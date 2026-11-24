"""Phase 3 — enrich_batch orchestrator with a MOCKED engine (no network, no LLM
spend). Covers batching by (engine,kwargs), engine_crashed isolation, should_stop
cooperation, page-cache-before-LLM ordering, terminal finalize, LLM mapping."""
import site_crawler.core as core
from site_crawler.core import CrawlResult, DomainCrawl, Ledger, Policy, EngineStep


_GOOD_BODY = "A real logistics company arranging freight across the US. " * 15  # >500 chars


def _good_dc(base):
    home = CrawlResult(url=base + "/", success=True, content=_GOOD_BODY,
                       status_code=200, error="", bot_blocked=False,
                       elapsed_s=0.5, engine="urllib")
    return DomainCrawl(base=base, home=home, about=None, error="")


def _fail_dc(base, status):
    home = CrawlResult(url=base + "/", success=False, content="", status_code=None,
                       error=status, bot_blocked=False, elapsed_s=0.1, engine="urllib")
    return DomainCrawl(base=base, home=home, about=None, error=status)


class _FakeEngine:
    """Stand-in engine module: records every crawl_domains call."""
    def __init__(self, results=None, raise_exc=None):
        self.results = results or {}
        self.raise_exc = raise_exc
        self.calls = []
        self.about_paths_seen = None

    def crawl_domains(self, bases, about_paths, **kwargs):
        self.calls.append((tuple(bases), kwargs))
        self.about_paths_seen = list(about_paths)
        if self.raise_exc is not None:
            raise self.raise_exc
        return {b: self.results[b] for b in bases if b in self.results}


def _seed_only_policy():
    return Policy(name="t", seed_engine=EngineStep("urllib", {}), recovery={},
                  max_attempts=1,
                  terminal_statuses=core.DEFAULT_POLICY.terminal_statuses)


def _run(monkeypatch, tmp_path, domains, engine, *, policy=None, **kw):
    monkeypatch.setattr(core, "_load_engine", lambda name: engine)
    led = Ledger(tmp_path / "led.jsonl")
    return core.enrich_batch(
        domains, policy=policy or _seed_only_policy(), ledger=led,
        run_id="run1", csv_path=tmp_path / "x.csv", niche="t",
        cache_root=tmp_path / "cache", **kw)


def test_happy_path_no_llm(monkeypatch, tmp_path):
    eng = _FakeEngine({"https://a.com": _good_dc("https://a.com")})
    out = _run(monkeypatch, tmp_path, ["a.com"], eng)
    assert out["a.com"].final_status == ""
    assert out["a.com"].content and "HOMEPAGE" in out["a.com"].content
    # cache written for the domain — now a JSON record, not the legacy .md
    assert core.record_path("t", "a.com", cache_root=tmp_path / "cache").exists()


def test_about_paths_default_is_about_candidates(monkeypatch, tmp_path):
    """No --pages / about_paths=None → engine gets the built-in ABOUT_PATH_CANDIDATES (behavior preserved)."""
    eng = _FakeEngine({"https://a.com": _good_dc("https://a.com")})
    _run(monkeypatch, tmp_path, ["a.com"], eng)
    assert eng.about_paths_seen == list(core.ABOUT_PATH_CANDIDATES)


def test_about_paths_override_passthrough(monkeypatch, tmp_path):
    """A caller-supplied about_paths reaches the engine verbatim (the --pages path)."""
    eng = _FakeEngine({"https://a.com": _good_dc("https://a.com")})
    _run(monkeypatch, tmp_path, ["a.com"], eng, about_paths=["contact", "contact-us", "team"])
    assert eng.about_paths_seen == ["contact", "contact-us", "team"]


def test_every_domain_reaches_the_engine_exactly_once(monkeypatch, tmp_path):
    """Streaming orchestrator: a batch-only engine (no crawl_one) is called per domain."""
    eng = _FakeEngine({f"https://{d}": _good_dc(f"https://{d}")
                       for d in ("a.com", "b.com", "c.com")})
    _run(monkeypatch, tmp_path, ["a.com", "b.com", "c.com"], eng)
    bases = sorted(b for call in eng.calls for b in call[0])
    assert bases == ["https://a.com", "https://b.com", "https://c.com"]


def test_streaming_recovery_starts_while_seed_still_running(monkeypatch, tmp_path):
    """No round barrier: a domain that fails the seed reaches the recovery engine WHILE
    another seed crawl is still in flight. In the old round-batched orchestrator this
    deadlocks (recovery only started after the whole seed round), so `slow.com` would
    time out waiting and surface as engine_crashed."""
    import threading
    recovered = threading.Event()

    class Seed:
        def crawl_domains(self, bases, about_paths, **kw):
            base = bases[0]
            if base == "https://slow.com":
                assert recovered.wait(5), "recovery never started while the seed was running"
                return {base: _good_dc(base)}
            return {base: _fail_dc(base, "thin")}

    class Recovery:
        def crawl_domains(self, bases, about_paths, **kw):
            recovered.set()
            return {b: _good_dc(b) for b in bases}

    engines = {"urllib": Seed(), "tavily-extract": Recovery()}
    monkeypatch.setattr(core, "_load_engine", lambda name: engines[name])
    policy = Policy(name="wf", seed_engine=EngineStep("urllib", {"workers": 2}),
                    recovery={"thin": [EngineStep("tavily-extract", {})]}, max_attempts=3,
                    terminal_statuses=core.DEFAULT_POLICY.terminal_statuses)
    out = core.enrich_batch(["slow.com", "fails.com"], policy=policy,
                            ledger=Ledger(tmp_path / "led.jsonl"), run_id="r",
                            csv_path=tmp_path / "x.csv", niche="t", cache_root=tmp_path / "cache")
    assert out["slow.com"].final_status == ""
    assert out["fails.com"].final_status == ""
    assert out["fails.com"].engines_tried == ["urllib", "tavily-extract"]


def test_engine_crash_isolated(monkeypatch, tmp_path):
    eng = _FakeEngine(raise_exc=RuntimeError("boom"))
    out = _run(monkeypatch, tmp_path, ["a.com"], eng)
    assert out["a.com"].final_status.startswith("engine_crashed: RuntimeError")
    assert out["a.com"].attempts == 1                     # attempt counted, not lost


def test_should_stop_leaves_untouched_domain_for_resume(monkeypatch, tmp_path):
    eng = _FakeEngine({"https://a.com": _good_dc("https://a.com")})
    out = _run(monkeypatch, tmp_path, ["a.com"], eng, should_stop=lambda: True)
    assert "a.com" not in out                             # attempts==0 → left for resume
    assert eng.calls == []                                # engine never invoked


def test_terminal_status_finalizes_immediately(monkeypatch, tmp_path):
    eng = _FakeEngine({"https://d.com": _fail_dc("https://d.com", "dns_dead")})
    out = _run(monkeypatch, tmp_path, ["d.com"], eng)
    assert out["d.com"].final_status == "dns_dead"


def test_cross_run_terminal_blocks_recrawl(monkeypatch, tmp_path):
    # Pre-seed the ledger with a terminal attempt from a prior run.
    led_path = tmp_path / "led.jsonl"
    pre = Ledger(led_path)
    pre.append(core.Attempt(run_id="old", started_at="t", csv="x", domain="dead.com",
                            engine="urllib", engine_kwargs={}, status="dns_dead",
                            duration_s=1.0, content_chars=0, cost_usd=0.0,
                            error_msg="", attempt_n=1))
    eng = _FakeEngine()
    monkeypatch.setattr(core, "_load_engine", lambda name: eng)
    out = core.enrich_batch(["dead.com"], policy=_seed_only_policy(), ledger=Ledger(led_path),
                            run_id="new", csv_path=tmp_path / "x.csv", niche="t",
                            cache_root=tmp_path / "cache")
    assert out["dead.com"].final_status == "dns_dead"
    assert eng.calls == []                                # resolved domain never re-crawled


def _waterfall_policy():
    # thin recovers crawl4ai -> tavily-extract; high max_attempts so the STOP is
    # driven by the engines_tried UNION (next_step -> None), not the attempt cap.
    return Policy(name="wf", seed_engine=EngineStep("urllib", {}),
                  recovery={"thin": [EngineStep("crawl4ai", {}),
                                     EngineStep("tavily-extract", {})]},
                  max_attempts=5,
                  terminal_statuses=core.DEFAULT_POLICY.terminal_statuses)


def _seed_ledger(path, domain, *engine_status):
    led = Ledger(path)
    for n, (eng, status) in enumerate(engine_status, start=1):
        led.append(core.Attempt(run_id="old", started_at="t", csv="x", domain=domain,
                                engine=eng, engine_kwargs={}, status=status,
                                duration_s=1.0, content_chars=0, cost_usd=0.0,
                                error_msg="", attempt_n=n))
    return led


def test_cross_run_union_retries_only_untried_engine(monkeypatch, tmp_path):
    # Prior run tried urllib + crawl4ai (both thin, non-terminal). The re-run must
    # pick ONLY the untried tavily-extract — the load-bearing half of cross-run
    # re-crawl prevention (core.py next_step over in-run ∪ ledger engines_tried).
    led_path = tmp_path / "led.jsonl"
    _seed_ledger(led_path, "x.com", ("urllib", "thin"), ("crawl4ai", "thin"))
    eng = _FakeEngine({"https://x.com": _good_dc("https://x.com")})
    requested = []
    monkeypatch.setattr(core, "_load_engine", lambda name: requested.append(name) or eng)
    out = core.enrich_batch(["x.com"], policy=_waterfall_policy(), ledger=Ledger(led_path),
                            run_id="new", csv_path=tmp_path / "x.csv", niche="t",
                            cache_root=tmp_path / "cache")
    assert requested == ["tavily-extract"]               # never re-crawls urllib/crawl4ai
    assert out["x.com"].final_status == ""               # tavily resolved it


def test_cross_run_union_all_engines_tried_no_recrawl(monkeypatch, tmp_path):
    # All three engines already tried (thin). The re-run must NOT crawl at all
    # (next_step -> None) — no wasted work / spend on an exhausted domain.
    led_path = tmp_path / "led.jsonl"
    _seed_ledger(led_path, "x.com", ("urllib", "thin"), ("crawl4ai", "thin"),
                 ("tavily-extract", "thin"))
    eng = _FakeEngine()
    monkeypatch.setattr(core, "_load_engine", lambda name: eng)
    out = core.enrich_batch(["x.com"], policy=_waterfall_policy(), ledger=Ledger(led_path),
                            run_id="new", csv_path=tmp_path / "x.csv", niche="t",
                            cache_root=tmp_path / "cache")
    assert eng.calls == []                                # no engine invoked → no re-crawl
    assert "x.com" in out                                # finalized from prior state


def test_page_cache_written_before_llm(monkeypatch, tmp_path):
    eng = _FakeEngine({"https://a.com": _good_dc("https://a.com")})
    cache_root = tmp_path / "cache"
    seen = {}

    def llm_for(domain):
        def _call(merged):
            # cache file must already exist by the time the LLM is invoked
            seen["cache_exists"] = core.record_path("t", domain, cache_root=cache_root).exists()
            return {"status": "real", "reason": "", "summary": "ok"}
        return _call

    monkeypatch.setattr(core, "_load_engine", lambda name: eng)
    out = core.enrich_batch(["a.com"], policy=_seed_only_policy(),
                            ledger=Ledger(tmp_path / "led.jsonl"), run_id="r",
                            csv_path=tmp_path / "x.csv", niche="t",
                            cache_root=cache_root, llm_call_for=llm_for)
    assert seen["cache_exists"] is True
    assert out["a.com"].final_status == "" and out["a.com"].llm_output["status"] == "real"


def test_llm_dead_verdict_is_terminal(monkeypatch, tmp_path):
    eng = _FakeEngine({"https://a.com": _good_dc("https://a.com")})

    def llm_for(domain):
        return lambda merged: {"status": "dead", "reason": "parked for sale"}

    monkeypatch.setattr(core, "_load_engine", lambda name: eng)
    out = core.enrich_batch(["a.com"], policy=_seed_only_policy(),
                            ledger=Ledger(tmp_path / "led.jsonl"), run_id="r",
                            csv_path=tmp_path / "x.csv", niche="t",
                            cache_root=tmp_path / "cache", llm_call_for=llm_for)
    assert out["a.com"].final_status == "lead_dead: parked for sale"


def test_llm_exception_records_prompt_err(monkeypatch, tmp_path):
    eng = _FakeEngine({"https://a.com": _good_dc("https://a.com")})

    def llm_for(domain):
        def _call(merged):
            raise ValueError("model exploded")
        return _call

    monkeypatch.setattr(core, "_load_engine", lambda name: eng)
    out = core.enrich_batch(["a.com"], policy=_seed_only_policy(),
                            ledger=Ledger(tmp_path / "led.jsonl"), run_id="r",
                            csv_path=tmp_path / "x.csv", niche="t",
                            cache_root=tmp_path / "cache", llm_call_for=llm_for)
    assert out["a.com"].final_status.startswith("prompt_err: ValueError")


def test_people_groups_withheld_from_incapable_engine(monkeypatch, tmp_path):
    """jina/tavily/crawl4ai take keyword-only params with no **kwargs — an unconditional
    people_groups kwarg would be a TypeError in three engines. Only an engine that
    declares SUPPORTS_FIND_PEOPLE gets it."""
    eng = _FakeEngine({"https://a.com": _good_dc("https://a.com")})
    _run(monkeypatch, tmp_path, ["a.com"], eng, people_groups=core.people_groups_from())
    assert "people_groups" not in eng.calls[0][1]

    eng = _FakeEngine({"https://a.com": _good_dc("https://a.com")})
    eng.SUPPORTS_FIND_PEOPLE = True
    _run(monkeypatch, tmp_path, ["a.com"], eng, people_groups=core.people_groups_from())
    assert eng.calls[0][1]["people_groups"][1][0] == "team"

    eng = _FakeEngine({"https://a.com": _good_dc("https://a.com")})
    eng.SUPPORTS_FIND_PEOPLE = True
    _run(monkeypatch, tmp_path, ["a.com"], eng)                # flag off → nothing handed over
    assert "people_groups" not in eng.calls[0][1]


def test_people_groups_from_parses_every_shape():
    assert core.people_groups_from() == [(g, list(p)) for g, p in core.PAGE_GROUPS]
    assert core.people_groups_from("team,our-team;contact") == \
        [("team", ["team", "our-team"]), ("contact", ["contact"])]
    assert core.people_groups_from(["team, /our-team/", "contact"]) == \
        [("team", ["team", "our-team"]), ("contact", ["contact"])]
    assert core.people_groups_from({"staff": ["team", "people"]}) == [("staff", ["team", "people"])]


def test_people_satisfied_and_pooling_across_pages():
    """The early stop reads the same cross-page view the record roll-up will."""
    home = CrawlResult(url="https://s.com/", success=True, content="x", status_code=200,
                       error="", bot_blocked=False, elapsed_s=0.1, engine="urllib",
                       html='<a href="mailto:jeffrey@s.com">e</a>')
    about = CrawlResult(url="https://s.com/about", success=True, content="x", status_code=200,
                        error="", bot_blocked=False, elapsed_s=0.1, engine="urllib",
                        html="<div><h3>Jeffrey Balvaro</h3><span>General Manager</span></div>")
    assert not core.people_satisfied(core.pooled_people([home], "https://s.com"))
    assert not core.people_satisfied(core.pooled_people([about], "https://s.com"))
    people = core.pooled_people([home, about, None], "https://s.com")
    assert people[0]["email"] == "jeffrey@s.com"              # attached ACROSS the two pages
    assert core.people_satisfied(people)                        # name + title + email → stop
    five = [{"name": f"P{i} Q", "title": "", "email": ""} for i in range(5)]
    assert core.people_satisfied(five) and not core.people_satisfied(five[:4])


def test_record_from_crawl_keeps_people_page_text():
    home = CrawlResult(url="https://s.com/", success=True, content="home text " * 60,
                       status_code=200, error="", bot_blocked=False, elapsed_s=0.1,
                       engine="urllib", html="<p>home</p>")
    team = CrawlResult(url="https://s.com/meet-the-team", success=True, content="prose",
                       status_code=200, error="", bot_blocked=False, elapsed_s=0.0,
                       engine="urllib", html=(
                           '<a href="mailto:sean@s.com">e</a>'
                           "<div><h3>Sean Doyle</h3><span>Managing Director</span></div>"))
    dc = DomainCrawl(base="https://s.com", home=home, about=None, error="", extra=[team],
                     stats={"fetched": ["https://s.com/", "https://s.com/meet-the-team"],
                            "extra": ["https://s.com/meet-the-team"],
                            "groups": {"team": "https://s.com/meet-the-team"},
                            "satisfied": True, "secs": 1.2, "bytes": 99})
    rec = core.record_from_crawl("s.com", dc)
    assert list(rec["website"]["pages"]) == ["home", "meet-the-team"]  # every fetched page keeps its text
    assert rec["website"]["pages"]["meet-the-team"]["text"] == "prose"
    assert rec["people"][0]["email"] == "sean@s.com" and rec["people"][0]["found_on"] == "meet-the-team"
    assert rec["website"]["crawl"]["groups"] == {"team": "https://s.com/meet-the-team"}
    assert "=== MEET-THE-TEAM" in core.record_text(rec)


def _res(url, content="page text " * 60, html="", error=""):
    return CrawlResult(url=url, success=not error, content=content, status_code=200, error=error,
                       bot_blocked=False, elapsed_s=0.0, engine="urllib", html=html)


def test_more_pages_follows_own_links_and_keeps_text():
    home = _res("https://s.com/", html=(
        '<a href="/services">s</a><a href="/pricing#x">p</a><a href="/about">a</a>'
        '<a href="/brochure.pdf">b</a><a href="https://other.com/x">o</a>'
        '<a href="/blog/2024/05/01/a-long-post">deep</a><a href="/faq">f</a>'))
    about = _res("https://s.com/about")
    dc = DomainCrawl(base="https://s.com", home=home, about=about, error="")
    fetched = []
    core.more_pages(dc, 2, fetch=lambda u: fetched.append(u) or _res(u))
    assert fetched == ["https://s.com/services", "https://s.com/pricing"]   # nav order, about/pdf/off-site/deep skipped
    rec = core.record_from_crawl("s.com", dc)
    assert {"home", "about", "services", "pricing"} <= set(rec["website"]["pages"])
    assert "=== SERVICES" in core.record_text(rec)


def test_more_pages_stops_on_transport_error_and_drops_bot_walls():
    home = _res("https://s.com/", html='<a href="/a">a</a><a href="/b">b</a><a href="/c">c</a>')
    dc = DomainCrawl(base="https://s.com", home=home, about=None, error="")
    answers = {"https://s.com/a": _res("https://s.com/a", content="Just a moment... verifying you are human"),
               "https://s.com/b": _res("https://s.com/b", error="timeout"),
               "https://s.com/c": _res("https://s.com/c")}
    fetched = []
    core.more_pages(dc, 5, fetch=lambda u: fetched.append(u) or answers[u])
    assert fetched == ["https://s.com/a", "https://s.com/b"] and dc.more == []
