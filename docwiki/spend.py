"""What the Claude API has cost this month, and the cap on it."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from .config import Settings, get_settings
from .db import now

# USD per million tokens (input, output): Anthropic's list prices when this
# was written. Override or add models with DOCWIKI_PRICE_OVERRIDES, e.g.
# "claude-haiku-5-5=0.10/0.50,my-model=3/15".
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-fable-5-2": (8.00, 40.00),
}
# Claude Haiku 5.5 costs more when the prompt is longer than 100K tokens.
LONG_PROMPT = {"claude-haiku-5-5": (100_000, (0.50, 2.50))}
# A model with no known price is counted at this rate, so the cap errs on the
# side of stopping early rather than overspending.
UNKNOWN_MODEL_PRICE = (10.00, 50.00)
CACHE_READ, CACHE_WRITE, BATCH = 0.1, 1.25, 0.5


def _overrides(settings: Settings) -> dict[str, tuple[float, float]]:
    result = {}
    for item in settings.price_overrides.split(","):
        model, _, price = item.strip().partition("=")
        try:
            price_in, price_out = (float(part) for part in price.split("/"))
        except ValueError:
            continue
        result[model.strip()] = (price_in, price_out)
    return result


def price_known(model: str, settings: Settings | None = None) -> bool:
    return model in PRICES or model in _overrides(settings or get_settings())


def cost_usd(model: str, *, input_tokens: int = 0, output_tokens: int = 0, cache_read_tokens: int = 0,
             cache_write_tokens: int = 0, batch: bool = False, settings: Settings | None = None) -> float:
    settings = settings or get_settings()
    overrides = _overrides(settings)
    price_in, price_out = overrides.get(model) or PRICES.get(model) or UNKNOWN_MODEL_PRICE
    if model in LONG_PROMPT and model not in overrides:
        limit, long_price = LONG_PROMPT[model]
        if input_tokens + cache_read_tokens + cache_write_tokens > limit:
            price_in, price_out = long_price
    total = (
        input_tokens * price_in
        + cache_read_tokens * price_in * CACHE_READ
        + cache_write_tokens * price_in * CACHE_WRITE
        + output_tokens * price_out
    ) / 1_000_000
    return total * (BATCH if batch else 1.0)


def record(conn: sqlite3.Connection, *, purpose: str, model: str, prompt, status: str, document_id: int | None = None,
           page_no: int | None = None, usage=None, batch: bool = False, error: str | None = None,
           request_id: str | None = None, custom_id: str | None = None, estimate_usd: float | None = None,
           settings: Settings | None = None) -> int:
    """Write one row for an API call. `usage` is the SDK's usage object."""
    tokens = dict(
        input_tokens=getattr(usage, "input_tokens", 0) or 0,
        output_tokens=getattr(usage, "output_tokens", 0) or 0,
        cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
        cache_write_tokens=getattr(usage, "cache_creation_input_tokens", 0) or 0,
    )
    cost = estimate_usd if estimate_usd is not None else cost_usd(model, batch=batch, settings=settings, **tokens)
    cur = conn.execute(
        "INSERT INTO api_calls(created_at, purpose, document_id, page_no, model, prompt_name, prompt_version,"
        " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, is_batch, cost_usd, status, error,"
        " request_id, custom_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (now(), purpose, document_id, page_no, model, prompt.name, prompt.version, tokens["input_tokens"],
         tokens["output_tokens"], tokens["cache_read_tokens"], tokens["cache_write_tokens"], 1 if batch else 0,
         cost, status, (error or None) and error[:1000], request_id, custom_id),
    )
    return cur.lastrowid


def settle(conn: sqlite3.Connection, custom_id: str, *, model: str, usage, status: str, error: str | None = None,
           settings: Settings | None = None) -> None:
    """Replace a batch request's estimate with what it really used."""
    tokens = dict(
        input_tokens=getattr(usage, "input_tokens", 0) or 0,
        output_tokens=getattr(usage, "output_tokens", 0) or 0,
        cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
        cache_write_tokens=getattr(usage, "cache_creation_input_tokens", 0) or 0,
    )
    conn.execute(
        "UPDATE api_calls SET model = ?, input_tokens = ?, output_tokens = ?, cache_read_tokens = ?,"
        " cache_write_tokens = ?, cost_usd = ?, status = ?, error = ? WHERE custom_id = ? AND status = 'pending'",
        (model, tokens["input_tokens"], tokens["output_tokens"], tokens["cache_read_tokens"],
         tokens["cache_write_tokens"], cost_usd(model, batch=True, settings=settings, **tokens), status,
         (error or None) and error[:1000], custom_id),
    )


def month_start() -> str:
    today = datetime.now(timezone.utc)
    return today.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")


def month_spend(conn: sqlite3.Connection) -> float:
    """This calendar month (UTC), including estimates for batches still running."""
    row = conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM api_calls WHERE created_at >= ?",
                       (month_start(),)).fetchone()
    return float(row[0])


@dataclass
class ClaudeState:
    code: str            # ok | no_key | cap
    spent: float
    cap: float

    @property
    def usable(self) -> bool:
        return self.code == "ok"


def state(conn: sqlite3.Connection, settings: Settings | None = None) -> ClaudeState:
    settings = settings or get_settings()
    spent = month_spend(conn)
    if not settings.anthropic_api_key:
        code = "no_key"
    elif spent >= settings.monthly_spend_cap_usd:
        code = "cap"
    else:
        code = "ok"
    return ClaudeState(code=code, spent=spent, cap=settings.monthly_spend_cap_usd)
