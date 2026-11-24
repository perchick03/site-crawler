"""Phase 3 — policy / waterfall: DEFAULT_POLICY routing (table-driven, all rows),
next_step seed/terminal/recovery, EngineStep hashing, load_policy."""
import pytest

import site_crawler.core as core
from site_crawler.core import DEFAULT_POLICY, EngineStep, Policy


def test_default_policy_seed_and_cap():
    assert DEFAULT_POLICY.seed_engine == EngineStep("urllib", {"timeout_s": 12})  # workers: the caller's
    assert DEFAULT_POLICY.max_attempts == 3


def test_default_policy_terminal_set():
    assert DEFAULT_POLICY.terminal_statuses == {
        "dns_dead", "soft_404_home", "lead_dead", "http_error_404", "exhausted"}


def test_next_step_seed_on_none():
    assert DEFAULT_POLICY.next_step(None, []) == DEFAULT_POLICY.seed_engine


def test_next_step_terminal_stops():
    assert DEFAULT_POLICY.next_step("dns_dead", ["urllib"]) is None
    assert DEFAULT_POLICY.next_step("lead_dead: parked", ["urllib"]) is None


def test_next_step_skips_disabled_engines(monkeypatch):
    # "thin" recovery = [jina-browser, tavily-extract]. Disable the browser tier →
    # tavily-extract survives.
    monkeypatch.setenv("CRAWL_DISABLED_ENGINES", "jina-browser")
    assert core.disabled_engines() == {"jina-browser"}
    assert DEFAULT_POLICY.next_step("thin", ["urllib"]).engine == "tavily-extract"
    # disabling both → no recovery step (urllib-only)
    monkeypatch.setenv("CRAWL_DISABLED_ENGINES", "jina-browser,tavily-extract")
    assert DEFAULT_POLICY.next_step("thin", ["urllib"]) is None


def test_next_step_disabled_argument_without_env():
    """Per-run disable (what a pipeline config passes) works with NO env var set."""
    assert DEFAULT_POLICY.next_step("thin", ["urllib"], ["jina-browser"]).engine == "tavily-extract"
    assert DEFAULT_POLICY.next_step("thin", ["urllib"],
                                    ["jina-browser", "tavily-extract"]) is None
    assert DEFAULT_POLICY.next_step("thin", ["urllib"]).engine == "jina-browser"  # default untouched


def test_next_step_unions_argument_with_env(monkeypatch):
    monkeypatch.setenv("CRAWL_DISABLED_ENGINES", "jina-browser")
    assert DEFAULT_POLICY.next_step("thin", ["urllib"], ["tavily-extract"]) is None


def test_seed_engine_never_disabled():
    """urllib is the free tier-0 — disabling it would leave nothing to crawl with."""
    assert DEFAULT_POLICY.next_step(None, [], ["urllib"]) == DEFAULT_POLICY.seed_engine


def test_default_engines_matches_the_stock_waterfall():
    routed = {step.engine
              for steps in DEFAULT_POLICY.recovery.values() for step in steps}
    assert core.DEFAULT_ENGINES == ("urllib", "jina-direct", "jina-browser", "tavily-extract")
    assert routed <= set(core.DEFAULT_ENGINES)          # no route to an off-default engine
    assert routed < core.known_engines()                # but the registry keeps the old ones


def test_validate_engines_rejects_typos():
    assert core.validate_engines(["jina-browser", " tavily-extract "]) == {
        "jina-browser", "tavily-extract"}
    assert core.validate_engines([]) == frozenset()
    with pytest.raises(ValueError, match="tavily-extrct"):
        core.validate_engines(["tavily-extrct"])


# Expected first-recovery engine for each failure status (urllib already tried).
_FIRST_HOP = {
    # TRANSPORT failures → jina-direct (0.6s, no browser): these are about our TLS
    # stack / IP reputation, not JS. `timeout` collapses to browser_timeout.
    "browser_timeout": ("jina-direct", 25),
    "connection_closed": ("jina-direct", 25),
    "connection_reset": ("jina-direct", 25),
    "connection_refused": ("jina-direct", 25),
    "no_result": ("jina-direct", 25),
    "http_error": ("jina-direct", 25),
    "ssl_error": ("jina-direct", 25),
    # JS-RENDERED / empty bodies + bot walls → the browser tier.
    "empty": ("jina-browser", 30),
    "thin": ("jina-browser", 30),
    "thin_llm": ("jina-browser", 30),
    "page_failed_llm": ("jina-browser", 30),
    "non_html": ("jina-browser", 30),
    "antibot_blocked": ("jina-browser", 30),
    "bot_check_page": ("tavily-extract", None),   # MEASURED 2026-09-05: browser 0/168, tavily 10/13
    "bot_check_home": ("jina-browser", 30),
    "browser_aborted": ("jina-browser", 30),
    "browser_closed": ("jina-browser", 30),
    # A wedged browser or a crashed engine must never re-enter the tier that broke.
    "browser_hang": ("tavily-extract", None),
    "engine_crashed": ("tavily-extract", None),
    "tavily_error": ("tavily-extract", None),
    # Jina's own failures: transport retries on the other tier, 429 falls through to paid.
    "jina_error": ("jina-browser", 30),
    "rate_limited": ("tavily-extract", None),
}


@pytest.mark.parametrize("status,expected", _FIRST_HOP.items())
def test_recovery_first_hop(status, expected):
    step = DEFAULT_POLICY.next_step(status, {"urllib"})
    assert step is not None
    engine, timeout = expected
    assert step.engine == engine
    if timeout is not None:
        assert step.kwargs.get("timeout_s") == timeout


def test_recovery_second_hop_antibot_then_tavily():
    # antibot_blocked → jina-browser → tavily-extract; once both tried, no more.
    step = DEFAULT_POLICY.next_step("antibot_blocked", {"urllib", "jina-browser"})
    assert step == EngineStep("tavily-extract", {})
    assert DEFAULT_POLICY.next_step("antibot_blocked",
                                    {"urllib", "jina-browser", "tavily-extract"}) is None


def test_recovery_genuinely_unknown_status_no_route():
    # A status with no _CATEGORY and no recovery entry still dead-ends (correct).
    assert DEFAULT_POLICY.next_step("totally_made_up_status", {"urllib"}) is None


def test_browser_hang_routes_to_tavily_not_finalize():
    # crawl4ai wedged (or absent) → browser_hang must escalate to tavily-extract,
    # NOT dead-end, and must NOT route back into the browser tier.
    step = DEFAULT_POLICY.next_step("browser_hang", {"urllib", "crawl4ai"})
    assert step == EngineStep("tavily-extract", {})
    # Even with only urllib tried, it never picks a browser tier (away from the wedge).
    assert DEFAULT_POLICY.next_step("browser_hang", {"urllib"}).engine == "tavily-extract"


def test_engine_crashed_dynamic_routes_to_tavily():
    # policy_key truncates "engine_crashed: RuntimeError" at ":" → engine_crashed.
    step = DEFAULT_POLICY.next_step("engine_crashed: RuntimeError", {"urllib"})
    assert step == EngineStep("tavily-extract", {})


def test_non_html_dynamic_routes_forward():
    # "non_html: application/pdf" → non_html key → jina-browser then tavily-extract.
    assert DEFAULT_POLICY.next_step("non_html: application/pdf",
                                    {"urllib"}).engine == "jina-browser"
    assert DEFAULT_POLICY.next_step("non_html: application/pdf",
                                    {"urllib", "jina-browser"}) == EngineStep("tavily-extract", {})


def test_thin_dynamic_routes_like_thin():
    step = DEFAULT_POLICY.next_step("thin_127c", {"urllib"})
    assert step.engine == "jina-browser"


def test_engine_step_hashable_on_engine_and_sorted_kwargs():
    a = EngineStep("crawl4ai", {"timeout_s": 40, "workers": 6})
    b = EngineStep("crawl4ai", {"workers": 6, "timeout_s": 40})
    assert hash(a) == hash(b)
    assert {a, b} == {a}                                  # dedup in a set


def test_apify_not_in_default_recovery():
    engines = {s.engine for steps in DEFAULT_POLICY.recovery.values() for s in steps}
    assert "apify" not in engines
    assert engines <= {"jina-direct", "jina-browser", "tavily-extract"}


def test_load_policy_known_and_unknown():
    assert core.load_policy("default") is DEFAULT_POLICY
    with pytest.raises(ValueError):
        core.load_policy("nope")


def test_single_engine_policy_no_recovery():
    p = Policy(name="single", seed_engine=EngineStep("urllib", {}), max_attempts=1)
    assert p.next_step("thin", ["urllib"]) is None       # empty recovery → stop
