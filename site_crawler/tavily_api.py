"""Tavily API client — search, crawl, extract, map, usage (stdlib urllib only).

Playbook (verified lessons + how to use): leads/infra/api/playbooks/tavily.md

In this repo Tavily is the LAST, PAID tier of the crawl waterfall; the live caller is
`leads/infra/crawl/engines/tavily.py`, which uses `extract()` on the DEFAULT waterfall
(`crawl()` and `map()` are reached only via the non-default `tavily-mapscrap` engine or
a direct `crawl_domains(mode=...)` call — see playbooks/tavily.md §6.1, §7.6). Every
POST is logged to logs/costs-api.csv via `log_api` for account-level spend tracking.

Rules this module enforces — don't refactor them away:

1. AUTH IS ASYMMETRIC. `/search` sends `api_key` in the JSON BODY; `/crawl`,
   `/extract`, `/map`, `/usage` send an `Authorization: Bearer` header. That is what
   the `use_bearer` flag on `_post` encodes. Mixing them up breaks specific
   endpoints; two tests in tests/infra/api/test_tavily.py pin it.
2. TWO ACCEPTED KEY NAMES. `TAVILY_API_KEY` or `TAVILY_DEV_API_KEY` — never narrow
   to one; live runs have used the DEV name.
3. `_post` IS THE BILLING CHOKEPOINT. `require_spend(...)` runs before the request,
   not in the callers, and raises SystemExit (BaseException) so a broad `except`
   in a retry loop or worker thread cannot swallow it and keep spending.
4. RETRY POLICY IS TUNED PER PROVIDER — do not unify it with apify.py. BOTH
   retry 502/503/429; the asymmetry is elsewhere: this client ALSO retries
   URLError/TimeoutError, apify.py deliberately does not (see its docstring).
   Note each retry is a fresh charge: there is no idempotency key, so a
   retried crawl/extract can double-bill.
5. COST FIGURES ARE ESTIMATES. `USD_PER_CREDIT` is an unverified list price, and
   `/extract` is not sent `include_usage`, so its credits are always heuristic.
   Preserve the estimators exactly — silent drift changes reported spend.
6. `map` shadows the builtin inside this module (it is public API — importers call
   `tavily.map`), and the pylint pragma below exists because `credits` is a Tavily
   field name. Keep both names matching the API.
"""
# pylint: disable=redefined-builtin  # `credits` is a Tavily field name

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from site_crawler.env import load_env
from site_crawler.costs import log_api
from site_crawler.spend_guard import require_spend

logger = logging.getLogger(__name__)

SEARCH_URL = "https://api.tavily.com/search"
CRAWL_URL = "https://api.tavily.com/crawl"
EXTRACT_URL = "https://api.tavily.com/extract"
MAP_URL = "https://api.tavily.com/map"
USAGE_URL = "https://api.tavily.com/usage"

MAX_RETRIES = 3
RETRY_WAIT = 5

# Pay-as-you-go list price, $/credit. Used when the response doesn't report usage.
# UNVERIFIED: never traced to an invoice or a vendor page — every tavily $ figure we
# report inherits it. See playbooks/tavily.md §3.
USD_PER_CREDIT = 0.008


@dataclass
class SearchResponse:
    answer: str
    results: list[dict]
    credits: float  # best-effort estimate
    cost_usd: float


@dataclass
class CrawlResponse:
    base_url: str
    results: list[dict]  # {url, raw_content, favicon?}
    credits: float
    cost_usd: float
    response_time: float = 0.0


@dataclass
class MapResponse:
    base_url: str
    urls: list[str]
    credits: float
    cost_usd: float
    response_time: float = 0.0


@dataclass
class UsageResponse:
    key_usage: dict = field(default_factory=dict)
    account: dict = field(default_factory=dict)


def _get_api_key() -> str:
    load_env()
    key = os.environ.get("TAVILY_API_KEY") or os.environ.get("TAVILY_DEV_API_KEY") or ""
    if not key:
        raise RuntimeError("TAVILY_API_KEY (or TAVILY_DEV_API_KEY) not set in .env")
    return key


def _post(url: str, body: dict, *, use_bearer: bool = False) -> dict:
    """POST with retry on rate-limit / transient errors. Every Tavily POST burns credits."""
    require_spend("tavily", url.rsplit("/", 1)[-1])
    payload = json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if use_bearer:
        headers["Authorization"] = f"Bearer {_get_api_key()}"

    last_error = ""
    for attempt in range(MAX_RETRIES):
        try:
            req = Request(url, data=payload, headers=headers, method="POST")
            with urlopen(req, timeout=180) as resp:
                return json.loads(resp.read().decode())
        except HTTPError as e:
            last_error = f"{e.code} {e.reason}"
            if e.code in (429, 502, 503) and attempt < MAX_RETRIES - 1:
                logger.warning("Tavily retry %d/%d: %s", attempt + 1, MAX_RETRIES, e)
                time.sleep(RETRY_WAIT * (attempt + 1))
                continue
            raise
        except (URLError, TimeoutError) as e:
            last_error = str(e)
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_WAIT)
                continue
            raise

    raise RuntimeError(f"Tavily max retries exceeded: {last_error}")


def search(
    query: str,
    *,
    search_depth: str = "basic",
    max_results: int = 5,
    include_domains: list[str] | None = None,
    stage: str = "tavily-search",
) -> SearchResponse:
    """Tavily Search with include_answer=true.

    Logs the call to costs-api.csv.
    """
    body: dict = {
        "api_key": _get_api_key(),
        "query": query,
        "search_depth": search_depth,
        "include_answer": True,
        "max_results": max_results,
    }
    if include_domains:
        body["include_domains"] = include_domains

    data = _post(SEARCH_URL, body)

    # Tavily doesn't currently return credits in the search response body;
    # flat estimate: 1 credit for basic, 2 for advanced.
    credits = 2.0 if search_depth == "advanced" else 1.0
    cost_usd = credits * USD_PER_CREDIT

    log_api(
        stage=stage,
        provider="tavily",
        operation=f"search-{search_depth}",
        units=1,
        unit_label="search",
        cost_usd=cost_usd,
        notes=f"max_results={max_results} query={query[:80]!r}",
    )

    return SearchResponse(
        answer=(data.get("answer") or "").strip(),
        results=data.get("results", []) or [],
        credits=credits,
        cost_usd=cost_usd,
    )


def crawl(
    url: str,
    *,
    max_depth: int = 1,
    max_breadth: int = 10,
    limit: int = 15,
    select_paths: list[str] | None = None,
    extract_depth: str = "basic",
    format_: str = "markdown",
    instructions: str | None = None,
    stage: str = "tavily-crawl",
) -> CrawlResponse:
    """Tavily Crawl — walk a site and return raw page content.

    Defaults are tuned for cheap per-domain crawling: `limit=15` caps the total
    pages (UNVERIFIED: ~3 credits per crawl, by the 1-credit-per-5-pages estimator).

    Sends `include_usage=true`, so this logs Tavily's REPORTED `usage.credits` when
    present and only estimates when the field is 0.

    Not reachable from the CLI — no engine name routes to crawl mode. See the playbook.
    """
    body: dict = {
        "url": url,
        "max_depth": max_depth,
        "max_breadth": max_breadth,
        "limit": limit,
        "extract_depth": extract_depth,
        "format": format_,
        "include_usage": True,
    }
    if select_paths:
        body["select_paths"] = select_paths
    if instructions:
        body["instructions"] = instructions

    data = _post(CRAWL_URL, body, use_bearer=True)

    results = data.get("results", []) or []
    pages = len(results)
    credits = float((data.get("usage") or {}).get("credits") or 0.0)
    if credits == 0.0:
        # estimate: basic = 1 credit per 5 successful pages
        per_five = 2.0 if extract_depth == "advanced" else 1.0
        credits = max(1.0, (pages / 5.0) * per_five)
    cost_usd = credits * USD_PER_CREDIT

    log_api(
        stage=stage,
        provider="tavily",
        operation=f"crawl-{extract_depth}",
        units=pages,
        unit_label="pages",
        cost_usd=cost_usd,
        notes=f"url={url} depth={max_depth} limit={limit} credits={credits}",
    )

    return CrawlResponse(
        base_url=data.get("base_url", url),
        results=results,
        credits=credits,
        cost_usd=cost_usd,
        response_time=float(data.get("response_time") or 0.0),
    )


def extract(
    urls: list[str],
    *,
    extract_depth: str = "advanced",
    format_: str = "markdown",
    stage: str = "tavily-extract",
) -> CrawlResponse:
    """Tavily Extract — fetch one or more specific URLs (no crawling).

    The ONE tavily call on a live path (the crawl waterfall's paid last tier).
    More reliable than /crawl on small / JS-heavy sites. Use as a fallback when
    crawl returns zero pages, or when you already know the URLs.

    Takes a LIST — credits are priced per 5 extractions, so batch a whole domain
    into one call. Note the default here is "advanced" (2x credits); the crawl
    engine deliberately overrides it to "basic".

    Unlike crawl()/map() this does NOT send `include_usage`, so its credits are
    ALWAYS the estimate below. Nobody has checked whether /extract honours the flag.
    """
    body = {
        "urls": urls,
        "extract_depth": extract_depth,
        "format": format_,
    }
    data = _post(EXTRACT_URL, body, use_bearer=True)

    results = data.get("results", []) or []
    pages = len(results)
    # Basic = 1 credit / 5 extractions; advanced = 2 credits / 5 extractions.
    per_five = 2.0 if extract_depth == "advanced" else 1.0
    credits = max(per_five, (pages / 5.0) * per_five)
    cost_usd = credits * USD_PER_CREDIT

    log_api(
        stage=stage,
        provider="tavily",
        operation=f"extract-{extract_depth}",
        units=pages,
        unit_label="pages",
        cost_usd=cost_usd,
        notes=f"urls={urls[:3]} credits={credits}",
    )

    return CrawlResponse(
        base_url=urls[0] if urls else "",
        results=results,
        credits=credits,
        cost_usd=cost_usd,
        response_time=float(data.get("response_time") or 0.0),
    )


def read_site(
    domain: str,
    *,
    max_pages: int = 10,
    stage: str = "tavily-read-site",
) -> CrawlResponse:
    """Read a website — crawl first, fall back to extract on failure.

    Normalizes the domain to https://www.{domain} for the crawl attempt
    (the www prefix improves reliability on small sites) and falls back
    to extracting the bare https://{domain} root if crawl returns zero
    pages.
    """
    clean = domain.replace("https://", "").replace("http://", "").strip("/")
    www_url = f"https://www.{clean}" if not clean.startswith("www.") else f"https://{clean}"

    crawl_resp = crawl(www_url, max_depth=2, max_breadth=20, limit=max_pages, stage=stage)
    if crawl_resp.results:
        return crawl_resp

    # Fallback: extract the root URL
    root_url = f"https://{clean}"
    logger.info("Crawl empty for %s, falling back to /extract", clean)
    return extract([root_url], stage=stage + "-fallback")


def map(
    url: str,
    *,
    max_depth: int = 1,
    max_breadth: int = 50,
    limit: int = 50,
    select_paths: list[str] | None = None,
    instructions: str | None = None,
    stage: str = "tavily-map",
) -> MapResponse:
    """Tavily Map — return the URLs Tavily discovers for a site.

    Cheaper than crawl(): DOCS say 1 credit per call regardless of pages found
    (we use the reported `usage.credits` when present, defaulting to 1).
    Returns its URL list under the `results` key, not `urls`.

    Map->extract was EVALUATED AND REJECTED as a cost saving — see the playbook §6.1
    before re-proposing it. `tavily-mapscrap` is retired-but-registered.
    """
    body: dict = {
        "url": url,
        "max_depth": max_depth,
        "max_breadth": max_breadth,
        "limit": limit,
        "include_usage": True,
    }
    if select_paths:
        body["select_paths"] = select_paths
    if instructions:
        body["instructions"] = instructions

    data = _post(MAP_URL, body, use_bearer=True)

    urls = data.get("results", []) or []
    credits = float((data.get("usage") or {}).get("credits") or 1.0)
    cost_usd = credits * USD_PER_CREDIT

    log_api(
        stage=stage,
        provider="tavily",
        operation="map",
        units=len(urls),
        unit_label="urls",
        cost_usd=cost_usd,
        notes=f"url={url} depth={max_depth} found={len(urls)} credits={credits}",
    )

    return MapResponse(
        base_url=data.get("base_url", url),
        urls=urls,
        credits=credits,
        cost_usd=cost_usd,
        response_time=float(data.get("response_time") or 0.0),
    )


def usage() -> UsageResponse:
    """GET /usage — returns current billing-cycle credit consumption.

    Not logged to costs-api.csv (it's a meter read, not a billable action).
    """
    headers = {"Authorization": f"Bearer {_get_api_key()}"}
    req = Request(USAGE_URL, headers=headers, method="GET")
    try:
        with urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
    except (HTTPError, URLError, TimeoutError) as e:
        logger.warning("Tavily /usage failed: %s", e)
        return UsageResponse()

    return UsageResponse(
        key_usage=data.get("key", {}) or {},
        account=data.get("account", {}) or {},
    )
