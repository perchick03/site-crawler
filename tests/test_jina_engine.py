"""Jina engine + the fail-fast contract.

The behaviour worth protecting: a MISCONFIGURED engine (bad key / no credits) aborts the
run, while an ordinary page failure degrades to a routable status. Getting that backwards
is silent and expensive — a whole run of empty descriptions plus a tavily bill.
"""

from __future__ import annotations

import io
import json
from urllib.error import HTTPError

import pytest

from site_crawler import core
from site_crawler.engines import jina


def _resp(content="x" * 800, tokens=120, http_status=200, html=None, **extra):
    data = {"content": content, "usage": {"tokens": tokens},
            "httpStatus": http_status, "title": "t", "url": "u", **extra}
    if html is not None:
        data["html"] = html
    return json.dumps({"code": 200, "status": 20000, "data": data}).encode()


class _FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(code):
    return HTTPError("https://r.jina.ai/x", code, "nope", {}, io.BytesIO(b'{"message":"bad"}'))


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("JINA_AI_API_KEY", "jina_testkey")
    # never let a test hit the real cost ledger or the spend cap
    monkeypatch.setattr(jina.costs, "log_api", lambda **kw: None)
    monkeypatch.setattr(jina, "require_spend", lambda *a, **k: None)


# ── fail-fast: the whole point of this change ────────────────────────────────

@pytest.mark.parametrize("code", sorted(core.FATAL_HTTP_CODES))
def test_auth_and_credit_failures_abort_the_run(monkeypatch, code):
    """401/402/403 must propagate out of crawl_domains, not become a crawl status."""
    monkeypatch.setattr(jina, "urlopen", lambda *a, **k: (_ for _ in ()).throw(_http_error(code)))
    with pytest.raises(core.EngineConfigError) as ei:
        jina.crawl_domains(["example.com"], ["about"], mode="direct")
    assert ei.value.engine == "jina-direct"
    assert str(code) in ei.value.detail


def test_missing_key_aborts_before_any_request(monkeypatch):
    monkeypatch.delenv("JINA_AI_API_KEY", raising=False)
    monkeypatch.setattr(jina, "load_env", lambda: None)
    called = []
    monkeypatch.setattr(jina, "urlopen", lambda *a, **k: called.append(1))
    with pytest.raises(core.EngineConfigError, match="JINA_AI_API_KEY"):
        jina.crawl_domains(["example.com"], ["about"], mode="direct")
    assert called == [], "must fail before spending a single request"


def test_config_error_is_not_swallowed_by_the_orchestrator(monkeypatch, tmp_path):
    """enrich_batch wraps engines in `except Exception` — a config error must survive it."""
    class _Boom:
        @staticmethod
        def crawl_domains(*a, **k):
            raise core.EngineConfigError("jina-direct", "HTTP 402 out of credits")

    monkeypatch.setattr(core, "_load_engine", lambda name: _Boom)
    ledger = core.Ledger(tmp_path / "l.jsonl")
    with pytest.raises(core.EngineConfigError, match="out of credits"):
        core.enrich_batch(
            ["example.com"], policy=core.DEFAULT_POLICY, ledger=ledger,
            run_id="r", csv_path=tmp_path / "c.csv", niche="n",
            cache_root=tmp_path / "cache",
        )


def test_engine_config_error_survives_a_bare_except_exception():
    """The BaseException choice is load-bearing — assert it, don't just document it."""
    try:
        try:
            raise core.EngineConfigError("jina-direct", "HTTP 401")
        except Exception:  # pylint: disable=broad-except
            pytest.fail("EngineConfigError was swallowed by `except Exception`")
    except core.EngineConfigError:
        pass


# ── ordinary failures must NOT abort ─────────────────────────────────────────

def test_422_is_a_recoverable_status_not_fatal(monkeypatch):
    """Jina reached the host and couldn't render it — that's a normal crawl failure."""
    monkeypatch.setattr(jina, "urlopen", lambda *a, **k: (_ for _ in ()).throw(_http_error(422)))
    out = jina.crawl_domains(["example.com"], ["about"], mode="direct")
    assert out["https://example.com"].error  # a status, no exception


def test_403_ssrf_block_is_per_domain_not_fatal(monkeypatch):
    """A 403 'domain resolved to a non-public IP' is ONE poisoned input domain, not an account
    misconfig — fail that domain, don't abort the batch (403 is otherwise in FATAL_HTTP_CODES).
    Fresh HTTPError per call: real Jina resends the body, and our detail-sniff depends on it."""
    def _raise(*a, **k):
        raise HTTPError("https://r.jina.ai/x", 403, "forbidden", {}, io.BytesIO(
            b'{"code":403,"name":"AbuseAlleviationError",'
            b'"message":"Suspicious action: Domain resolved to non-public IP: 127.0.0.1"}'))
    monkeypatch.setattr(jina, "urlopen", _raise)
    out = jina.crawl_domains(["example.com"], ["about"], mode="direct")  # must NOT raise
    assert out["https://example.com"].error  # a per-domain status, no exception


def test_one_bad_domain_does_not_kill_the_batch(monkeypatch):
    def _fake(req, **k):
        if "bad.com" in req.full_url:
            raise ValueError("kaboom")
        return _FakeResp(_resp())
    monkeypatch.setattr(jina, "urlopen", _fake)
    out = jina.crawl_domains(["good.com", "bad.com"], [], mode="direct")
    assert out["https://good.com"].home.success
    assert not out["https://bad.com"].home.success


# ── request shape: the two gotchas that cost 100% of the reach ───────────────

def test_sends_a_browser_user_agent(monkeypatch):
    """Without it Cloudflare 1010-bans the request: measured 0/30 domains."""
    seen = {}

    def _fake(req, **k):
        seen.update(req.headers)
        return _FakeResp(_resp())
    monkeypatch.setattr(jina, "urlopen", _fake)
    jina.crawl_domains(["example.com"], [], mode="direct")
    ua = seen.get("User-agent", "")
    assert ua.startswith("Mozilla/5.0"), f"non-browser UA would be 403'd: {ua!r}"


def test_falls_back_to_http_when_https_fails(monkeypatch):
    """TLS-broken hosts serve fine over http; ssl_error is our biggest failure bucket."""
    tried = []

    def _fake(req, **k):
        tried.append(req.full_url)
        if "https%3A%2F%2F" in req.full_url or req.full_url.endswith("https://example.com/"):
            raise _http_error(422)
        return _FakeResp(_resp())
    monkeypatch.setattr(jina, "urlopen", _fake)
    out = jina.crawl_domains(["example.com"], [], mode="direct")
    assert len(tried) == 2 and "http://example.com" in tried[1]
    assert out["https://example.com"].home.success


def test_mode_selects_the_engine_header(monkeypatch):
    seen = {}
    monkeypatch.setattr(jina, "urlopen",
                        lambda req, **k: (seen.update(req.headers), _FakeResp(_resp()))[1])
    jina.crawl_domains(["example.com"], [], mode="direct")
    assert seen["X-engine"] == "direct" and "X-respond-timing" not in seen
    seen.clear()
    jina.crawl_domains(["example.com"], [], mode="browser")
    assert seen["X-engine"] == "browser"
    assert seen["X-respond-timing"] == "visible-content"


def test_rejects_unknown_mode():
    with pytest.raises(ValueError, match="unknown jina mode"):
        jina.crawl_domains(["example.com"], [], mode="turbo")


def test_target_404_is_terminal(monkeypatch):
    """Jina reports the TARGET's real status — a served 404 is provably dead."""
    monkeypatch.setattr(jina, "urlopen",
                        lambda *a, **k: _FakeResp(_resp(http_status=404)))
    out = jina.crawl_domains(["example.com"], [], mode="direct")
    assert out["https://example.com"].error == "http_error_404"
    assert core.is_terminal("http_error_404")


def test_tokens_are_logged_to_the_cost_ledger(monkeypatch):
    logged = {}
    monkeypatch.setattr(jina, "urlopen", lambda *a, **k: _FakeResp(_resp(tokens=500)))
    monkeypatch.setattr(jina.costs, "log_api", lambda **kw: logged.update(kw))
    jina.crawl_domains(["example.com"], [], mode="direct")
    assert logged["units"] == 500 and logged["provider"] == "jina"
    assert logged["cost_usd"] == pytest.approx(500 * 0.05 / 1_000_000)


def test_about_fetches_are_capped(monkeypatch):
    """Every about guess is a BILLED request here, unlike urllib's free ones."""
    n = {"c": 0}

    def _fake(req, **k):
        n["c"] += 1
        # homepage succeeds; every about candidate returns the same body so none is viable
        return _FakeResp(_resp(content="y" * 800))
    monkeypatch.setattr(jina, "urlopen", _fake)
    jina.crawl_domains(["example.com"], ["about", "team", "story", "company", "who-we-are"],
                       mode="direct")
    assert n["c"] == 1 + jina.MAX_ABOUT_FETCHES


# ── policy wiring ────────────────────────────────────────────────────────────

def test_jina_is_in_the_default_waterfall():
    assert core.DEFAULT_ENGINES == ("urllib", "jina-direct", "jina-browser", "tavily-extract")
    assert {"jina-direct", "jina-browser"} <= core.known_engines()


def test_transport_failures_route_to_direct_and_js_failures_to_browser():
    p = core.DEFAULT_POLICY
    for status in ("ssl_error", "http_error: 403", "timeout", "connection_reset"):
        assert p.next_step(status, []).engine == "jina-direct", status
    for status in ("empty", "thin_120c", "non_html", "bot_check_home"):
        assert p.next_step(status, []).engine == "jina-browser", status


def test_direct_escalates_to_browser_then_stops():
    p = core.DEFAULT_POLICY
    assert p.next_step("ssl_error", ["urllib", "jina-direct"]).engine == "jina-browser"
    assert p.next_step("ssl_error", ["urllib", "jina-direct", "jina-browser"]) is None


def test_crawl4ai_is_not_shipped():
    """crawl4ai was retired (26% win rate, needs a local browser) and is not in this package."""
    assert "crawl4ai" not in core.known_engines()
    assert "crawl4ai" not in core.DEFAULT_ENGINES
    routed = {s.engine for steps in core.DEFAULT_POLICY.recovery.values() for s in steps}
    assert "crawl4ai" not in routed


def test_meta_description_rides_along_with_the_markdown(monkeypatch):
    """Markdown has no <head>; Jina returns ``data.description`` beside it and the
    record's ``company_details.description`` comes from there for jina-fetched pages."""
    body = json.loads(_resp())
    body["data"]["description"] = "  We plan trips  "
    monkeypatch.setattr(jina, "urlopen", lambda *a, **k: _FakeResp(json.dumps(body).encode()))
    dc = jina.crawl_domains(["https://a.com"], [], workers=1)["https://a.com"]
    assert dc.home.success and dc.home.description == "We plan trips"
    rec = core.record_from_crawl("a.com", dc)
    assert rec["company_details"]["description"] == "We plan trips"


# ── the people crawl on the PAID tier (2026-09-05) ───────────────────────────
# Why jina runs it: PLAYBOOK.md §"Known ceilings"; evidence in an internal run log.

_MD_HOME = (
    "# Acme Travel\n\n[Home](https://acme.com/) [Meet the Team](https://acme.com/meet-the-team/) "
    "[Blog](https://acme.com/blog/10-tips-for-travel-photos-with-no-people/)\n\n"
    + "Acme Travel plans bespoke itineraries for discerning clients. " * 20
)
_MD_TEAM = (
    "# Our Team\n\n## Jane Doe — Founder & CEO\n\n[jane@acme.com](mailto:jane@acme.com)\n\n"
    + "Jane founded Acme Travel after two decades in luxury hospitality. " * 20
)
# The people pages are fetched as RAW HTML (X-Return-Format: html), because their text is
# discarded anyway and html yields +44% emails / +63% socials / the JSON-LD markdown drops.
_HTML_TEAM = (
    "<html><head><title>Our Team | Acme Travel</title></head><body>"
    "<h1>Our Team</h1><h2>Jane Doe</h2><p>Founder &amp; CEO</p>"
    '<a href="mailto:jane@acme.com">jane@acme.com</a>'
    + "<p>Jane founded Acme Travel after two decades in luxury hospitality.</p>" * 20
    + "</body></html>"
)


def _md_site(pages: dict[str, str], seen: list[str], html_pages: dict[str, str] | None = None):
    """urlopen fake keyed on the TARGET url embedded in the r.jina.ai request.

    FORMAT-AWARE, like the real API: `X-Respond-With: markdown,html` returns BOTH —
    markdown on `data.content` AND raw html on `data.html`. (A page with no markdown is
    `empty` regardless of the html, which is what the engine checks.)
    """
    html_pages = html_pages or {}

    def _fake(req, **k):
        target = getattr(req, "full_url", str(req)).split("r.jina.ai/", 1)[-1]
        seen.append(target)
        key = target.rstrip("/")
        body = pages.get(key) or pages.get(target)
        if body is None:
            return _FakeResp(_resp(content="", http_status=404))
        html = None
        if "html" in (req.get_header("X-respond-with") or ""):
            html = html_pages.get(key, html_pages.get(target))
        return _FakeResp(_resp(content=body, html=html))
    return _fake


def test_jina_runs_the_people_crawl_and_discovers_from_MARKDOWN_links(monkeypatch):
    """The unlock: jina hands back markdown, and `X-Retain-Links: all` means the anchors
    are already in it — so discovery costs no extra request on the paid tier either."""
    seen: list[str] = []
    monkeypatch.setattr(jina, "urlopen", _md_site(
        {"https://acme.com": _MD_HOME, "https://acme.com/meet-the-team": _MD_TEAM},
        seen,
        html_pages={"https://acme.com/meet-the-team": _HTML_TEAM}))
    groups = [("team", ["team", "meet-the-team"]), ("contact", ["contact"])]
    dc, _tokens = jina._crawl_one("https://acme.com", ["about"], "k", "direct", 5, groups)

    assert dc.stats, "the people leg must record website.crawl — it is the 'did we look' marker"
    assert dc.stats["groups"].get("team") == "https://acme.com/meet-the-team/"
    assert [r.url for r in dc.extra] == ["https://acme.com/meet-the-team/"]
    # the linked team page beat the blind guess, and the long blog slug was never followed
    assert not any("10-tips" in u for u in seen)
    # html is ADDITIVE: markdown on .content (page_summary) AND raw html on .html (JSON-LD,
    # mailto/social hrefs). Both present → the record extracts the union.
    team = dc.extra[0]
    assert team.content and team.html, "both formats must survive onto the result"
    assert core.result_format(team) == "markdown", "the TEXT is still markdown"


def test_jina_people_crawl_is_off_unless_asked_and_respects_its_smaller_budget(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(jina, "urlopen", _md_site({"https://acme.com": _MD_HOME}, seen))
    dc, _ = jina._crawl_one("https://acme.com", ["about"], "k", "direct", 5, None)
    assert dc.stats == {}, "no people_groups → no people leg, no stats, nothing billed"

    seen.clear()
    monkeypatch.setattr(jina, "urlopen", _md_site({"https://acme.com": _MD_HOME}, seen))
    many = [(f"g{i}", [f"path{i}"]) for i in range(8)]
    dc, _ = jina._crawl_one("https://acme.com", ["about"], "k", "direct", 5, many)
    # billed fetches, so the budget is 3 — tighter than urllib's 5
    from site_crawler.engines import urllib_engine
    assert len(dc.stats["extra"]) <= jina.PEOPLE_PAGE_BUDGET < urllib_engine.PEOPLE_PAGE_BUDGET


def test_jina_people_pages_are_billed_into_the_domain_token_total(monkeypatch):
    """A people page that is fetched and then judged non-viable still cost money."""
    seen: list[str] = []
    monkeypatch.setattr(jina, "urlopen", _md_site(
        {"https://acme.com": _MD_HOME, "https://acme.com/meet-the-team": _MD_TEAM}, seen,
        html_pages={"https://acme.com/meet-the-team": _HTML_TEAM}))
    groups = [("team", ["team", "meet-the-team"])]
    _dc, with_people = jina._crawl_one("https://acme.com", ["about"], "k", "direct", 5, groups)

    seen.clear()
    monkeypatch.setattr(jina, "urlopen", _md_site({"https://acme.com": _MD_HOME}, seen))
    _dc2, without = jina._crawl_one("https://acme.com", ["about"], "k", "direct", 5, None)
    assert with_people > without, "people-page tokens must reach the batch cost ledger"


def test_core_only_hands_people_groups_to_engines_that_declare_support():
    assert jina.SUPPORTS_FIND_PEOPLE is True
    from site_crawler.engines import tavily, urllib_engine
    assert urllib_engine.SUPPORTS_FIND_PEOPLE is True
    # tavily takes keyword-only params with no **kwargs — an unconditional kwarg is a TypeError
    assert getattr(tavily, "SUPPORTS_FIND_PEOPLE", False) is False


# ── the free company name (2026-09-05) ───────────────────────────────────────
# MEASURED: `data.title` present on 84% of pages, `og:site_name` on 37% — while 100% of the
# 1,098 jina-fetched travel-agency records had an EMPTY company_details.company_name, because
# markdown has no <head> for extract() to read. Same request, no extra cost.

def test_site_name_prefers_og_site_name_then_strips_page_labels():
    assert jina.site_name({"metadata": {"og:site_name": "Acme Travel"}, "title": "Home"}) \
        == "Acme Travel"
    # a title is usually "<page> | <business>" or "<business> – <tagline>"
    assert jina.site_name({"title": "Home | Terik Tours East Africa"}) == "Terik Tours East Africa"
    assert jina.site_name({"title": "Fulfilling Dreams Travel – Your trip, your way"}) \
        == "Fulfilling Dreams Travel"
    assert jina.site_name({"title": "Elite Travel Connection - Consultants"}) \
        == "Elite Travel Connection"
    assert jina.site_name({"title": "  1000 Mile Travel Vacations  "}) == "1000 Mile Travel Vacations"
    assert jina.site_name({}) == ""
    assert jina.site_name({"title": "Home | Welcome"}) == "", "all-junk title yields nothing"


def test_company_name_rides_the_result_into_the_record(monkeypatch):
    seen: list[str] = []

    def _fake(req, **k):
        seen.append(req.full_url)
        return _FakeResp(_resp(content=_MD_HOME, title="Home | Acme Travel",
                               description="Bespoke itineraries."))
    monkeypatch.setattr(jina, "urlopen", _fake)
    dc, _ = jina._crawl_one("https://acme.com", ["about"], "k", "direct", 5, None)
    assert dc.home.company_name == "Acme Travel"
    assert dc.home.description == "Bespoke itineraries."

    rec = core.record_from_crawl("acme.com", dc)
    assert rec["company_details"]["company_name"] == "Acme Travel"
    assert rec["company_details"]["description"] == "Bespoke itineraries."


def test_page_body_evidence_beats_the_metadata_name():
    """The out-of-band name only ever FILLS A BLANK — a name found in the page wins."""
    from site_crawler.page_record import add_page, new_record
    rec = new_record("acme.com")
    html = ('<html><head><title>Home | Wrong Name</title>'
            '<script type="application/ld+json">'
            '{"@type":"Organization","name":"Real Name LLC"}</script></head>'
            '<body><p>hello</p></body></html>')
    add_page(rec, "https://acme.com/", text="hello", html=html, fmt="html",
             key="home", company_name="Wrong Name")
    assert rec["website"]["pages"]["home"]["company_name"] == "Real Name LLC"


def test_html_is_additive_never_substitutive(monkeypatch):
    """⚠️ The one thing not to "simplify". `X-Respond-With: markdown,html` returns BOTH and
    the record unions them. An earlier version sent `X-Return-Format: html` INSTEAD of
    markdown and measured strictly WORSE people (17 → 15 over 13 domains) — people come from
    prose, and raw tag soup is worse prose. Union is >= either by construction."""
    seen: list[str] = []
    monkeypatch.setattr(jina, "urlopen", _md_site(
        {"https://acme.com": _MD_HOME}, seen,
        html_pages={"https://acme.com": _HTML_TEAM}))
    dc, _ = jina._crawl_one("https://acme.com", ["about"], "k", "direct", 5, None)
    assert jina.FETCH_HTML is True
    assert dc.home.content, "markdown must survive — page_summary reads it"
    assert dc.home.html, "html must ride alongside for the attribute data"
    assert core.result_format(dc.home) == "markdown"


def test_headers_ask_for_the_fuller_markdown_and_strip_only_bloat():
    """`X-Respond-With` defaults to `content`, a FILTERED rendering. Asking for `markdown`
    measured +48% characters, socials 11→20, phones 5→12 — and 1.78s → 1.01s. The single
    biggest win in the config sweep."""
    h = jina._headers("k", "direct", 25)
    assert h["X-Respond-With"] == "markdown"
    assert jina._headers("k", "direct", 25, want_html=True)["X-Respond-With"] == "markdown,html"
    sel = h["X-Remove-Selector"]
    # the ld+json script is the whole reason to fetch html — a bare `script` would drop it
    assert "script:not([type='application/ld+json'])" in sel
    # MEASURED: stripping these cost socials 26→9, linkedins 2→0 (small firms put contact
    # details in the footer). They must never be added to the selector.
    for keep in ("header", "nav", "footer"):
        assert keep not in sel.replace("link[rel='stylesheet']", "")
