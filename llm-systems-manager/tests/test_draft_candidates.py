"""#889: draft-model discovery — family match, size ceiling, instruct preference, file choice, route."""
from __future__ import annotations

import configparser
import json
import sqlite3
import types

import pytest

import draft_candidates as dc
from model_meta import ERROR_TTL_S

TARGET = "unsloth/Qwen3.8-27B-GGUF"
ROWS = [
    {"id": "unsloth/Qwen3.8-0.6B-GGUF", "downloads": 900, "tags": ["gguf"]},
    {"id": "unsloth/Qwen3.8-4B-GGUF", "downloads": 5000, "tags": ["gguf"]},
    {"id": "unsloth/Qwen3.8-0.6B-Base-GGUF", "downloads": 100, "tags": ["gguf"]},
    {"id": "bartowski/Qwen3.8-1.7B-Instruct-GGUF", "downloads": 300, "tags": ["gguf", "instruct"]},
    {"id": "someone/Llama-1B-GGUF", "downloads": 9000, "tags": ["gguf"]},
    {"id": "unsloth/Qwen3.8-9B-GGUF", "downloads": 100, "tags": ["gguf"]},
]


def test_family_prefix_and_params():
    assert dc.family_prefix(TARGET) == "qwen3.8"
    assert dc.params_b("unsloth/Qwen3.8-0.6B-GGUF") == 0.6
    assert dc.params_b("org/NoSizeHere-GGUF") is None


def test_pick_repo_prefers_an_instruct_repo_then_the_smallest_of_the_family():
    got = dc.pick_repo(TARGET, ROWS)
    assert got["id"] == "bartowski/Qwen3.8-1.7B-Instruct-GGUF"
    rows = [r for r in ROWS if "Instruct" not in r["id"]]
    assert dc.pick_repo(TARGET, rows)["id"] == "unsloth/Qwen3.8-0.6B-GGUF"


def test_pick_repo_rejects_base_repos_other_families_and_oversize():
    only_base = [ROWS[2], ROWS[4], ROWS[5]]
    assert dc.pick_repo(TARGET, only_base) is None
    assert dc.pick_repo("org/Tiny-1B-GGUF", ROWS) is None      # nothing ≤ 25 % of 1B in the family


SIBS = [{"rfilename": "m-0.6B-Q8_0.gguf", "size": 700}, {"rfilename": "m-0.6B-Q4_K_M.gguf", "size": 400},
        {"rfilename": "m-0.6B-Q5_K_S.gguf", "size": 500}, {"rfilename": "mmproj-m.gguf", "size": 9},
        {"rfilename": "README.md", "size": 1}]


def test_pick_file_takes_q4_k_m_else_the_smallest_q4_or_q5():
    assert dc.pick_file(SIBS) == {"file": "m-0.6B-Q4_K_M.gguf", "size_bytes": 400}
    no_q4km = [s for s in SIBS if "Q4_K_M" not in s["rfilename"]]
    assert dc.pick_file(no_q4km) == {"file": "m-0.6B-Q5_K_S.gguf", "size_bytes": 500}
    assert dc.pick_file([{"rfilename": "m-Q8_0.gguf", "size": 1}]) is None


class _Fetch:
    def __init__(self, rows, sibs, search_status=200):
        self.rows, self.sibs, self.search_status, self.urls = rows, sibs, search_status, []

    def __call__(self, url):
        self.urls.append(url)
        if "/api/models?" in url:
            return self.search_status, json.dumps(self.rows)
        if url.endswith("blobs=true"):
            return 200, json.dumps({"siblings": self.sibs})
        return 404, ""


def test_build_candidate_searches_the_family_and_lists_the_first_repos():
    f = _Fetch(ROWS, SIBS)
    doc = dc.build_candidate(TARGET, f)
    assert doc["candidate"] == {"repo": "bartowski/Qwen3.8-1.7B-Instruct-GGUF", "file": "m-0.6B-Q4_K_M.gguf",
                                "size_bytes": 400, "params_b": 1.7}
    assert doc["reason"].startswith("smallest instruct")
    assert f.urls[0] == "https://huggingface.co/api/models?search=Qwen3.8&filter=gguf&sort=downloads&direction=-1&limit=50"
    assert sum("blobs=true" in u for u in f.urls) == dc.MAX_REPOS


def test_build_candidate_explains_an_empty_result():
    doc = dc.build_candidate("org/NoSizeHere-GGUF", _Fetch(ROWS, SIBS))
    assert doc["candidate"] is None and doc["reason"] == "target parameter count unknown"
    doc = dc.build_candidate(TARGET, _Fetch([], SIBS))
    assert doc["candidate"] is None and doc["reason"] == "no smaller GGUF of the qwen3.8 family on Hugging Face"
    doc = dc.build_candidate(TARGET, _Fetch(ROWS, SIBS, search_status=503))
    assert doc["candidate"] is None and doc["error"] == "search unavailable"


Q8_ONLY = [{"rfilename": "m-Q8_0.gguf", "size": 800}]
MANY = ROWS + [
    {"id": "unsloth/Qwen3.8-1.5B-GGUF", "downloads": 50, "tags": ["gguf"]},
    {"id": "unsloth/Qwen3.8-2B-GGUF", "downloads": 40, "tags": ["gguf"]},
]


class _PerRepoFetch:
    """Search returns rows; each repo listing returns sibs_by_repo[repo], defaulting to a Q8-only repo."""

    def __init__(self, rows, sibs_by_repo):
        self.rows, self.sibs_by_repo, self.urls = rows, sibs_by_repo, []

    def __call__(self, url):
        self.urls.append(url)
        if "/api/models?" in url:
            return 200, json.dumps(self.rows)
        if url.endswith("blobs=true"):
            repo = url.split("/api/models/")[1].split("?")[0]
            return 200, json.dumps({"siblings": self.sibs_by_repo.get(repo, Q8_ONLY)})
        return 404, ""


def test_build_candidate_skips_a_repo_with_no_usable_quant_and_tries_the_next():
    f = _PerRepoFetch(ROWS, {"bartowski/Qwen3.8-1.7B-Instruct-GGUF": Q8_ONLY,
                             "unsloth/Qwen3.8-0.6B-GGUF": SIBS})
    doc = dc.build_candidate(TARGET, f)
    assert doc["candidate"] == {"repo": "unsloth/Qwen3.8-0.6B-GGUF", "file": "m-0.6B-Q4_K_M.gguf",
                                "size_bytes": 400, "params_b": 0.6}
    assert doc["reason"].startswith("smallest same-family")
    assert sum("blobs=true" in u for u in f.urls) == dc.MAX_REPOS


def test_build_candidate_gives_up_after_three_repos_without_a_usable_file():
    eligible = [r for r in MANY if dc.pick_repo(TARGET, [r])]
    assert len(eligible) == 5          # more of the family than the three attempts
    f = _PerRepoFetch(MANY, {})
    doc = dc.build_candidate(TARGET, f)
    assert doc["candidate"] is None
    assert doc["reason"] == "no smaller GGUF of the qwen3.8 family on Hugging Face"
    assert sum("blobs=true" in u for u in f.urls) == 3


def test_pick_repo_rejects_a_malformed_repo_id():
    hostile = [{"id": "--Qwen3.8-0.6B-GGUF", "downloads": 9999, "tags": ["gguf", "instruct"]},
               {"id": "unsloth/Qwen3.8-0.6B-GGUF", "downloads": 900, "tags": ["gguf"]}]
    assert dc.pick_repo(TARGET, hostile)["id"] == "unsloth/Qwen3.8-0.6B-GGUF"
    assert dc.pick_repo(TARGET, hostile[:1]) is None


def test_pick_file_rejects_a_malformed_file_name():
    hostile = [{"rfilename": "-m-0.6B-Q4_K_M.gguf", "size": 100},
               {"rfilename": "sub/dir/m-0.6B-Q4_K_M.gguf", "size": 100},
               {"rfilename": "m-0.6B-Q5_K_S.gguf", "size": 500}]
    assert dc.pick_file(hostile) == {"file": "m-0.6B-Q5_K_S.gguf", "size_bytes": 500}
    assert dc.pick_file(hostile[:2]) is None


def test_pick_file_honours_a_byte_ceiling():
    assert dc.pick_file(SIBS, max_bytes=450)["file"] == "m-0.6B-Q4_K_M.gguf"
    assert dc.pick_file(SIBS, max_bytes=300) is None
    assert dc.pick_file([{"rfilename": "m-Q4_K_M.gguf", "size": 0}], max_bytes=10)["size_bytes"] == 0


def test_build_candidate_reason_names_the_ceiling_when_every_file_is_too_big():
    f = _PerRepoFetch(ROWS, {"bartowski/Qwen3.8-1.7B-Instruct-GGUF": SIBS,
                             "unsloth/Qwen3.8-0.6B-GGUF": SIBS})
    doc = dc.build_candidate(TARGET, f, max_bytes=100)
    assert doc["candidate"] is None
    assert doc["reason"] == "no draft small enough for auto-detect (≤ 0.0 GB)"
    doc = dc.build_candidate(TARGET, _PerRepoFetch(ROWS, {"bartowski/Qwen3.8-1.7B-Instruct-GGUF": SIBS}),
                             max_bytes=450)
    assert doc["candidate"]["file"] == "m-0.6B-Q4_K_M.gguf"


def _ini(sections):
    cp = configparser.ConfigParser(default_section="__DEFAULTS__", interpolation=None)
    cp.optionxform = str
    for name, kv in sections.items():
        cp.add_section(name)
        for k, v in kv.items():
            cp.set(name, k, v)
    return cp


class _FakeFetcher:
    made = []

    def __init__(self, token=""):
        _FakeFetcher.made.append(token)

    def get(self, url):
        return _Fetch(ROWS, SIBS)(url)


@pytest.fixture
def client(tmp_path):
    from flask import Flask
    app = Flask(__name__)
    ctx = types.SimpleNamespace(settings=types.SimpleNamespace(manager=types.SimpleNamespace(
        model_meta=types.SimpleNamespace(hf_token="hf_x", ttl_days=7))))
    ini = _ini({"qwen-local": {"hf-repo": TARGET, "hf-file": "Q4_K_M"}})
    _FakeFetcher.made.clear()
    dc.register_routes(app, ctx, db_path=str(tmp_path / "t.db"), read_ini=lambda: ini, fetcher_factory=_FakeFetcher)
    c = app.test_client()
    c.db_path = str(tmp_path / "t.db")
    return c


def test_route_requires_model_id_and_a_resolvable_repo(client):
    assert client.get("/api/llm/draft-candidates").status_code == 400
    assert client.get("/api/llm/draft-candidates?model_id=nope").status_code == 400


def test_route_resolves_a_slashless_id_through_config_and_caches(client):
    body = client.get("/api/llm/draft-candidates?model_id=qwen-local").get_json()
    assert body["ok"] is True and body["cached"] is False
    assert body["candidate"]["repo"] == "bartowski/Qwen3.8-1.7B-Instruct-GGUF"
    assert _FakeFetcher.made == ["hf_x"]
    again = client.get(f"/api/llm/draft-candidates?model_id={TARGET}:Q4_K_XL").get_json()
    assert again["cached"] is True
    _age_cache(client, 61)
    fresh = client.get(f"/api/llm/draft-candidates?model_id={TARGET}:Q4_K_XL&refresh=1").get_json()
    assert fresh["cached"] is False and len(_FakeFetcher.made) == 2


def _age_cache(client, seconds):
    conn = sqlite3.connect(client.db_path)
    conn.execute("UPDATE model_meta SET fetched_ts = fetched_ts - ?", (seconds,))
    conn.commit()
    conn.close()


def test_refresh_reuses_a_listing_fetched_under_a_minute_ago(client):
    url = f"/api/llm/draft-candidates?model_id={TARGET}:Q4&refresh=1"
    assert client.get(url).get_json()["cached"] is False
    assert client.get(url).get_json()["cached"] is True
    assert len(_FakeFetcher.made) == 1


def test_many_ceilings_share_one_build_and_one_row(client):
    for n in range(1, 101):
        body = client.get(f"/api/llm/draft-candidates?model_id={TARGET}:Q4&max_bytes={n * 10}").get_json()
        assert (body["candidate"] is not None) is (n * 10 >= 400)
    assert len(_FakeFetcher.made) == 1
    conn = sqlite3.connect(client.db_path)
    assert conn.execute("SELECT COUNT(*) FROM model_meta").fetchone()[0] == 1
    conn.close()


def _one_list_fails(status):
    def fetch(url):
        if "/api/models?" in url:
            return 200, json.dumps(ROWS)
        return (status, "") if "1.7B" in url else (200, json.dumps({"siblings": SIBS}))
    return fetch


def test_a_failed_file_list_is_reported_only_when_nothing_was_found():
    listing = dc.build_listing(TARGET, _one_list_fails(503))
    assert listing["error"] == "file list unavailable"
    doc = dc.choose_candidate(listing)
    assert doc["candidate"]["repo"] == "unsloth/Qwen3.8-0.6B-GGUF" and doc["error"] is None
    doc = dc.choose_candidate(listing, 100)
    assert doc["candidate"] is None and doc["error"] == "file list unavailable"
    assert "try again later" in doc["reason"]


@pytest.mark.parametrize("status, error", [(404, None), (401, "file list unavailable"), (403, "file list unavailable")])
def test_only_a_gone_repo_counts_as_empty(status, error):
    assert dc.build_listing(TARGET, _one_list_fails(status))["error"] == error


def test_a_listing_with_a_failed_part_is_rebuilt_after_the_error_ttl(client, monkeypatch):
    monkeypatch.setattr(_FakeFetcher, "get", lambda self, url: _one_list_fails(503)(url))
    url = f"/api/llm/draft-candidates?model_id={TARGET}:Q4"
    assert client.get(url).get_json()["cached"] is False
    assert client.get(url).get_json()["cached"] is True
    _age_cache(client, ERROR_TTL_S + 1)
    assert client.get(url).get_json()["cached"] is False


def test_route_applies_a_max_bytes_ceiling_to_the_cached_listing(client):
    tight = client.get(f"/api/llm/draft-candidates?model_id={TARGET}:Q4&max_bytes=100").get_json()
    assert tight["candidate"] is None and "small enough" in tight["reason"]
    loose = client.get(f"/api/llm/draft-candidates?model_id={TARGET}:Q4&max_bytes=abc").get_json()
    assert loose["cached"] is True and loose["candidate"]["file"] == "m-0.6B-Q4_K_M.gguf"
    again = client.get(f"/api/llm/draft-candidates?model_id={TARGET}:Q4&max_bytes=100").get_json()
    assert again["cached"] is True and again["candidate"] is None


def test_startup_drops_only_the_old_per_limit_rows(tmp_path):
    conn = sqlite3.connect(tmp_path / "t.db")
    conn.execute("CREATE TABLE model_meta (repo TEXT PRIMARY KEY, fetched_ts INTEGER NOT NULL, json TEXT NOT NULL)")
    keep = {"draft:org/a-7B-GGUF", "org/a-7B-GGUF"}
    conn.executemany("INSERT INTO model_meta VALUES (?, 1, '{}')",
                     [(k,) for k in keep | {"draft:org/a-7B-GGUF:0", "draft:org/a-7B-GGUF:512"}])
    conn.commit()
    dc._drop_per_limit_rows(conn)
    assert {r[0] for r in conn.execute("SELECT repo FROM model_meta")} == keep
    conn.close()
