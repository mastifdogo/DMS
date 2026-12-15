"""Subtags, and the Samba share: its folders of links, its settings and the request to root."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from dms import db, index, ingest, smb, worker


def add(conn, env, title="Bill", *, tags=(), correspondent="", date=None, archive=True, local_only=False):
    doc_id = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM documents").fetchone()[0]
    original = f"originals/2026/12/{doc_id}.jpg"
    archive_path = f"archive/2026/12/{doc_id}.pdf" if archive else None
    conn.execute(
        "INSERT INTO documents(id, sha256, original_name, original_path, archive_path, media_type, size_bytes, source,"
        " status, title, correspondent, document_date, page_count, created_at, updated_at)"
        " VALUES (?, ?, 'scan.jpg', ?, ?, 'image/jpeg', 10, 'upload', 'done', ?, ?, ?, 1, ?, ?)",
        (doc_id, f"sha{doc_id}", original, archive_path, title, correspondent, date, "2026-12-01T10:00:00Z", db.now()))
    ingest.set_tags(conn, doc_id, list(tags) + (["local_only"] if local_only else []))
    index.reindex(conn, doc_id)
    conn.commit()
    return doc_id


@pytest.fixture(autouse=True)
def fresh_clock():
    smb._last.update(checked=0.0, built=0.0, signature=None)


def enable(conn, **changes):
    smb.save(conn, {**smb.DEFAULTS, "enabled": True, **changes})


# ---- subtags -------------------------------------------------------------------------

def test_subtags_are_paths_tidied_part_by_part():
    assert ingest.normalise_tag(" Finance /  Taxes/ 2025 ") == "finance/taxes/2025"
    assert ingest.normalise_tag("//housing//") == "housing"
    assert ingest.normalise_tag("Car  Insurance") == "car insurance"
    assert ingest.tag_parents("a/b/c") == ["a", "a/b"]


def test_a_tag_tree_lists_implied_parents_in_order():
    tree = ingest.tag_tree(["finance/taxes/2025", "car", "finance/bank"])
    assert tree == [("car", 0, "car"), ("finance", 0, "finance"), ("finance/bank", 1, "bank"),
                    ("finance/taxes", 1, "taxes"), ("finance/taxes/2025", 2, "2025")]


def test_a_tag_finds_its_subtags_documents(env, conn):
    taxes = add(conn, env, "Tax return", tags=["Finance/Taxes"])
    bank = add(conn, env, "Statement", tags=["finance/bank"])
    other = add(conn, env, "Car", tags=["financed car"])
    found = lambda tag: {row["id"] for row in index.search(conn, "", index.Filters(tag=tag))}
    assert found("finance") == {taxes, bank}, "a parent, not a tag that merely starts with the same letters"
    assert found("finance/taxes") == {taxes}
    assert found("financed car") == {other}


def test_search_page_shows_the_tag_tree(env, conn, client):
    add(conn, env, tags=["finance/taxes"])
    page = client.get("/").text
    assert '<option value="finance" >finance</option>' in page
    assert '<option value="finance/taxes" >   taxes</option>' in page


# ---- the folders of links --------------------------------------------------------

def test_folders_follow_tags_and_names_are_readable(env, conn):
    a = add(conn, env, "Bill", tags=["finance/utilities", "house"], correspondent="Hydro One", date="2025-03-14")
    add(conn, env, "Letter: from/the bank?", date="2024-01-02", archive=False)
    view = smb.wanted(conn, smb.load(conn), env)
    assert view == {
        "Finance/Utilities/2025-03-14 Hydro One - Bill.pdf": f"{env.data_dir}/archive/2026/12/{a}.pdf",
        "House/2025-03-14 Hydro One - Bill.pdf": f"{env.data_dir}/archive/2026/12/{a}.pdf",
        "Untagged/2024-01-02 Letter from the bank.jpg": f"{env.data_dir}/originals/2026/12/2.jpg",
    }


def test_same_names_in_one_folder_get_the_document_number(env, conn):
    add(conn, env, "Bill", tags=["house"], date="2025-01-01")
    second = add(conn, env, "BILL", tags=["house"], date="2025-01-01")
    assert set(smb.wanted(conn, smb.load(conn), env)) == {
        "House/2025-01-01 Bill.pdf", f"House/2025-01-01 BILL ({second}).pdf"}


def test_local_only_documents_are_left_out_unless_asked(env, conn):
    add(conn, env, "Private", tags=["health"], local_only=True)
    add(conn, env, "Public", tags=["health"])
    names = lambda cfg: sorted(smb.wanted(conn, cfg, env))
    assert names(smb.DEFAULTS) == ["Health/2026-12-01 Public.pdf"]
    assert names({**smb.DEFAULTS, "include_local_only": True}) == [
        "Health/2026-12-01 Private.pdf", "Health/2026-12-01 Public.pdf"], "and no local_only folder"


def test_names_desktops_refuse_are_made_safe():
    assert smb.clean_name('a<b>c:"d"|e?*  ') == "a b c d e"
    assert smb.clean_name("CON.pdf") == "_CON.pdf"
    assert smb.clean_name("...hidden. ") == "hidden"
    assert len(smb.clean_name("x" * 500)) == smb.MAX_NAME
    assert smb.folder_name("taxes") == "Taxes"


def test_sync_makes_links_removes_stale_ones_and_empty_folders(tmp_path):
    root = tmp_path / "view"
    assert smb.sync_view(root, {"A/one.pdf": "/data/archive/1.pdf", "B/two.pdf": "/data/archive/2.pdf"}) == \
        {"added": 2, "removed": 0}
    assert os.readlink(root / "A/one.pdf") == "/data/archive/1.pdf"
    (root / "stray.txt").write_text("x")
    assert smb.sync_view(root, {"A/one.pdf": "/data/archive/1b.pdf"}) == {"added": 1, "removed": 2}
    assert os.readlink(root / "A/one.pdf") == "/data/archive/1b.pdf"
    assert not (root / "B").exists() and not (root / "stray.txt").exists()
    assert smb.sync_view(root, {"A/one.pdf": "/data/archive/1b.pdf"}) == {"added": 0, "removed": 0}


def test_the_worker_keeps_the_folders_up_to_date_even_without_the_nas(env, conn):
    doc = add(conn, env, "Bill", tags=["house"])
    view = smb.view_dir(env)
    worker.run_once(conn, env)
    assert not view.exists() or not any(view.iterdir()), "off: no folders"
    enable(conn)
    smb._last["checked"] = 0
    shutil.rmtree(env.data_dir)    # the NAS is away: the links are still made
    worker.run_once(conn, env)
    assert (view / "House/2026-12-01 Bill.pdf").is_symlink()
    assert smb.view_state(conn)["documents"] == 1
    ingest.update_meta(conn, doc, {"tags": ["finance/taxes"]})
    conn.commit()
    assert smb.refresh(conn, env, now=10**10) is not None
    assert (view / "Finance/Taxes/2026-12-01 Bill.pdf").is_symlink() and not (view / "House").exists()
    assert smb.refresh(conn, env, now=10**10 + 120) is None, "nothing changed: nothing done"
    smb.save(conn, {**smb.DEFAULTS, "enabled": False})
    smb.refresh(conn, env, now=10**10 + 240)
    assert not any(view.iterdir()), "switched off: the folders go"


# ---- settings and the request to root ------------------------------------------------

def test_form_checks_name_and_password():
    cfg, password, errors = smb.from_form("on", " Marcus ", "secret12", "on", "")
    assert cfg == {"enabled": True, "username": "marcus", "import_enabled": True, "include_local_only": False}
    assert password == "secret12" and not errors
    assert set(smb.from_form("on", "root", "short")[2]) == {"username", "password"}
    assert "password" in smb.from_form("on", "dms", "line\nbreak!")[2]


@pytest.fixture
def unit(env):
    (env.db_path.parent / "smb-config").mkdir()
    (env.db_path.parent / "update-status").mkdir()


def test_settings_page_asks_root_and_keeps_no_password(env, conn, client, unit):
    answer = client.post("/settings/smb", data={"enabled": "on", "username": "Marcus", "password": "secret12",
                                                 "password2": "secret12", "import_enabled": "on"}, follow_redirects=False)
    assert answer.status_code == 303
    request = smb.request_file(env)
    assert request.stat().st_mode & 0o777 == 0o600
    assert json.loads(request.read_text()) == {"enabled": True, "username": "marcus", "import_enabled": True,
                                               "include_local_only": False, "password": "secret12"}
    assert "secret12" not in json.dumps(db.kv_get(conn, smb.KV_KEY)), "the password is not in the database"
    assert "being applied" in client.get("/settings/samba").text


def test_settings_page_refuses_without_a_password_or_the_unit(env, conn, client):
    form = {"enabled": "on", "username": "dms", "password": "", "password2": ""}
    page = client.post("/settings/smb", data=form)
    assert page.status_code == 400 and "no dms-smb unit" in page.text
    (env.db_path.parent / "smb-config").mkdir()
    page = client.post("/settings/smb", data=form)
    assert page.status_code == 400 and "first time the share is switched on" in page.text
    page = client.post("/settings/smb", data={**form, "password": "secret12", "password2": "secret13"})
    assert page.status_code == 400 and "repetition differ" in page.text
    assert not smb.request_file(env).exists()


def test_settings_page_shows_the_addresses_once_running(env, conn, client, unit):
    enable(conn, username="marcus")
    conn.commit()
    smb.result_file(env).write_text(json.dumps({"ok": True, "message": "share on", "running": True,
                                                "password_set": True, "username": "marcus"}))
    page = client.get("/settings/samba").text
    assert "\\\\testserver\\Documents" in page and "smb://testserver/Import" in page
    assert "leave empty to keep it" in page


def test_root_checks_the_request_again(env, unit, monkeypatch):
    applied = []
    monkeypatch.setattr(smb, "need_root", lambda: None)
    monkeypatch.setattr(smb, "apply", lambda cfg, password, settings: applied.append((cfg, password)) or ["share on"])
    monkeypatch.setattr(smb, "record", lambda settings, ok, message, cfg: applied.append((ok, message)))
    request = smb.request_file(env)
    request.write_text(json.dumps({"enabled": True, "username": "marcus", "password": "secret12",
                                   "import_enabled": "yes"}))
    assert smb.apply_requests(env) == (True, "share on")
    assert applied[0] == ({"enabled": True, "username": "marcus", "import_enabled": False,
                           "include_local_only": False}, "secret12"), "only a real true switches something on"
    assert not request.exists()
    request.write_text(json.dumps({"enabled": True, "username": "root; rm -rf /"}))
    ok, message = smb.apply_requests(env)
    assert not ok and "lowercase" in message
    target = Path(env.db_path.parent / "elsewhere")
    target.write_text("{}")
    request.symlink_to(target)
    assert smb.apply_requests(env)[0] is False and target.exists() and not request.exists()


def test_smb_conf_shares_read_only_documents_and_an_optional_import(env):
    on = smb.smb_conf({**smb.DEFAULTS, "enabled": True}, env)
    assert "[Documents]" in on and "[Import]" in on and f"path = {env.consume_dir}" in on
    documents = on.split("[Documents]")[1].split("[Import]")[0]
    assert "read only = yes" in documents and f"path = {smb.view_dir(env)}" in documents
    assert "map to guest = never" in on and "disable netbios = yes" in on
    assert on.count("vfs objects = fake_perms") == 2, "Samba leaves the permission check to the NAS"
    assert "[Import]" not in smb.smb_conf({**smb.DEFAULTS, "enabled": True, "import_enabled": False}, env)
    off = smb.smb_conf(smb.DEFAULTS, env)
    assert "[Documents]" not in off and off.startswith(smb.MARKER)


@pytest.mark.skipif(not shutil.which("testparm"), reason="Samba's testparm is not installed")
def test_samba_accepts_the_configuration(env, tmp_path):
    conf = tmp_path / "smb.conf"
    conf.write_text(smb.smb_conf({**smb.DEFAULTS, "enabled": True}, env).replace(str(smb.USER_MAP),
                                                                                str(tmp_path / "map")))
    out = subprocess.run(["testparm", "-s", str(conf)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "Unknown parameter" not in out.stderr and "Ignoring unknown" not in out.stderr, out.stderr


def test_the_nfs_ingest_share_is_gone(env, conn):
    """The Import folder replaced it: its table and settings were dropped."""
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'share_seen'").fetchone()
    assert db.kv_get(conn, "ingest_share") is None


def test_an_upgrade_rewrites_the_config_from_the_saved_settings(env, conn, tmp_path, monkeypatch):
    enable(conn, username="marcus", import_enabled=False)
    conn.commit()
    assert smb.saved_settings(env) == {"enabled": True, "username": "marcus", "import_enabled": False,
                                       "include_local_only": False}
    conf = tmp_path / "samba" / "smb.conf"
    conf.parent.mkdir()
    conf.write_text(smb.MARKER + "\n[global]\n")
    monkeypatch.setattr(smb, "SMB_CONF", conf)
    monkeypatch.setattr(smb, "USER_MAP", tmp_path / "samba" / "map")
    monkeypatch.setattr(smb, "_run", lambda args, stdin=None: subprocess.CompletedProcess(args, 0, "", ""))
    assert "rewritten" in smb.setup(env)
    assert "[Documents]" in conf.read_text() and "fake_perms" in conf.read_text()
    assert (tmp_path / "samba" / "map").read_text() == "dms = marcus\n"
