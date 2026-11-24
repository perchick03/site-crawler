"""Crawl engines. Each engine is loaded lazily by the orchestrator so that
optional deps (crawl4ai, tavily, apify) only have to be installed when actually
used. The tier-0 engine (urllib_engine) is stdlib-only — no install needed.
"""
