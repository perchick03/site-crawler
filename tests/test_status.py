"""Phase 3 — status taxonomy: enum↔category coverage, terminal set, policy_key
normalization, parse_dynamic, is_terminal."""
import site_crawler.core as core
from site_crawler.core import Status, StatusCategory


def test_every_status_has_a_category_and_vice_versa():
    enum_vals = {s.value for s in Status}
    cat_keys = set(core._CATEGORY)
    assert enum_vals == cat_keys                       # 1:1, no orphan codes either way


def test_terminal_set_exact():
    terminal = {k for k, v in core._CATEGORY.items() if v is StatusCategory.TERMINAL}
    assert terminal == {"dns_dead", "lead_dead", "soft_404_home",
                        "http_error_404", "exhausted"}


def test_category_buckets_membership():
    cat = core._CATEGORY
    assert cat["browser_timeout"] is StatusCategory.RECOVERABLE_ENGINE
    assert cat["connection_reset"] is StatusCategory.RECOVERABLE_ENGINE
    assert cat["scrapy_dropped"] is StatusCategory.RECOVERABLE_ENGINE   # taxonomy leftover kept
    assert cat["apify_failed"] is StatusCategory.RECOVERABLE_ENGINE
    assert cat["antibot_blocked"] is StatusCategory.RECOVERABLE_DEFENSE
    assert cat["bot_check_home"] is StatusCategory.RECOVERABLE_DEFENSE
    assert cat["ssl_error"] is StatusCategory.RECOVERABLE_DEFENSE
    assert cat["thin"] is StatusCategory.RECOVERABLE_CONTENT
    assert cat["http_error"] is StatusCategory.RECOVERABLE_CONTENT
    assert cat["prompt_err"] is StatusCategory.OPERATIONAL
    assert cat["tavily_error"] is StatusCategory.OPERATIONAL


def test_parse_dynamic():
    assert core.parse_dynamic("lead_dead: parked") == ("lead_dead", "parked")
    assert core.parse_dynamic("dns_dead") == ("dns_dead", "")
    assert core.parse_dynamic("") == ("", "")


def test_policy_key_thin_collapse():
    assert core.policy_key("thin_127c") == "thin"
    assert core.policy_key("thin_home_40c") == "thin"
    assert core.policy_key("thin_5") == "thin"


def test_policy_key_timeout_alias():
    assert core.policy_key("timeout") == "browser_timeout"


def test_policy_key_dynamic_http_error():
    # unknown dynamic "<x>error: <code>" collapses to http_error
    assert core.policy_key("weird_error: 503") == "http_error"
    # an already-canonical key is returned untouched
    assert core.policy_key("http_error: 403") == "http_error"
    assert core.policy_key("ssl_error") == "ssl_error"


def test_policy_key_passthrough_and_dynamic_head():
    assert core.policy_key("antibot_blocked") == "antibot_blocked"
    assert core.policy_key("lead_dead: redirected to acquirer") == "lead_dead"
    assert core.policy_key("") == ""


def test_is_terminal():
    assert core.is_terminal("dns_dead") is True
    assert core.is_terminal("lead_dead: parked") is True
    assert core.is_terminal("exhausted") is True
    assert core.is_terminal("thin") is False
    assert core.is_terminal("antibot_blocked") is False
    assert core.is_terminal("browser_timeout") is False
