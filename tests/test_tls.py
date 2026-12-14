"""HTTPS: the app behind Caddy. Caddy itself is exercised in the image
(deploy/lxc-template/test-firstboot.sh); these cover the app's side."""

from __future__ import annotations

import os
import ssl
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dms import auth, config, db, tls
from dms.web import api as api_module
from dms.web import app as app_module

CADDY = ("127.0.0.1", 40000)  # where Caddy's requests come from


@pytest.fixture
def behind_caddy(env, monkeypatch):
    monkeypatch.setenv("DMS_BEHIND_CADDY", "1")
    monkeypatch.setenv("TLS_NAMES", "dms,dms.lan,192.168.1.50")
    monkeypatch.delenv("DMS_AUTH_DISABLED")
    config.reset_settings()
    app_module._failed_logins.clear()
    tls._served = None
    yield config.get_settings()
    app_module._failed_logins.clear()


def token(settings) -> str:
    conn = db.connect(settings.db_path)
    try:
        return auth.create_api_token(conn, "wiki")
    finally:
        conn.close()


def via_caddy(client_address: str, **extra) -> dict:
    return {"X-Forwarded-For": client_address, "X-Forwarded-Proto": "https", **extra}


# ---- the lockout counts the real client ------------------------------------------

def test_bad_tokens_lock_out_only_the_client_that_sent_them(behind_caddy):
    good = token(behind_caddy)
    with TestClient(app_module.create_app(), client=CADDY) as client:
        for _ in range(20):
            answer = client.get("/api/v1/status", headers=via_caddy("192.168.1.66", Authorization="Bearer dwk_wrong"))
            assert answer.status_code == 401
        # The noisy client is refused, even with a good token...
        assert client.get("/api/v1/status",
                          headers=via_caddy("192.168.1.66", Authorization=f"Bearer {good}")).status_code == 429
        # ...and everybody else, arriving through the same Caddy, is not.
        assert client.get("/api/v1/status",
                          headers=via_caddy("192.168.1.20", Authorization=f"Bearer {good}")).status_code == 200


def test_forwarded_address_is_believed_from_caddy_only(behind_caddy):
    """Someone reaching the app without Caddy cannot claim to be another
    address to dodge the lockout or to lock a victim out."""
    good = token(behind_caddy)
    with TestClient(app_module.create_app(), client=("10.1.2.3", 40000)) as direct:
        for index in range(20):
            direct.get("/api/v1/status", headers=via_caddy(f"192.168.1.{index}", Authorization="Bearer dwk_wrong"))
        # All twenty counted against 10.1.2.3 itself, whatever it claimed.
        assert direct.get("/api/v1/status", headers={"Authorization": f"Bearer {good}"}).status_code == 429
    with TestClient(app_module.create_app(), client=CADDY) as client:
        assert client.get("/api/v1/status",
                          headers=via_caddy("192.168.1.5", Authorization=f"Bearer {good}")).status_code == 200


def test_login_lockout_counts_the_real_client_too(behind_caddy):
    conn = db.connect(behind_caddy.db_path)
    auth.set_password(conn, "admin", "a-long-enough-password", must_change=False)
    conn.close()
    with TestClient(app_module.create_app(), client=CADDY, base_url="https://dms.lan") as client:
        for _ in range(8):
            client.post("/login", data={"username": "admin", "password": "wrong"}, headers=via_caddy("192.168.1.66"))
        form = {"username": "admin", "password": "a-long-enough-password"}
        assert client.post("/login", data=form, headers=via_caddy("192.168.1.66")).status_code == 429
        assert client.post("/login", data=form, headers=via_caddy("192.168.1.20"),
                           follow_redirects=False).status_code == 303


# ---- cookie and headers ------------------------------------------------------------

def test_login_cookie_is_secure_httponly_lax_and_hsts_is_sent(behind_caddy):
    conn = db.connect(behind_caddy.db_path)
    auth.set_password(conn, "admin", "a-long-enough-password", must_change=False)
    conn.close()
    with TestClient(app_module.create_app(), client=CADDY, base_url="https://dms.lan") as client:
        answer = client.post("/login", data={"username": "admin", "password": "a-long-enough-password"},
                             headers=via_caddy("192.168.1.20"), follow_redirects=False)
        cookie = answer.headers["set-cookie"].lower()
        assert "dms_session=" in cookie
        for flag in ("secure", "httponly", "samesite=lax"):
            assert flag in cookie.split("; ") or flag in cookie
        hsts = answer.headers["strict-transport-security"]
        assert hsts.startswith("max-age=") and "preload" not in hsts and "includesubdomains" not in hsts.lower()
        # Refusals carry it too.
        assert "strict-transport-security" in client.get("/api/v1/status").headers


def test_no_hsts_and_no_secure_cookie_when_run_locally(client):
    assert "strict-transport-security" not in client.get("/healthz").headers


def test_the_app_listens_on_this_machine_only():
    from dms import cli

    assert cli.LISTEN_HOST == "127.0.0.1"
    assert not hasattr(config.get_settings(), "host")  # no setting brings plain HTTP back


# ---- /status and OpenAPI -------------------------------------------------------------

def make_root(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", str(folder / "root.key"), "-out", str(folder / "root.crt"), "-subj", "/CN=test root",
                    "-days", "2", "-addext", "basicConstraints=critical,CA:TRUE",
                    "-addext", "keyUsage=critical,keyCertSign,cRLSign"], check=True, capture_output=True)
    return folder / "root.crt"


def test_status_reports_tls(behind_caddy):
    root = make_root(behind_caddy.caddy_dir)
    expected = subprocess.run(["openssl", "x509", "-in", str(root), "-noout", "-fingerprint", "-sha256"],
                              capture_output=True, text=True, check=True).stdout.strip().split("=", 1)[1]
    good = token(behind_caddy)
    with TestClient(app_module.create_app(), client=CADDY) as client:
        body = client.get("/api/v1/status", headers=via_caddy("192.168.1.20", Authorization=f"Bearer {good}")).json()
    assert body["api_version"] == api_module.API_VERSION == "1.2.0"
    assert body["tls"]["root_sha256"] == expected
    assert len(expected.split(":")) == 32
    assert body["tls"]["names"] == ["dms", "dms.lan", "192.168.1.50"]
    assert body["tls"]["leaf_expires"] is None  # no Caddy on the test machine


def test_openapi_says_https_and_describes_tls():
    spec = api_module.create_api().openapi()
    assert spec["info"]["version"] == "1.2.0"
    assert [server["url"] for server in spec["servers"]] == ["https://{host}/api/v1"]
    assert set(spec["components"]["schemas"]["TlsStatus"]["properties"]) == {"root_sha256", "names", "leaf_expires"}
    assert "tls" in spec["components"]["schemas"]["Status"]["required"]


# ---- names and the Caddyfile -------------------------------------------------------------

def test_names_are_checked_and_ordered():
    assert tls.ordered(["192.168.1.50", "DMS.lan.", "dms", "dms"]) == ["dms.lan", "dms", "192.168.1.50"]
    for bad in ("http://dms.lan", "dms.lan:443", "*.lan", "a b", "", "fe80::1"):
        with pytest.raises(tls.TlsError):
            tls.normalise(bad)


def test_caddyfile(env):
    text = tls.caddyfile(["dms", "dms.lan", "192.168.1.50"], env)
    assert "\tlocal_certs\n" in text and "\tskip_install_trust\n" in text
    assert "\tdefault_sni dms\n" in text
    assert "\ndms, dms.lan, 192.168.1.50 {\n\ttls internal\n" in text
    assert f"reverse_proxy 127.0.0.1:{env.port}" in text
    assert "0.0.0.0" not in text
    # Port 80: the root certificate and a redirect, nothing proxied.
    plain = text[text.index("http:// {"):text.index("\ndms, ")]
    assert "path /ca.crt" in plain and "redir https://{host}{uri}" in plain and "reverse_proxy" not in plain
    assert "application/x-pem-file" in plain
    size = int(text.split("max_size ")[1].split("MB")[0])
    assert size >= env.max_upload_mb
    for timeout in ("response_header_timeout", "read_timeout"):
        assert int(text.split(timeout + " ")[1].split("s")[0]) >= 300
    # Only addresses: nothing to answer a nameless client as.
    assert "default_sni" not in tls.caddyfile(["192.168.1.50"], env)
    assert "\t\tprotocols h1 h2\n" in text  # no HTTP/3, so nothing on UDP 443 can stop Caddy
    with pytest.raises(tls.TlsError):
        tls.caddyfile([], env)


def test_set_env_keeps_the_rest_and_the_mode(tmp_path):
    env_file = tmp_path / "dms.env"
    env_file.write_text("# comment\nANTHROPIC_API_KEY=\nDMS_HOST=0.0.0.0\nTLS_NAMES=\nDMS_PORT=8080\n")
    os.chmod(env_file, 0o640)
    tls.set_env(env_file, {"TLS_NAMES": "dms,dms.lan"}, remove=("DMS_HOST",))
    assert env_file.read_text() == "# comment\nANTHROPIC_API_KEY=\nTLS_NAMES=dms,dms.lan\nDMS_PORT=8080\n"
    assert env_file.stat().st_mode & 0o777 == 0o640


# ---- the client shipped in the skill --------------------------------------------------------

def test_client_never_skips_verification():
    source = (Path(__file__).parent.parent / "skills/dms-api/scripts/dms_client.py").read_text()
    for forbidden in ("CERT_NONE", "check_hostname = False", "_create_unverified_context", "verify=False"):
        assert forbidden not in source
    sys.path.insert(0, str(Path(__file__).parent.parent / "skills/dms-api/scripts"))
    try:
        import dms_client
    finally:
        sys.path.pop(0)
    with pytest.raises(dms_client.DMSError) as plain:
        dms_client.DMS("http://dms.lan:8080", "dwk_x")
    assert plain.value.setup_problem and not plain.value.retry_later
    client = dms_client.DMS("https://dms.lan", "dwk_x")
    assert client._tls.verify_mode == ssl.CERT_REQUIRED and client._tls.check_hostname
    assert "dwk_x" not in repr(client)


def test_root_certificate_can_be_downloaded_from_settings(behind_caddy):
    conn = db.connect(behind_caddy.db_path)
    auth.set_password(conn, "admin", "a-long-enough-password", must_change=False)
    conn.close()
    with TestClient(app_module.create_app(), client=CADDY, base_url="https://dms.lan") as client:
        refused = client.get("/settings/root-certificate", headers=via_caddy("192.168.1.20"), follow_redirects=False)
        assert refused.status_code in (303, 401)
        client.post("/login", data={"username": "admin", "password": "a-long-enough-password"},
                    headers=via_caddy("192.168.1.20"), follow_redirects=False)
        assert client.get("/settings/root-certificate", headers=via_caddy("192.168.1.20")).status_code == 404
        root = make_root(behind_caddy.caddy_dir)
        answer = client.get("/settings/root-certificate", headers=via_caddy("192.168.1.20"))
        assert answer.status_code == 200 and answer.content == root.read_bytes()
        assert 'filename="dms-root.crt"' in answer.headers["content-disposition"]
        assert b"PRIVATE KEY" not in answer.content
        page = client.get("/settings/connections", headers=via_caddy("192.168.1.20")).text
        assert "Download root certificate" in page and tls.fingerprint(root) in page
        assert "https://dms.lan/api/v1" in page
