"""Tavily crawl engine — three modes: extract, crawl, mapscrap.

Public surface:

    crawl_domains(bases, about_paths, *, workers, timeout_s, mode, on_done=None)
        -> dict[str, DomainCrawl]
"""

from __future__ import annotations

import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Iterable
from urllib.parse import urlparse

from site_crawler import tavily_api as tavily
from site_crawler.env import load_env
from site_crawler.core import (
    CrawlResult,
    DomainCrawl,
    EngineConfigError,
    home_failure_reason,
    is_bot_check,
    is_viable_about,
    normalize_base,
    raise_if_misconfigured,
)

logger = logging.getLogger(__name__)

ABOUT_KEYWORD_RE = re.compile(r"/(about|company|team|story|who-we-are|our-)", re.IGNORECASE)


def _engine_name(mode: str) -> str:
    return f"tavily-{mode}"


def _result_from_text(url: str, text: str, elapsed_s: float, mode: str) -> CrawlResult:
    text = (text or "").strip()
    engine = _engine_name(mode)
    if not text:
        return CrawlResult(
            url=url, success=False, content="", status_code=None,
            error="empty", bot_blocked=False, elapsed_s=elapsed_s, engine=engine,
        )
    if is_bot_check(text):
        return CrawlResult(
            url=url, success=False, content="", status_code=None,
            error="bot_check_page", bot_blocked=True, elapsed_s=elapsed_s, engine=engine,
        )
    if len(text) < 50:
        return CrawlResult(
            url=url, success=False, content="", status_code=None,
            error=f"thin_{len(text)}c", bot_blocked=False,
            elapsed_s=elapsed_s, engine=engine,
        )
    return CrawlResult(
        url=url, success=True, content=text, status_code=200,
        error="", bot_blocked=False, elapsed_s=elapsed_s, engine=engine,
    )


def _failed_dc(base: str, err: str, elapsed_s: float, mode: str) -> DomainCrawl:
    return DomainCrawl(
        base=base,
        home=CrawlResult(
            url=base, success=False, content="", status_code=None,
            error=err, bot_blocked=False, elapsed_s=elapsed_s,
            engine=_engine_name(mode),
        ),
        about=None, error=err,
    )


def _extract_results_to_dict(results: list[dict]) -> dict[str, str]:
    out: dict[str, str] = {}
    for r in results:
        url = r.get("url") or ""
        text = r.get("raw_content") or r.get("content") or ""
        if url:
            out[url] = (text or "").strip()
    return out


def _pick_about(home: CrawlResult, candidates: Iterable[tuple[str, str]],
                elapsed_s: float, mode: str) -> CrawlResult | None:
    for url, text in candidates:
        candidate = _result_from_text(url, text, elapsed_s, mode)
        if is_viable_about(home, candidate):
            return candidate
    return None


def _do_extract(base: str, about_paths: list[str], timeout_s: int) -> DomainCrawl:  # pylint: disable=unused-argument
    started = time.time()
    home_url = base.rstrip("/") + "/"
    about_urls = [base.rstrip("/") + "/" + p.lstrip("/") for p in about_paths]
    urls = [home_url, *about_urls]

    try:
        resp = tavily.extract(urls, extract_depth="basic",
                              stage="crawl-tavily-extract-bench")
    except Exception as exc:  # pylint: disable=broad-except
        raise_if_misconfigured("tavily-extract", exc)
        return _failed_dc(base, f"tavily_error: {type(exc).__name__}",
                          round(time.time() - started, 2), "extract")

    elapsed = round(time.time() - started, 2)
    by_url = _extract_results_to_dict(resp.results)
    home_text = by_url.get(home_url, "")
    home = _result_from_text(home_url, home_text, elapsed, "extract")
    reason = home_failure_reason(home)
    if reason:
        return DomainCrawl(base=base, home=home, about=None, error=reason)

    about = _pick_about(home, [(u, by_url.get(u, "")) for u in about_urls],
                        elapsed, "extract")
    return DomainCrawl(base=base, home=home, about=about, error="")


def _do_crawl(base: str, timeout_s: int) -> DomainCrawl:  # pylint: disable=unused-argument
    started = time.time()
    try:
        resp = tavily.crawl(
            base.rstrip("/") + "/",
            max_depth=1,
            max_breadth=20,
            limit=5,
            extract_depth="basic",
            instructions="company about page, team, who we are",
            stage="crawl-tavily-crawl-bench",
        )
    except Exception as exc:  # pylint: disable=broad-except
        raise_if_misconfigured("tavily-crawl", exc)
        return _failed_dc(base, f"tavily_error: {type(exc).__name__}",
                          round(time.time() - started, 2), "crawl")

    elapsed = round(time.time() - started, 2)
    pairs = [(r.get("url", ""), (r.get("raw_content") or "").strip())
             for r in resp.results]
    if not pairs:
        return _failed_dc(base, "no_result", elapsed, "crawl")

    home_pair = next(
        ((u, t) for u, t in pairs if urlparse(u).path in ("", "/")),
        pairs[0],
    )
    home = _result_from_text(home_pair[0], home_pair[1], elapsed, "crawl")
    reason = home_failure_reason(home)
    if reason:
        return DomainCrawl(base=base, home=home, about=None, error=reason)

    others = [p for p in pairs if p is not home_pair]
    about = _pick_about(home, others, elapsed, "crawl")
    return DomainCrawl(base=base, home=home, about=about, error="")


def _do_mapscrap(base: str, about_paths: list[str], timeout_s: int) -> DomainCrawl:  # pylint: disable=unused-argument
    started = time.time()
    home_url = base.rstrip("/") + "/"
    try:
        map_resp = tavily.map(
            home_url, max_depth=1, limit=50,
            instructions="company about page, team, who we are, our story, leadership",
            stage="crawl-tavily-map-bench",
        )
    except Exception as exc:  # pylint: disable=broad-except
        raise_if_misconfigured("tavily-mapscrap", exc)
        return _failed_dc(base, f"tavily_error: map_{type(exc).__name__}",
                          round(time.time() - started, 2), "mapscrap")

    candidates = [u for u in map_resp.urls if ABOUT_KEYWORD_RE.search(urlparse(u).path)]
    explicit = [base.rstrip("/") + "/" + p.lstrip("/") for p in about_paths]
    picks = list(dict.fromkeys(candidates[:5] + explicit))[:5]

    extract_urls = [home_url, *picks]
    try:
        ext_resp = tavily.extract(extract_urls, extract_depth="basic",
                                  stage="crawl-tavily-mapscrap-bench")
    except Exception as exc:  # pylint: disable=broad-except
        raise_if_misconfigured("tavily-mapscrap", exc)
        return _failed_dc(base, f"tavily_error: extract_{type(exc).__name__}",
                          round(time.time() - started, 2), "mapscrap")

    elapsed = round(time.time() - started, 2)
    by_url = _extract_results_to_dict(ext_resp.results)
    home = _result_from_text(home_url, by_url.get(home_url, ""), elapsed, "mapscrap")
    reason = home_failure_reason(home)
    if reason:
        return DomainCrawl(base=base, home=home, about=None, error=reason)

    about = _pick_about(home, [(u, by_url.get(u, "")) for u in picks],
                        elapsed, "mapscrap")
    return DomainCrawl(base=base, home=home, about=about, error="")


def crawl_domains(
    bases: list[str],
    about_paths: list[str],
    *,
    workers: int = 8,
    timeout_s: int = 30,
    mode: str = "extract",
    on_done=None,
) -> dict[str, DomainCrawl]:
    if not bases:
        return {}
    if mode not in ("extract", "crawl", "mapscrap"):
        raise ValueError(f"unknown tavily mode: {mode}")
    load_env()  # self-sufficient: don't rely on an earlier engine (jina) having loaded .env first
    if not (os.environ.get("TAVILY_API_KEY") or os.environ.get("TAVILY_DEV_API_KEY")):
        # Fail BEFORE the batch, not once per domain as `tavily_error`.
        raise EngineConfigError(_engine_name(mode), "TAVILY_API_KEY (or TAVILY_DEV_API_KEY) not set in .env")

    bases_norm = [normalize_base(b) for b in bases]
    sink: dict[str, DomainCrawl] = {}

    def _runner(base: str) -> tuple[str, DomainCrawl]:
        if mode == "extract":
            dc = _do_extract(base, about_paths, timeout_s)
        elif mode == "crawl":
            dc = _do_crawl(base, timeout_s)
        else:
            dc = _do_mapscrap(base, about_paths, timeout_s)
        return base, dc

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_runner, b): b for b in bases_norm}
        for fut in as_completed(futures):
            try:
                base, dc = fut.result()
            except EngineConfigError:
                raise
            except Exception as exc:  # pylint: disable=broad-except
                # One bad domain must never abort the whole batch: else the
                # orchestrator marks EVERY domain engine_crashed and discards
                # partials. Synthesize a failed result and keep going.
                base = futures[fut]
                logger.warning("tavily crawl_domains failed on %s: %s: %s",
                               base, type(exc).__name__, exc)
                dc = DomainCrawl(
                    base=base,
                    home=CrawlResult(
                        url=base, success=False, content="", status_code=None,
                        error=f"crashed: {type(exc).__name__}", bot_blocked=False,
                        elapsed_s=0.0, engine=_engine_name(mode)),
                    about=None, error="no_result")
            sink[base] = dc
            if on_done is not None:
                try:
                    on_done(base, dc)
                except Exception:  # pylint: disable=broad-except
                    pass

    return sink
