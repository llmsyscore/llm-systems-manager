"""#1226: with the agent-security switch off, only read-only routes skip the token check;
everything that changes the agent or its providers still requires it."""
from __future__ import annotations

import hmac
import re
from pathlib import Path

import pytest

AGENT_PY = Path(__file__).resolve().parents[1] / "llm-systems-agent.py"
SRC = AGENT_PY.read_text()


class _HTTPException(Exception):
    def __init__(self, status_code, detail=""):
        super().__init__(detail)
        self.status_code = status_code


def _extract(name: str) -> str:
    m = re.search(rf"^(?:async )?def {name}\(.*?(?=^\S)", SRC, re.MULTILINE | re.DOTALL)
    assert m, f"could not extract {name}()"
    return m.group(0)


def _check_bearer(switch_off: bool):
    ns = {"_state": {"auth_disabled_global": switch_off}, "_token_provider": lambda: "tok",
          "HTTPException": _HTTPException, "hmac": hmac, "Optional": object}
    exec(compile(_extract("_check_bearer"), str(AGENT_PY), "exec"), ns)
    return ns["_check_bearer"]


def test_switch_off_waives_only_relaxed_calls():
    chk = _check_bearer(True)
    chk(None, relaxed=True)
    chk("Bearer nope", relaxed=True)
    chk("Bearer tok")
    with pytest.raises(_HTTPException) as missing:
        chk(None)
    assert missing.value.status_code == 401
    with pytest.raises(_HTTPException) as wrong:
        chk("Bearer nope")
    assert wrong.value.status_code == 403


def test_switch_on_checks_every_call():
    chk = _check_bearer(False)
    with pytest.raises(_HTTPException):
        chk(None, relaxed=True)
    chk("Bearer tok", relaxed=True)


def _route_body(decorator: str) -> str:
    start = SRC.index(decorator)
    end = SRC.find("\n@app.", start + 1)
    return SRC[start:end if end > 0 else len(SRC)]


@pytest.mark.parametrize("decorator", [
    '@app.get("/status")', '@app.get("/metrics")', '@app.get("/config")', '@app.get("/agent/config-file")',
    '@app.get("/agent/log/tail")', '@app.get("/agent/log/stream")', '@app.get("/openclaw/aggregate")',
])
def test_read_only_routes_are_the_relaxed_ones(decorator):
    assert "_check_bearer(authorization, relaxed=True)" in _route_body(decorator)


@pytest.mark.parametrize("decorator", [
    '@app.post("/agent/restart")', '@app.post("/agent/self-update")', '@app.post("/config/reload")',
    '@app.post("/agent/collection")', '@app.put("/agent/config-file")', '@app.post("/agent/gpu-device")',
])
def test_routes_that_change_the_agent_always_check_the_token(decorator):
    body = _route_body(decorator)
    assert "_check_bearer(authorization)" in body and "relaxed=True" not in body


@pytest.mark.parametrize("loaded,text,strict", [
    ("", "MANAGER_URL: x\n", False), ("", '# VLLM_API_KEY: ""\nA: 1\n', False), ("", "VLLM_API_KEY: ''   # blank\n", False),
    ("", "VLLM_API_KEY:\n", False), ("", "A: [\n", False),
    ("test-key-1", "A: 1\n", True), ("", "VLLM_API_KEY: test-key-1\n", True), ("", "VLLM_API_KEY: 12345\n", True),
    ("", "VLLM_API_KEY:\n  test-key-1\n", True), ("", '{"VLLM_API_KEY": "test-key-1"}', True),
    ("", '# VLLM_API_KEY: "test-old-key"\n', True), ("", "A: [\nVLLM_API_KEY\n", True),
    ("", "A: 2026-13-45\n", False), ("", "A: !!bool x\n", False), ("", "A: " + "[" * 5000 + "\n", False),
    ("", "A: 2026-13-45\nVLLM_API_KEY: test-key-1\n", True), ("", "A: 2026-13-45\n? VLLM_API_KEY\n: test-key-1\n", True)])
def test_a_config_file_with_an_api_key_always_needs_the_token(tmp_path, loaded, text, strict):
    import ast
    import asyncio
    import os
    yaml = pytest.importorskip("yaml")
    path = tmp_path / "agent_config.yaml"
    path.write_text(text)
    fns = [n for n in ast.parse(SRC).body if getattr(n, "name", "") in ("agent_config_file_get", "_shows_api_key")]
    for fn in fns:
        fn.decorator_list = []
    ns = {"_check_bearer": _check_bearer(True), "CONFIG": type("C", (), {"_loaded_from": str(path), "VLLM_API_KEY": loaded}),
          "os": os, "re": re, "yaml": yaml, "Path": Path, "HTTPException": _HTTPException, "Header": lambda default=None: None}
    future = ast.parse("from __future__ import annotations").body
    exec(compile(ast.Module(body=future + fns, type_ignores=[]), str(AGENT_PY), "exec"), ns)
    get = ns["agent_config_file_get"]
    assert asyncio.run(get("Bearer tok"))["text"] == text
    if not strict:
        assert asyncio.run(get(None))["text"] == text
        return
    for header, status in ((None, 401), ("Bearer nope", 403)):
        with pytest.raises(_HTTPException) as e:
            asyncio.run(get(header))
        assert e.value.status_code == status and "test-" not in str(e.value)


@pytest.mark.parametrize("text", ["A: 2026-13-45\n", "A: [\n", "A: !!bool x\n", "A: " + "[" * 5000 + "\n"])
def test_saving_a_config_file_that_cannot_be_read_is_a_400(tmp_path, text):
    import ast
    import asyncio
    yaml = pytest.importorskip("yaml")
    path = tmp_path / "agent_config.yaml"
    path.write_text("MANAGER_URL: x\n")
    fn = next(n for n in ast.parse(SRC).body if getattr(n, "name", "") == "agent_config_file_put")
    fn.decorator_list = []
    ns = {"_check_bearer": _check_bearer(True), "CONFIG": type("C", (), {"_loaded_from": str(path)}), "yaml": yaml,
          "Path": Path, "HTTPException": _HTTPException, "Header": lambda default=None: None}
    future = ast.parse("from __future__ import annotations").body
    exec(compile(ast.Module(body=[*future, fn], type_ignores=[]), str(AGENT_PY), "exec"), ns)
    with pytest.raises(_HTTPException) as e:
        asyncio.run(ns["agent_config_file_put"]({"text": text}, "Bearer tok"))
    assert e.value.status_code == 400 and path.read_text() == "MANAGER_URL: x\n"


def test_a_config_that_cannot_be_parsed_does_not_print_its_text():
    start = SRC.index("# Malformed YAML: refuse to start")
    assert "failed to parse: {e}" not in SRC[start:start + 900]


def test_provider_routes_get_the_strict_check():
    assert SRC.count("check_bearer=_check_bearer,") == 2
    assert SRC.count("_check_bearer(authorization, relaxed=True)") == 7
