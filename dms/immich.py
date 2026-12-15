"""Pictures to Immich: every picture DMS takes in (an upload, the Import
share, the consume folder) is also sent to an Immich server on the local
network, once it is set up on Settings → Immich.

Only pictures go (JPEG, PNG, TIFF, HEIC); PDFs stay in DMS. The original file
is sent unchanged, so Immich reads its own date and place from it. DMS keeps
its copy and everything it does with it (OCR, Claude, tags) as before.

The server's address and choices are kept in the database (``kv``). The API
key is kept like the Claude key: one file beside the database on the
container's disk, mode 0600, never in the database (its backups go to the
NAS), never shown again and never logged.

Sending is a worker job, so a slow or switched-off Immich never holds up an
upload. A job that cannot reach Immich is tried again for about 45 minutes;
after that the picture is marked failed and "Retry failed" on the Settings
page queues it again. Pictures that were in DMS before Immich was set up are
sent only when someone presses "Send pictures already in DMS"."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import ssl
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import db, jobs, storage
from .config import Settings, get_settings
from .db import now

log = logging.getLogger("dms.immich")

KV_KEY = "immich"
KEY_FILE_NAME = "immich-api-key"
DEFAULTS = {"enabled": False, "url": "", "include_local_only": True, "verify_tls": True}
PICTURE_TYPES = ("image/jpeg", "image/png", "image/tiff", "image/heic", "image/heif")
JOB_KIND = "immich"
MAX_ATTEMPTS = 10          # with the job queue's back-off: about 45 minutes of trying
TIMEOUT = 15               # seconds to connect and for each read; an upload gets more
UPLOAD_TIMEOUT = 300
DEVICE_ID = "DMS"


class ImmichError(Exception):
    """A failure; the message is for a person. `retry` is False when trying
    again cannot help until something is changed (the key, the address)."""

    def __init__(self, message: str, retry: bool = True):
        super().__init__(message)
        self.retry = retry


# --- settings ---------------------------------------------------------------------

def load(conn: sqlite3.Connection) -> dict:
    try:
        saved = json.loads(db.kv_get(conn, KV_KEY, "") or "{}")
    except ValueError:
        saved = {}
    return {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}


def save(conn: sqlite3.Connection, cfg: dict) -> None:
    db.kv_set(conn, KV_KEY, json.dumps({k: cfg[k] for k in DEFAULTS}))


def _on(value: object) -> bool:
    return str(value).lower() in ("on", "1", "true", "yes")


def clean_url(url: str) -> str:
    """The server's address as DMS keeps it: scheme, host and port, without
    a trailing / or /api. Raises ValueError with a message for a person."""
    url = str(url).strip()
    if not url:
        raise ValueError("is needed")
    if "://" not in url:
        url = "http://" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("must be an address such as http://192.168.1.20:2283")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("must be just the address, such as http://192.168.1.20:2283")
    try:
        parts.port
    except ValueError:
        raise ValueError("has a port that is not a number") from None
    path = re.sub(r"/+$", "", parts.path)
    path = re.sub(r"/api$", "", path)
    return f"{parts.scheme}://{parts.netloc}{path}"


def clean_key(key: str) -> str:
    key = str(key).strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-.]{20,200}", key):
        raise ValueError("does not look like an Immich API key (letters and digits, no spaces)")
    return key


def from_form(enabled: object = "", url: str = "", key: str = "", include_local_only: object = "",
              verify_tls: object = "", key_saved: bool = False) -> tuple[dict, str, dict[str, str]]:
    """The Settings form: (settings, new key or "", {field: problem})."""
    errors: dict[str, str] = {}
    cfg = {"enabled": _on(enabled), "url": str(url).strip(), "include_local_only": _on(include_local_only),
           "verify_tls": _on(verify_tls)}
    if cfg["url"] or cfg["enabled"]:
        try:
            cfg["url"] = clean_url(url)
        except ValueError as exc:
            errors["url"] = str(exc)
    key = str(key).strip()
    if key:
        try:
            key = clean_key(key)
        except ValueError as exc:
            errors["key"] = str(exc)
    elif cfg["enabled"] and not key_saved:
        errors["key"] = "is needed the first time"
    return cfg, key, errors


def key_file(settings: Settings) -> Path:
    return settings.db_path.parent / KEY_FILE_NAME


def read_key(settings: Settings | None = None) -> str:
    try:
        path = key_file(settings or get_settings())
        if path.stat().st_size > 1024:
            return ""
        return path.read_text().strip()
    except (OSError, ValueError):
        return ""


def save_key(key: str, settings: Settings | None = None) -> None:
    target = key_file(settings or get_settings())
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=target.parent, prefix=".immich-")
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w") as stream:
            stream.write(clean_key(key) + "\n")
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def remove_key(settings: Settings | None = None) -> bool:
    try:
        key_file(settings or get_settings()).unlink()
        return True
    except FileNotFoundError:
        return False


def active(conn: sqlite3.Connection, settings: Settings | None = None) -> dict | None:
    """The settings when pictures are to be sent, else None."""
    cfg = load(conn)
    if cfg["enabled"] and cfg["url"] and read_key(settings):
        return cfg
    return None


# --- talking to Immich --------------------------------------------------------------

def _opener(cfg: dict) -> urllib.request.OpenerDirector:
    context = ssl.create_default_context()
    if not cfg.get("verify_tls", True):
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    # Immich is on the local network: never through a proxy set for the internet.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))


def _request(cfg: dict, key: str, method: str, path: str, body: bytes | None = None,
             content_type: str | None = None, timeout: float = TIMEOUT) -> tuple[int, dict]:
    headers = {"Accept": "application/json", "x-api-key": key, "User-Agent": "DMS"}
    if content_type:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(cfg["url"] + "/api" + path, data=body, method=method, headers=headers)
    try:
        with _opener(cfg).open(request, timeout=timeout) as response:
            status, raw = response.status, response.read(1024 * 1024)
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read(64 * 1024)
    except ssl.SSLCertVerificationError as exc:
        raise ImmichError(f"Immich's certificate is not trusted ({exc.verify_message}). Untick "
                          "“Check Immich's certificate” if it uses a self-signed one.", retry=False) from exc
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ImmichError(f"Immich at {cfg['url']} could not be reached: {reason}") from exc
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        data = {}
    if status in (401, 403):
        raise ImmichError("Immich refused the API key" + (f": {data.get('message')}" if data.get("message") else "")
                          + ". Check it under Account Settings → API Keys in Immich (it needs the asset.upload"
                            " permission).", retry=False)
    if status == 404:
        raise ImmichError(f"There is no Immich API at {cfg['url']}/api. Check the address.", retry=False)
    if status >= 500:
        raise ImmichError(f"Immich answered with an error ({status}).")
    if status >= 400:
        message = data.get("message")
        if isinstance(message, list):
            message = "; ".join(map(str, message))
        raise ImmichError(f"Immich did not accept it ({status}): {message or 'no reason given'}", retry=False)
    return status, data if isinstance(data, dict) else {}


def check(cfg: dict, key: str) -> str:
    """Whether DMS can talk to Immich with this key; a sentence for the page.
    Raises ImmichError."""
    _, me = _request(cfg, key, "GET", "/users/me")
    who = me.get("email") or me.get("name") or "the key's owner"
    try:
        _, about = _request(cfg, key, "GET", "/server/about")
        version = about.get("version")
    except ImmichError:
        version = None
    return f"Connected to Immich{' ' + version if version else ''} at {cfg['url']} as {who}."


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _multipart(fields: dict[str, str], file_field: str, filename: str, media_type: str,
               content: bytes) -> tuple[bytes, str]:
    boundary = "dms-" + secrets.token_hex(16)
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    safe = filename.replace('"', "_").replace("\r", "_").replace("\n", "_")
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{safe}"\r\n'
                 f"Content-Type: {media_type}\r\n\r\n".encode("utf-8"))
    parts.append(content)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def upload(cfg: dict, key: str, path: Path, name: str, media_type: str, device_asset_id: str) -> tuple[str, str]:
    """Send one file. Returns (asset id, "created" or "duplicate")."""
    stat = path.stat()
    body, content_type = _multipart(
        {"deviceAssetId": device_asset_id, "deviceId": DEVICE_ID,
         "fileCreatedAt": _iso(stat.st_mtime), "fileModifiedAt": _iso(stat.st_mtime)},
        "assetData", name, media_type, path.read_bytes())
    status, data = _request(cfg, key, "POST", "/assets", body, content_type, timeout=UPLOAD_TIMEOUT)
    outcome = data.get("status") or ("duplicate" if data.get("duplicate") else "created")
    return str(data.get("id") or ""), "duplicate" if outcome == "duplicate" else "created"


# --- the queue ------------------------------------------------------------------------

def is_picture(media_type: str | None) -> bool:
    return (media_type or "") in PICTURE_TYPES


def queue(conn: sqlite3.Connection, document_id: int) -> bool:
    """Queue one picture for Immich (no-op for a PDF, or one already sent or queued).
    Call inside the caller's transaction."""
    row = conn.execute("SELECT status FROM immich_uploads WHERE document_id = ?", (document_id,)).fetchone()
    if row and row["status"] in ("queued", "sent", "duplicate"):
        return False
    conn.execute("INSERT INTO immich_uploads(document_id, status, queued_at) VALUES (?, 'queued', ?)"
                 " ON CONFLICT(document_id) DO UPDATE SET status = 'queued', error = NULL, queued_at = excluded.queued_at",
                 (document_id, now()))
    jobs.enqueue(conn, JOB_KIND, {"immich_document_id": document_id}, max_attempts=MAX_ATTEMPTS)
    return True


def on_ingest(conn: sqlite3.Connection, document_id: int, media_type: str, settings: Settings | None = None) -> None:
    """A new document came in: a picture is queued if Immich is set up."""
    if is_picture(media_type) and active(conn, settings):
        queue(conn, document_id)


def _pictures_sql(cfg: dict) -> str:
    where = "media_type IN (" + ", ".join(f"'{t}'" for t in PICTURE_TYPES) + ")"
    if not cfg["include_local_only"]:
        where += " AND local_only = 0"
    return where


def backlog(conn: sqlite3.Connection, cfg: dict | None = None) -> int:
    """Pictures in DMS that have never been queued for Immich."""
    cfg = cfg or load(conn)
    return conn.execute(f"SELECT COUNT(*) FROM documents WHERE {_pictures_sql(cfg)}"
                        " AND id NOT IN (SELECT document_id FROM immich_uploads)").fetchone()[0]


def queue_backlog(conn: sqlite3.Connection, cfg: dict | None = None) -> int:
    """Queue every picture already in DMS that has not gone to Immich."""
    cfg = cfg or load(conn)
    ids = [row[0] for row in conn.execute(
        f"SELECT id FROM documents WHERE {_pictures_sql(cfg)}"
        " AND id NOT IN (SELECT document_id FROM immich_uploads) ORDER BY id")]
    conn.execute("BEGIN IMMEDIATE")
    try:
        for document_id in ids:
            queue(conn, document_id)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(ids)


def retry_failed(conn: sqlite3.Connection) -> int:
    ids = [row[0] for row in conn.execute("SELECT document_id FROM immich_uploads WHERE status = 'failed'")]
    conn.execute("BEGIN IMMEDIATE")
    try:
        for document_id in ids:
            queue(conn, document_id)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(ids)


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    result = {"queued": 0, "sent": 0, "duplicate": 0, "skipped": 0, "failed": 0}
    for row in conn.execute("SELECT status, COUNT(*) FROM immich_uploads GROUP BY status"):
        result[row[0]] = row[1]
    return result


def last_error(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT error FROM immich_uploads WHERE status IN ('failed', 'queued') AND error IS NOT NULL"
                       " ORDER BY queued_at DESC LIMIT 1").fetchone()
    return row[0] if row else ""


def _mark(conn: sqlite3.Connection, document_id: int, status: str, error: str | None = None,
          asset_id: str | None = None) -> None:
    conn.execute("UPDATE immich_uploads SET status = ?, error = ?, asset_id = COALESCE(?, asset_id),"
                 " sent_at = CASE WHEN ? IN ('sent', 'duplicate') THEN ? ELSE sent_at END WHERE document_id = ?",
                 (status, error, asset_id, status, now(), document_id))


def push(conn: sqlite3.Connection, document_id: int, settings: Settings | None = None) -> str:
    """The worker's step: send one queued picture. Returns what happened.
    Raises ImmichError (to be tried again when .retry) or StorageUnavailable."""
    settings = settings or get_settings()
    row = conn.execute("SELECT status FROM immich_uploads WHERE document_id = ?", (document_id,)).fetchone()
    if row is None or row["status"] != "queued":
        return "nothing to do"
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    cfg, key = load(conn), read_key(settings)
    if doc is None or not is_picture(doc["media_type"]):
        _mark(conn, document_id, "skipped", "not a picture")
        return "skipped"
    if not (cfg["enabled"] and cfg["url"] and key):
        _mark(conn, document_id, "skipped", "sending to Immich was switched off")
        return "skipped"
    if doc["local_only"] and not cfg["include_local_only"]:
        _mark(conn, document_id, "skipped", "tagged local_only")
        return "skipped"
    storage.require_data(settings)
    path = storage.resolve(doc["original_path"], settings)
    if not path.is_file():
        raise ImmichError(f"the original is missing from the NAS: {doc['original_path']}", retry=False)
    asset_id, outcome = upload(cfg, key, path, doc["original_name"], doc["media_type"], f"dms-{document_id}")
    _mark(conn, document_id, "sent" if outcome == "created" else "duplicate", asset_id=asset_id or None)
    log.info("document %s sent to Immich: %s %s", document_id, outcome, asset_id)
    return outcome


def note_error(conn: sqlite3.Connection, document_id: int, error: str, final: bool) -> None:
    _mark(conn, document_id, "failed" if final else "queued", error[:500])
