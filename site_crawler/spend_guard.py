"""Per-run dollar cap for every outbound call that BILLS (jina, tavily).

    (default)                 -> $2.00 cap per run
    CRAWL_SPEND_CAP=5         -> raise the cap to $5.00 for this run
    CRAWL_ALLOW_SPEND=1       -> uncapped

The running total is a process global, so "per run" == one process. Spend is fed in from the
cost ledger (`costs.log_api`), the single funnel every billable call flows through.

Soft cap by design: `require_spend` runs *before* a call whose cost isn't known yet, so it
blocks on spend-so-far. The call that crosses the line finishes; the next one aborts.

Raises SystemExit (a BaseException) on purpose: a bare `except Exception` in a retry loop or
a worker thread must not swallow it and silently keep spending.
"""

from __future__ import annotations

import os
import threading

ALLOW_ENV = "CRAWL_ALLOW_SPEND"   # "1" → uncapped
CAP_ENV = "CRAWL_SPEND_CAP"       # USD, overrides the default cap
DEFAULT_CAP_USD = 2.0

_spent_usd = 0.0                  # this run's running total (process-global == per-run)
_spend_lock = threading.Lock()   # record_spend runs from threaded workers (jina/tavily)


def spend_allowed() -> bool:
    """True when the operator opted out of the cap entirely for this process."""
    return os.environ.get(ALLOW_ENV, "") == "1"


def cap_usd() -> float | None:
    """This run's spend ceiling in USD, or None when uncapped (CRAWL_ALLOW_SPEND=1)."""
    if spend_allowed():
        return None
    raw = os.environ.get(CAP_ENV, "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_CAP_USD


def record_spend(cost_usd: float) -> None:
    """Add a billed cost to this run's total. Called from the cost ledger, not by callers."""
    global _spent_usd
    if cost_usd and cost_usd > 0:
        with _spend_lock:           # += is not atomic; threaded workers would lose updates
            _spent_usd += cost_usd


def spent_usd() -> float:
    """Dollars billed so far this run."""
    return _spent_usd


def require_spend(service: str, op: str = "") -> None:
    """Abort if this run has already hit its spend cap. Call at billing chokepoints only."""
    cap = cap_usd()
    if cap is None or _spent_usd < cap:
        return
    where = f"{service}.{op}" if op else service
    raise SystemExit(
        f"BLOCKED: {where} would exceed this run's ${cap:.2f} spend cap "
        f"(already spent ${_spent_usd:.4f}).\n"
        f"Raise it with {CAP_ENV}=<usd>, or remove it with {ALLOW_ENV}=1, e.g.\n"
        f"    {CAP_ENV}=5 <your command>"
    )


def _selfcheck() -> None:
    global _spent_usd
    os.environ.pop(ALLOW_ENV, None)
    os.environ.pop(CAP_ENV, None)
    _spent_usd = 0.0

    # under the cap → allowed
    require_spend("jina", "fetch")
    record_spend(1.50)
    require_spend("tavily", "extract")  # still under $2

    # crossing the cap → the next call blocks
    record_spend(0.60)                  # now $2.10 ≥ $2.00
    try:
        require_spend("tavily", "extract")
    except SystemExit as e:
        assert "spend cap" in str(e) and "tavily.extract" in str(e)
    else:  # pragma: no cover
        raise AssertionError("require_spend must block once the cap is hit")

    # custom cap
    _spent_usd = 0.0
    os.environ[CAP_ENV] = "3"
    record_spend(2.5)
    require_spend("jina")              # under $3 → allowed
    os.environ.pop(CAP_ENV, None)

    # uncapped
    _spent_usd = 999.0
    os.environ[ALLOW_ENV] = "1"
    assert cap_usd() is None
    require_spend("jina", "fetch")  # must not raise even at $999
    os.environ.pop(ALLOW_ENV, None)
    _spent_usd = 0.0
    print("selfcheck ok")


if __name__ == "__main__":
    _selfcheck()
