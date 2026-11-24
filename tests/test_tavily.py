"""Phase 3 — tavily API client: auth asymmetry, credit/cost heuristics, read_site
www-normalize + extract fallback, every billable call → log_api. HTTP mocked."""
import site_crawler.tavily_api as tav


def _patch(monkeypatch, responses):
    """Mock the HTTP seam + cost log + key. Returns (post_calls, api_logs)."""
    post_calls, api_logs = [], []

    def fake_post(url, body, *, use_bearer=False):
        post_calls.append({"url": url, "body": body, "use_bearer": use_bearer})
        return responses.get(url, {})

    monkeypatch.setattr(tav, "_post", fake_post)
    monkeypatch.setattr(tav, "_get_api_key", lambda: "k")
    monkeypatch.setattr(tav, "log_api", lambda **kw: api_logs.append(kw))
    return post_calls, api_logs


def test_search_uses_body_api_key_not_bearer(monkeypatch):
    calls, logs = _patch(monkeypatch, {tav.SEARCH_URL: {"answer": "A", "results": [{"x": 1}]}})
    resp = tav.search("hello", search_depth="basic")
    assert calls[0]["use_bearer"] is False            # search auths via body
    assert calls[0]["body"]["api_key"] == "k"
    assert resp.credits == 1.0 and abs(resp.cost_usd - 0.008) < 1e-9
    assert len(logs) == 1 and logs[0]["provider"] == "tavily"


def test_search_advanced_credits(monkeypatch):
    _patch(monkeypatch, {tav.SEARCH_URL: {"answer": "", "results": []}})
    resp = tav.search("q", search_depth="advanced")
    assert resp.credits == 2.0 and abs(resp.cost_usd - 0.016) < 1e-9


def test_extract_uses_bearer_and_cost(monkeypatch):
    results = [{"url": f"u{i}", "raw_content": "c"} for i in range(10)]
    calls, logs = _patch(monkeypatch, {tav.EXTRACT_URL: {"results": results}})
    resp = tav.extract(["a", "b"], extract_depth="basic")
    assert calls[0]["use_bearer"] is True             # extract auths via Bearer header
    assert "api_key" not in calls[0]["body"]
    # basic = 1 credit / 5 pages → 10 pages = 2 credits
    assert resp.credits == 2.0 and abs(resp.cost_usd - 0.016) < 1e-9
    assert len(logs) == 1


def test_extract_advanced_min_floor(monkeypatch):
    _patch(monkeypatch, {tav.EXTRACT_URL: {"results": []}})
    resp = tav.extract(["a"], extract_depth="advanced")
    assert resp.credits == 2.0                        # max(per_five=2, 0)


def test_crawl_uses_reported_usage_credits(monkeypatch):
    body_results = [{"url": "u", "raw_content": "c"} for _ in range(5)]
    _patch(monkeypatch, {tav.CRAWL_URL: {"results": body_results, "usage": {"credits": 3}}})
    resp = tav.crawl("https://x.com/")
    assert resp.credits == 3.0 and abs(resp.cost_usd - 0.024) < 1e-9


def test_crawl_estimates_when_no_usage(monkeypatch):
    body_results = [{"url": "u", "raw_content": "c"} for _ in range(10)]
    _patch(monkeypatch, {tav.CRAWL_URL: {"results": body_results}})
    resp = tav.crawl("https://x.com/", extract_depth="basic")
    assert resp.credits == 2.0                        # max(1, 10/5 * 1)


def test_map_default_one_credit(monkeypatch):
    calls, logs = _patch(monkeypatch, {tav.MAP_URL: {"results": ["u1", "u2", "u3"]}})
    resp = tav.map("https://x.com/")
    assert calls[0]["use_bearer"] is True
    assert resp.urls == ["u1", "u2", "u3"]
    assert resp.credits == 1.0 and abs(resp.cost_usd - 0.008) < 1e-9
    assert len(logs) == 1


def test_read_site_www_normalize_and_returns_crawl(monkeypatch):
    seen = {}

    def fake_crawl(url, **kw):
        seen["url"] = url
        return tav.CrawlResponse(base_url=url, results=[{"url": url, "raw_content": "c"}],
                                 credits=1.0, cost_usd=0.008)

    monkeypatch.setattr(tav, "crawl", fake_crawl)
    resp = tav.read_site("example.com")
    assert seen["url"].startswith("https://www.")     # www prefix added
    assert resp.results


def test_read_site_falls_back_to_extract(monkeypatch):
    monkeypatch.setattr(tav, "crawl", lambda url, **kw: tav.CrawlResponse(
        base_url=url, results=[], credits=1.0, cost_usd=0.008))
    called = {}
    monkeypatch.setattr(tav, "extract", lambda urls, **kw: called.setdefault("urls", urls))
    tav.read_site("example.com")
    assert called["urls"] == ["https://example.com"]  # bare root extract fallback


def test_usage_not_logged(monkeypatch):
    import json as _json

    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return _json.dumps({"key": {"usage": 5}, "account": {}}).encode()

    monkeypatch.setattr(tav, "_get_api_key", lambda: "k")
    monkeypatch.setattr(tav, "urlopen", lambda *a, **k: _Resp())
    logs = []
    monkeypatch.setattr(tav, "log_api", lambda **kw: logs.append(kw))
    out = tav.usage()
    assert out.key_usage == {"usage": 5}
    assert logs == []                                  # meter read is not billable
