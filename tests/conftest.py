"""Shared test fixtures: no test touches the real ledger, cache or a paid API."""

import pytest


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    import site_crawler.costs as costs
    monkeypatch.setattr(costs, "API_CSV", tmp_path / "_costs-api.csv")
    from site_crawler.spend_guard import ALLOW_ENV
    monkeypatch.setenv(ALLOW_ENV, "1")  # transports are mocked; uncap so no test trips the guard
