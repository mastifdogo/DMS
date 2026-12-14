"""Settings: the Claude API key, API tokens and the certificate's names."""

import json
import os
import stat

import pytest
from fastapi.testclient import TestClient

from dms import auth, claude_key, config, db, tls
from dms.web import app as app_module

KEY = "sk-ant-api03-" + "a1B2" * 12 + "wxyz"


@pytest.fixture
def checked(monkeypatch):
    """Anthropic's answer to "is this key accepted", without the network."""
    calls = []
    verdict = {"value": "ok"}

    def check(key):
        calls.append(key)
        return verdict["value"]

    monkeypatch.setattr(claude_key, "check", check)
    return verdict, calls


# ---- the Claude API key --------------------------------------------------------

def test_key_is_saved_to_a_private_file_and_never_shown(env, client, checked, caplog):
    assert "No key" in client.get("/settings/claude").text
    answer = client.post("/settings/claude-key", data={"key": f"  {KEY}\n"}, follow_redirects=False)
    assert answer.status_code == 303
    path = config.key_file(env)
    assert path.read_text().strip() == KEY
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.parent == env.db_path.parent and env.data_dir not in path.parents
    settings = config.get_settings()                    # picked up without a restart
    assert settings.anthropic_api_key == KEY and settings.api_key_source == "settings"
    page = client.get("/settings/claude").text
    assert "Key saved" in page and "…wxyz" in page and KEY not in page
    assert KEY not in caplog.text and KEY not in repr(settings)
    conn = db.connect(env.db_path)
    assert all(KEY not in str(tuple(row)) for row in conn.execute("SELECT * FROM kv"))
    conn.close()


def test_a_rejected_or_malformed_key_is_not_saved(env, client, checked):
    verdict, calls = checked
    for bad in ("", "hello", "sk-ant-short", KEY + " extra"):
        answer = client.post("/settings/claude-key", data={"key": bad})
        assert answer.status_code == 400 and (not bad or bad not in answer.text)
    assert calls == []
    verdict["value"] = "rejected"
    answer = client.post("/settings/claude-key", data={"key": KEY})
    assert answer.status_code == 400 and "did not accept" in answer.text and KEY not in answer.text
    assert not config.key_file(env).exists() and config.get_settings().anthropic_api_key == ""


def test_key_is_saved_when_anthropic_cannot_be_reached(env, client, checked):
    checked[0]["value"] = "unknown"
    client.post("/settings/claude-key", data={"key": KEY}, follow_redirects=False)
    assert "could not be reached" in client.get("/settings/claude").text
    assert config.get_settings().anthropic_api_key == KEY


def test_removing_the_saved_key_falls_back_to_the_env_file(env, client, checked, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-from-the-env-file-0000000000")
    config.reset_settings()
    assert config.get_settings().api_key_source == "env"
    assert "Remove saved key" not in client.get("/settings/claude").text
    client.post("/settings/claude-key", data={"key": KEY})
    assert config.get_settings().anthropic_api_key == KEY
    assert client.post("/settings/claude-key/remove", follow_redirects=False).status_code == 303
    settings = config.get_settings()
    assert settings.anthropic_api_key.endswith("0000000000") and settings.api_key_source == "env"


# ---- API tokens ----------------------------------------------------------------

def test_token_is_created_shown_once_and_revoked(env, client):
    answer = client.post("/settings/tokens/create", data={"name": " the  wiki ", "read_only": "on"})
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
    token = answer.text.split('id="new-token">')[1].split("<")[0]
    assert token.startswith(auth.TOKEN_PREFIX)
    conn = db.connect(env.db_path)
    row = auth.check_api_token(conn, token)
    assert row["name"] == "the wiki" and row["read_only"] == 1
    page = client.get("/settings/connections").text
    assert "the wiki" in page and "read-only" in page and token not in page
    again = client.post("/settings/tokens/create", data={"name": "the wiki"})
    assert again.status_code == 400 and "already exists" in again.text
    assert client.post("/settings/tokens/create", data={"name": "   "}).status_code == 400
    assert client.post("/settings/tokens/revoke", data={"name": "the wiki"}, follow_redirects=False).status_code == 303
    assert auth.check_api_token(conn, token) is None
    conn.close()


# ---- names ---------------------------------------------------------------------

@pytest.fixture
def named(env, monkeypatch):
    monkeypatch.setenv("DMS_BEHIND_CADDY", "1")
    monkeypatch.setenv("TLS_NAMES", "dms,dms.lan")
    config.reset_settings()
    settings = config.get_settings()
    tls.request_file(settings).parent.mkdir()
    return settings


CADDY = ("127.0.0.1", 40000)
VIA = {"X-Forwarded-For": "192.168.1.20", "X-Forwarded-Proto": "https"}


def test_names_are_asked_for_not_applied_by_the_app(named):
    with TestClient(app_module.create_app(), client=CADDY, base_url="https://dms.lan") as client:
        assert client.post("/settings/names/add", data={"name": "Archive.Example.LAN."}, headers=VIA,
                           follow_redirects=False).status_code == 303
        assert client.post("/settings/names/add", data={"name": "10.0.0.7"}, headers=VIA,
                           follow_redirects=False).status_code == 303
        assert tls.request_file(named).read_text() == "add archive.example.lan\nadd 10.0.0.7\n"
        assert "being applied" in client.get("/settings/connections", headers=VIA).text
        for bad in ("https://x.lan", "*.lan", "a b", "dms", "x.lan:8443", "::1"):
            assert client.post("/settings/names/add", data={"name": bad}, headers=VIA).status_code == 400
        refused = client.post("/settings/names/remove", data={"name": "dms.lan"}, headers=VIA)
        assert refused.status_code == 400 and "right now" in refused.text
        assert client.post("/settings/names/remove", data={"name": "nope.lan"}, headers=VIA).status_code == 400
        assert client.post("/settings/names/remove", data={"name": "dms"}, headers=VIA,
                           follow_redirects=False).status_code == 303
    assert tls.request_file(named).read_text().splitlines()[-1] == "remove dms"
    assert config.get_settings().tls_names == ("dms", "dms.lan")     # nothing changed yet


def test_root_checks_every_request_again(named, monkeypatch, tmp_path):
    written = []
    monkeypatch.setattr(tls, "need_root", lambda: None)
    monkeypatch.setattr(tls, "write", lambda names, settings=None, reload=True: written.append(list(names)) or names)
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    tls.result_file(named).parent.mkdir()
    request = tls.request_file(named)
    request.write_text("add ok.lan\nadd http://bad\nremove dms\nremove dms.lan\nremove ok.lan\nrm -rf /\nadd $(reboot)\n")
    ok, message = tls.apply_requests(named)
    assert written == [["ok.lan"]] and not request.exists()
    assert not ok and "added ok.lan" in message and "removed dms.lan" in message and "ok.lan is the last name" in message
    assert json.loads(tls.result_file(named).read_text())["ok"] is False
    assert tls.last_result(named)["message"] == message

    # A symlink, a directory or a huge file in the app's folder is never followed or trusted.
    secret = tmp_path / "secret"
    secret.write_text("add stolen.lan\n")
    request.symlink_to(secret)
    written.clear()
    assert tls.apply_requests(named) == (True, "nothing to change")
    assert written == [] and not request.is_symlink() and secret.exists()
    request.mkdir()
    (request / "x").write_text("add x.lan\n")
    tls.apply_requests(named)
    assert written == [] and not request.exists()


def test_the_last_name_stays(named, monkeypatch):
    monkeypatch.setenv("TLS_NAMES", "dms")
    config.reset_settings()
    settings = config.get_settings()
    with pytest.raises(tls.TlsError):
        tls.ask("remove", "dms", settings)
    monkeypatch.setattr(tls, "need_root", lambda: None)
    monkeypatch.setattr(tls, "write", lambda *a, **k: pytest.fail("must not be written"))
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    tls.result_file(settings).parent.mkdir(exist_ok=True)
    tls.request_file(settings).write_text("remove dms\n")
    ok, message = tls.apply_requests(settings)
    assert not ok and "last name" in message
