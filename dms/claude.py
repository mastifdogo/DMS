"""The one place that calls the Claude API. Every call is checked against the
spend cap first and recorded afterwards. The API key is never logged."""

from __future__ import annotations

import logging
import sqlite3

import anthropic

from . import db, spend
from .config import Settings, get_settings
from .prompts import Prompt

log = logging.getLogger("dms.claude")

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that accept `fallbacks: "default"`: a request declined by a safety
# classifier is retried on another model inside the same call.
FALLBACK_MODELS = {"claude-sonnet-5-5", "claude-opus-5-5", "claude-opus-5"}


class ClaudeError(Exception):
    """A call failed. `retry` says whether trying again later can help."""

    def __init__(self, message: str, retry: bool = False):
        super().__init__(message)
        self.retry = retry


class ClaudeUnavailable(ClaudeError):
    """No API key is configured."""


class SpendCapReached(ClaudeError):
    """This month's spend cap has been reached; API calls are paused."""


class ClaudeRefused(ClaudeError):
    """The model declined the request."""


class ClaudeTruncated(ClaudeError):
    """The answer hit max_tokens before it was finished."""


def get_client(settings: Settings | None = None) -> anthropic.Anthropic:
    settings = settings or get_settings()
    return anthropic.Anthropic(api_key=settings.anthropic_api_key, max_retries=2, timeout=300.0)


def ensure_usable(conn: sqlite3.Connection, settings: Settings) -> None:
    state = spend.state(conn, settings)
    if state.code == "no_key":
        raise ClaudeUnavailable("no Claude API key is set (Settings, or ANTHROPIC_API_KEY)")
    if state.code == "cap":
        raise SpendCapReached(f"monthly spend cap reached (${state.spent:.2f} of ${state.cap:.2f})")


def request_params(*, model: str, system: str, content, max_tokens: int, effort: str = "", schema: dict | None = None) -> dict:
    """The Messages API parameters for one request. Used for direct calls and,
    unchanged, for requests inside a batch."""
    params: dict = dict(model=model, max_tokens=max_tokens, system=system,
                        messages=[{"role": "user", "content": content}])
    output_config: dict = {}
    if effort:
        output_config["effort"] = effort
    if schema is not None:
        output_config["format"] = {"type": "json_schema", "schema": schema}
    if output_config:
        params["output_config"] = output_config
    return params


def text_of(message) -> str:
    """The answer's text. Blocks are read by type: a response can begin with thinking blocks."""
    return "".join(block.text for block in message.content if block.type == "text").strip()


def check_stop(message) -> None:
    if message.stop_reason == "refusal":
        details = getattr(message, "stop_details", None)
        category = getattr(details, "category", None)
        raise ClaudeRefused("the model declined the request" + (f" ({category})" if category else ""))
    if message.stop_reason == "max_tokens":
        raise ClaudeTruncated("the answer was cut off at max_tokens")


def complete(conn: sqlite3.Connection, *, purpose: str, prompt: Prompt, params: dict, document_id: int | None = None,
             page_no: int | None = None, settings: Settings | None = None) -> str:
    """Make one call and return the answer's text."""
    settings = settings or get_settings()
    ensure_usable(conn, settings)
    client = get_client(settings)
    model = params["model"]
    common = dict(purpose=purpose, prompt=prompt, document_id=document_id, page_no=page_no, settings=settings)
    try:
        if settings.claude_fallbacks and model in FALLBACK_MODELS:
            message = client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **params)
        else:
            message = client.messages.create(**params)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
        _remember_error(conn, "The Claude API key was rejected. Replace it in Settings.")
        spend.record(conn, model=model, status="error", error=f"{type(exc).__name__}", **common)
        raise ClaudeError("the API key was rejected", retry=False) from exc
    except anthropic.BadRequestError as exc:
        spend.record(conn, model=model, status="error", error=exc.message, **common)
        raise ClaudeError(f"the request was rejected: {exc.message}", retry=False) from exc
    except anthropic.APIStatusError as exc:   # rate limit, overload, server error (after the SDK's own retries)
        spend.record(conn, model=model, status="error", error=f"HTTP {exc.status_code}", **common)
        raise ClaudeError(f"the API answered HTTP {exc.status_code}", retry=True) from exc
    except anthropic.APIConnectionError as exc:
        spend.record(conn, model=model, status="error", error="connection failed", **common)
        raise ClaudeError("could not reach the API", retry=True) from exc

    served_by = getattr(message, "model", None) or model
    request_id = getattr(message, "_request_id", None)
    try:
        check_stop(message)
    except ClaudeRefused as exc:
        spend.record(conn, model=served_by, status="refusal", usage=message.usage, error=str(exc),
                     request_id=request_id, **common)
        raise
    except ClaudeTruncated as exc:
        spend.record(conn, model=served_by, status="truncated", usage=message.usage, error=str(exc),
                     request_id=request_id, **common)
        raise
    spend.record(conn, model=served_by, status="ok", usage=message.usage, request_id=request_id, **common)
    db.kv_set(conn, "claude_last_error", "")
    return text_of(message)


def _remember_error(conn: sqlite3.Connection, message: str) -> None:
    db.kv_set(conn, "claude_last_error", message)
    log.error("%s", message)
