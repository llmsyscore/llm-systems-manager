"""Safe file saving (#1516, #1517, #1518, #1521, #1528): private modes, damaged files kept, locked edits."""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

import pytest

import _pki
import auth
import companion
import durable_io
import export_log
import lms_load_prefs
import manager_mod as M
import manager_users
import model_profiles

LOG = logging.getLogger("test.safe-save")


class _Os:
    """The os module with some functions replaced, for one module only."""
    def __init__(self, **over):
        self.__dict__.update(over)

    def __getattr__(self, name):
        return getattr(os, name)


@pytest.fixture(autouse=True)
def _umask():
    old = os.umask(0o022)
    yield
    os.umask(old)


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def _corrupt(p):
    return list(p.parent.glob(f"{p.name}.corrupt-*"))


def _together(*fns):
    errs = []

    def run(fn):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=run, args=(f,)) for f in fns]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert not any(t.is_alive() for t in ts) and errs == []


# ── durable_io ──────────────────────────────────────────────────────

def test_simultaneous_writes_of_one_file_use_separate_temp_files(tmp_path, monkeypatch):
    p, gate, real, temps = tmp_path / "x.json", threading.Barrier(2, timeout=10), os.replace, []

    def replace(a, b):
        temps.append(str(a))
        gate.wait()
        real(a, b)
    monkeypatch.setattr(durable_io, "os", _Os(replace=replace))
    _together(lambda: durable_io.write_durable(p, "a" * 50), lambda: durable_io.write_durable(p, "b" * 50))
    assert len(set(temps)) == 2
    assert p.read_text() in ("a" * 50, "b" * 50)
    assert os.listdir(tmp_path) == ["x.json"]


def test_temp_file_is_private_before_the_rename(tmp_path):
    seen = []
    durable_io.write_durable(tmp_path / "k", b"k", before_replace=lambda: seen.extend(
        _mode(f) for f in tmp_path.glob("k.*.tmp")))
    assert seen == [0o600] and _mode(tmp_path / "k") == 0o600


@pytest.mark.parametrize("content", ['{"a": ', "", "[1]", "\udcff"])
def test_keep_damaged_moves_the_file_and_logs(tmp_path, caplog, content):
    p = tmp_path / "s.json"
    p.write_bytes(content.encode("utf-8", "surrogateescape"))
    with caplog.at_level(logging.ERROR):
        durable_io.keep_damaged(p, LOG)
    assert not p.exists() and len(_corrupt(p)) == 1
    assert "s.json unreadable" in caplog.text


def test_keep_damaged_leaves_good_and_missing_files(tmp_path):
    p = tmp_path / "s.json"
    durable_io.keep_damaged(p, LOG)
    p.write_text("{}")
    durable_io.keep_damaged(p, LOG)
    assert os.listdir(tmp_path) == ["s.json"]


def test_copy_private_is_0600_and_keeps_the_time(tmp_path):
    src, dst = tmp_path / "a", tmp_path / "b"
    src.write_bytes(b"data")
    os.chmod(src, 0o644)
    os.utime(src, (1000, 1000))
    durable_io.copy_private(src, dst)
    assert dst.read_bytes() == b"data" and _mode(dst) == 0o600 and dst.stat().st_mtime == 1000


def test_failed_copy_leaves_no_partial_file(tmp_path, monkeypatch):
    (tmp_path / "a").write_bytes(b"data")

    def fail(*a):
        raise OSError("disk full")
    monkeypatch.setattr(durable_io, "os", _Os(fsync=fail))
    with pytest.raises(OSError):
        durable_io.copy_private(tmp_path / "a", tmp_path / "b")
    assert os.listdir(tmp_path) == ["a"]


def test_two_damaged_copies_in_one_second_are_both_kept(tmp_path):
    p = tmp_path / "s.json"
    for text in ("{1", "{2", "{3"):
        p.write_text(text)
        durable_io.keep_damaged(p, LOG)
    assert sorted(f.read_text() for f in _corrupt(p)) == ["{1", "{2", "{3"]


def test_damaged_file_is_logged_once_until_it_changes(tmp_path, caplog):
    p = tmp_path / "s.json"
    p.write_text("{")
    for _ in range(3):
        assert durable_io.read_object(p, LOG) == {}
    assert len(caplog.records) == 1
    p.write_text("[1, 2]")
    assert durable_io.read_object(p, LOG) == {} and len(caplog.records) == 2


# ── stores keep a damaged file when they save over it ───────────────

def _profiles(p):
    model_profiles.ProfileStore(p).put_profile("a", "m", "default", {})


def _prefs(p):
    lms_load_prefs.PrefStore(p).put("a", "m", {})


def _users(p):
    manager_users.UserStore(p).create("bob", "h", "admin")


def _subs(p):
    companion.SubscriptionStore(p)._write({"x": {}})


@pytest.mark.parametrize("save", [_profiles, _prefs, _users, _subs])
@pytest.mark.parametrize("content", ['{"a": {"m": ', "[1, 2]"])
def test_store_save_keeps_a_damaged_file(tmp_path, caplog, save, content):
    p = tmp_path / "store.json"
    p.write_text(content)
    with caplog.at_level(logging.ERROR):
        save(p)
    kept = _corrupt(p)
    assert len(kept) == 1 and kept[0].read_text() == content
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    assert isinstance(json.loads(p.read_text()), dict) and _mode(p) == 0o600


def test_export_log_and_login_settings_keep_a_damaged_file(tmp_path, monkeypatch):
    ex, au = tmp_path / "export.json", tmp_path / "manager_auth.json"
    ex.write_text("{")
    au.write_text("{")
    monkeypatch.setattr(export_log, "_path", ex)
    monkeypatch.setattr(export_log, "_cache", {})
    monkeypatch.setattr(auth, "MANAGER_AUTH_FILE", au)
    export_log.record("manager", 10)
    auth.auth_write({"mode": "password"})
    assert len(_corrupt(ex)) == 1 and json.loads(ex.read_text())["manager"]["bytes"] == 10
    assert len(_corrupt(au)) == 1 and json.loads(au.read_text())["mode"] == "password"


# ── model names ─────────────────────────────────────────────────────

@pytest.fixture
def aliases(tmp_path, monkeypatch):
    f = tmp_path / "model_aliases.json"
    monkeypatch.setattr(M, "ALIASES_FILE", f)
    monkeypatch.setattr(auth, "auth_mode", lambda: "disabled")
    return f


def test_simultaneous_alias_edits_all_survive(aliases, monkeypatch):
    aliases.write_text(json.dumps({"gone": "Old", "drop": "Old"}))
    real = M.load_aliases

    def slow():
        d = real()
        time.sleep(0.1)
        return d
    monkeypatch.setattr(M, "load_aliases", slow)
    monkeypatch.setattr(M._store_reconciler, "_load_aliases", slow)
    monkeypatch.setattr(M._store_reconciler, "run", lambda reason="": {})

    def post(mid):
        r = M.app.test_client().post("/api/llm/aliases", json={"model_id": mid, "alias": mid.upper()})
        assert r.status_code == 200
    _together(lambda: post("m1"), lambda: post("m2"),
              lambda: M.app.test_client().delete("/api/llm/aliases/gone"),
              lambda: M._tower_alias_set("t1", "Tower Model"),
              lambda: M._store_reconciler.clean({"aliases": ["drop"]}))
    assert json.loads(aliases.read_text()) == {"m1": "M1", "m2": "M2", "t1": "Tower Model · t1"}


def test_damaged_alias_file_is_kept(aliases, caplog):
    aliases.write_text('{"m1": "One", "m2"')
    assert M.load_aliases() == {}
    r = M.app.test_client().post("/api/llm/aliases", json={"model_id": "m3", "alias": "Three"})
    assert r.status_code == 200
    assert json.loads(aliases.read_text()) == {"m3": "Three"}
    assert "damaged file kept at" in caplog.text
    kept = _corrupt(aliases)
    assert len(kept) == 1 and kept[0].read_text() == '{"m1": "One", "m2"'


def test_failed_layout_save_keeps_the_old_layout(tmp_path, monkeypatch):
    f = tmp_path / "layout.json"
    f.write_text('{"cols": 3}')
    monkeypatch.setattr(M, "LAYOUT_FILE", f)

    def fail(*a):
        raise OSError("disk full")
    with monkeypatch.context() as m:
        m.setattr(durable_io, "os", _Os(fsync=fail))
        with pytest.raises(OSError):
            M.save_layout({"cols": 5})
    assert json.loads(f.read_text()) == {"cols": 3} and os.listdir(tmp_path) == ["layout.json"]


# ── keys, backups, imports ──────────────────────────────────────────

def test_ca_key_is_private_and_cert_is_readable(tmp_path):
    _pki.load_or_create_ca(tmp_path)
    assert _mode(tmp_path / _pki._CA_KEY_NAME) == 0o600
    assert _mode(tmp_path / _pki._CA_CERT_NAME) == 0o644


def test_tls_and_push_keys_are_private(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "DATA_DIR", tmp_path)
    monkeypatch.setattr(M, "_pki_ca", None)
    M._ensure_manager_server_cert()
    assert _mode(tmp_path / "manager-tls.key") == 0o600 and _mode(tmp_path / "manager-tls.crt") == 0o644
    assert _mode(companion.ensure_vapid_key(tmp_path)) == 0o600


def test_alarm_engine_key_is_private(tmp_path, monkeypatch):
    ae_data = tmp_path / "llm-systems-alarm-engine" / "data"
    ae_data.mkdir(parents=True)
    monkeypatch.setattr(M, "__file__", str(tmp_path / "llm-systems-manager" / "backend" / "m.py"))
    monkeypatch.setattr(M, "DATA_DIR", tmp_path)
    monkeypatch.setattr(M, "_pki_ca", None)
    monkeypatch.setattr(M.settings.alarm_engine, "tls_enabled", True)
    M._ensure_ae_server_cert()
    assert _mode(ae_data / "ae-tls.key") == 0o600 and _mode(ae_data / "ae-tls.crt") == 0o644


def test_installer_writes_a_private_alarm_engine_key(tmp_path):
    backend = Path(auth.__file__).resolve().parent
    sh = (backend.parents[1] / "tools/installer/install-config-bootstrap.sh").read_text()
    code = next(b for b in re.findall(r"<<'PYEOF'[^\n]*\n(.*?)\nPYEOF\n", sh, re.S) if "ae-tls.key" in b)
    env = {**os.environ, "PYTHONPATH": str(backend), "INSTALL_DIR": str(tmp_path),
           "DETECTED_IP": "127.0.0.1", "ALARM_ENGINE_URL": ""}
    r = subprocess.run([sys.executable, "-"], input=code, env=env, cwd=tmp_path,
                       capture_output=True, text=True, timeout=60)
    ae_data = tmp_path / "llm-systems-alarm-engine" / "data"
    assert "AE cert:" in r.stdout, r.stderr
    assert _mode(ae_data / "ae-tls.key") == 0o600 and _mode(ae_data / "ae-tls.crt") == 0o644


def test_password_tool_starts_outside_the_repo(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    tool = Path(auth.__file__).with_name("admin_password.py")
    r = subprocess.run([sys.executable, str(tool), "--help"], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_auto_backup_archive_is_private(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "_BACKUP_DIR", tmp_path)
    p = M._write_auto_backup("manager", "20260101-000000", b"blob")
    assert _mode(p) == 0o600 and p.read_bytes() == b"blob"


def test_import_writes_private_files_and_clears_db_sidecars_at_the_swap(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "_REPO_ROOT_PATH", tmp_path)
    name = next(n for n in M._MANAGER_EXPORT_SQLITE if n.endswith(".db"))
    dest = tmp_path / name
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"old")
    os.chmod(dest, 0o644)
    calls = []
    monkeypatch.setattr(M._archive, "clear_sqlite_sidecars",
                        lambda d: calls.append((d, dest.read_bytes(), len(list(dest.parent.glob("*.tmp"))))))
    out = M._import_apply_manager({name: b"new"})
    assert calls == [(str(dest), b"old", 1)]
    assert dest.read_bytes() == b"new" and _mode(dest) == 0o600
    assert _mode(out["backups"][0]) == 0o600


# ── login mode ──────────────────────────────────────────────────────

def test_login_mode_change_keeps_comments_and_makes_a_backup(tmp_path, monkeypatch):
    cfg = tmp_path / "llm-systems.toml"
    cfg.write_text('# top\n[manager]\nport = 5000  # port note\n\n[manager.auth]\nmode = "auto"  # mode note\n')
    monkeypatch.setattr(auth, "_config_path", cfg)
    auth.write_toml_auth_mode("password")
    text = cfg.read_text()
    assert tomllib.loads(text)["manager"] == {"port": 5000, "auth": {"mode": "password"}}
    assert all(c in text for c in ("# top", "# port note", "# mode note"))
    assert len(list((tmp_path / "backups").iterdir())) == 1


def test_login_mode_change_needs_a_config_file(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "_config_path", tmp_path / "none.toml")
    with pytest.raises(RuntimeError):
        auth.write_toml_auth_mode("password")
    assert os.listdir(tmp_path) == []
