"""Phase 3 — LLM output → crawl_status mapping seam (both prompt shapes)."""
import site_crawler.core as core


def test_prose_sentinels():
    assert core.llm_failure_status("Page too thin for description, skip") == "thin_llm"
    assert core.llm_failure_status("Page crawl failed entirely") == "page_failed_llm"
    assert core.llm_failure_status("") == ""
    assert core.llm_failure_status("This is a real company summary") == ""


def test_prose_lead_dead_carries_reason():
    out = core.llm_failure_status("Lead is dead: domain parked for sale")
    assert out.startswith("lead_dead:") and "parked" in out


def test_structured_status_map():
    assert core.structured_failure_status({"status": "real"}) == ""
    assert core.structured_failure_status({"status": "thin"}) == "thin_llm"
    assert core.structured_failure_status({"status": "error"}) == "page_failed_llm"
    assert core.structured_failure_status({"status": "dead", "reason": "parked"}) == "lead_dead: parked"
    assert core.structured_failure_status({}) == ""                 # no status key → ok


def test_structured_unknown_token_treated_as_real(caplog):
    # prompt drift: unknown token must surface a warning, not silently gate
    assert core.structured_failure_status({"status": "maybe"}) == ""
    assert any("unknown LLM status" in r.message for r in caplog.records)


def test_llm_output_status_seam():
    assert core.llm_output_status({"status": "real", "reason": "", "summary": "x"}) == ("", "")
    s, v = core.llm_output_status({"status": "dead", "reason": "parked"})
    assert s == "lead_dead: parked"
    # prose shape (no status key): scan values
    s2, v2 = core.llm_output_status({"description": "Page crawl failed"})
    assert s2 == "page_failed_llm"
