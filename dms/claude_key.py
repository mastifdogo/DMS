"""The Claude API key, set from the Settings page.

The key is kept in one file beside the database on the container's disk
(mode 0600, the service user's). It is never shown again, never logged, never
put in the database (whose backups go to the NAS) and never written to the
NAS. A key saved here wins over ANTHROPIC_API_KEY in the env file; removing
it falls back to that one."""

from __future__ import annotations

import os
import re
import tempfile

from .config import Settings, get_settings, key_file

_SHAPE = re.compile(r"^sk-ant-[A-Za-z0-9_\-]{20,300}$")


class InvalidKey(ValueError):
    """Something the person can act on; the message never contains the key."""


def clean(key: str) -> str:
    key = key.strip()
    if not key:
        raise InvalidKey("Paste the key first.")
    if not _SHAPE.match(key):
        raise InvalidKey("That does not look like a Claude API key: it starts with sk-ant- and has no spaces.")
    return key


def check(key: str) -> str:
    """Ask Anthropic whether the key is accepted, without spending anything:
    'ok', 'rejected', or 'unknown' when Anthropic could not be reached."""
    import anthropic

    try:
        anthropic.Anthropic(api_key=key, max_retries=0, timeout=15.0).models.list(limit=1)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
        return "rejected"
    except Exception:  # no network, a timeout, Anthropic down: not the key's fault
        return "unknown"
    return "ok"


def save(key: str, settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    target = key_file(settings)
    handle, temp = tempfile.mkstemp(dir=target.parent, prefix=".key-")
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w") as stream:
            stream.write(clean(key) + "\n")
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def remove(settings: Settings | None = None) -> bool:
    try:
        key_file(settings or get_settings()).unlink()
        return True
    except FileNotFoundError:
        return False


def view(settings: Settings | None = None) -> dict:
    """What the Settings page may show: where the key comes from and its last
    four characters, never the key."""
    settings = settings or get_settings()
    key = settings.anthropic_api_key
    return {"source": settings.api_key_source, "ending": key[-4:] if len(key) >= 24 else ""}
