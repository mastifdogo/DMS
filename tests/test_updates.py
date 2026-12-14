"""The app's side of updating: it only writes request files and reads status.json."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from dms import cli, updates
from dms.web.app import create_app


@pytest.fixture
def updater(env):
    """What the installer creates: the two folders next to the database."""
    updates.config_dir(env).mkdir(parents=True)
    updates.status_file(env).parent.mkdir(parents=True)
    return env


@pytest.fixture
def client(env):
    with TestClient(create_app()) as test_client:
        yield test_client


def write_status(env, **values):
    base = {"state": "ok", "message": "Up to date (v0.2.1).", "current": "v0.2.1", "latest": "v0.2.1",
            "installed": "", "started_at": "2026-12-08T03:00:00Z", "finished_at": "2026-12-08T03:00:02Z"}
    updates.status_file(env).write_text(json.dumps(base | values))


def test_without_an_updater_the_page_says_so_and_nothing_is_written(env, client):
    assert not updates.available(env)
    page = client.get("/settings/updates")
    assert "No updater is installed" in page.text
    assert "Check now" not in page.text
    assert client.post("/updates/check", follow_redirects=False).status_code == 303
    assert client.post("/updates/auto", data={"auto": "on"}, follow_redirects=False).status_code == 303
    assert not updates.config_dir(env).exists()


def test_check_now_writes_only_an_empty_request_file(updater, client):
    assert client.post("/updates/check", follow_redirects=False).status_code == 303
    files = list(updates.config_dir(updater).iterdir())
    assert [f.name for f in files] == ["run-now"]
    assert files[0].read_bytes() == b""
    assert "Asked the updater to check GitHub" in client.get("/settings/updates").text


def test_automatic_switch_writes_the_word_on_or_removes_the_file(updater, client):
    auto = updates.config_dir(updater) / "auto"
    client.post("/updates/auto", data={"auto": "on"})
    assert auto.read_text() == "on"
    assert 'name="auto" value="on" checked' in client.get("/settings/updates").text
    client.post("/updates/auto", data={"auto": "off"})
    assert not auto.exists()
    # Anything but "on" is off: the form cannot put another word in the file.
    client.post("/updates/auto", data={"auto": "v9.9.9; reboot"})
    assert not auto.exists()
    assert 'name="auto" value="on" checked' not in client.get("/settings/updates").text


def test_status_page_shows_what_the_updater_reported(updater, client):
    assert "never" in client.get("/settings/updates").text
    write_status(updater, state="error", message="Update failed: checksum mismatch for <b>x</b>")
    page = client.get("/settings/updates").text
    assert 'class="notice error"' in page
    assert "Update failed: checksum mismatch for &lt;b&gt;x&lt;/b&gt;" in page
    assert "2026-12-08 03:00 UTC" in page


@pytest.mark.parametrize("content", ["", "not json", "[1, 2]", '"text"'])
def test_a_damaged_status_file_is_treated_as_no_report(updater, content):
    updates.status_file(updater).write_text(content)
    assert updates.status(updater) is None


def test_status_fields_are_text_and_bounded(updater):
    write_status(updater, message="x" * 5000, latest=None, extra="ignored")
    report = updates.status(updater)
    assert len(report["message"]) == 500
    assert report["latest"] == ""
    assert "extra" not in report


def test_cli_update_reports_the_result(updater, monkeypatch, capsys):
    def fake_sleep(_seconds):
        # The root updater's part: take the request, write the result.
        (updates.config_dir(updater) / "run-now").unlink(missing_ok=True)
        write_status(updater, message="Installed v0.3.0 (was v0.2.1).", finished_at="2026-12-08T04:00:00Z")

    monkeypatch.setattr("time.sleep", fake_sleep)
    assert cli.main(["update"]) == 0
    assert "Installed v0.3.0" in capsys.readouterr().out

    def failing(_seconds):
        (updates.config_dir(updater) / "run-now").unlink(missing_ok=True)
        write_status(updater, state="error", message="Update failed: x", finished_at="2026-12-08T05:00:00Z")

    monkeypatch.setattr("time.sleep", failing)
    assert cli.main(["update"]) == 1


def test_cli_update_auto_and_missing_updater(env, capsys):
    assert cli.main(["update"]) == 1
    assert "no updater" in capsys.readouterr().err
    updates.config_dir(env).mkdir(parents=True)
    assert cli.main(["update", "--auto", "on"]) == 0
    assert updates.auto_on(env)
    assert cli.main(["update", "--auto", "off"]) == 0
    assert not updates.auto_on(env)


def test_settings_page_and_sidebar_foot(env, client):
    # /settings opens the first tab; Theme is on Appearance.
    first = client.get("/settings", follow_redirects=False)
    assert first.status_code == 303 and first.headers["location"].startswith("/settings/")
    page = client.get("/settings/appearance")
    assert page.status_code == 200
    for value in ("system", "light", "dark"):
        assert f'name="theme" value="{value}"' in page.text
    foot = page.text[page.text.index('<ul class="bottom">'):]
    assert foot.index("Settings") < foot.index("Updates") < foot.index("Theme")
    assert 'href="/settings" title="Settings" aria-current="page"' in page.text
    # One window titled Settings, with the row of tabs; Updates is one of them.
    assert '<span class="win-title">Settings</span>' in page.text and '<nav class="tabs" aria-label="Settings">' in page.text
    assert 'href="/settings/appearance" title="Theme" aria-current="page"' in page.text
    assert client.get("/settings/nope").status_code == 404
    updates_tab = client.get("/settings/updates").text
    assert 'href="/settings/updates" title="Updates" aria-current="page"' in updates_tab
    assert 'href="/settings" title="Settings" aria-current="page"' not in updates_tab
    old = client.get("/updates", follow_redirects=False)
    assert old.status_code == 303 and old.headers["location"] == "/settings/updates"


def test_pages_have_a_window_with_the_sections_name(env, client):
    for path, title in (("/", "Search"), ("/ask", "Ask"), ("/upload", "Upload"), ("/review", "Review"), ("/status", "Status")):
        text = client.get(path).text
        assert f'<span class="win-title">{title}</span>' in text, path
        assert 'class="icon-button win-close"' in text
        assert "<h1>" not in text, path


TOKEN = "github_pat_" + "a" * 40


def test_a_token_is_handed_to_the_updater_once_and_never_shown(updater, client):
    assert "No token is saved" in client.get("/settings/updates").text
    assert client.post("/updates/token", data={"token": f"  {TOKEN}\n"}, follow_redirects=False).status_code == 303
    req = updates.config_dir(updater) / "github-token"
    assert req.read_text() == TOKEN + "\n"
    assert req.stat().st_mode & 0o777 == 0o600
    page = client.get("/settings/updates").text
    assert "Handing the token to the updater" in page and TOKEN not in page
    # The updater moved it and says a token is saved.
    req.unlink()
    write_status(updater, token="saved")
    page = client.get("/settings/updates").text
    assert "A token is saved" in page and 'name="clear"' in page
    client.post("/updates/token", data={"clear": "1"})
    assert req.read_text() == "clear\n"


@pytest.mark.parametrize("bad", ["", "short", "github_pat_aaaaaaaaaaaaaaaaaaaaaaaa; reboot", "a" * 300])
def test_something_that_is_not_a_token_is_not_written(updater, client, bad):
    r = client.post("/updates/token", data={"token": bad}, follow_redirects=False)
    assert r.headers["location"].endswith("?token=bad")
    assert not (updates.config_dir(updater) / "github-token").exists()
    assert "doesn't look like a GitHub token" in client.get("/settings/updates?token=bad").text


def test_without_an_updater_a_token_is_not_written(env, client):
    client.post("/updates/token", data={"token": TOKEN})
    assert not updates.config_dir(env).exists()
