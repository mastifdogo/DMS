"""HTTPS. Caddy (the Caddy project's own package, pinned
in deploy/caddy-install.sh) listens on 80 and 443 and passes requests to the
app on 127.0.0.1. Certificates come from Caddy's own certificate authority,
created in each container at first boot; the owner installs its root on
their devices.

The app runs as `dms` and cannot read Caddy's keys. What it needs is
public: the root certificate, copied to <caddy_dir>/root.crt, and the
certificate Caddy actually serves, seen by connecting to it.

The functions in the second half change the system (Caddyfile, env file,
Caddy itself) and run as root, from `dms tls ...` and first boot."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import stat as stat_module
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings, get_settings, reset_settings

CADDY_USER = "caddy"
CADDY_HOME = Path("/var/lib/caddy")
# Caddy's CA: root and intermediate, certificates and keys. Never in the
# image, never in a backup.
PKI_DIR = CADDY_HOME / ".local/share/caddy/pki/authorities/local"
HTTPS_PORT = 443
# Caddy renews by itself: the leaf lasts 12 hours and is renewed about 4 hours
# before it ends, the intermediate lasts 7 days and is renewed about 2 days
# before. Less time left than this means Caddy has not been renewing.
LEAF_WARN_SECONDS = 2 * 3600
INTERMEDIATE_WARN_SECONDS = 24 * 3600
HSTS = "max-age=2592000"  # 30 days; no includeSubDomains, no preload

_HOSTNAME = re.compile(r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")


class TlsError(Exception):
    """Something the person can act on; the message says what."""


# ---- names ---------------------------------------------------------------------

def is_ip(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def normalise(name: str) -> str:
    """A hostname or IPv4 address as it goes in the certificate."""
    name = name.strip().lower().rstrip(".")
    if is_ip(name):
        address = ipaddress.ip_address(name)
        if address.version != 4:
            raise TlsError(f"{name}: IPv6 addresses are not supported as names; use a hostname")
        return str(address)
    if not _HOSTNAME.match(name):
        raise TlsError(f"'{name}' is not a hostname or an IP address (no http://, no port, no wildcard)")
    return name


def ordered(names) -> list[str]:
    """No duplicates; hostnames first, so the first name can be the one a
    client with no name of its own (one that connects by IP) is answered as."""
    seen: list[str] = []
    for name in names:
        name = normalise(name)
        if name not in seen:
            seen.append(name)
    return [n for n in seen if not is_ip(n)] + [n for n in seen if is_ip(n)]


# ---- the Caddyfile -------------------------------------------------------------

def caddyfile(names: list[str], settings: Settings) -> str:
    names = ordered(names)
    if not names:
        raise TlsError("at least one name is needed")
    hostnames = [n for n in names if not is_ip(n)]
    # A ceiling only. The app enforces the real limit per file (DMS_MAX_UPLOAD_MB MB) and
    # answers 413 with a reason; the web page can send several files in one
    # request, so this is well above one file. Caddy 2.6 answers 502 when its
    # own limit is hit, which says nothing useful.
    body_mb = settings.max_upload_mb * 10
    default_sni = f"\tdefault_sni {hostnames[0]}\n" if hostnames else ""
    ca = f"""\t@ca {{
\t\tmethod GET HEAD
\t\tpath /ca.crt
\t}}
\thandle @ca {{
\t\troot * {settings.caddy_dir}
\t\trewrite * /root.crt
\t\theader Content-Type application/x-pem-file
\t\theader Content-Disposition "attachment; filename=\\"dms-root.crt\\""
\t\tfile_server
\t}}"""
    return f"""# Written by DMS (dms tls ...). Do not edit: it is rewritten whenever
# the names change. The names are TLS_NAMES in {settings.env_file}.
{{
\t# Certificates from Caddy's own authority, created in this container.
\tlocal_certs
\t# Caddy runs as the caddy user and must not touch the system trust store.
\tskip_install_trust
\t# Port 80 is spelled out below instead.
\tauto_https disable_redirects
\t# HTTP/1.1 and HTTP/2 only. HTTP/3 needs UDP port 443 as well, and if
\t# anything else holds that, Caddy does not start at all.
\tservers {{
\t\tprotocols h1 h2
\t}}
{default_sni}}}

# Plain HTTP: only the root certificate, so a new device can fetch it before
# it trusts anything. Everything else is sent to HTTPS.
http:// {{
{ca}
\thandle {{
\t\tredir https://{{host}}{{uri}} 308
\t}}
}}

{", ".join(names)} {{
\ttls internal
{ca}
\thandle {{
\t\trequest_body {{
\t\t\tmax_size {body_mb}MB
\t\t}}
\t\t# The app sets X-Forwarded-For itself from this connection only; what a
\t\t# client sends in that header is dropped by Caddy.
\t\treverse_proxy 127.0.0.1:{settings.port} {{
\t\t\ttransport http {{
\t\t\t\t# Questions and summaries wait on Claude for up to two minutes,
\t\t\t\t# and a large upload is checked before the answer starts.
\t\t\t\tresponse_header_timeout 600s
\t\t\t\tread_timeout 600s
\t\t\t\twrite_timeout 600s
\t\t\t}}
\t\t}}
\t}}
}}
"""


# ---- what the app shows ----------------------------------------------------------

def root_file(settings: Settings) -> Path:
    return settings.caddy_dir / "root.crt"


def caddyfile_path(settings: Settings) -> Path:
    return settings.caddy_dir / "Caddyfile"


def fingerprint(path: Path) -> str | None:
    """SHA-256 of the certificate, as `openssl x509 -fingerprint -sha256` prints it."""
    try:
        der = ssl.PEM_cert_to_DER_cert(path.read_text())
    except (OSError, ValueError):
        return None
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def _not_after(der: bytes) -> datetime | None:
    """A certificate's end date. Python can verify a certificate but not read
    one, so openssl (always installed with ca-certificates) does this."""
    try:
        out = subprocess.run(["openssl", "x509", "-inform", "DER", "-noout", "-enddate"], input=der,
                             capture_output=True, timeout=10)
        text = out.stdout.decode().strip().removeprefix("notAfter=")
        return datetime.fromtimestamp(ssl.cert_time_to_seconds(text), timezone.utc)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


@dataclass
class Served:
    """What Caddy answers with right now, checked against the root."""
    ok: bool = False
    error: str = ""
    leaf_expires: datetime | None = None
    intermediate_expires: datetime | None = None


_served: tuple[float, Served] | None = None
_served_lock = threading.Lock()


def served(settings: Settings | None = None, max_age: float = 300.0, timeout: float = 3.0) -> Served:
    """Connect to Caddy on this machine as a client would, trusting only our
    root, and read the dates of the certificates it sends."""
    global _served
    settings = settings or get_settings()
    with _served_lock:
        if _served and max_age and time.monotonic() - _served[0] < max_age:
            return _served[1]
    result = Served()
    names = ordered(settings.tls_names) if settings.tls_names else []
    root = root_file(settings)
    if not names or not root.is_file():
        result.error = "HTTPS is not set up (no names or no root certificate): run `dms upgrade-tls`"
    else:
        try:
            context = ssl.create_default_context(cafile=str(root))
            if is_ip(names[0]):
                context.check_hostname = False  # verified against the root; the address here is 127.0.0.1
            with socket.create_connection(("127.0.0.1", HTTPS_PORT), timeout=timeout) as sock:
                with context.wrap_socket(sock, server_hostname=None if is_ip(names[0]) else names[0]) as tls_sock:
                    chain = tls_sock.get_verified_chain()
            dates = [_not_after(bytes(cert)) for cert in chain]
            result.leaf_expires = dates[0] if dates else None
            result.intermediate_expires = dates[1] if len(dates) > 2 else None
            result.ok = result.leaf_expires is not None
            if not result.ok:
                result.error = "could not read the certificate's end date"
        except ssl.SSLCertVerificationError as exc:
            result.error = (f"Caddy's certificate does not verify against {root}: {exc.verify_message}. "
                            "Run `dms tls sync` and `systemctl restart caddy`")
        except (OSError, ssl.SSLError) as exc:
            result.error = f"Caddy is not answering on port {HTTPS_PORT}: {exc}"
    with _served_lock:
        _served = (time.monotonic(), result)
    return result


def iso(moment: datetime | None) -> str | None:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ") if moment else None


def info(settings: Settings | None = None) -> dict:
    """The `tls` object of /api/v1/status and the Status page."""
    settings = settings or get_settings()
    if not settings.behind_caddy:
        return {"root_sha256": None, "names": [], "leaf_expires": None}
    return {
        "root_sha256": fingerprint(root_file(settings)),
        "names": list(settings.tls_names),
        "leaf_expires": iso(served(settings).leaf_expires),
    }


# ---- asking for a change of names (the app) --------------------------------------
#
# The app cannot write the Caddyfile or reload Caddy. Like updates, it only
# asks: lines "add NAME" / "remove NAME" in a file in a folder it owns. A root
# unit (dms-tls.path) runs `dms tls apply-requests`, which checks every
# line again, applies it and writes what happened where only root can write.

MAX_NAMES = 30


def request_file(settings: Settings) -> Path:
    return settings.db_path.parent / "tls-config" / "request"


def result_file(settings: Settings) -> Path:
    return settings.db_path.parent / "update-status" / "tls.json"


def requests_available(settings: Settings | None = None) -> bool:
    """False on a development machine and on an install without the root unit."""
    settings = settings or get_settings()
    return settings.behind_caddy and request_file(settings).parent.is_dir()


def ask(action: str, name: str, settings: Settings | None = None) -> str:
    """Queue one change. Raises TlsError with a reason when it cannot be done."""
    settings = settings or get_settings()
    if action not in ("add", "remove"):
        raise TlsError("unknown action")
    name = normalise(name)
    names = list(settings.tls_names)
    if action == "add":
        if name in names:
            raise TlsError(f"{name} is already covered")
        if len(names) >= MAX_NAMES:
            raise TlsError(f"the certificate already has {MAX_NAMES} names; remove one first")
    else:
        if name not in names:
            raise TlsError(f"{name} is not in the list")
        if len(names) == 1:
            raise TlsError("that is the last name; add another one first")
    target = request_file(settings)
    try:
        earlier = target.read_text()[:4096] if target.is_file() else ""
    except OSError:
        earlier = ""
    handle, temp = tempfile.mkstemp(dir=target.parent, prefix=".request-")
    with os.fdopen(handle, "w") as stream:
        stream.write(earlier + f"{action} {name}\n")
    os.replace(temp, target)
    return name


def pending(settings: Settings | None = None) -> bool:
    return request_file(settings or get_settings()).exists()


def last_result(settings: Settings | None = None) -> dict | None:
    try:
        raw = json.loads(result_file(settings or get_settings()).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return {"ok": bool(raw.get("ok")), "message": str(raw.get("message") or "")[:500], "at": str(raw.get("at") or "")[:40]}


# ---- changing the system (root only) --------------------------------------------

def _take_requests(path: Path) -> list[str]:
    """Read and remove the request file. It sits in a folder the service user
    owns, so nothing about it is trusted: no symlinks, a regular file only,
    a small size; whatever is there is removed so the trigger does not loop."""
    lines: list[str] = []
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if stat_module.S_ISREG(os.fstat(handle).st_mode):
                lines = os.read(handle, 4096).decode("ascii", "replace").splitlines()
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
    return lines[:20]


def apply_requests(settings: Settings | None = None) -> tuple[bool, str]:
    """Root: apply what the app asked for. Returns (ok, message) and records it."""
    need_root()
    settings = settings or get_settings()
    lines = _take_requests(request_file(settings))
    names = list(settings.tls_names)
    done: list[str] = []
    problems: list[str] = []
    for line in lines:
        parts = line.split()
        if len(parts) != 2 or parts[0] not in ("add", "remove"):
            problems.append("a request that is not 'add NAME' or 'remove NAME' was ignored")
            continue
        try:
            name = normalise(parts[1])
        except TlsError as exc:
            problems.append(str(exc))
            continue
        if parts[0] == "add" and name not in names:
            if len(names) >= MAX_NAMES:
                problems.append(f"{name}: the certificate already has {MAX_NAMES} names")
                continue
            names.append(name)
            done.append(f"added {name}")
        elif parts[0] == "remove" and name in names:
            if len(names) == 1:
                problems.append(f"{name} is the last name and stays")
                continue
            names.remove(name)
            done.append(f"removed {name}")
    ok = not problems
    if done:
        try:
            write(names, settings)
        except TlsError as exc:
            ok, done = False, []
            problems.append(str(exc))
    message = "; ".join(done + problems) or "nothing to change"
    target = result_file(settings)
    try:
        temp = target.with_name("tls.json.new")
        temp.write_text(json.dumps({"ok": ok, "message": message,
                                    "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}) + "\n")
        os.chown(temp, 0, target.parent.stat().st_gid)
        os.chmod(temp, 0o640)
        os.replace(temp, target)
    except OSError:
        pass
    return ok, message


def need_root() -> None:
    if os.geteuid() != 0:
        raise TlsError("run this as root")
    if not shutil.which("caddy"):
        raise TlsError("Caddy is not installed. Run the installer again with INSTALL_PACKAGES=1 "
                       "(or: sh /usr/local/share/dms/caddy-install.sh), then `dms upgrade-tls`")


def current_ips() -> list[str]:
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    found = []
    for word in out.split():
        if is_ip(word) and ipaddress.ip_address(word).version == 4 and not ipaddress.ip_address(word).is_loopback:
            found.append(word)
    return found


def detect_names() -> list[str]:
    """What a new container is reached by: its hostname, <hostname>.lan and
    its addresses."""
    names: list[str] = []
    host = socket.gethostname().strip().lower().split(".")[0]
    for candidate in (host, f"{host}.lan"):
        try:
            names.append(normalise(candidate))
        except TlsError:
            pass
    if not names or names == ["localhost", "localhost.lan"]:
        names = ["dms", "dms.lan"]
    return ordered(names + current_ips())


def set_env(env_file: Path, values: dict[str, str], remove: tuple[str, ...] = ()) -> None:
    """Set KEY=value lines in the env file, keeping everything else, its
    owner and its mode (0640 root:dms)."""
    lines = env_file.read_text().splitlines() if env_file.exists() else []
    out, done = [], set()
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if key in remove:
            continue
        if key in values:
            if key not in done:
                out.append(f"{key}={values[key]}")
                done.add(key)
            continue
        out.append(line)
    for key, value in values.items():
        if key not in done:
            out.append(f"{key}={value}")
    handle, temp = tempfile.mkstemp(dir=env_file.parent, prefix=".env-")
    with os.fdopen(handle, "w") as stream:
        stream.write("\n".join(out) + "\n")
    if env_file.exists():
        stat = env_file.stat()
        os.chown(temp, stat.st_uid, stat.st_gid)
        os.chmod(temp, stat.st_mode & 0o777)
    else:
        os.chmod(temp, 0o640)
    os.replace(temp, env_file)
    reset_settings()


def _as_caddy(args: list[str]) -> subprocess.CompletedProcess:
    """Run caddy as the caddy user with its own home: the CA lives there, and
    run as root it would make a second one under /root."""
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": str(CADDY_HOME)}
    return subprocess.run(["runuser", "-u", CADDY_USER, "--", "caddy", *args], env=env, capture_output=True,
                          text=True, timeout=120, cwd="/")


def systemd_running() -> bool:
    return Path("/run/systemd/system").is_dir()


def write(names: list[str], settings: Settings | None = None, reload: bool = True) -> list[str]:
    """Make `names` the names Caddy serves: write the Caddyfile, have Caddy
    check it, save the names in the env file and tell Caddy. Checking it is
    also what creates the CA the first time. Nothing changes if the check fails."""
    need_root()
    settings = settings or get_settings()
    names = ordered(names)
    text = caddyfile(names, settings)
    settings.caddy_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    target = caddyfile_path(settings)
    candidate = target.with_name("Caddyfile.new")
    candidate.write_text(text)
    os.chmod(candidate, 0o644)
    check = _as_caddy(["validate", "--config", str(candidate), "--adapter", "caddyfile"])
    if check.returncode != 0:
        candidate.unlink(missing_ok=True)
        detail = [line for line in (check.stderr + check.stdout).splitlines() if line.strip()][-1:]
        raise TlsError("Caddy refused the new configuration; nothing was changed. " + " ".join(detail))
    changed = not target.exists() or target.read_text() != text
    os.replace(candidate, target)
    copy_root(settings)
    if tuple(names) != tuple(settings.tls_names):
        set_env(settings.env_file, {"TLS_NAMES": ",".join(names)})
    if reload and changed and systemd_running():
        active = subprocess.run(["systemctl", "is-active", "--quiet", "caddy"]).returncode == 0
        if active:
            done = subprocess.run(["systemctl", "reload", "caddy"], capture_output=True, text=True)
            if done.returncode != 0:
                raise TlsError("the configuration was written, but Caddy did not reload: "
                               + (done.stderr.strip() or "see journalctl -u caddy"))
    global _served
    _served = None
    return names


def copy_root(settings: Settings | None = None) -> str:
    """Put the public root certificate where Caddy serves it as /ca.crt and
    the app can read it. Only the certificate: the key never leaves PKI_DIR."""
    settings = settings or get_settings()
    source = PKI_DIR / "root.crt"
    if not source.is_file():
        raise TlsError(f"Caddy's root certificate is missing ({source})")
    target = root_file(settings)
    pem = source.read_text()
    if not target.exists() or target.read_text() != pem:
        temp = target.with_name("root.crt.new")
        temp.write_text(pem)
        os.chmod(temp, 0o644)
        os.replace(temp, target)
    return fingerprint(target) or ""


def setup(settings: Settings | None = None, reload: bool = True) -> list[str]:
    """Idempotent: names if there are none yet, the Caddyfile, the CA."""
    settings = settings or get_settings()
    names = list(settings.tls_names) or detect_names()
    return write(names, settings, reload=reload)


def sync(settings: Settings | None = None) -> list[str]:
    """Before Caddy starts, at every boot: add an address the container has
    now and the certificate does not cover yet (a new DHCP lease, Tailscale).
    Old addresses stay until removed by hand."""
    settings = settings or get_settings()
    names = list(settings.tls_names) or detect_names()
    return write(names + [ip for ip in current_ips() if ip not in names], settings, reload=False)
