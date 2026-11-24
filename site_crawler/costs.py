"""Spend ledger: one CSV row per billable API call (jina, tavily) in ./logs/costs-api.csv."""

import csv
from datetime import datetime
from pathlib import Path

from site_crawler.spend_guard import record_spend

API_CSV = Path("logs") / "costs-api.csv"
API_HEADER = ["timestamp", "stage", "provider", "operation", "units", "unit_label", "cost_usd", "notes"]


def log_api(stage: str, provider: str, operation: str, units: int, unit_label: str,
            cost_usd: float, notes: str = "") -> None:
    """Append one row to the ledger and count it against the run's spend cap."""
    record_spend(cost_usd)
    API_CSV.parent.mkdir(parents=True, exist_ok=True)
    new = not API_CSV.exists() or API_CSV.stat().st_size == 0
    with open(API_CSV, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(API_HEADER)
        w.writerow([datetime.now().isoformat(timespec="seconds"), stage, provider, operation,
                    units, unit_label, round(cost_usd, 4), notes])
