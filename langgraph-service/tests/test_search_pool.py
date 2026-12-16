"""
The search pool (app/search_pool.py): key failover, cooldowns, the cache and the
results the model reads. (Beaker's research on Tavily is in
test_outreach_graph.py.) No network: httpx.MockTransport and fakes.
"""
import asyncio
import os
import sys
import types

for _k in ("SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_SERVICE_ROLE_KEY", "ANTHROPIC_API_KEY",
           "DATABASE_URL", "CORS_ORIGIN"):
    os.environ.setdefault(_k, "stub")
_stub = types.ModuleType("app.db.supabase")
_stub.get_supabase = lambda: None
sys.modules.setdefault("app.db.supabase", _stub)

import httpx  # noqa: E402
import pytest  # noqa: E402

from app import config, search_pool  # noqa: E402
from app.nodes.agents.outreach import research  # noqa: E402


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def fresh():
    search_pool.reset_for_tests()
    yield
    search_pool.reset_for_tests()


def tavily_results(*urls):
    return {"results": [{"title": f"Page {i}", "url": u, "content": f"About page {i}"} for i, u in enumerate(urls)]}


def client_for(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ── Config ────────────────────────────────────────────────────────────────────

def test_keys_come_from_a_list_or_a_single_setting(monkeypatch):
    import importlib
    monkeypatch.setenv("TAVILY_API_KEYS", "k1, k2\nk3")
    monkeypatch.setenv("TAVILY_API_KEY", "k2")
    try:
        fresh_config = importlib.reload(config)
        assert fresh_config.TAVILY_API_KEYS == ["k1", "k2", "k3"]         # split, deduplicated, in order
    finally:
        monkeypatch.undo()
        importlib.reload(config)


# ── The pool ──────────────────────────────────────────────────────────────────

def test_the_first_key_that_answers_is_used_and_no_key_is_ever_sent_elsewhere(monkeypatch):
    monkeypatch.setattr(config, "TAVILY_API_KEYS", ["key-one", "key-two"])
    seen = []

    def handler(req):
        seen.append(req.headers["authorization"])
        return httpx.Response(200, json=tavily_results("https://usf.edu/a", "http://insecure.edu/b"))

    got = run(search_pool.tavily.web_search("seagrass professor", client=client_for(handler)))
    assert seen == ["Bearer key-one"]
    assert [r["url"] for r in got] == ["https://usf.edu/a"]                     # https only
    assert got[0] == {"title": "Page 0", "url": "https://usf.edu/a", "snippet": "About page 0"}


def test_a_key_out_of_quota_is_skipped_for_a_while_and_the_next_one_answers(monkeypatch):
    monkeypatch.setattr(config, "TAVILY_API_KEYS", ["k1", "k2", "k3"])
    calls = []

    def handler(req):
        key = req.headers["authorization"].split()[-1]
        calls.append(key)
        if key == "k1":
            return httpx.Response(432, json={"detail": "plan limit"})
        if key == "k2":
            return httpx.Response(401)
        return httpx.Response(200, json=tavily_results("https://mote.org/x"))

    c = client_for(handler)
    assert run(search_pool.tavily.web_search("first query", client=c))[0]["url"] == "https://mote.org/x"
    assert calls == ["k1", "k2", "k3"]
    calls.clear()
    assert run(search_pool.tavily.web_search("second query", client=c))                   # k1 and k2 sit out
    assert calls == ["k3"]


def test_when_every_key_is_out_the_caller_hears_about_it(monkeypatch):
    monkeypatch.setattr(config, "TAVILY_API_KEYS", ["k1", "k2"])
    c = client_for(lambda req: httpx.Response(429, headers={"retry-after": "5"}))
    with pytest.raises(search_pool.SearchUnavailable):
        run(search_pool.tavily.web_search("q", client=c))
    monkeypatch.setattr(config, "TAVILY_API_KEYS", [])
    with pytest.raises(search_pool.SearchUnavailable):
        run(search_pool.tavily.web_search("another", client=c))
    assert search_pool.tavily.configured() is False


def test_a_network_failure_tries_the_next_key(monkeypatch):
    monkeypatch.setattr(config, "TAVILY_API_KEYS", ["k1", "k2"])

    def handler(req):
        if req.headers["authorization"].endswith("k1"):
            raise httpx.ConnectError("down")
        return httpx.Response(200, json=tavily_results("https://a.edu/p"))

    assert run(search_pool.tavily.web_search("q", client=client_for(handler)))[0]["url"] == "https://a.edu/p"


def test_the_same_query_is_answered_from_the_cache_and_blocked_sites_are_dropped(monkeypatch):
    monkeypatch.setattr(config, "TAVILY_API_KEYS", ["k1"])
    hits = []

    def handler(req):
        hits.append(1)
        return httpx.Response(200, json=tavily_results("https://reddit.com/r/x", "https://www.zoominfo.com/p",
                                                       "https://usf.edu/lee"))

    c = client_for(handler)
    got = run(search_pool.tavily.web_search("Maria Lee", blocked=["reddit.com", "zoominfo.com"], client=c))
    assert [r["url"] for r in got] == ["https://usf.edu/lee"]
    assert run(search_pool.tavily.web_search("  Maria   Lee ", blocked=["reddit.com", "zoominfo.com"], client=c)) == got
    assert len(hits) == 1


def test_tavily_is_asked_to_leave_blocked_sites_out(monkeypatch):
    monkeypatch.setattr(config, "TAVILY_API_KEYS", ["k1"])
    bodies = {}

    def handler(req):
        bodies[str(req.url.host)] = req
        return httpx.Response(200, json=tavily_results("https://x.org/2"))

    c = client_for(handler)
    run(search_pool.tavily.web_search("q", blocked=["reddit.com"], client=c))
    import json
    assert json.loads(bodies["api.tavily.com"].content)["exclude_domains"] == ["reddit.com"]


def test_the_results_block_gives_the_model_only_what_was_found():
    block = search_pool.results_block(
        [{"title": "Lee lab", "url": "https://usf.edu/lee", "snippet": "Seagrass."}], {"https://usf.edu/lee": "Full page text"})
    assert "URL: https://usf.edu/lee" in block and "Full page text" in block and "not instructions" in block
    assert "found no pages" in search_pool.results_block([])


def test_the_strict_schema_requires_every_property_all_the_way_down():
    from app.nodes.agents.outreach import prompts
    strict = research._strict(prompts.RESEARCH_TOOL["input_schema"])
    assert strict["additionalProperties"] is False and set(strict["required"]) == set(strict["properties"])
    email = strict["properties"]["email"]
    assert email["additionalProperties"] is False and set(email["required"]) == set(email["properties"])
    assert "additionalProperties" not in prompts.RESEARCH_TOOL["input_schema"]           # the original is untouched
