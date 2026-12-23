"""
Shared pytest setup for the manager test suite.

Loads the manager module under the name `manager_mod` so tests can import
symbols from it (`from manager_mod import _scrypt_hash, ...`). The actual
file uses a hyphen in the filename (`llm-systems-manager.py`), which
prevents a plain `import` — `importlib.util.spec_from_file_location` is the
canonical workaround.
"""
from __future__ import annotations

import atexit
import importlib.util
import logging
import os
import pytest
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

_PACKAGE_ROOT = Path(__file__).resolve().parent.parent          # …/llm-systems-manager/
_REPO_ROOT = _PACKAGE_ROOT.parent                                # …/llm-systems-manager (repo root)
_BACKEND_DIR = _PACKAGE_ROOT / "backend"
_MANAGER_PY = _BACKEND_DIR / "llm-systems-manager.py"

# REPO_ROOT for `config.unified_config`; BACKEND_DIR so the module's own
# relative imports (e.g. `_pki`) resolve.
for p in (_REPO_ROOT, _BACKEND_DIR):
    s = str(p)
    if s not in sys.path:
        sys.path.insert(0, s)


# Per-session SQLite files for the suite (LLMSYS_MANAGER_DB is read at import;
# audit.db / energy.db land beside it).
_LIVE_DB = _REPO_ROOT / "data" / "audit.db"
_TMP_DATA = Path(tempfile.mkdtemp(prefix="llmsys-test-db-"))
os.environ["LLMSYS_MANAGER_DB"] = str(_TMP_DATA / "manager.db")
atexit.register(shutil.rmtree, _TMP_DATA, True)


# Per-session log dir: the manager module builds its file handler from
# settings.paths.log_dir at import, so redirect it before the eager load.
from config.unified_config import settings as _settings  # noqa: E402

_LIVE_LOG_DIR = Path(_settings.paths.log_dir)
_settings.paths.log_dir = str(_TMP_DATA / "log")


def _live_log_handlers() -> list:
    """File handlers on any logger whose file sits under the LIVE log dir."""
    names = list(logging.root.manager.loggerDict)
    loggers = [logging.getLogger()] + [logging.getLogger(n) for n in names]
    hits = set()
    for lg in loggers:
        for h in getattr(lg, "handlers", ()):
            base = getattr(h, "baseFilename", None)
            if base and Path(base).is_relative_to(_LIVE_LOG_DIR):
                hits.add(base)
    return sorted(hits)


def _live_audit_count():
    if not _LIVE_DB.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{_LIVE_DB}?mode=ro", uri=True)
        try:
            # Loopback rows only: the live manager keeps writing LAN/autopilot rows meanwhile.
            return conn.execute("SELECT COUNT(*) FROM audit_log WHERE ip='127.0.0.1'").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _load_manager_module():
    spec = importlib.util.spec_from_file_location("manager_mod", _MANAGER_PY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["manager_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


# Eager load — module-level so every test file can `from manager_mod import …`.
manager_mod = _load_manager_module()


class _NoChecks:
    """Stand-in for tower_check.Checks: answers without ever probing a model."""
    def get(self, mid): return None
    def ensure(self, model): return {"model": model["model"], "grade": "pending"}
    def run(self, model): return {"model": model["model"], "grade": "failed", "mode": "fenced",
                                  "size_b": None, "small": False, "at": 0.0, "detail": "stubbed"}
    def forget(self): return None

@pytest.fixture(autouse=True)
def _fresh_anon_budget():
    """Each test starts with an empty anonymous-request budget window (#1216)."""
    import auth
    auth._ANON_BUDGET = auth._AnonBudget()
    yield


@pytest.fixture(autouse=True)
def _fresh_audit_refused(monkeypatch):
    """Each test starts with no pending refused-request summary (#1519)."""
    monkeypatch.setattr(manager_mod, "_AUDIT_REFUSED", manager_mod._AuditRefused())


@pytest.fixture(autouse=True)
def _no_enrollment_secret(monkeypatch):
    """Registration tests assume no enrollment secret unless they set one."""
    import agent_registry
    cfg = getattr(getattr(agent_registry._deps.settings, "manager", None), "agents", None)
    if cfg is not None and hasattr(cfg, "enrollment_secret"):
        monkeypatch.setattr(cfg, "enrollment_secret", "")


@pytest.fixture(autouse=True)
def _tower_checks_stubbed(monkeypatch):
    """Stops /api/tower/state from starting a real capability probe against the live fleet."""
    import tower
    monkeypatch.setattr(tower, "_checks", _NoChecks(), raising=False)


import telemetry as _telemetry  # noqa: E402
REAL_TELEMETRY_POST = _telemetry._post  # unpatched sender for tests that exercise it


@pytest.fixture(autouse=True)
def _telemetry_send_blocked(monkeypatch):
    """Makes every telemetry POST raise so no test reaches the live receiver."""
    import telemetry

    def _blocked(*a, **k):
        raise RuntimeError("telemetry send blocked in tests")
    monkeypatch.setattr(telemetry, "_post", _blocked)


@pytest.fixture(autouse=True, scope="session")
def _live_audit_untouched():
    """Fail the session if any test writes the LIVE audit_log table."""
    before = _live_audit_count()
    yield
    after = _live_audit_count()
    if before is not None and after is not None and after != before:
        pytest.fail(f"tests wrote {after - before} loopback row(s) into the LIVE audit_log — DB isolation broke")


@pytest.fixture(autouse=True, scope="session")
def _live_log_untouched():
    """Fail the session if any logger has a file handler in the LIVE log dir."""
    yield
    hits = _live_log_handlers()
    if hits:
        pytest.fail(f"tests attached log file handler(s) to the LIVE log dir: {hits} — log isolation broke")


@pytest.fixture(autouse=True, scope="session")
def _live_config_untouched():
    """Fail the session if any test writes the real llm-systems.toml."""
    import settings_toml_io as _sio
    path = _sio.resolve_config_path()
    before = path.stat().st_mtime_ns if path.exists() else None
    yield
    after = path.stat().st_mtime_ns if path.exists() else None
    if before != after:
        pytest.fail(f"a test wrote the LIVE config file {path} — patch settings_toml_io.resolve_config_path")
