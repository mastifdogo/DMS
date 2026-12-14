"""Updates from GitHub, seen from the app.

The app runs unprivileged and cannot (and must not) replace its own code. It
only *asks*: an empty file `run-now` for "check now", and a file `auto`
holding the word `on` for automatic updates, and `github-token` holding a
read-only GitHub token (needed once the repository is private), all in a
folder it owns. A root
program, /usr/local/sbin/dms-update, does the rest and writes what
happened to status.json, which the app shows. The app never says which
version or from where: that comes from GitHub and a root-owned file."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import __version__
from .config import Settings, get_settings

VERSION_FILE = Path("/opt/dms/VERSION")
REPO_FILE = Path("/etc/dms/update-repo")
_FIELDS = ("state", "message", "current", "latest", "installed", "started_at", "finished_at", "token")
# What a GitHub token looks like (classic ghp_..., fine-grained github_pat_...).
TOKEN_RE = re.compile(r"[A-Za-z0-9_]{20,255}")


def config_dir(settings: Settings) -> Path:
    return settings.db_path.parent / "update-config"


def status_file(settings: Settings) -> Path:
    return settings.db_path.parent / "update-status" / "status.json"


def available(settings: Settings | None = None) -> bool:
    """False on a development machine: there is no updater to ask."""
    return config_dir(settings or get_settings()).is_dir()


def installed_version() -> str:
    try:
        return VERSION_FILE.read_text().strip() or f"v{__version__}"
    except OSError:
        return f"v{__version__}"


def repository() -> str:
    try:
        return REPO_FILE.read_text().strip().splitlines()[0]
    except (OSError, IndexError):
        return ""


def status(settings: Settings | None = None) -> dict | None:
    """What the updater last reported, or None if it has never run."""
    try:
        raw = json.loads(status_file(settings or get_settings()).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return {key: str(raw.get(key) or "")[:500] for key in _FIELDS}


def auto_on(settings: Settings | None = None) -> bool:
    try:
        return (config_dir(settings or get_settings()) / "auto").read_text().strip() == "on"
    except OSError:
        return False


def set_auto(on: bool, settings: Settings | None = None) -> None:
    path = config_dir(settings or get_settings()) / "auto"
    if on:
        path.write_text("on")
    else:
        path.unlink(missing_ok=True)


def request_check(settings: Settings | None = None) -> None:
    """Ask the updater to look now. It installs a newer release if there is one."""
    (config_dir(settings or get_settings()) / "run-now").touch()


def pending(settings: Settings | None = None) -> bool:
    cfg = config_dir(settings or get_settings())
    return (cfg / "run-now").exists() or (cfg / "github-token").exists()


def save_token(token: str, settings: Settings | None = None) -> None:
    """Hand a GitHub token (or "clear") to the updater, which moves it into a
    root-only file and then checks for updates with it. The app never keeps
    it and can't read it back."""
    token = token.strip()
    if token != "clear" and not TOKEN_RE.fullmatch(token):
        raise ValueError("That doesn't look like a GitHub token (github_pat_... or ghp_...).")
    path = config_dir(settings or get_settings()) / "github-token"
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")


def view(settings: Settings | None = None) -> dict:
    """Everything the Updates page shows."""
    settings = settings or get_settings()
    return {
        "available": available(settings), "installed": installed_version(), "repository": repository(),
        "status": status(settings), "auto": auto_on(settings), "pending": pending(settings),
        "token": token_state(settings),
    }


def token_state(settings: Settings | None = None) -> str:
    """"saved", "none", or "" before the updater has said."""
    if (config_dir(settings or get_settings()) / "github-token").exists():
        return "pending"
    return (status(settings) or {}).get("token", "")
