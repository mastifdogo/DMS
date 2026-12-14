"""The `dms` command."""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from . import __version__, auth, db, storage
from .config import get_settings

LISTEN_HOST = "127.0.0.1"
SERVICE_USER = "dms"


def _logging() -> None:
    logging.basicConfig(level=os.environ.get("DMS_LOG_LEVEL", "INFO"),
                        format="%(levelname)s %(name)s: %(message)s")


def cmd_web(args) -> int:
    import uvicorn

    settings = get_settings()
    db.migrate(settings.db_path)
    # Always this machine only: Caddy is the one door from the network. The app
    # itself reads X-Forwarded-For/Proto, and only from 127.0.0.1 (web/app.py).
    uvicorn.run("dms.web.app:create_app", factory=True, host=args.host or LISTEN_HOST,
                port=args.port or settings.port, log_level="info", proxy_headers=False)
    return 0


def cmd_worker(args) -> int:
    from . import worker

    if args.once:
        settings = get_settings()
        db.migrate(settings.db_path)
        conn = db.connect(settings.db_path)
        # Two polls: a file is only taken when unchanged since the poll before.
        worker.run_once(conn, settings)
        summary = worker.run_once(conn, settings)
        print(summary)
        return 0 if summary["nas_ok"] else 1
    worker.main()
    return 0


def cmd_migrate(args) -> int:
    applied = db.migrate(get_settings().db_path)
    print("applied: " + ", ".join(applied) if applied else "database is up to date")
    return 0


def cmd_create_admin(args) -> int:
    """Create the login, or give it a new password. Prints a generated password
    unless --password-file is given, in which case it is written there (0600)."""
    settings = get_settings()
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    if args.if_missing and auth.user_count(conn) > 0:
        print("a login already exists; nothing changed")
        return 0
    password = auth.generate_password()
    auth.set_password(conn, args.username, password, must_change=not args.no_force_change)
    if args.password_file:
        path = Path(args.password_file)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(f"username: {args.username}\npassword: {password}\n")
        os.chmod(path, 0o600)
        print(f"login '{args.username}' set; password written to {path}")
    else:
        print(f"username: {args.username}\npassword: {password}")
    return 0


def cmd_api_token(args) -> int:
    """Tokens for other programs (the wiki) to use the API at /api/v1."""
    settings = get_settings()
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    if args.action == "list":
        rows = auth.list_api_tokens(conn)
        for row in rows:
            print(f"{row['name']}\t{'read-only' if row['read_only'] else 'full'}\tcreated {row['created_at'][:10]}"
                  f"\tlast used {row['last_used_at'] or 'never'}")
        if not rows:
            print("no API tokens")
        return 0
    if not args.name:
        print(f"usage: dms api-token {args.action} NAME", file=sys.stderr)
        return 2
    if args.action == "revoke":
        if not auth.revoke_api_token(conn, args.name):
            print(f"no token named '{args.name}'", file=sys.stderr)
            return 1
        print(f"token '{args.name}' revoked; programs using it are refused from now on")
        return 0
    if args.if_missing and any(row["name"] == args.name for row in auth.list_api_tokens(conn)):
        print(f"a token named '{args.name}' already exists; nothing changed")
        return 0
    try:
        token = auth.create_api_token(conn, args.name, read_only=args.read_only)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    # The token goes to stdout alone, so a script can capture it; it cannot be shown again.
    print(f"API token '{args.name}' ({'read-only' if args.read_only else 'full access'}). "
          "Keep it secret; it is not stored and cannot be shown again:", file=sys.stderr)
    print(token)
    return 0


def cmd_backup(args) -> int:
    """Online backup of the database to the NFS export chosen on Settings →
    Backups. Safe while the app runs."""
    from . import backup

    settings = get_settings()
    try:
        if args.list or args.fetch:
            conn = db.connect(settings.db_path)
            try:
                cfg = backup.load(conn)
            finally:
                conn.close()
            if args.fetch:
                # The copy is the service user's, so it can be put in place with install -o dms.
                print(backup.fetch_nfs(cfg, args.fetch, settings))
            else:
                for item in backup.list_nfs(cfg):
                    print(f"{item['name']}  {item['size_bytes'] / 1048576:.1f} MB")
            return 0
        print(backup.run(settings))
    except backup.BackupError as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        # 3: no export is set at all (the updater says so); 1: the backup itself failed.
        return 3 if str(exc) == backup.NOT_SET else 1
    return 0


def _drop_to_service_user(keep_bind_capability: bool = False) -> str:
    """`dms doctor` is usually run as root; the answers that matter are the
    service user's, so become that user when it exists."""
    if os.geteuid() != 0:
        return ""
    import pwd

    try:
        user = pwd.getpwnam(SERVICE_USER)
    except KeyError:
        return ""
    os.setgroups([])
    os.setgid(user.pw_gid)
    keep = keep_bind_capability and _keep_capabilities(True)
    os.setuid(user.pw_uid)
    if keep:
        _raise_bind_capability()
    return f"(checked as user {SERVICE_USER}, uid {user.pw_uid})"


_CAP_NET_BIND_SERVICE = 10


def _keep_capabilities(on: bool) -> bool:
    """prctl(PR_SET_KEEPCAPS): keep the permitted capabilities across setuid."""
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(8, 1 if on else 0, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def _raise_bind_capability() -> None:
    """After setuid, keep only CAP_NET_BIND_SERVICE, as dms-backup.service has:
    an NFS export expects a client on a reserved port. Best effort: without it the
    NFS client falls back to an ordinary port and says so."""
    try:
        import ctypes

        class Header(ctypes.Structure):
            _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]

        class Data(ctypes.Structure):
            _fields_ = [("effective", ctypes.c_uint32), ("permitted", ctypes.c_uint32),
                        ("inheritable", ctypes.c_uint32)]

        bit = 1 << _CAP_NET_BIND_SERVICE
        data = (Data * 2)(Data(bit, bit, 0), Data(0, 0, 0))
        libc = ctypes.CDLL(None, use_errno=True)
        libc.capset(ctypes.byref(Header(0x20080522, 0)), data)   # _LINUX_CAPABILITY_VERSION_3
    except (OSError, AttributeError):
        pass
    finally:
        _keep_capabilities(False)


def _owner(path: Path) -> str:
    import grp
    import pwd

    stat = path.stat()
    try:
        user = pwd.getpwuid(stat.st_uid).pw_name
    except KeyError:
        user = "?"
    try:
        group = grp.getgrgid(stat.st_gid).gr_name
    except KeyError:
        group = "?"
    return f"{stat.st_uid}:{stat.st_gid} ({user}:{group}) mode {stat.st_mode & 0o7777:o}"


def cmd_import(args) -> int:
    """Ingest a folder of existing documents. With --batch, Claude's work on
    them goes through the Message Batches API: half the price, results within
    a day instead of at once."""
    from . import batch

    settings = get_settings()
    directory = Path(args.directory)
    if not directory.is_dir():
        print(f"not a folder: {directory}", file=sys.stderr)
        return 1
    conn = db.connect(settings.db_path)
    try:
        report = batch.import_backlog(conn, directory, batch=args.batch, settings=settings)
    except storage.StorageUnavailable as exc:
        print(f"NAS unavailable, nothing imported: {exc}", file=sys.stderr)
        return 1
    print("imported {ingested}, skipped {duplicates} duplicate(s), ignored {ignored} unsupported file(s), "
          "{errors} error(s)".format(**report))
    if report["ingested"]:
        print("The worker will OCR them" + (
            ", then send them to Claude in batches. Progress is on the status page." if args.batch
            else " and send each to Claude as it is done."))
    return 1 if report["errors"] else 0


def cmd_enrich(args) -> int:
    """Queue documents for Claude (again)."""
    from . import claude_steps

    settings = get_settings()
    conn = db.connect(settings.db_path)
    if args.document:
        ids = [args.document]
    else:
        ids = [row[0] for row in conn.execute(
            "SELECT id FROM documents WHERE status = 'done' AND local_only = 0"
            " AND (enrich_status IS NULL OR enrich_status IN ('waiting_key', 'paused_cap', 'error', 'review'))")]
    for document_id in ids:
        claude_steps.enqueue(conn, document_id)
    print(f"queued {len(ids)} document(s)")
    return 0


def _pki_facts(settings) -> list[tuple[str, str, str]]:
    """Checks on Caddy's CA files, made as root before `doctor` gives root up."""
    from . import tls

    facts: list[tuple[str, str, str]] = []
    if os.geteuid() != 0 or not settings.behind_caddy:
        return facts
    root = tls.PKI_DIR / "root.crt"
    if not root.is_file():
        return [("FAIL", "Caddy's certificate authority", f"{root} is missing: run dms upgrade-tls")]
    same = tls.fingerprint(root) == tls.fingerprint(tls.root_file(settings))
    facts.append(("ok" if same else "FAIL", "/ca.crt is Caddy's current root",
                  "" if same else "the served copy is out of date: run dms tls sync"))
    for key in (tls.PKI_DIR / "root.key", tls.PKI_DIR / "intermediate.key"):
        if not key.exists():
            continue
        stat = key.stat()
        private = stat.st_mode & 0o077 == 0 and _owner_name(stat.st_uid) == tls.CADDY_USER
        facts.append(("ok" if private else "FAIL", f"{key.name} readable by caddy only",
                      "" if private else f"mode {stat.st_mode & 0o777:o}, owner {_owner_name(stat.st_uid)}: "
                                         f"chown caddy:caddy {key} && chmod 600 {key}"))
    stray = Path("/root/.local/share/caddy/pki")
    if stray.exists():
        facts.append(("warn", "a second certificate authority", f"{stray} exists (caddy was run as root). "
                                                                 "It is not used; delete it"))
    return facts


def _owner_name(uid: int) -> str:
    import pwd

    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


# ---- HTTPS (these run as root: they write Caddy's configuration) ------------------

def _https_urls(settings) -> list[str]:
    return [f"https://{name}/" for name in settings.tls_names]


def write_motd(settings, data_state: str = "") -> None:
    """/etc/motd and /etc/issue, from what is true now. One writer, used by
    first boot, upgrade-tls and every change of names."""
    from . import tls

    names = list(settings.tls_names)
    first = names[0] if names else "<this container's address>"
    fingerprint = tls.fingerprint(tls.root_file(settings)) or "not created yet: run dms upgrade-tls"
    if not data_state:
        data_state = "ok" if storage.is_mount(settings.data_dir) else "not mounted"
    data = {
        "ok": f"{settings.data_dir}  (the NAS folder; drop scans into {settings.data_dir}/consume)",
        "not mounted": "NOT MOUNTED. Fix on the Proxmox host, then run: dms doctor",
        "not writable": "NOT WRITABLE. Fix on the Proxmox host, then run: dms doctor",
    }.get(data_state, data_state)
    password_file = Path("/root/dms-admin-password")
    login = (f"admin / the password in {password_file}\n"
             "             (you choose your own at the first login; delete the file afterwards)"
             if password_file.exists() else "admin / the password you chose   (lost: dms reset-admin-password)")
    also = ", ".join(names[1:])
    motd = f"""
  DMS
  Web:       https://{first}/{f"   (also: {also})" if also else ""}
  Root cert: http://{first}/ca.crt   install it once on every device that opens DMS,
             after comparing its SHA-256 fingerprint with this one:
             {fingerprint}
  Login:     {login}
  API token: /root/dms-api-token   (for the wiki server; more: dms api-token create NAME)
  Names:     dms tls names | add-name NAME | remove-name NAME
  Settings:  {settings.env_file}
             Claude is off until ANTHROPIC_API_KEY is set there. Then:
             systemctl restart dms-web dms-worker
  Data:      {data}
  Check:     dms doctor
  Logs:      journalctl -u dms-web -u dms-worker -u caddy -f
             journalctl -u dms-firstboot

"""
    Path("/etc/motd").write_text(motd)
    # Above the console's login prompt. agetty replaces \4 with the IPv4 address.
    Path("/etc/issue").write_text(
        "Debian GNU/Linux \\n \\l\n\n"
        f"  DMS: https://{first}/   or   https://\\4/\n"
        f"  Root certificate: http://\\4/ca.crt\n"
        f"  SHA-256 {fingerprint}\n\n")


TS_NET_NOTE = """
Note: a full Tailscale name (*.ts.net) is the one kind of name Caddy does not
sign with DMS's own certificate authority. For these, Caddy asks the
Tailscale service in this container for Tailscale's (publicly trusted)
certificate. That works only if:
  - Tailscale runs in this container (see docs/install-proxmox.md),
  - HTTPS certificates are switched on for your tailnet (Tailscale admin, DNS),
  - /etc/default/tailscaled contains  TS_PERMIT_CERT_UID=caddy
    (then: systemctl restart tailscaled caddy).
Otherwise connections to this name fail with a TLS error. Without any of
that, use the machine's short Tailscale name (MagicDNS, e.g. "dms") or its
100.x address instead: add those with `dms tls add-name`, and they get
a certificate from DMS's own authority like every other name."""


def cmd_tls(args) -> int:
    from . import tls

    settings = get_settings()
    try:
        if args.action == "names":
            for name in settings.tls_names:
                print(name)
            if not settings.tls_names:
                print("no names set: run dms upgrade-tls", file=sys.stderr)
                return 1
            print(f"root SHA-256 {tls.fingerprint(tls.root_file(settings)) or 'not found'}", file=sys.stderr)
            return 0
        if args.action == "apply-requests":   # root, from dms-tls.service: what the Settings page asked for
            ok, message = tls.apply_requests(settings)
            print(message, file=sys.stdout if ok else sys.stderr)
            if Path("/etc/dms/provisioned").exists():
                write_motd(get_settings())
            return 0   # recorded for the Settings page; a refused name is not a failed unit
        if args.action == "setup":      # first boot: names, Caddyfile, CA. Caddy is not running yet.
            names = tls.setup(settings, reload=False)
        elif args.action == "sync":     # before Caddy starts, at every boot
            names = tls.sync(settings)
        else:
            if not args.name:
                print(f"usage: dms tls {args.action} NAME", file=sys.stderr)
                return 2
            name = tls.normalise(args.name)
            names = list(settings.tls_names)
            if args.action == "add-name":
                if name in names:
                    print(f"{name} is already covered")
                    return 0
                names.append(name)
            else:
                if name not in names:
                    print(f"{name} is not in the list: {', '.join(names)}", file=sys.stderr)
                    return 1
                names.remove(name)
                if not names:
                    print("that is the last name; add another one first", file=sys.stderr)
                    return 1
            names = tls.write(names, settings)
    except tls.TlsError as exc:
        print(f"dms tls: {exc}", file=sys.stderr)
        return 1
    settings = get_settings()
    if Path("/etc/dms/provisioned").exists():
        write_motd(settings)
    if args.action in ("add-name", "remove-name"):
        print(f"the certificate now covers: {', '.join(names)}")
        if args.action == "add-name" and tls.normalise(args.name).endswith(".ts.net"):
            print(TS_NET_NOTE)
        elif args.action == "add-name":
            print(f"open https://{tls.normalise(args.name)}/ (Caddy issues the new certificate within seconds)")
    return 0


def cmd_smb(args) -> int:
    """The Samba share (Settings → Samba share). Root only, apart from `folders`."""
    from . import smb

    settings = get_settings()
    try:
        if args.action == "apply-requests":   # root, from dms-smb.service: what the Settings page asked for
            ok, message = smb.apply_requests(settings)
            print(message, file=sys.stdout if ok else sys.stderr)
            return 0   # recorded for the Settings page; a refused change is not a failed unit
        if args.action == "setup":            # the installer
            if os.geteuid() != 0:
                raise smb.SmbError("run this as root")
            print(smb.setup(settings))
            return 0
        if args.action == "folders":          # rebuild the share's folders now
            if os.geteuid() == 0:
                _drop_to_service_user()
            conn = db.connect(settings.db_path)
            try:
                state = smb.refresh(conn, settings, force=True)
            finally:
                conn.close()
            if state is None:
                print("the Samba share is off (Settings → Samba share)")
            else:
                print(f"{state['documents']} documents in {state['links']} places; "
                      f"{state['added']} added, {state['removed']} removed")
            return 0
    except smb.SmbError as exc:
        print(f"dms smb: {exc}", file=sys.stderr)
        return 1
    return 2


def cmd_upgrade_tls(args) -> int:
    """Bring an install from before HTTPS up to date. Does nothing that is
    already done, so the installer runs it on every upgrade."""
    from . import tls

    settings = get_settings()
    try:
        tls.need_root()
        had_root = (tls.PKI_DIR / "root.crt").is_file()
        if settings.env_file.exists():
            # The app listens on 127.0.0.1 only now; the old setting is gone.
            tls.set_env(settings.env_file, {}, remove=("DMS_HOST",))
            settings = get_settings()
        names = tls.setup(settings, reload=True)
    except tls.TlsError as exc:
        print(f"dms upgrade-tls: {exc}", file=sys.stderr)
        return 1
    settings = get_settings()
    if tls.systemd_running():
        subprocess.run(["systemctl", "daemon-reload"], check=False)
        # The app first (it moves to 127.0.0.1), then Caddy in front of it.
        subprocess.run(["systemctl", "restart", "dms-web"], check=False)
        subprocess.run(["systemctl", "enable", "--quiet", "caddy"], check=False)
        subprocess.run(["systemctl", "restart", "caddy"], check=False)
    write_motd(settings)
    fingerprint = tls.fingerprint(tls.root_file(settings))
    if had_root and not args.verbose:
        print(f"https is set up: https://{names[0]}/  root SHA-256 {fingerprint}")
        return 0
    print(f"""
DMS is now served over HTTPS only.

  Web and API:   {"  ".join(f"https://{name}/" for name in names)}
  Old address:   http://...:{settings.port} no longer answers from the network.
  Root cert:     http://{names[0]}/ca.crt
  Root SHA-256:  {fingerprint}

Every device and every program that uses DMS must trust this root once:
  browsers and phones   docs/https.md
  the wiki, API clients change http://...:{settings.port} to https://{names[0]} and give them the
                        root (DMS_CA=/path/to/ca.crt); compare the fingerprint first.
Another name (Tailscale, a DNS name):  dms tls add-name NAME
""")
    return 0


def cmd_motd(args) -> int:
    if os.geteuid() != 0:
        print("run as root", file=sys.stderr)
        return 1
    write_motd(get_settings(), args.data_state or "")
    return 0


def cmd_update(args) -> int:
    """Ask the root updater to check GitHub now, and wait for what it says."""
    import time

    from . import updates

    settings = get_settings()
    if not updates.available(settings):
        print("no updater is installed on this machine", file=sys.stderr)
        return 1
    if args.auto:
        updates.set_auto(args.auto == "on", settings)
        print(f"automatic updates are {args.auto}")
        return 0
    before = (updates.status(settings) or {}).get("finished_at", "")
    updates.request_check(settings)
    print(f"installed: {updates.installed_version()}. Asked the updater to check github.com/{updates.repository()} ...")
    deadline = time.monotonic() + 1800
    shown = ""
    while time.monotonic() < deadline:
        time.sleep(2)
        try:
            now = updates.status(settings)
        except OSError:
            now = None
        if now and now["message"] != shown and (now["state"] == "running" or now["finished_at"] != before):
            shown = now["message"]
            print(shown)
        if now and now["state"] in ("ok", "error") and now["finished_at"] != before and not updates.pending(settings):
            return 0 if now["state"] == "ok" else 1
    print("the updater did not report back. Check: systemctl status dms-update.path dms-update.service; "
          "journalctl -u dms-update", file=sys.stderr)
    return 1


def cmd_sidecars(args) -> int:
    """Write the sidecar files, or bring the database up to date from them."""
    from . import sidecar

    settings = get_settings()
    status = storage.check_data(settings)
    if not status.ok:
        print(f"NAS unavailable: {status.reason}", file=sys.stderr)
        return 1
    db.migrate(settings.db_path)
    conn = db.connect(settings.db_path)
    try:
        if args.action == "write":
            total = 0
            while True:
                written = sidecar.write_due(conn, settings, limit=500, everything=False)
                total += written
                if written < 500:
                    break
            print(f"wrote {total} sidecar file(s); {sidecar.due(conn)} still due")
            return 0
        report = sidecar.restore(conn, settings, dry_run=args.dry_run)
    finally:
        conn.close()
    would = "would be " if args.dry_run else ""
    for label in report.added:
        print(f"{would}added: {label}")
    for label in report.updated:
        print(f"{would}updated: {label}")
    for line in report.skipped:
        print(f"skipped: {line}", file=sys.stderr)
    print(f"{len(report.added)} {would}added, {len(report.updated)} {would}updated, {report.unchanged} already "
          f"up to date, {len(report.skipped)} skipped")
    if report.no_sidecar:
        print(f"{len(report.no_sidecar)} file(s) in originals have no sidecar and are not in the database "
              "(they arrived just before the container was lost). To have them processed, copy them into "
              "the consume folder:")
        for relative in report.no_sidecar[:50]:
            print(f"  {settings.data_dir / relative}")
    return 1 if report.skipped else 0


def cmd_openapi(args) -> int:
    """The API's description, as attached to each release."""
    import json

    from .web import api

    print(json.dumps(api.create_api().openapi(), indent=2, sort_keys=True))
    return 0


def cmd_doctor(args) -> int:
    settings = get_settings()  # read the env file while still root
    pki_facts = _pki_facts(settings)  # Caddy's own files: only root can look
    note = _drop_to_service_user()
    failures = 0

    def report(level: str, what: str, detail: str = "") -> None:
        nonlocal failures
        if level == "FAIL":
            failures += 1
        print(f"[{level:4}] {what}" + (f": {detail}" if detail else ""))

    print(f"dms {__version__} doctor {note}".rstrip())

    # OCR tools
    for tool in ("tesseract", "ocrmypdf", "pdftoppm", "pdftotext", "gs"):
        path = shutil.which(tool)
        report("ok" if path else "FAIL", f"{tool} installed", path or "not found on PATH")
    if shutil.which("tesseract"):
        out = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True)
        installed = set((out.stdout + out.stderr).split())
        for lang in settings.languages:
            report("ok" if lang in installed else "FAIL", f"tesseract language '{lang}'",
                   "" if lang in installed else f"install tesseract-ocr-{lang}")

    # Data directory
    status = storage.check_data(settings)
    data = settings.data_dir
    report("ok" if status.exists else "FAIL", f"{data} exists")
    if status.exists:
        if status.mounted:
            report("ok", f"{data} is a mount")
        else:
            report("FAIL" if settings.require_mount else "warn", f"{data} is a mount",
                   "no: it is a plain directory on this machine's disk. On the Proxmox host: "
                   "pct set <ctid> -mp0 /mnt/pve/nas/dms,mp=/data")
        if status.mounted or not settings.require_mount:
            report("ok" if status.writable else "FAIL", f"{data} writable by uid {os.getuid()}",
                   "" if status.writable else
                   f"{status.reason}. On the Proxmox host: chown -R 100990:100990 /mnt/pve/nas/dms "
                   "(or set the NAS export to map all users to the owner of the folder)")
            try:
                for path in [data] + [data / name for name in storage.SUBDIRS]:
                    if not path.exists():
                        report("warn", f"{path} missing", "created by the worker once /data is writable")
                        continue
                    owner = _owner(path)
                    nobody = path.stat().st_uid == 65534 or path.stat().st_gid == 65534
                    report("warn" if nobody else "ok", f"owner of {path}", owner + (
                        " <- 'nobody': the host's root or an unmapped NFS user. Use chown 100990:100990 on the "
                        "host or the NAS map-all option; for NFSv4 also set the same Domain in /etc/idmapd.conf "
                        "on the host and the NAS" if nobody else ""))
            except OSError as exc:
                report("FAIL", "reading ownership", str(exc))
            if status.free_bytes is not None:
                low = status.free_bytes < 1024**3
                report("warn" if low else "ok", f"free space on {data}", storage.human_bytes(status.free_bytes))

    # Database
    try:
        conn = db.connect(settings.db_path)
        check = conn.execute("PRAGMA quick_check").fetchone()[0]
        version = db.schema_version(conn)
        report("ok" if check == "ok" else "FAIL", f"database {settings.db_path}", f"{check}, schema {version}")
        documents = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        report("ok", "documents", str(documents))
        if version >= 5:
            from . import sidecar

            waiting = sidecar.due(conn)
            report("ok" if waiting == 0 else "warn", "sidecar files on the NAS",
                   "up to date" if waiting == 0 else
                   f"{waiting} document(s) not written yet; the worker writes them when the NAS is there")
        if auth.user_count(conn) == 0 and settings.auth_enabled:
            report("warn", "login", "no login exists yet: run `dms create-admin`")
        from . import backup

        cfg = backup.load(conn)
        last = backup.last(conn)
        if not backup.configured(cfg):
            report("warn", "backups", "none: set up an NFS export under Settings → Backups (updates install nothing until then)")
        elif last and not last["ok"]:
            report("warn", "backups", f"to {backup.where(cfg)}; the last one failed: {last['message']}")
        else:
            report("ok", "backups", f"to {backup.where(cfg)}" + ("" if last else ", none made yet"))
        conn.close()
        if settings.db_path.resolve().is_relative_to(data.resolve()):
            report("FAIL", "database location", f"the database is inside {data}; it must be on this machine's own disk, never on the NAS")
        free = shutil.disk_usage(settings.db_path.parent).free
        report("warn" if free < 512 * 1024**2 else "ok", f"free space on {settings.db_path.parent}",
               storage.human_bytes(free))
    except (sqlite3.Error, OSError) as exc:
        report("FAIL", f"database {settings.db_path}", str(exc))

    # HTTPS
    if settings.behind_caddy:
        from datetime import datetime, timezone

        from . import tls

        report("ok" if shutil.which("caddy") else "FAIL", "caddy installed",
               shutil.which("caddy") or "not found: sh /usr/local/share/dms/caddy-install.sh, then dms upgrade-tls")
        fingerprint = tls.fingerprint(tls.root_file(settings))
        report("ok" if fingerprint else "FAIL", "root certificate (served at /ca.crt)",
               f"SHA-256 {fingerprint}" if fingerprint else f"{tls.root_file(settings)} is missing: run dms upgrade-tls")
        report("ok" if settings.tls_names else "FAIL", "names in the certificate (TLS_NAMES)",
               ", ".join(settings.tls_names) or f"none set in {settings.env_file}: run dms upgrade-tls")
        for level, what, detail in pki_facts:
            report(level, what, detail)
        seen = tls.served(settings, max_age=0)
        if not seen.ok:
            report("FAIL", "https on port 443", seen.error + ". Check: systemctl status caddy")
        else:
            now = datetime.now(timezone.utc)
            for label, expires, floor in (("certificate", seen.leaf_expires, tls.LEAF_WARN_SECONDS),
                                          ("intermediate certificate", seen.intermediate_expires,
                                           tls.INTERMEDIATE_WARN_SECONDS)):
                if expires is None:
                    continue
                left = (expires - now).total_seconds()
                late = left < floor
                report("warn" if late else "ok", f"{label} valid until {tls.iso(expires)}",
                       "Caddy has not renewed it in time. Check: journalctl -u caddy; systemctl restart caddy"
                       if late else "renewed by Caddy on its own")
        # Nothing but Caddy may reach the app.
        import socket

        for address in tls.current_ips()[:1]:
            try:
                socket.create_connection((address, settings.port), timeout=2).close()
                report("FAIL", f"port {settings.port} closed to the network",
                       f"the app answers on {address}:{settings.port}; it must listen on 127.0.0.1 only. "
                       "Restart it: systemctl restart dms-web")
            except OSError:
                report("ok", f"port {settings.port} closed to the network", "only Caddy reaches the app")

    # Claude
    if settings.anthropic_api_key:
        report("ok", "ANTHROPIC_API_KEY", "set")
        try:
            from . import spend

            state = spend.state(db.connect(settings.db_path), settings)
            report("warn" if state.code == "cap" else "ok", "Claude spend this month",
                   f"${state.spent:.2f} of ${state.cap:.2f}" + (" (cap reached: API calls are paused)"
                                                                if state.code == "cap" else ""))
        except sqlite3.Error:
            pass
    else:
        report("warn", "ANTHROPIC_API_KEY",
               f"not set: running with Tesseract only. Add it in {settings.env_file} and restart the services")

    print("\nall checks passed" if failures == 0 else f"\n{failures} check(s) failed")
    return 1 if failures else 0


def cmd_selftest(args) -> int:
    """Prove the installation can do its job: OCR a generated page in each
    configured language and index it. Touches nothing outside a temp folder,
    so it also runs in the image at build time, before any configuration."""
    import tempfile

    from PIL import Image, ImageDraw, ImageFont

    from . import extract

    settings = get_settings()
    lines = ["Invoice number 48213 from Northwind Traders", "Facture payable avant le premier octobre"]
    with tempfile.TemporaryDirectory(prefix="dms-selftest-") as tmp:
        work = Path(tmp)
        image = Image.new("RGB", (1700, 600), "white")
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=56)
        for index, line in enumerate(lines):
            draw.text((80, 120 + index * 160), line, fill="black", font=font)
        source = work / "selftest.png"
        image.save(source, dpi=(300, 300))
        try:
            result = extract.extract(source, work, settings=settings)
        except Exception as exc:  # any failure here means the image is unusable
            print(f"selftest FAILED: OCR did not run: {exc}", file=sys.stderr)
            return 1
        text = " ".join(page.text for page in result.pages).lower()
        missing = [word for word in ("invoice", "48213", "northwind", "facture", "octobre") if word not in text]
        if missing:
            print(f"selftest FAILED: OCR ran but did not read {missing}; got: {text[:200]!r}", file=sys.stderr)
            return 1
        if result.archive is None or not result.archive.exists():
            print("selftest FAILED: no searchable PDF was produced", file=sys.stderr)
            return 1
        database = work / "selftest.db"
        db.migrate(database)
        conn = db.connect(database)
        conn.execute("CREATE VIRTUAL TABLE selftest_fts USING fts5(body)")
        conn.execute("INSERT INTO selftest_fts(body) VALUES (?)", (text,))
        found = conn.execute("SELECT COUNT(*) FROM selftest_fts WHERE selftest_fts MATCH 'northwind'").fetchone()[0]
        conn.close()
        if found != 1:
            print("selftest FAILED: SQLite full-text search (FTS5) is not working", file=sys.stderr)
            return 1
    import anthropic  # noqa: F401  the SDK must import, even with no key
    import uvicorn  # noqa: F401

    print(f"selftest ok: OCR ({'+'.join(settings.languages)}), searchable PDF, database and search all work")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dms", description="DMS: document wiki with OCR")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    web = sub.add_parser("web", help="run the web interface")
    web.add_argument("--host", help=argparse.SUPPRESS)  # for development only
    web.add_argument("--port", type=int)
    web.set_defaults(func=cmd_web)

    worker = sub.add_parser("worker", help="run the background worker")
    worker.add_argument("--once", action="store_true", help="poll and process what is due, then exit")
    worker.set_defaults(func=cmd_worker)

    sub.add_parser("migrate", help="create or upgrade the database").set_defaults(func=cmd_migrate)

    admin = sub.add_parser("create-admin", help="create the login or reset its password")
    admin.add_argument("--username", default="admin")
    admin.add_argument("--password-file", help="write the generated password here instead of printing it")
    admin.add_argument("--if-missing", action="store_true", help="do nothing when a login already exists")
    admin.add_argument("--no-force-change", action="store_true", help="don't require a new password at first login")
    admin.set_defaults(func=cmd_create_admin)
    # The one way back in for a forgotten password, as in every container of
    # this kind: pct exec <ctid> -- dms reset-admin-password (runs as the service user, like the rest).
    reset = sub.add_parser("reset-admin-password", help="give the login a new generated password, to be changed at the next sign-in")
    reset.add_argument("--username", default="admin")
    reset.set_defaults(func=cmd_create_admin, password_file=None, if_missing=False, no_force_change=False)

    token = sub.add_parser("api-token", help="create, list or revoke API tokens for other programs")
    token.add_argument("action", choices=["create", "list", "revoke"])
    token.add_argument("name", nargs="?", help="what will use it, e.g. wiki")
    token.add_argument("--read-only", action="store_true", help="the token can read but not change or ask")
    token.add_argument("--if-missing", action="store_true", help="do nothing when the name already exists")
    token.set_defaults(func=cmd_api_token)

    backup = sub.add_parser("backup", help="online backup of the database to the NFS export on Settings → Backups")
    backup.add_argument("--keep", type=int, help=argparse.SUPPRESS)  # before 0.9; the export keeps backups for its keep days
    backup.add_argument("--list", action="store_true", help="list the newest backups on the NFS export")
    backup.add_argument("--fetch", metavar="NAME", help="copy one backup from the NFS export to the container's disk and print its path")
    backup.set_defaults(func=cmd_backup)

    sub.add_parser("doctor", help="check the installation").set_defaults(func=cmd_doctor)

    tls_parser = sub.add_parser("tls", help="names in the HTTPS certificate: names | add-name NAME | remove-name NAME")
    tls_parser.add_argument("action", choices=["names", "add-name", "remove-name", "sync", "setup", "apply-requests"])
    tls_parser.add_argument("name", nargs="?", help="a hostname or IPv4 address, e.g. dms.lan")
    tls_parser.set_defaults(func=cmd_tls)

    smb_parser = sub.add_parser("smb", help="the Samba share: folders (rebuild them now) | apply-requests | setup")
    smb_parser.add_argument("action", choices=["folders", "apply-requests", "setup"])
    smb_parser.set_defaults(func=cmd_smb)

    upgrade = sub.add_parser("upgrade-tls", help="set up HTTPS on an install from before it (safe to run again)")
    upgrade.add_argument("--verbose", action="store_true", help="print the full notice even if HTTPS was already set up")
    upgrade.set_defaults(func=cmd_upgrade_tls)

    motd = sub.add_parser("motd", help=argparse.SUPPRESS)  # rewrites /etc/motd and /etc/issue
    motd.add_argument("--data-state", choices=["ok", "not mounted", "not writable"])
    motd.set_defaults(func=cmd_motd)

    sub.add_parser("openapi", help="print the API's OpenAPI description").set_defaults(func=cmd_openapi)

    sidecars = sub.add_parser("sidecars", help="write: the per-document files on the NAS | restore: read them "
                                               "back after restoring a database backup")
    sidecars.add_argument("action", choices=["write", "restore"])
    sidecars.add_argument("--dry-run", action="store_true", help="restore: only say what would change")
    sidecars.set_defaults(func=cmd_sidecars)

    update = sub.add_parser("update", help="install the newest release from GitHub, if there is one")
    update.add_argument("--auto", choices=["on", "off"], help="switch daily automatic updates on or off instead")
    update.set_defaults(func=cmd_update)
    sub.add_parser("selftest", help="OCR and index a generated page in a temp folder").set_defaults(func=cmd_selftest)

    importer = sub.add_parser("import", help="ingest a folder of existing documents")
    importer.add_argument("directory")
    importer.add_argument("--batch", action="store_true", help="use the Message Batches API for Claude's part")
    importer.set_defaults(func=cmd_import)

    enricher = sub.add_parser("enrich", help="queue documents for Claude")
    enricher.add_argument("--document", type=int, help="one document id (default: all that still need it)")
    enricher.set_defaults(func=cmd_enrich)

    args = parser.parse_args(argv)
    _logging()
    get_settings()  # read the env file (root:dms 0640) before giving up root
    if args.func not in (cmd_doctor, cmd_tls, cmd_smb, cmd_upgrade_tls, cmd_motd):   # these need root, or drop it themselves
        # Run as the service user, so nothing in /data or the database ends up owned by root.
        # A backup keeps the right to connect from a reserved port, for an NFS export.
        _drop_to_service_user(keep_bind_capability=args.func is cmd_backup)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
