"""The Samba share: desktops on the network browse the archive as folders.

Two shares, both behind one login set on Settings → Samba share:

- **Documents** (read-only): a folder per tag, a subfolder per subtag
  ("finance/taxes" is Finance › Taxes), and in each the documents carrying
  that tag, under readable names ("2025-03-14 Hydro One - Bill.pdf"). A
  document with several tags is in each of their folders; one without tags is
  in "Untagged". The folders are links kept by the worker in
  /var/lib/dms/smb-view on the container's own disk, pointing at the files
  under /data: nothing is copied and nothing is written to the NAS for them.
  Documents tagged ``local_only`` are left out unless Settings says otherwise.
- **Import** (optional, writable): the consume folder, /data/consume. A file
  dropped there is taken in like an upload; a ``local_only`` folder in it
  keeps its documents away from Claude, as it always has.

The app runs unprivileged and cannot configure Samba. As with the
certificate's names, it only asks: it writes what it wants (and a new password,
if one was typed) to smb-config/request, in a folder it owns. A root unit
(dms-smb.path → ``dms smb apply-requests``) checks every value again, writes
/etc/samba/smb.conf, sets the password, starts or stops smbd and records the
outcome in update-status/smb.json, where only root writes. The password is
never stored by DMS: Samba keeps only its hash.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import stat as stat_module
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from . import db
from .config import Settings, get_settings
from .ingest import LOCAL_ONLY, TAG_SEPARATOR

log = logging.getLogger("dms.smb")

KV_KEY = "smb_share"
VIEW_KEY = "smb_view"
DEFAULTS = {"enabled": False, "username": "dms", "import_enabled": True, "include_local_only": False}
DOCUMENTS_SHARE = "Documents"
IMPORT_SHARE = "Import"
UNTAGGED = "Untagged"
SERVICE_USER = "dms"
MIN_PASSWORD = 8
MAX_PASSWORD = 128
MAX_NAME = 120          # characters in one file or folder name: well inside Windows' path limits
VIEW_EVERY = 60         # seconds between checks for changed documents
VIEW_REBUILD = 3600     # seconds after which the folders are checked against the documents anyway
USERNAME_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
SMB_CONF = Path("/etc/samba/smb.conf")
USER_MAP = Path("/etc/samba/dms-users.map")
MARKER = "# Written by DMS (Settings → Samba share)."


class SmbError(Exception):
    """A problem a person can act on; the message is for them."""


# --- settings, kept in the database -----------------------------------------------

def load(conn: sqlite3.Connection) -> dict:
    try:
        saved = json.loads(db.kv_get(conn, KV_KEY, "") or "{}")
    except ValueError:
        saved = {}
    return {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS}}


def _on(value: object) -> bool:
    return str(value).lower() in ("on", "1", "true", "yes")


def check_username(name: str) -> str:
    name = str(name).strip().lower()
    if not USERNAME_RE.fullmatch(name):
        raise SmbError("must be 1 to 32 lowercase letters, digits, _ or -, starting with a letter or _")
    if name in ("root", "nobody", "guest", "caddy"):
        raise SmbError(f"cannot be {name}")
    return name


def check_password(password: str) -> str:
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise SmbError(f"must be {MIN_PASSWORD} to {MAX_PASSWORD} characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in password):
        raise SmbError("cannot contain control characters or line breaks")
    return password


def from_form(enabled: object = "", username: str = "dms", password: str = "", import_enabled: object = "",
              include_local_only: object = "") -> tuple[dict, str, dict[str, str]]:
    """The Settings form: (settings, new password or "", {field: problem})."""
    errors: dict[str, str] = {}
    cfg = {"enabled": _on(enabled), "username": str(username).strip().lower(),
           "import_enabled": _on(import_enabled), "include_local_only": _on(include_local_only)}
    try:
        cfg["username"] = check_username(username)
    except SmbError as exc:
        errors["username"] = str(exc)
    if password:
        try:
            check_password(password)
        except SmbError as exc:
            errors["password"] = str(exc)
    return cfg, password, errors


def save(conn: sqlite3.Connection, cfg: dict) -> None:
    db.kv_set(conn, KV_KEY, json.dumps({k: cfg[k] for k in DEFAULTS}))
    conn.commit()


# --- asking root (the app's side) ---------------------------------------------------

def request_file(settings: Settings) -> Path:
    return settings.db_path.parent / "smb-config" / "request"


def result_file(settings: Settings) -> Path:
    return settings.db_path.parent / "update-status" / "smb.json"


def view_dir(settings: Settings) -> Path:
    return settings.db_path.parent / "smb-view"


def requests_available(settings: Settings | None = None) -> bool:
    """False on a development machine and on an install without the root unit."""
    return request_file(settings or get_settings()).parent.is_dir()


def ask(cfg: dict, password: str = "", settings: Settings | None = None) -> None:
    """Have root apply these settings (and the password, if one was given)."""
    settings = settings or get_settings()
    target = request_file(settings)
    body = {k: cfg[k] for k in DEFAULTS}
    if password:
        body["password"] = password
    handle, temp = tempfile.mkstemp(dir=target.parent, prefix=".request-")
    with os.fdopen(handle, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(json.dumps(body) + "\n")
    os.replace(temp, target)


def pending(settings: Settings | None = None) -> bool:
    return request_file(settings or get_settings()).exists()


def last_result(settings: Settings | None = None) -> dict | None:
    try:
        raw = json.loads(result_file(settings or get_settings()).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return {"ok": bool(raw.get("ok")), "message": str(raw.get("message") or "")[:500],
            "at": str(raw.get("at") or "")[:40], "running": bool(raw.get("running")),
            "password_set": bool(raw.get("password_set")), "username": str(raw.get("username") or "")[:32]}


def view_state(conn: sqlite3.Connection) -> dict | None:
    try:
        return json.loads(db.kv_get(conn, VIEW_KEY, "") or "null")
    except ValueError:
        return None


# --- the folders of links (the worker's side) --------------------------------------

_BAD = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def clean_name(text: str, limit: int = MAX_NAME) -> str:
    """A name every desktop can show and open: no characters Windows refuses,
    no trailing dots or spaces, not a reserved device name, not too long."""
    name = _BAD.sub(" ", str(text))
    name = re.sub(r"\s+", " ", name).strip()
    name = name[:limit].rstrip(" .")
    name = name.lstrip(".")       # a leading dot hides it on Mac and Linux
    if name.split(".")[0].lower() in _RESERVED:
        name = "_" + name
    return name


def folder_name(part: str) -> str:
    """A tag's part as a folder: "taxes" -> "Taxes" (tags are stored lowercase)."""
    name = clean_name(part, 60) or "_"
    return name[:1].upper() + name[1:]


def _date(doc: sqlite3.Row) -> str:
    value = (doc["document_date"] or "").strip()
    if re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", value):
        return value
    return (doc["created_at"] or "")[:10]


def file_name(doc: sqlite3.Row, suffix: str) -> str:
    """"2025-03-14 Hydro One - Bill.pdf"; without a correspondent, "2025-03-14 Bill.pdf"."""
    title = clean_name(doc["title"] or doc["original_name"] or f"Document {doc['id']}", 80)
    correspondent = clean_name(doc["correspondent"] or "", 40)
    stem = " ".join(part for part in (_date(doc), f"{correspondent} - {title}" if correspondent else title) if part)
    return clean_name(stem, MAX_NAME - len(suffix)) + suffix


def _source(doc: sqlite3.Row) -> str | None:
    """The file to show, relative to /data: the searchable PDF once there is one."""
    for relative in (doc["archive_path"], doc["original_path"]):
        if relative and not relative.startswith("/") and ".." not in PurePosixPath(relative).parts:
            return relative
    return None


def wanted(conn: sqlite3.Connection, cfg: dict, settings: Settings) -> dict[str, str]:
    """{path in the view: absolute target under /data} for every document shown."""
    docs = conn.execute(
        "SELECT id, title, original_name, correspondent, document_date, created_at, archive_path, original_path,"
        " local_only FROM documents ORDER BY id").fetchall()
    tags: dict[int, list[str]] = {}
    for row in conn.execute("SELECT dt.document_id, t.name FROM document_tags dt JOIN tags t ON t.id = dt.tag_id"):
        tags.setdefault(row[0], []).append(row[1])
    view: dict[str, str] = {}
    taken: set[str] = set()   # case-insensitively, as Windows and macOS see names
    data = str(settings.data_dir)
    for doc in docs:
        if doc["local_only"] and not cfg.get("include_local_only"):
            continue
        source = _source(doc)
        if not source:
            continue
        suffix = PurePosixPath(source).suffix.lower()
        name = file_name(doc, suffix)
        folders = [tag for tag in tags.get(doc["id"], []) if tag != LOCAL_ONLY] or [None]
        for tag in sorted(folders, key=lambda t: t or ""):
            parts = [folder_name(p) for p in tag.split(TAG_SEPARATOR)] if tag else [UNTAGGED]
            path = "/".join(parts + [name])
            if path.lower() in taken:
                path = "/".join(parts + [f"{name[:-len(suffix)] if suffix else name} ({doc['id']}){suffix}"])
            if path.lower() in taken:
                continue
            taken.add(path.lower())
            view[path] = f"{data}/{source}"
    return view


def _existing(root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for folder, dirs, files in os.walk(root):
        for name in files + dirs:
            path = Path(folder) / name
            if path.is_symlink():
                found[path.relative_to(root).as_posix()] = os.readlink(path)
    return found


def sync_view(root: Path, view: dict[str, str]) -> dict:
    """Make the folder of links under `root` match `view`. Only links and the
    folders holding them are ever made or removed there; the targets on the
    NAS are never opened, so this works the same while the NAS is away."""
    root.mkdir(mode=0o750, parents=True, exist_ok=True)
    have = _existing(root)
    added = removed = 0
    for path, target in have.items():
        if view.get(path) != target:
            (root / path).unlink(missing_ok=True)
            removed += 1
    # Anything else that is not a folder (a stray file) goes too: the share shows links only.
    for folder, dirs, files in os.walk(root):
        for name in files:
            path = Path(folder) / name
            if not path.is_symlink():
                path.unlink(missing_ok=True)
    for path, target in view.items():
        if have.get(path) == target:
            continue
        link = root / path
        link.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        if link.is_symlink() or link.exists():
            if link.is_dir() and not link.is_symlink():
                shutil.rmtree(link)
            else:
                link.unlink()
        os.symlink(target, link)
        added += 1
    for folder, dirs, files in os.walk(root, topdown=False):
        if Path(folder) != root and not os.listdir(folder):
            os.rmdir(folder)
    return {"added": added, "removed": removed}


def _signature(conn: sqlite3.Connection, cfg: dict) -> str:
    docs = conn.execute("SELECT COUNT(*), MAX(updated_at), MAX(id) FROM documents").fetchone()
    tags = conn.execute("SELECT COUNT(*), MAX(rowid) FROM document_tags").fetchone()
    return json.dumps([list(docs), list(tags), cfg.get("enabled"), cfg.get("include_local_only")])


_last: dict = {"checked": 0.0, "built": 0.0, "signature": None}


def refresh(conn: sqlite3.Connection, settings: Settings | None = None, now: float | None = None,
            force: bool = False) -> dict | None:
    """Called by the worker every few seconds: brings the folders up to date
    once a minute when documents or tags changed (hourly regardless). Returns
    what it did, or None when it did nothing."""
    settings = settings or get_settings()
    now = time.time() if now is None else now
    if not force and now - _last["checked"] < VIEW_EVERY:
        return None
    _last["checked"] = now
    cfg = load(conn)
    root = view_dir(settings)
    if not cfg["enabled"]:
        if root.exists() and any(root.iterdir()):
            shutil.rmtree(root, ignore_errors=True)
            root.mkdir(mode=0o750, exist_ok=True)
            db.kv_set(conn, VIEW_KEY, json.dumps({"at": now, "documents": 0, "links": 0}))
            conn.commit()
        _last["signature"] = None
        return None
    signature = _signature(conn, cfg)
    if not force and signature == _last["signature"] and now - _last["built"] < VIEW_REBUILD:
        return None
    view = wanted(conn, cfg, settings)
    changes = sync_view(root, view)
    _last.update(built=now, signature=signature)
    state = {"at": now, "documents": len(set(view.values())), "links": len(view), **changes}
    db.kv_set(conn, VIEW_KEY, json.dumps(state))
    conn.commit()
    if changes["added"] or changes["removed"]:
        log.info("samba folders: %s added, %s removed, %s documents", changes["added"], changes["removed"],
                 state["documents"])
    return state


# --- applying it (root, from dms-smb.service) ----------------------------------------

def need_root() -> None:
    if os.geteuid() != 0:
        raise SmbError("run this as root")
    for tool in ("smbd", "smbpasswd", "pdbedit"):
        if not shutil.which(tool):
            raise SmbError(f"{tool} is not installed (apt install samba samba-common-bin)")


# Samba checks permissions itself, from the owner and mode it sees, before it
# asks the kernel. On a NAS export that maps all users to one (TrueNAS Mapall,
# Synology "map all users to admin"), /data's files show an owner that is not
# dms, so Samba refused every read and write although the NAS would allow
# them. fake_perms shows each file as the connected user's own, so the check
# is left to the kernel and the NAS, which DMS itself relies on. "read only"
# still keeps Documents read-only.
FAKE_PERMS = "   vfs objects = fake_perms"


def smb_conf(cfg: dict, settings: Settings) -> str:
    """The whole of /etc/samba/smb.conf. Nothing in it comes from the request
    but the two switches: the login name is in the user map, checked."""
    lines = [
        MARKER,
        "# Changes made here are replaced the next time the settings are saved there.",
        "[global]",
        "   server string = DMS",
        "   workgroup = WORKGROUP",
        "   server role = standalone server",
        "   security = user",
        "   passdb backend = tdbsam",
        f"   username map = {USER_MAP}",
        "   map to guest = never",
        "   restrict anonymous = 2",
        "   server min protocol = SMB2_10",
        "   smb ports = 445",
        "   disable netbios = yes",
        "   smb1 unix extensions = no",
        "   load printers = no",
        "   printing = bsd",
        "   printcap name = /dev/null",
        "   disable spoolss = yes",
        "   obey pam restrictions = no",
        "   unix password sync = no",
        "   logging = file",
        "   log file = /var/log/samba/log.%m",
        "   max log size = 1000",
        "",
    ]
    if cfg["enabled"]:
        lines += [
            f"[{DOCUMENTS_SHARE}]",
            "   comment = DMS documents, by tag (read-only)",
            f"   path = {view_dir(settings)}",
            f"   valid users = {SERVICE_USER}",
            "   read only = yes",
            f"   force user = {SERVICE_USER}",
            f"   force group = {SERVICE_USER}",
            "   browseable = yes",
            FAKE_PERMS,
            # The folders hold links to the files under /data, made by DMS
            # alone in a folder only it writes. Files are read as the dms user.
            "   follow symlinks = yes",
            "   wide links = yes",
            "",
        ]
        if cfg["import_enabled"]:
            lines += [
                f"[{IMPORT_SHARE}]",
                "   comment = Drop documents here for DMS to take in",
                f"   path = {settings.consume_dir}",
                f"   valid users = {SERVICE_USER}",
                "   read only = no",
                f"   force user = {SERVICE_USER}",
                f"   force group = {SERVICE_USER}",
                "   create mask = 0640",
                "   directory mask = 0750",
                "   browseable = yes",
                FAKE_PERMS,
                "   follow symlinks = no",
                "   wide links = no",
                "   hide dot files = yes",
                "   veto files = /._*/.DS_Store/Thumbs.db/desktop.ini/",
                "   delete veto files = yes",
                "",
            ]
    return "\n".join(lines)


def _take_request(path: Path) -> dict | None:
    """Read and remove the request. It is in a folder the service user owns,
    so nothing about it is trusted: no symlinks, a small regular file only."""
    raw = b""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if stat_module.S_ISREG(os.fstat(handle).st_mode):
                raw = os.read(handle, 8192)
        finally:
            os.close(handle)
    except OSError:
        pass
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _run(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, input=stdin, capture_output=True, text=True, timeout=60)


def _systemd() -> bool:
    return Path("/run/systemd/system").is_dir() and bool(shutil.which("systemctl"))


def password_set() -> bool:
    out = _run(["pdbedit", "-L"])
    return out.returncode == 0 and any(line.split(":")[0] == SERVICE_USER for line in out.stdout.splitlines())


def smbd_running() -> bool:
    return _systemd() and _run(["systemctl", "is-active", "--quiet", "smbd.service"]).returncode == 0


def _write(path: Path, text: str, mode: int = 0o644) -> None:
    temp = path.with_name(path.name + ".dms-new")
    temp.write_text(text)
    os.chmod(temp, mode)
    os.replace(temp, path)


def write_config(cfg: dict, settings: Settings) -> None:
    SMB_CONF.parent.mkdir(parents=True, exist_ok=True)
    if SMB_CONF.exists() and MARKER not in SMB_CONF.read_text(errors="replace"):
        original = SMB_CONF.with_name("smb.conf.before-dms")
        if not original.exists():
            shutil.copy2(SMB_CONF, original)
    _write(USER_MAP, f"{SERVICE_USER} = {cfg['username']}\n")
    _write(SMB_CONF, smb_conf(cfg, settings))
    if shutil.which("testparm"):
        check = _run(["testparm", "-s", str(SMB_CONF)])
        if check.returncode != 0:
            raise SmbError("Samba refused the configuration: " + (check.stderr or check.stdout).strip()[-300:])


WSDD_UNITS = ("wsdd-server.service", "wsdd.service")


def _wsdd_units() -> list[str]:
    """Web Service Discovery, so Windows lists DMS under Network: used only if
    installed by hand (Debian 13 has no package for it, so the template has none)."""
    return [unit for unit in WSDD_UNITS
            if any(Path(base, unit).exists() for base in ("/usr/lib/systemd/system", "/lib/systemd/system"))][:1]


def _service(enable: bool) -> None:
    if not _systemd():
        return
    units = ["smbd.service"] + _wsdd_units()
    if enable:
        out = _run(["systemctl", "enable", "--now", *units])
        if out.returncode != 0:
            raise SmbError("smbd did not start: " + out.stderr.strip()[-300:])
        _run(["systemctl", "reload-or-restart", "smbd.service"])
    else:
        _run(["systemctl", "disable", "--now", *units])


def apply(cfg: dict, password: str, settings: Settings) -> list[str]:
    done: list[str] = []
    write_config(cfg, settings)
    if password:
        check_password(password)
        out = _run(["smbpasswd", "-s", "-a", SERVICE_USER], stdin=f"{password}\n{password}\n")
        if out.returncode != 0:
            raise SmbError("the password was not accepted: " + (out.stderr or out.stdout).strip()[-200:])
        _run(["smbpasswd", "-e", SERVICE_USER])
        done.append("password set")
    if cfg["enabled"] and not password_set():
        _service(False)
        raise SmbError("choose a password for the share first")
    _service(cfg["enabled"])
    done.append("share on" if cfg["enabled"] else "share off")
    return done


def apply_requests(settings: Settings | None = None) -> tuple[bool, str]:
    """Root: apply what the Settings page asked for. Returns (ok, message) and records it."""
    need_root()
    settings = settings or get_settings()
    data = _take_request(request_file(settings))
    ok, message, cfg = True, "nothing to change", None
    if data is None:
        ok, message = False, "the request could not be read; save the settings again"
    else:
        try:
            cfg = {"enabled": data.get("enabled") is True, "username": check_username(data.get("username", "")),
                   "import_enabled": data.get("import_enabled") is True,
                   "include_local_only": data.get("include_local_only") is True}
            password = data.get("password") or ""
            if not isinstance(password, str):
                raise SmbError("the password must be text")
            message = "; ".join(apply(cfg, password, settings))
        except SmbError as exc:
            ok, message = False, str(exc)
        except (OSError, subprocess.SubprocessError) as exc:
            ok, message = False, f"could not apply: {exc}"
    record(settings, ok, message, cfg)
    return ok, message


def record(settings: Settings, ok: bool, message: str, cfg: dict | None) -> None:
    target = result_file(settings)
    try:
        body = {"ok": ok, "message": message, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "running": smbd_running(), "password_set": password_set(),
                "username": (cfg or {}).get("username", "")}
        temp = target.with_name("smb.json.new")
        temp.write_text(json.dumps(body) + "\n")
        os.chown(temp, 0, target.parent.stat().st_gid)
        os.chmod(temp, 0o640)
        os.replace(temp, target)
    except OSError:
        pass


def saved_settings(settings: Settings) -> dict:
    """Root: the share's settings from the database, read-only; the defaults
    (off) when there is no database yet, as in the template's build."""
    if not settings.db_path.exists():
        return {**DEFAULTS}
    try:
        conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            cfg = load(conn)
        finally:
            conn.close()
        return {"enabled": cfg["enabled"] is True, "username": check_username(cfg["username"]),
                "import_enabled": cfg["import_enabled"] is True,
                "include_local_only": cfg["include_local_only"] is True}
    except (sqlite3.Error, SmbError):
        return {**DEFAULTS}


def setup(settings: Settings | None = None) -> str:
    """Root, from the installer: a new install gets DMS's smb.conf with no
    shares and smbd off; one DMS already configured gets its settings written
    again the way this release writes them (smbd reloaded). nmbd (NetBIOS)
    is never needed."""
    settings = settings or get_settings()
    if _systemd() or shutil.which("systemctl"):
        _run(["systemctl", "disable", "--now", "nmbd.service"])
    if SMB_CONF.exists() and MARKER in SMB_CONF.read_text(errors="replace"):
        # An upgrade: the same settings, written the way this release writes them.
        cfg = saved_settings(settings)
        write_config(cfg, settings)
        if cfg["enabled"] and smbd_running():
            _run(["systemctl", "reload-or-restart", "smbd.service"])
        return "Samba settings rewritten for this release"
    write_config({**DEFAULTS, "enabled": False}, settings)
    if shutil.which("systemctl"):
        _run(["systemctl", "disable", "--now", "smbd.service", *_wsdd_units()])
    return "Samba installed and off: switch it on under Settings → Samba share"
