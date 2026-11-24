"""Jina Reader crawl engine — the tier-2 recovery engine, two modes off one API.

Public surface:

    crawl_domains(bases, about_paths, *, workers, timeout_s, mode, on_done=None)
        -> dict[str, DomainCrawl]

`mode="direct"`  — Jina fetches over plain HTTP from its own infra. 0.6s median, no
                   browser. Fixes *transport* failures (`ssl_error`, `http_error`,
                   `timeout`) — those are about OUR TLS stack and IP reputation, not
                   about JavaScript, so a browser is pure waste on them.
`mode="browser"` — headless render with `X-Respond-Timing: visible-content`. Only worth
                   it for genuinely JS-built pages (`empty` / `thin_*`).

Every constant below is measured; the numbers live in
an internal eval (2026-07-21); the design is in PLAYBOOK.md.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from site_crawler.core import (
    more_pages,
    FATAL_HTTP_CODES,
    USER_AGENT,
    CrawlResult,
    DomainCrawl,
    EngineConfigError,
    find_people,
    home_failure_reason,
    is_bot_check,
    is_viable_about,
    normalize_base,
)
from site_crawler import costs
from site_crawler.env import load_env
from site_crawler.spend_guard import require_spend

logger = logging.getLogger(__name__)

READER_BASE = "https://r.jina.ai/"
PRICE_PER_1M_TOKENS = 0.05          # jina.ai/reader, 2026-07; billed on OUTPUT tokens only

# Cloudflare 1010-bans urllib's default `Python-urllib/3.x` UA on r.jina.ai — the
# request is rejected before it ever reaches the API, and the body says "browser
# signature banned", which reads like an auth problem but isn't. Measured: 0/30
# domains without a browser UA, 26/30 with one. Never drop this header.
_BROWSER_UA = USER_AGENT

# Fatal codes come from core (401 bad key · 402 no credits · 403 blocked) — one source
# of truth across engines. Note 422 is deliberately NOT fatal: it means Jina reached the
# host and couldn't render the page, an ordinary recoverable crawl failure.

# ponytail: 3, a ceiling over ABOUT_PATH_CANDIDATES (2 paths since 2026-09-04). Every about-page guess
# is a billed request here (urllib's are free), and the homepage alone already summarises
# at parity — 23/28 `real` vs 25/28 for the full local crawl. Raise if a niche needs
# deeper pages; it costs ~350 tokens per extra path per domain.
MAX_ABOUT_FETCHES = 3

# 500 RPM on a standard key. The old default of 12 was set when responses were markdown-only;
# they are ~10x the bytes now (html rides along), so it was re-measured rather than assumed —
# MEASURED 2026-09-05, 24 domains, html on: 12 workers 100.8 domains/min, **32 workers 176.6
# (1.75x), zero rate_limited**. 48 was measured safe on the smaller markdown-only payloads
# (497/min); 32 leaves headroom for the bigger ones. Above ~48 you just collect `rate_limited`.
DEFAULT_WORKERS = 32

# The people crawl runs here too (2026-09-05). It is NOT the same trade as urllib's:
#   - `X-Retain-Links: all` means the homepage markdown already lists the anchors, so
#     DISCOVERY is free — and discovered links are 95% viable vs 3% for blind guesses.
#   - each fetched page is BILLED, so the budget is 3, not urllib's 5.
# Cost is small: MEASURED $0.05/M tokens over 15.1M tokens billed to date, and a people
# page runs ~350-1,500 tokens ⇒ ~$0.26 to sweep all 1,036 jina-only travel-agency domains.
# Why jina runs it at all (it was urllib-only until 2026-09-05, and the domains urllib
# cannot reach are exactly the ones jina recovers): PLAYBOOK.md §"Known ceilings",
# evidence in an internal run log.
# Strip pure token bloat before extraction. The `script:not([ld+json])` form is load-bearing:
# a bare `script` would drop the JSON-LD that is the whole reason to fetch html at all.
# header/nav/footer are deliberately absent — MEASURED, removing them cost socials 26→9.
_REMOVE_SELECTOR = ("script:not([type='application/ld+json']),style,svg,noscript,"
                    "link[rel='stylesheet'],iframe")

PEOPLE_PAGE_BUDGET = 3

# Ask for raw html ALONGSIDE the markdown (`X-Respond-With: markdown,html`) and extract the
# UNION. Neither format is a superset — MEASURED 2026-09-05, 12 domains paired:
#
#     socials   markdown 20 · html 23 · UNION 37        people +1   emails +1   JSON-LD 6 blocks
#     cost      $0.090 → $1.387 per 1,000 domains (23× tokens)   time 1.01s → 1.23s
#
# html carries the ATTRIBUTE data (mailto:/tel:/social hrefs, <script> JSON-LD); markdown
# carries the clean PROSE the name/role parser reads. Union is ≥ either by construction, so
# the only thing this costs is tokens — and at $1.39 per 1,000 domains, on the ~13% of a list
# that reaches jina at all, that is a rounding error.
#
# ⚠️ ADDITIVE, never substitutive. An earlier version sent `X-Return-Format: html` INSTEAD of
# markdown and measured strictly WORSE people (17 → 15 over 13 domains): people come from
# prose, and raw tag soup is worse prose than their markdown. Do not "simplify" this back
# into a format switch. See PLAYBOOK.md §X-Respond-With.
FETCH_HTML = True

# Handed `people_groups` by core only because of this flag.
SUPPORTS_FIND_PEOPLE = True


def _engine_name(mode: str) -> str:
    return f"jina-{mode}"


def _get_api_key() -> str:
    """Fail BEFORE the batch spends anything if the key is missing."""
    load_env()
    key = os.environ.get("JINA_AI_API_KEY", "").strip()
    if not key:
        raise EngineConfigError("jina", "JINA_AI_API_KEY not set in .env")
    return key


def _headers(key: str, mode: str, timeout_s: int, want_html: bool = False) -> dict[str, str]:
    h = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": _BROWSER_UA,
        "X-Engine": "browser" if mode == "browser" else "direct",
        # `text` keeps anchor TEXT and drops the URLs: `none` also strips the anchor
        # text, which halves real content on nav-heavy sites (1,862 vs 3,646 median
        # chars) to save tokens we don't need to save.
        # `all`, not `text`: the JSON page record extracts socials / mailto / tel / links
        # from the markdown, and `text` keeps anchor text but DROPS the URLs — a jina-fetched
        # page then reads as "no Facebook, no phone" (1abcruisin.com, 2026-09-04: 0 → 26
        # links, the Facebook page and a phone number appeared; 676 → 1,535 tokens).
        "X-Retain-Links": "all",
        "X-Retain-Images": "none",
        "X-Timeout": str(timeout_s),
        # ⬇ NOT the default. `X-Respond-With` defaults to `content`, which is a FILTERED
        # rendering; asking for `markdown` explicitly returns the fuller one. MEASURED
        # 2026-09-05, 12 domains paired: +48% markdown characters, socials 11→20, phones
        # 5→12 — and it is FASTER (1.78s → 1.01s). It costs 1.5× tokens ($0.060 → $0.090
        # per 1,000 domains), which is nothing. This one header was the single biggest win
        # in the whole config sweep; see PLAYBOOK.md §X-Respond-With.
        "X-Respond-With": "markdown,html" if want_html else "markdown",
        # Token bloat that carries no contact data. ⚠️ `script` is qualified, NOT dropped —
        # the ld+json block is the only reason html is worth fetching. ⚠️ And header/nav/
        # footer are deliberately NOT here: stripping them cost socials 26→9 and linkedins
        # 2→0, because a small business puts its contact details in the footer.
        "X-Remove-Selector": _REMOVE_SELECTOR,
    }
    # Benchmarking only: Jina serves its own cache by default (billed at full price, ~0.4s),
    # which makes any repeat A/B over the same domains lie. Never set in production.
    if os.environ.get("JINA_NO_CACHE"):
        h["X-No-Cache"] = "true"
    if want_html:
        # RAW HTML instead of their markdown, in `data.html`. MEASURED 2026-09-05 over 19
        # domains, both formats, same minute: +44% emails, +63% socials, +38% phones, and
        # the JSON-LD markdown drops entirely — for 83× the tokens ($4.12 vs $0.049 per 1k
        # domains). Worth it ONLY where the text is discarded anyway, because
        # strip_html(their html) is a median 0.39× their markdown and page_summary would
        # lose 61% of its prose. See PLAYBOOK.md §X-Return-Format.
        h["X-Return-Format"] = "html"
    if mode == "browser":
        # 4.3s -> 1.6s median with no measured quality loss.
        h["X-Respond-Timing"] = "visible-content"
    return h


def _fetch(url: str, key: str, mode: str, timeout_s: int,
           want_html: bool = False) -> tuple[str, str, int, int, dict]:
    """Fetch one URL through Jina. Returns ``(content, error, tokens, target_status, data)``.

    ``data`` is Jina's whole ``data`` object ({} on any error), because everything the
    markdown cannot carry rides there: ``description`` (no <head> in markdown),
    ``title`` / ``metadata.og:site_name`` (the company name), and — with ``want_html`` —
    ``html``, the raw body including the <script> JSON-LD.

    ``want_html`` means **as well as**, not instead of: `X-Respond-With` takes "any
    combination", so one request returns both and the record extracts the UNION. An earlier
    version swapped markdown FOR html and measured strictly worse people (17→15), because
    people come from prose. Additive wins, substitutive loses.

    ``error`` is '' on success and otherwise a routable crawl_status. Raises
    EngineConfigError (never caught downstream) when the account/key is the problem.
    """
    target = READER_BASE + quote(url, safe=":/")
    req = Request(target, headers=_headers(key, mode, timeout_s, want_html))
    try:
        with urlopen(req, timeout=timeout_s + 30) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
    except HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # pylint: disable=broad-except
            pass
        # A 403 that names a PER-DOMAIN resolution/SSRF block (the target domain resolves to a
        # non-public IP like 127.0.0.1) is a poisoned INPUT domain, not an account misconfig —
        # fail just that one domain instead of aborting the whole run.
        ssrf_403 = exc.code == 403 and any(
            s in detail for s in ("non-public IP", "AbuseAlleviation", "resolved to"))
        if exc.code in FATAL_HTTP_CODES and not ssrf_403:
            raise EngineConfigError(
                _engine_name(mode),
                f"HTTP {exc.code} from r.jina.ai — {detail or exc.reason}",
            ) from exc
        if exc.code == 429:
            return "", "rate_limited", 0, 0, {}
        if exc.code == 422:
            # Jina reached the host but could not load the page (dead TLS, hard
            # timeout). Recoverable — the caller retries http:// and then escalates.
            return "", "no_result", 0, 0, {}
        return "", f"http_error: {exc.code}", 0, 0, {}
    except (URLError, TimeoutError) as exc:
        return "", f"jina_error: {type(exc).__name__}", 0, 0, {}
    except json.JSONDecodeError:
        return "", "jina_error: bad_json", 0, 0, {}

    data = body.get("data") or {}
    tokens = int((data.get("usage") or {}).get("tokens") or 0)
    target_status = int(data.get("httpStatus") or 0)
    # `content` is the markdown in every mode we use. (With `X-Return-Format: html` it
    # would be EMPTY and the body would be in `html` — a silent "empty" on every page. We
    # do not use that mode; `X-Respond-With` gives us both fields instead.)
    content = (data.get("content") or "").strip()
    if not content:
        return "", "empty", tokens, target_status, {}
    return content, "", tokens, target_status, data


# Page-title segments that name the PAGE, not the business. A title is commonly
# "Home | Terik Tours East Africa" or "Fulfilling Dreams Travel – Your trip, your way".
_TITLE_JUNK = {"home", "homepage", "welcome", "index", "main", "start", "about",
               "about us", "contact", "contact us", "landing", "untitled"}
_TITLE_SPLIT = re.compile(r"\s*[|–—:·»]+\s*|\s+[-]\s+")


def site_name(data: dict) -> str:
    """The business's own name from jina's out-of-band metadata. FREE — same request.

    MEASURED 2026-09-05: `data.title` is present on 84% of pages and `og:site_name` on 37%,
    while **100% of the 1,098 jina-fetched travel-agency records had an empty
    `company_details.company_name`** — markdown has no <head>, so `extract` never saw one.

    `og:site_name` first (it IS the site's name); else the title's first segment that is not
    a page label. Only ever FILLS A BLANK in the record — page-body evidence always wins.
    """
    meta = data.get("metadata") or {}
    og = str(meta.get("og:site_name") or "").strip()
    if og:
        return og[:200]
    for part in _TITLE_SPLIT.split(str(data.get("title") or "")):
        part = part.strip()
        if part and part.lower() not in _TITLE_JUNK:
            return part[:200]
    return ""


def _make_result(url: str, text: str, err: str, elapsed_s: float, mode: str,
                 target_status: int, data: dict | None = None) -> CrawlResult:
    """``data`` is Jina's response object — everything the markdown cannot carry rides there.

    ``data['html']`` exists only when the request asked for it, so it is taken whenever
    present rather than gated on a flag the caller has to remember to forward (it was
    forgotten once already, silently costing every homepage its html)."""
    engine = _engine_name(mode)
    data = data or {}
    if err:
        return CrawlResult(url=url, success=False, content="", status_code=None,
                           error=err, bot_blocked=False, elapsed_s=elapsed_s,
                           engine=engine)
    # Jina reports the TARGET's real status code, which crawl4ai never did — so a
    # served 404 is provably terminal here instead of being guessed at by regex.
    if target_status == 404:
        return CrawlResult(url=url, success=False, content="", status_code=404,
                           error="http_error_404", bot_blocked=False,
                           elapsed_s=elapsed_s, engine=engine)
    if is_bot_check(text):
        return CrawlResult(url=url, success=False, content="", status_code=target_status or 200,
                           error="bot_check_page", bot_blocked=True,
                           elapsed_s=elapsed_s, engine=engine)
    return CrawlResult(url=url, success=True, content=text,
                       status_code=target_status or 200, error="",
                       bot_blocked=False, elapsed_s=elapsed_s, engine=engine,
                       description=(data.get("description") or "").strip(),
                       company_name=site_name(data),
                       # `.content` is markdown, `.html` the raw body when we asked for it.
                       # Both populated → the record extracts from both and unions.
                       html=(data.get("html") or ""),
                       fmt="markdown")


def _fetch_home(base: str, key: str, mode: str, timeout_s: int,
                want_html: bool = False) -> tuple[str, str, int, int, dict]:
    """Homepage over https, falling back to http.

    Jina's browser hard-fails TLS-broken hosts that plain http serves fine, and
    `ssl_error` is our single biggest urllib failure bucket (950 of 4,038). Measured:
    the http:// retry alone recovered 7 of 10 otherwise-dead domains.
    """
    total_tokens = 0
    host = base.split("://", 1)[-1].rstrip("/")
    for scheme in ("https", "http"):
        text, err, tokens, status, data = _fetch(f"{scheme}://{host}/", key, mode,
                                                 timeout_s, want_html)
        total_tokens += tokens
        if not err:
            return text, "", total_tokens, status, data
        last = (err, status)
    return "", last[0], total_tokens, last[1], {}


def _crawl_one(base: str, about_paths: list[str], key: str, mode: str, timeout_s: int,
               people_groups: list[tuple[str, list[str]]] | None = None,
               extra_pages: int = 0) -> tuple[DomainCrawl, int]:
    base = base.rstrip("/")
    home_url = base + "/"
    t0 = time.time()
    text, err, tokens, status, data = _fetch_home(base, key, mode, timeout_s, FETCH_HTML)
    home = _make_result(home_url, text, err, round(time.time() - t0, 2), mode, status, data)

    reason = home_failure_reason(home)
    if reason:
        return DomainCrawl(base=base, home=home, about=None, error=reason), tokens

    def _fetch_page(url: str, want_html: bool = FETCH_HTML) -> CrawlResult:
        """One billed fetch → CrawlResult. Its tokens land in the domain total even when
        the page is then judged non-viable — it still cost money."""
        nonlocal tokens
        t1 = time.time()
        text, err, toks, status, data = _fetch(url, key, mode, timeout_s, want_html)
        tokens += toks
        return _make_result(url, text, err, round(time.time() - t1, 2), mode, status, data)

    about: CrawlResult | None = None
    tried: list[str] = []
    for path in about_paths[:MAX_ABOUT_FETCHES]:
        url = f"{base}/{path.lstrip('/')}"
        tried.append(url)
        candidate = _fetch_page(url)
        if is_viable_about(home, candidate):
            about = candidate
            break

    dc = DomainCrawl(base=base, home=home, about=about, error="")
    if people_groups is not None:
        # RAW HTML for the people pages only. `record_from_crawl` files them with
        # keep_text=False — their prose is discarded by design — so markdown's one
        # advantage is worth nothing here, while html's is exactly what the leg hunts.
        find_people(dc, people_groups, tried, fetch=_fetch_page,
                    budget=PEOPLE_PAGE_BUDGET, t0=t0)
    more_pages(dc, extra_pages, fetch=_fetch_page)    # billed per page, like the about guesses
    return dc, tokens


def crawl_one(base: str, about_paths: list[str], *, timeout_s: int = 25, mode: str = "direct",
              people_groups: list[tuple[str, list[str]]] | None = None,
              extra_pages: int = 0) -> tuple[DomainCrawl, int]:
    """ONE domain → (DomainCrawl, tokens billed). The streaming orchestrator's entry point.
    Honours the per-run spend cap per call (cheap). The CALLER sums the tokens and writes
    `log_cost(mode, total)` once — one cost row per engine per run, as the batch path does."""
    if mode not in ("direct", "browser"):
        raise ValueError(f"unknown jina mode: {mode!r} (expected 'direct' or 'browser')")
    require_spend("jina", f"crawl-{_engine_name(mode)}")
    return _crawl_one(normalize_base(base), about_paths, _get_api_key(), mode, timeout_s, people_groups,
                      extra_pages)


def log_cost(mode: str, tokens: int, n_domains: int = 0) -> None:
    """One `costs-api.csv` row for a run's worth of Reader tokens. In a `finally` at the caller —
    an aborted run still burned them."""
    if tokens:
        costs.log_api(
            stage=f"crawl-{_engine_name(mode)}", provider="jina", operation="reader",
            units=tokens, unit_label="tokens",
            cost_usd=tokens * PRICE_PER_1M_TOKENS / 1_000_000,
            notes=f"{n_domains} domains",
        )


def crawl_domains(
    bases: list[str],
    about_paths: list[str],
    *,
    workers: int = DEFAULT_WORKERS,
    timeout_s: int = 25,
    mode: str = "direct",
    on_done=None,
    people_groups: list[tuple[str, list[str]]] | None = None,
) -> dict[str, DomainCrawl]:
    if not bases:
        return {}
    if mode not in ("direct", "browser"):
        raise ValueError(f"unknown jina mode: {mode!r} (expected 'direct' or 'browser')")

    stage = f"crawl-{_engine_name(mode)}"
    require_spend("jina", stage)          # honour the per-run spend cap before spending
    key = _get_api_key()                  # ...and fail loudly if the key is missing

    bases_norm = [normalize_base(b) for b in bases]
    sink: dict[str, DomainCrawl] = {}
    total_tokens = 0

    def _runner(base: str) -> tuple[str, DomainCrawl, int]:
        dc, tokens = _crawl_one(base, about_paths, key, mode, timeout_s, people_groups)
        return base, dc, tokens

    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {pool.submit(_runner, b): b for b in bases_norm}
            for fut in as_completed(futures):
                try:
                    base, dc, tokens = fut.result()
                    total_tokens += tokens
                except EngineConfigError:
                    raise
                except Exception as exc:  # pylint: disable=broad-except
                    # One bad domain must never abort the batch — otherwise the
                    # orchestrator marks EVERY domain engine_crashed and throws the
                    # partials away. Config errors are the deliberate exception above.
                    base = futures[fut]
                    # WARNING, not exception(): a per-domain network failure is an EXPECTED
                    # outcome here — it is precisely why the waterfall has a next engine. The
                    # engine's `_ErrorCounter` counts ERROR-with-traceback as "unplanned
                    # exception" and the anomaly gate then refuses the pool merge, so logging
                    # this as an exception let 3 transient ConnectionResetErrors block a merge
                    # of 2,451 clean leads (2026-08-03). A genuine misconfiguration raises
                    # EngineConfigError, which is re-raised above and still aborts the run.
                    logger.warning("jina crawl_domains failed on %s: %s: %s",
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
    finally:
        # Log whatever was spent even if the batch aborted half-way — an aborted run
        # still burned tokens, and a cost ledger with a hole in it is worse than none.
        log_cost(mode, total_tokens, len(sink))

    return sink
