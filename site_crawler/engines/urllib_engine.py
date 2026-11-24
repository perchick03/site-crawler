"""Stdlib (urllib) crawl engine — the free tier-0.

Replaces the scrapy engine: zero third-party deps, and on real B2B lead lists it
fetches the large majority of static sites for free. Anything it can't get
(JS-rendered, anti-bot, CDN-blocked, timeouts) escalates through the policy
waterfall to crawl4ai → tavily.

Public surface (mirrors the other engines):

    crawl_urls(urls, *, workers, timeout_s) -> dict[str, CrawlResult]
    crawl_domains(bases, about_paths, *, workers, timeout_s, on_done=None)
        -> dict[str, DomainCrawl]
"""

from __future__ import annotations

import http.client
import logging
import re
import socket
import ssl
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from html import unescape
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from site_crawler.core import (
    more_pages,
    USER_AGENT,
    TRANSPORT_ERRORS,
    CrawlResult,
    DomainCrawl,
    find_people,
    in_page_group,
    home_failure_reason,
    is_bot_check,
    is_viable_about,
    normalize_base,
    same_host,
)
from site_crawler.page_record import UNCLOSED_RE, UNCLOSED_TAG_RE, extract

logger = logging.getLogger(__name__)

ENGINE_NAME = "urllib"
# Follows team/contact links for the record (`people_groups=`, core.find_people). Fetches
# are FREE here, so the people leg spends the full budget; jina (billed) runs it with 3.
SUPPORTS_FIND_PEOPLE = True
PEOPLE_PAGE_BUDGET = 5

# Read cap vs return cap. Wix puts ~1.9 MB of <style> ahead of the copy (one travel site, 2026-09-17), so an
# 800 KB read held only the <title>. Read more, drop the CSS, THEN cap what callers get at the old bound —
# the CPU guard (playbook: a 758 K-char blob pinned a CPU >7 min) is on what downstream regexes see.
_MAX_BYTES = 4_000_000
_MAX_CHARS = 800_000
# ponytail: the landing URL of the LAST _fetch on this thread, so _fetch keeps its (text, err)
# shape (every caller and test stub uses it). Read it right after the homepage fetch, same thread.
_LAST = threading.local()

# Contact-link discovery: read the hrefs the homepage actually offers instead of
# only guessing paths. Lives here (not in the harvester) so every urllib crawl —
# enrichment included — benefits. `limit` bounds the ADDED fetches.
# MEASURED 2026-09-04 over 7,146 records: 94% of about pages came from one of these
# links, 5.5% from a blind guess. Groups are tried in this order — an about page beats
# a contact page as the text the LLM summarises. Token match on the path, never a
# substring: `/trip-s**team**boat-colorado` was one travel site's about page.
MAX_DISCOVERED_LINKS = 4
_ABOUT_GROUPS: tuple[tuple[str, ...], ...] = (
    ("about", "about-us", "our-story", "who-we-are", "company"),
    ("team", "our-team", "staff", "leadership"),
    ("contact", "contact-us"),
)

# Many small-business sites sit behind ONE edge IP (GoDaddy Website Builder fronts hundreds
# behind two addresses). Parallelising by domain then means N connections to one host —
# 16 workers got this IP dropped by that edge within 70 minutes (238 domains, 2026-09-04).
# So concurrency is capped per resolved IP; unrelated domains are unaffected.
MAX_PER_IP = 3
# One gate per resolved IP for the whole PROCESS, not per crawl_domains call: the streaming
# orchestrator (and any concurrent batches) must share the cap or a shared edge sees N× it.
_GATES: dict[str, threading.Semaphore] = {}
_GATES_LOCK = threading.Lock()


def _ip_gate(base: str) -> threading.Semaphore | None:
    ip = _resolve_ip(base)
    if not ip:
        return None
    with _GATES_LOCK:
        return _GATES.setdefault(ip, threading.Semaphore(MAX_PER_IP))

_SCRIPT_RE = re.compile(r"<script\b[^<]*(?:(?!</script>)<[^<]*)*</script>", re.I)
_STYLE_RE = re.compile(r"<style\b[^<]*(?:(?!</style>)<[^<]*)*</style>", re.I)
# Whole comments, before tags: `<!-- a > b -->` loses only `<!-- a >` to _TAG_RE and
# leaves ` b -->` as page copy (one site's /about began with "-->").
_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t]+")
_BLANK_RE = re.compile(r"\n\s*\n+")


def strip_html(raw: str) -> str:
    """Crude but dependency-free HTML→text: drop script/style, strip tags,
    unescape entities, collapse whitespace."""
    raw = _SCRIPT_RE.sub(" ", raw)
    raw = _STYLE_RE.sub(" ", raw)
    # _MAX_BYTES cuts a page mid-<script>/<style>; the two regexes above need the closing
    # tag, so the cut block's JSON/CSS became the page text (338 K chars on one site,
    # 681 cached pages on 537 domains, 2026-09-04). Same rule page_record applies.
    raw = UNCLOSED_RE.sub(" ", raw)
    raw = _COMMENT_RE.sub(" ", raw)
    raw = UNCLOSED_TAG_RE.sub(" ", _TAG_RE.sub(" ", raw))   # the cut can land inside any tag
    raw = unescape(raw)
    raw = _WS_RE.sub(" ", raw)
    raw = _BLANK_RE.sub("\n\n", raw)
    return raw.strip()


def _http_error_status(code: int) -> str:
    """404 is terminal (page genuinely gone); other codes are recoverable."""
    return "http_error_404" if code == 404 else f"http_error: {code}"


# Ordered substring → crawl_status rules, matched against "<exc-type> <message>".
# First match wins; unknown failures fall through to `no_result` (recoverable).
_URL_ERR_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("gaierror", "name or service not known", "nodename", "getaddrinfo",
      "no address", "name resolution"), "dns_dead"),
    (("timed out", "timeout"), "timeout"),
    (("refused",), "connection_refused"),
    (("reset",), "connection_reset"),
    (("aborted", "closed", "incompleteread", "remotedisconnected",
      "badstatusline"), "connection_closed"),
)


def _url_error_status(exc: Exception) -> str:
    """Map a URLError/OSError to a system crawl_status so the policy can route
    the recovery. Unknown failures default to `no_result` (→ escalates)."""
    reason = getattr(exc, "reason", exc)
    name = type(reason).__name__.lower()
    msg = str(reason).lower()
    if isinstance(reason, ssl.SSLError) or "ssl" in name or "certificate" in msg:
        return "ssl_error"
    haystack = f"{name} {msg}"
    for needles, status in _URL_ERR_RULES:
        if any(n in haystack for n in needles):
            return status
    return "no_result"


def _fetch(url: str, timeout_s: int, *, raw: bool = False) -> tuple[str, str]:
    """Return (text, error). error == '' on a successful HTML fetch.

    ``raw=True`` returns the body UNSTRIPPED — callers that need `mailto:`/`href`
    (contact-link discovery, the email harvester) can't work off stripped text.
    Measured: raw finds an email on 44% of domains vs 35% stripped."""
    _LAST.final_url = ""
    try:
        req = Request(url, headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 (https only below)
            _LAST.final_url = resp.geturl() if hasattr(resp, "geturl") else ""
            ctype = resp.headers.get("Content-Type", "").lower()
            if ctype and "html" not in ctype and "xml" not in ctype:
                return "", f"non_html: {ctype[:40]}"
            body = resp.read(_MAX_BYTES)
            # We send no Accept-Encoding, yet regalairtrip.com gzips anyway: its record held
            # 66 K chars of gzip bytes as "text". Trust the magic bytes, not just the header;
            # decompressobj tolerates the _MAX_BYTES cut (gzip.decompress would raise).
            if body[:2] == b"\x1f\x8b" or "gzip" in resp.headers.get("Content-Encoding", ""):
                body = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body)
    except HTTPError as exc:
        return "", _http_error_status(exc.code)
    except (URLError, TimeoutError, OSError, ValueError,
            http.client.HTTPException) as exc:
        # HTTPException covers IncompleteRead/BadStatusLine/RemoteDisconnected — a
        # malformed chunked response. NOT an OSError/ValueError, so it would
        # otherwise escape and abort the whole batch (see crawl_domains guard).
        return "", _url_error_status(exc)
    text = body.decode("utf-8", errors="replace")
    # raw keeps <script> (JSON-LD) and hrefs; CSS never carries either, so it can go before the cap
    return (_STYLE_RE.sub(" ", text) if raw else strip_html(text))[:_MAX_CHARS], ""


def fetch_page(url: str, timeout_s: int = 12, *, raw: bool = False) -> tuple[str, str]:
    """Public single-page fetch: ``(text, status)``, status == '' on success.

    THE one HTTP entry point for anything that needs a page. Enrichment goes
    through the engine waterfall; one-off consumers (the email harvester) call
    this directly and get the full status taxonomy (`dns_dead` / `ssl_error` /
    `http_error: 403` / …) rather than a bare "it failed"."""
    return _fetch(url, timeout_s, raw=raw)


def _make_result(url: str, text: str, err: str, elapsed_s: float,
                 html: str = "", final_url: str = "") -> CrawlResult:
    """Turn a fetch outcome into a CrawlResult. Content-validity (parked /
    soft_404 / placeholder / thin) is left to `home_failure_reason`."""
    if err:
        return CrawlResult(url=url, success=False, content="", status_code=None,
                           error=err, bot_blocked=False, elapsed_s=elapsed_s,
                           engine=ENGINE_NAME)
    if is_bot_check(text):
        return CrawlResult(url=url, success=False, content="", status_code=200,
                           error="bot_check_page", bot_blocked=True,
                           elapsed_s=elapsed_s, engine=ENGINE_NAME)
    if not text:
        return CrawlResult(url=url, success=False, content="", status_code=200,
                           error="empty", bot_blocked=False,
                           elapsed_s=elapsed_s, engine=ENGINE_NAME)
    return CrawlResult(url=url, success=True, content=text, status_code=200,
                       error="", bot_blocked=False, elapsed_s=elapsed_s,
                       engine=ENGINE_NAME, html=html, final_url=final_url)


def discover_contact_links(base: str, home_html: str,
                           limit: int = MAX_DISCOVERED_LINKS) -> list[str]:
    """About/team/contact URLs the homepage actually LINKS TO — about-ish first, then
    team, then contact; page order within a group; same host only; capped.

    Measured on 187 domains: a linked contact page carries an email 49% of the time vs
    29% for a blind path guess; over 7,146 records 94% of about pages were such a link.
    Uses the same anchor extraction as the page record (memoised), so this costs nothing
    the record was not already paying."""
    links = [u for u in extract(home_html, base)["links"] if same_host(u, base)]
    out: list[str] = []
    for paths in _ABOUT_GROUPS:
        for u in links:
            if u not in out and in_page_group(u, list(paths)):
                out.append(u)
            if len(out) >= limit:
                return out
    return out


def _crawl_one(base: str, about_paths: list[str], timeout_s: int,
               people_groups: list[tuple[str, list[str]]] | None = None,
               extra_pages: int = 0) -> DomainCrawl:
    base = base.rstrip("/")
    home_url = base + "/"
    t0 = time.time()
    # Fetch RAW so the hrefs survive for link discovery, then strip for everything
    # downstream — is_bot_check/home_failure_reason/is_viable_about all read text.
    raw, err = _fetch(home_url, timeout_s, raw=True)
    final_url = getattr(_LAST, "final_url", "")
    text = strip_html(raw) if raw else raw
    home = _make_result(home_url, text, err, round(time.time() - t0, 2), html=raw, final_url=final_url)

    reason = home_failure_reason(home)
    if reason:
        return DomainCrawl(base=base, home=home, about=None, error=reason)

    # Links the homepage offers first, then the (few, measured) blind guesses. The loop
    # stops at the FIRST viable about page, and at the first transport error — a host
    # that times out on /about times out on /about-us too, and each one costs the full
    # timeout (one slow host spent 12 guesses × 12 s before this).
    candidates = discover_contact_links(base, raw)
    for path in about_paths:
        guess = base + "/" + path.lstrip("/")
        if guess not in candidates:
            candidates.append(guess)

    tried: list[str] = []
    about: CrawlResult | None = None
    for about_url in candidates:
        tried.append(about_url)
        candidate = _fetch_result(about_url, timeout_s)
        if candidate.error.split(":", 1)[0] in TRANSPORT_ERRORS:
            break
        if is_viable_about(home, candidate):
            about = candidate
            break
    dc = DomainCrawl(base=base, home=home, about=about, error="")
    if people_groups is not None:
        find_people(dc, people_groups, tried, fetch=lambda u: _fetch_result(u, timeout_s),
                    budget=PEOPLE_PAGE_BUDGET, t0=t0)
    more_pages(dc, extra_pages, fetch=lambda u: _fetch_result(u, timeout_s))
    return dc


def crawl_one(base: str, about_paths: list[str], *, timeout_s: int = 12,
              people_groups: list[tuple[str, list[str]]] | None = None,
              extra_pages: int = 0) -> DomainCrawl:
    """ONE domain, under the per-IP cap. The streaming orchestrator's entry point; free."""
    base = normalize_base(base)
    gate = _ip_gate(base)
    if gate is None:
        return _crawl_one(base, about_paths, timeout_s, people_groups, extra_pages)
    with gate:
        return _crawl_one(base, about_paths, timeout_s, people_groups, extra_pages)


def _fetch_result(url: str, timeout_s: int) -> CrawlResult:
    """One raw fetch → CrawlResult: text stripped for the checks, html kept for discovery."""
    raw, err = _fetch(url, timeout_s, raw=True)
    return _make_result(url, strip_html(raw) if raw else raw, err, 0.0, html=raw)


def _resolve_ip(base: str) -> str:
    """The IP a base resolves to, '' if it does not (the fetch will say dns_dead)."""
    try:
        return socket.gethostbyname(urlparse(base).hostname or "")
    except (OSError, ValueError):
        return ""


def crawl_urls(
    urls: list[str],
    *,
    workers: int = 10,
    timeout_s: int = 12,
) -> dict[str, CrawlResult]:
    if not urls:
        return {}
    out: dict[str, CrawlResult] = {}
    n_workers = max(1, min(workers, len(urls)))
    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        futures = {pool.submit(_fetch_as_result, u, timeout_s): u for u in urls}
        for fut in as_completed(futures):
            url = futures[fut]
            try:
                out[url] = fut.result()
            except Exception as exc:  # pylint: disable=broad-except
                # One bad fetch must never abort the batch.
                logger.warning("urllib crawl_urls failed on %s: %s: %s",
                               url, type(exc).__name__, exc)
                out[url] = CrawlResult(
                    url=url, success=False, content="", status_code=None,
                    error=f"crashed: {type(exc).__name__}", bot_blocked=False,
                    elapsed_s=0.0, engine=ENGINE_NAME)
    return out


def _fetch_as_result(url: str, timeout_s: int) -> CrawlResult:
    t0 = time.time()
    text, err = _fetch(url, timeout_s)
    return _make_result(url, text, err, round(time.time() - t0, 2))


def crawl_domains(
    bases: list[str],
    about_paths: list[str],
    *,
    workers: int = 10,
    timeout_s: int = 12,
    on_done=None,
    people_groups: list[tuple[str, list[str]]] | None = None,
) -> dict[str, DomainCrawl]:
    if not bases:
        return {}
    bases_norm = [normalize_base(b) for b in bases]
    sink: dict[str, DomainCrawl] = {}
    n_workers = max(1, min(workers, len(bases_norm)))

    # Per-IP cap: resolve first (the OS caches it for the fetch), one semaphore per IP,
    # and submit round-robin across IPs so a shared-edge cluster is spread through the
    # batch instead of arriving as a block. ponytail: a blocked worker just waits —
    # a per-IP queue is the upgrade if edge-heavy batches ever idle the pool.
    with ThreadPoolExecutor(max_workers=n_workers) as dns:
        ip_of = dict(zip(bases_norm, dns.map(_resolve_ip, bases_norm)))
    by_ip: dict[str, list[str]] = {}
    for b in bases_norm:
        by_ip.setdefault(ip_of[b], []).append(b)
    order: list[str] = []
    while any(by_ip.values()):
        for ip, group in by_ip.items():
            if group:
                order.append(group.pop(0))

    def _runner(base: str) -> tuple[str, DomainCrawl]:
        ip = ip_of.get(base, "")
        with _GATES_LOCK:
            gate = _GATES.setdefault(ip, threading.Semaphore(MAX_PER_IP)) if ip else None
        if gate is None:
            return base, _crawl_one(base, about_paths, timeout_s, people_groups)
        with gate:
            return base, _crawl_one(base, about_paths, timeout_s, people_groups)

    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        futures = {pool.submit(_runner, b): b for b in order}
        for fut in as_completed(futures):
            try:
                base, dc = fut.result()
            except Exception as exc:  # pylint: disable=broad-except
                # One bad domain must never abort the whole batch (an IncompleteRead
                # / unforeseen throw): synthesize a failed result and keep going.
                base = futures[fut]
                logger.warning("urllib crawl_domains failed on %s: %s: %s",
                               base, type(exc).__name__, exc)
                dc = DomainCrawl(
                    base=base,
                    home=CrawlResult(
                        url=base, success=False, content="", status_code=None,
                        error=f"crashed: {type(exc).__name__}", bot_blocked=False,
                        elapsed_s=0.0, engine=ENGINE_NAME),
                    about=None, error="no_result")
            sink[base] = dc
            if on_done is not None:
                try:
                    on_done(base, dc)
                except Exception as exc:  # pylint: disable=broad-except
                    logger.exception("urllib on_done callback crashed on %s: %s", base, exc)
    return sink
