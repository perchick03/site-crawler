"""Phase 3 — JSONL Ledger: append/reload, fsync-every-25, engines_tried union,
attempt_count, last/terminal status, path_for_csv, engine_report."""
from pathlib import Path

import site_crawler.core as core
from site_crawler.core import Attempt, Ledger


def _attempt(domain, engine, status, *, dur=1.0, n=1):
    return Attempt(run_id="r1", started_at="2026-06-16T00:00:00", csv="x.csv",
                   domain=domain, engine=engine, engine_kwargs={}, status=status,
                   duration_s=dur, content_chars=100, cost_usd=0.0,
                   error_msg="", attempt_n=n)


def test_append_and_reload(tmp_path):
    p = tmp_path / "led.jsonl"
    led = Ledger(p)
    led.append(_attempt("a.com", "urllib", "ok"))
    led.append(_attempt("a.com", "crawl4ai", "thin", n=2))
    # fresh Ledger reads the same file back (lazy load)
    led2 = Ledger(p)
    assert led2.attempt_count("a.com") == 2
    assert led2.last_status("a.com") == "thin"
    assert led2.engines_tried("a.com") == {"urllib", "crawl4ai"}


def test_ledger_touches_file_on_construct(tmp_path):
    p = tmp_path / "deep" / "led.jsonl"
    Ledger(p)
    assert p.exists()                                    # parent dirs + touch


def test_fsync_every_25_writes_all_lines(tmp_path, monkeypatch):
    p = tmp_path / "led.jsonl"
    led = Ledger(p)
    # Spy os.fsync so the test actually GATES the durability boundary (not just the
    # line count — a line-count-only assert passes even with fsync disabled).
    real_fsync = core.os.fsync
    synced = []
    monkeypatch.setattr(core.os, "fsync", lambda fd: synced.append(fd) or real_fsync(fd))
    for i in range(30):
        led.append(_attempt(f"d{i}.com", "urllib", "ok", n=1))
    n_lines = sum(1 for _ in p.open())
    assert n_lines == 30                                 # crosses the fsync boundary cleanly
    assert len(synced) == 1                              # fsync fired exactly once at the 25-line boundary (30 // 25)


def test_skips_unparseable_lines(tmp_path):
    p = tmp_path / "led.jsonl"
    led = Ledger(p)
    led.append(_attempt("a.com", "urllib", "ok"))
    with p.open("a") as f:
        f.write("{not json\n")
        f.write("\n")
    led2 = Ledger(p)
    assert led2.attempt_count("a.com") == 1              # bad/blank lines ignored


def test_last_and_terminal_status(tmp_path):
    led = Ledger(tmp_path / "led.jsonl")
    assert led.last_status("missing.com") is None
    led.append(_attempt("dead.com", "urllib", "dns_dead"))
    assert led.terminal_status_for("dead.com") == "dns_dead"
    led.append(_attempt("live.com", "urllib", "thin"))
    assert led.terminal_status_for("live.com") is None   # non-terminal


def test_path_for_csv():
    out = Ledger.path_for_csv(Path("lists/travel/enrich.csv"))
    assert out == Path("logs/crawl/travel__enrich.jsonl")
    # two batches with the same file name never share a ledger (one batch's terminal failure is not the next's)
    assert Ledger.path_for_csv(Path("a/domains.csv")) != Ledger.path_for_csv(Path("b/domains.csv"))


def test_engine_report_over_sample_ledger(tmp_path):
    led = Ledger(tmp_path / "led.jsonl")
    led.append(_attempt("a.com", "urllib", "ok", dur=1.0))
    led.append(_attempt("b.com", "urllib", "thin", dur=2.0))
    led.append(_attempt("b.com", "crawl4ai", "ok", dur=3.0))
    report = core.engine_report(led)
    assert "ENGINE REPORT" in report
    assert "urllib" in report and "crawl4ai" in report
    assert "costs-api.csv" in report                     # paid-$ pointer line


def test_engine_report_empty(tmp_path):
    led = Ledger(tmp_path / "led.jsonl")
    assert "ledger empty" in core.engine_report(led)
