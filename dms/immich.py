"""Sending photos to Immich, the self-hosted photo library, through its API.

Optional, set on Settings → Immich: the server's address, an API key made in
Immich (Account Settings → API Keys, with the asset.upload permission), and
whether each new photo is sent. Photos already in DMS are sent with the
"Send existing photos" button. DMS keeps its own copy: Immich gets one too.

- A photo is a document whose original is an image (JPEG, PNG, TIFF, HEIC).
  PDFs are never sent.
- The worker uploads them (job kind "immich"), one at a time, from the
  original on the NAS. Immich answers "duplicate" for a photo it already has,
  which counts as done.
- The key is kept like the Claude key: one file beside the database, mode
  0600, never shown again, never logged, not in the database or on the NAS.
- Documents tagged local_only are sent too by default (Immich is a server of
  your own, not an outside service); "Send photos tagged local_only" turns
  that off.
- An Immich served over https with a self-signed certificate is reached with
  "Check Immich's certificate" unticked. Immich is on the local network, so
  it is never reached through a proxy set for the internet.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import sqlite3
import ssl
import tempfile
import uuid
from pathlib import Path
from urllib import error, request
from urllib.parse import urlsplit

from . import db, jobs, storage
from .config import Settings, get_settings

PHOTO_TYPES = ("image/jpeg", "image/png", "image/tiff", "image/heic", "image/heif")
KEY_FILE_NAME = "immich-api-key"
_KEY_SHAPE = re.compile(r"^[A-Za-z0-9_\-]{16,200}$")
TIMEOUT = 120
USER_AGENT = "DMS (Immich upload)"


class ImmichError(Exception):
    """A send that failed. `retry` is False when trying again cannot help."""

    def __init__(self, message: str, retry: bool = True):
        super().__init__(message)
        self.retry = retry


class InvalidSetting(ValueError):
    """Something the person can act on; the message never contains the key."""


# ---- settings ------------------------------------------------------------------

def key_file(settings: Settings | None = None) -> Path:
    settings = settings or get_settings()
    return settings.db_path.parent / KEY_FILE_NAME


def read_key(settings: Settings | None = None) -> str:
    try:
        path = key_file(settings)
        if path.stat().st_size > 1024:
            return ""
        return path.read_text().strip()
    except (OSError, ValueError):
        return ""


def clean_url(url: str) -> str:
    """The server's address as Immich's own pages show it, without /api."""
    url = url.strip().rstrip("/")
    if not url:
        raise InvalidSetting("Enter Immich's address, e.g. http://immich.lan:2283.")
    if url.endswith("/api"):
        url = url[:-4]
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise InvalidSetting("Immich's address starts with http:// or https://, e.g. http://immich.lan:2283.")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise InvalidSetting("Enter just Immich's address, without a login, ? or #.")
    if len(url) > 300:
        raise InvalidSetting("That address is too long.")
    return url


def clean_key(key: str) -> str:
    key = key.strip()
    if not _KEY_SHAPE.match(key):
        raise InvalidSetting("That does not look like an Immich API key: letters and digits, no spaces.")
    return key


def save_key(key: str, settings: Settings | None = None) -> None:
    target = key_file(settings)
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
        key_file(settings).unlink()
        return True
    except FileNotFoundError:
        return False


def load(conn: sqlite3.Connection, settings: Settings | None = None) -> dict:
    """What Settings shows: never the key, only its last four characters."""
    key = read_key(settings)
    url = db.kv_get(conn, "immich_url", "") or ""
    return {
        "url": url,
        "send_new": db.kv_get(conn, "immich_send_new", "0") == "1",
        "send_local_only": sends_local_only(conn),
        "verify_tls": verifies_tls(conn),
        "key_set": bool(key),
        "key_ending": key[-4:] if len(key) >= 16 else "",
        "ready": bool(url and key),
    }


def save_settings(conn: sqlite3.Connection, url: str, send_new: bool, send_local_only: bool = True,
                  verify_tls: bool = True) -> None:
    db.kv_set(conn, "immich_url", clean_url(url) if url.strip() else "")
    db.kv_set(conn, "immich_send_new", "1" if send_new else "0")
    db.kv_set(conn, "immich_send_local_only", "1" if send_local_only else "0")
    db.kv_set(conn, "immich_verify_tls", "1" if verify_tls else "0")


def sends_local_only(conn: sqlite3.Connection) -> bool:
    return db.kv_get(conn, "immich_send_local_only", "1") != "0"


def verifies_tls(conn: sqlite3.Connection) -> bool:
    return db.kv_get(conn, "immich_verify_tls", "1") != "0"


# ---- talking to Immich ---------------------------------------------------------

def _opener(verify_tls: bool) -> request.OpenerDirector:
    context = ssl.create_default_context()
    if not verify_tls:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    # Immich is on the local network: never through a proxy set for the internet.
    return request.build_opener(request.ProxyHandler({}), request.HTTPSHandler(context=context))


def _call(url: str, key: str, path: str, *, data: bytes | None = None, content_type: str | None = None,
          timeout: int = TIMEOUT, verify_tls: bool = True) -> tuple[int, dict]:
    headers = {"x-api-key": key, "Accept": "application/json", "User-Agent": USER_AGENT}
    if content_type:
        headers["Content-Type"] = content_type
    req = request.Request(url + "/api" + path, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with _opener(verify_tls).open(req, timeout=timeout) as answer:
            body = answer.read(1024 * 1024)
            return answer.status, (json.loads(body) if body else {})
    except error.HTTPError as exc:
        try:
            detail = json.loads(exc.read(64 * 1024) or b"{}")
        except ValueError:
            detail = {}
        message = detail.get("message") if isinstance(detail, dict) else None
        if isinstance(message, list):
            message = "; ".join(str(m) for m in message)
        if exc.code in (401, 403):
            raise ImmichError(f"Immich refused the API key ({exc.code}{': ' + str(message) if message else ''}). "
                              "Check it has the asset.upload permission.", retry=False) from None
        raise ImmichError(f"Immich answered {exc.code}{': ' + str(message) if message else ''}",
                          retry=exc.code >= 500 or exc.code == 429) from None
    except (error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise ImmichError(f"Immich's certificate at {url} is not trusted ({reason.verify_message}). If it uses a "
                              "self-signed certificate, untick “Check Immich's certificate”.", retry=False) from None
        raise ImmichError(f"Immich could not be reached at {url}: {reason}") from None
    except ValueError:
        raise ImmichError(f"{url} did not answer like Immich (is that its address?)") from None


def check(url: str, key: str, verify_tls: bool = True) -> str:
    """'ok', or why not, in words. Uses the key on a read-only call."""
    try:
        status, me = _call(url, key, "/users/me", timeout=15, verify_tls=verify_tls)
    except ImmichError as exc:
        return str(exc)
    if status != 200 or not isinstance(me, dict):
        return f"{url} did not answer like Immich (is that its address?)"
    return "ok"


def _multipart(fields: dict[str, str], file_field: str, filename: str, media_type: str, content: bytes) -> tuple[bytes, str]:
    boundary = "dms-" + uuid.uuid4().hex
    out = bytearray()
    for name, value in fields.items():
        out += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
    safe = filename.replace('"', "").replace("\r", "").replace("\n", "")
    out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{safe}\"\r\n"
            f"Content-Type: {media_type}\r\n\r\n").encode()
    out += content
    out += f"\r\n--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


# ---- queueing and sending ------------------------------------------------------

def is_photo(media_type: str) -> bool:
    return media_type in PHOTO_TYPES


def _queue(conn: sqlite3.Connection, document_id: int, why: str) -> bool:
    cur = conn.execute(
        "INSERT INTO immich_sends(document_id, status, requested_by, updated_at) VALUES (?, 'queued', ?, ?)"
        " ON CONFLICT(document_id) DO UPDATE SET status = 'queued', error = NULL, requested_by = excluded.requested_by,"
        " updated_at = excluded.updated_at WHERE immich_sends.status = 'failed'",
        (document_id, why, db.now()),
    )
    if cur.rowcount:
        jobs.enqueue(conn, "immich", {"document_id": document_id}, max_attempts=5)
        return True
    return False


def queue_new(conn: sqlite3.Connection, document_id: int, media_type: str, settings: Settings | None = None) -> bool:
    """A document just taken in: queued for Immich when it is a photo and
    sending new photos is on. Called inside the ingest's transaction."""
    if not is_photo(media_type) or db.kv_get(conn, "immich_send_new", "0") != "1":
        return False
    if not sends_local_only(conn) and conn.execute(
            "SELECT local_only FROM documents WHERE id = ?", (document_id,)).fetchone()[0]:
        return False
    if not (db.kv_get(conn, "immich_url", "") and read_key(settings)):
        return False
    return _queue(conn, document_id, "new upload")


def _kept_back(conn: sqlite3.Connection) -> str:
    """SQL that leaves out the photos that are not to go (local_only, when that is off)."""
    return "" if sends_local_only(conn) else " AND d.local_only = 0"


def queue_existing(conn: sqlite3.Connection) -> int:
    """Every photo not sent yet (and every one that failed): queued. Returns how many."""
    placeholders = ",".join("?" * len(PHOTO_TYPES))
    rows = conn.execute(
        f"SELECT d.id FROM documents d LEFT JOIN immich_sends s ON s.document_id = d.id"
        f" WHERE d.media_type IN ({placeholders}) AND (s.document_id IS NULL OR s.status = 'failed')"
        f"{_kept_back(conn)} ORDER BY d.id",
        PHOTO_TYPES,
    ).fetchall()
    conn.execute("BEGIN IMMEDIATE")
    try:
        queued = sum(1 for row in rows if _queue(conn, row["id"], "send existing"))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return queued


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    result = {"queued": 0, "sent": 0, "duplicate": 0, "failed": 0}
    for row in conn.execute("SELECT status, COUNT(*) FROM immich_sends GROUP BY status"):
        result[row[0]] = row[1]
    placeholders = ",".join("?" * len(PHOTO_TYPES))
    result["photos"] = conn.execute(f"SELECT COUNT(*) FROM documents WHERE media_type IN ({placeholders})", PHOTO_TYPES).fetchone()[0]
    result["not_sent"] = conn.execute(
        f"SELECT COUNT(*) FROM documents d LEFT JOIN immich_sends s ON s.document_id = d.id"
        f" WHERE d.media_type IN ({placeholders}) AND (s.document_id IS NULL OR s.status = 'failed'){_kept_back(conn)}",
        PHOTO_TYPES,
    ).fetchone()[0]
    last = conn.execute("SELECT error FROM immich_sends WHERE status = 'failed' ORDER BY updated_at DESC LIMIT 1").fetchone()
    result["last_error"] = last[0] if last else ""
    return result


def _record(conn: sqlite3.Connection, document_id: int, status: str, asset_id: str | None = None, err: str | None = None) -> None:
    conn.execute(
        "UPDATE immich_sends SET status = ?, asset_id = COALESCE(?, asset_id), error = ?, updated_at = ? WHERE document_id = ?",
        (status, asset_id, err, db.now(), document_id),
    )


def send(conn: sqlite3.Connection, document_id: int, settings: Settings | None = None) -> str:
    """Upload one photo's original. Returns 'sent', 'duplicate' or 'skipped'.
    Raises ImmichError (the worker retries when `retry`) or StorageUnavailable."""
    settings = settings or get_settings()
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    pending = conn.execute("SELECT status FROM immich_sends WHERE document_id = ?", (document_id,)).fetchone()
    if doc is None or pending is None or pending["status"] != "queued":
        return "skipped"  # deleted, or already done by another job
    url, key = db.kv_get(conn, "immich_url", "") or "", read_key(settings)
    if not (url and key):
        raise ImmichError("Immich isn't set up any more (Settings → Immich)", retry=False)
    if doc["local_only"] and not sends_local_only(conn):
        # Tagged local_only after it was queued: not sent, and not counted as
        # failed. It is sent if photos tagged local_only are allowed again.
        conn.execute("DELETE FROM immich_sends WHERE document_id = ?", (document_id,))
        return "skipped"
    storage.require_data(settings)
    path = settings.data_dir / doc["original_path"]
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        raise ImmichError(f"the original is missing on the NAS: {doc['original_path']}", retry=False) from None
    except OSError as exc:
        raise storage.StorageUnavailable(str(exc)) from None
    stamp = doc["created_at"]
    if doc["document_date"] and re.match(r"^\d{4}-\d{2}-\d{2}$", doc["document_date"]):
        stamp = doc["document_date"] + "T12:00:00+00:00"
    media_type = doc["media_type"] or mimetypes.guess_type(doc["original_name"])[0] or "application/octet-stream"
    body, content_type = _multipart(
        {
            # Older Immich releases need the device fields; newer ones ignore them.
            "deviceAssetId": f"dms-{doc['id']}-{doc['sha256'][:16]}",
            "deviceId": "DMS",
            # Immich reads the date from the photo's EXIF data; these are the fallback.
            "fileCreatedAt": stamp,
            "fileModifiedAt": stamp,
            "filename": doc["original_name"],
        },
        "assetData", doc["original_name"], media_type, content,
    )
    status, answer = _call(url, key, "/assets", data=body, content_type=content_type, verify_tls=verifies_tls(conn))
    asset_id = str(answer.get("id") or "") if isinstance(answer, dict) else ""
    outcome = "duplicate" if (isinstance(answer, dict) and answer.get("status") == "duplicate") or status == 200 else "sent"
    _record(conn, document_id, outcome, asset_id or None)
    return outcome


def give_up(conn: sqlite3.Connection, document_id: int, message: str) -> None:
    _record(conn, document_id, "failed", err=message[:500])
