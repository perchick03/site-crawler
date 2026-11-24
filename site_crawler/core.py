"""Crawl framework core — types, status taxonomy, policy, ledger, orchestrator.

Single-file core for the crawl pipeline. Engines live separately in
`shared.crawl.engines.*` so each engine can pull its own optional deps
(tavily, apify) without forcing the others. The seed engine, urllib,
is stdlib-only.

Sections (top to bottom):
  1. Types + page-content helpers (was crawl_common)
  2. Status taxonomy (was crawl_status)
  3. Policy / waterfall (was crawl_policy)
  4. Ledger — JSONL attempt log (was crawl_ledger)
  5. Orchestrator — batched per-domain waterfall (was crawl_orchestrator)
  6. Engine-economics report (over the ledger)

Deliberately a single file (status taxonomy, policy, ledger and orchestrator are
one tightly-coupled unit); the line budget is raised to match that design.
"""
# pylint: disable=too-many-lines

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import statistics
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from importlib import import_module
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

from site_crawler.page_record import (
    _attach_emails,
    merge_evidence,
    add_page,
    extract,
    merge_people,
    new_record,
    page_key,
    read_record,
    record_path,
    record_text,
    write_record,
)
from site_crawler.predicates import is_generic_inbox

logger = logging.getLogger(__name__)


class EngineConfigError(BaseException):
    """An engine is MISCONFIGURED — bad/missing API key, no credits, blocked account.

    Not a crawl failure: no domain will ever succeed until a human fixes it, so it must
    abort the run rather than be laundered into `engine_crashed` and escalate into the
    *next* paid tier. Silently continuing turns "the key expired" into a full run of
    empty descriptions that looks like the web got harder.

    Subclasses **BaseException on purpose**, mirroring `site_crawler.spend_guard` — every
    engine and the orchestrator wrap their work in `except Exception` to keep one bad
    domain from killing a batch, and this must pass straight through all of them. Catch
    it explicitly or not at all.
    """

    def __init__(self, engine: str, detail: str) -> None:
        self.engine = engine
        self.detail = detail
        super().__init__(
            f"{engine} is misconfigured — {detail}. "
            f"Run aborted: fix the key/credits, then re-run (cached and dead domains are skipped)."
        )


# 401 bad/missing key · 402 out of credits · 403 account blocked at the edge. One
# source of truth — every engine treats these three the same way.
FATAL_HTTP_CODES = frozenset({401, 402, 403})


def raise_if_misconfigured(engine: str, exc: BaseException) -> None:
    """Turn an auth/credit HTTP failure into a fatal EngineConfigError; no-op otherwise.

    Engines call this from their broad `except` BEFORE degrading the exception into a
    per-domain crawl status, so "the key expired" aborts instead of quietly escalating
    every domain to the next paid tier.
    """
    code = getattr(exc, "code", None)
    if isinstance(code, int) and code in FATAL_HTTP_CODES:
        reason = str(getattr(exc, "reason", "") or "")
        raise EngineConfigError(engine, f"HTTP {code} {reason}".strip()) from exc


# ═══════════════════════════════════════════════════════════════════════════
# 1. Types + page-content helpers
# ═══════════════════════════════════════════════════════════════════════════

# Blind guesses for the about slot, tried only after the links the homepage offers.
# MEASURED 2026-09-04 over 7,146 travel-agency records: 5,591 of 5,916 about pages (94%) came
# from a homepage LINK; guesses gave `about` 212 · `about-us` 69 · team 14 · our-story 11 ·
# our-team 8 · who-we-are 6 · company 5 · leadership 0 — while the six dropped ones cost
# ~7,000 fetches (40% of all about-loop fetches) for 44 pages (0.6% of records).
ABOUT_PATH_CANDIDATES: tuple[str, ...] = ("about", "about-us")

# --find-people: the pages people live on, in priority order. Per group the engine tries
# the links the homepage actually offers first, then these blind guesses, and keeps ONE
# viable page. Budgeted per ENGINE (each one's PEOPLE_PAGE_BUDGET: urllib 5 free extra
# fetches, jina 3 billed) and seeded from home+about, so the common case costs zero extra.
PAGE_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("about",   ("about", "about-us", "our-story", "who-we-are")),
    ("team",    ("team", "our-team", "meet-the-team", "staff", "leadership",
                 "people", "our-people", "advisors")),
    ("contact", ("contact", "contact-us")),
)
PEOPLE_ENOUGH = 5       # stop once this many NAMED people are in hand


def people_groups_from(raw: Any = None) -> list[tuple[str, list[str]]]:
    """Page groups for the people crawl, from a config/CLI value.

    ``None``/``""``/``True`` → ``PAGE_GROUPS``. A string is ``"team,our-team;contact"``
    (``;`` between groups, ``,`` within); a list is one group per item (each item may
    itself be a comma list); a mapping is ``{group: [paths]}``. A group is named after
    its first path unless the mapping names it.
    """
    if raw is None or raw is True or raw == "":
        return [(g, list(paths)) for g, paths in PAGE_GROUPS]
    if isinstance(raw, dict):
        items = [(str(g), v) for g, v in raw.items()]
    else:
        items = [(None, p) for p in (raw.split(";") if isinstance(raw, str) else list(raw))]
    out: list[tuple[str, list[str]]] = []
    for name, paths in items:
        if isinstance(paths, str):
            paths = paths.split(",")
        paths = [str(p).strip().strip("/") for p in paths if str(p).strip().strip("/")]
        if paths:
            out.append((name or paths[0], paths))
    return out

BOT_CHECK_PATTERNS: tuple[str, ...] = (
    r"checking the site connection security",
    r"robot-suspicion\.svg",
    r"please check this setting and enable cookies",
    r"please enable javascript and cookies",
    r"verifying you are human",
    r"performance & security by cloudflare",
    r"just a moment\.\.\.",
    r"ddos protection by",
)

SOFT_404_PATTERNS: tuple[str, ...] = (
    r"\bpage not found\b",
    r"\b404\s+(?:not found|error|page)\b",
    r"\berror\s+404\b",
    r"\bnot\s+found\s*\.?\s*$",
    r"(?:can'?t|cannot|couldn'?t)\s+(?:find|seem to find)\s+the\s+page",
    r"page (?:you'?re|you are)\s+looking\s+for",
    r"page (?:you'?ve|you have)\s+requested",
    r"page (?:does\s*not|doesn'?t)\s+exist",
    r"page is no longer (?:available|here)",
    r"the\s+requested\s+(?:page|url|resource)",
    r"sorry,?\s*about\s+(?:this|that)",
    # Narrow: must be "oops the/that page" — the looser variant tripped on real
    # contact forms ("Oops! Something went wrong while submitting the form").
    r"oops!?\s+(?:the|that)\s+page",
    r"this\s+page\s+(?:has\s+been\s+removed|isn'?t\s+available|could\s+not\s+be\s+found)",
    r"we\s+(?:can'?t|couldn'?t|cannot)\s+find\s+(?:what|the\s+page|that\s+page)",
    r"lost\s+in\s+(?:space|cyberspace)",
    r"this\s+is\s+not\s+the\s+page\s+you",
    r"the\s+page\s+you\s+(?:requested|wanted|tried)",
    r"\bgone\s+missing\b",
)
# A served soft-404 is a small page. Above this size the "404"/"not found" token
# is almost always a nav/footer link or template demo on a real site (e.g. a
# logistics homepage that links to its own "Error 404" page), so skip the check.
SOFT_404_MAX_LEN = 4000

# Parked / for-sale / not-connected / suspended host stubs — these return HTTP
# 200 with junk, so they pass the length+botcheck gate. Length-independent and
# HIGH PRECISION: a match means the host is dead, so the domain is TERMINAL
# (`lead_dead`) — no engine will ever get real content, don't waste the
# waterfall. Ported from an earlier crawler (freight-broker finding).
PARKED_PATTERNS: tuple[str, ...] = (
    # domain-parking hosts / page signatures
    r"images-v6/parking-page",                       # squarespace parking
    r"is parked free,?\s+courtesy of",               # godaddy
    r"this (?:domain|web ?page) is parked",
    r"parkingcrew\.net|bodis\.com|sedoparking|parking\.godaddy",
    r"forsale\.godaddy\.com",                        # godaddy for-sale stub
    r"\bparkedpages\b",                              # godaddy/afternic park utm
    r"zkcdn\.net/advertisers",                       # godaddy parked-ad network
    r"reach your audience with godaddy",             # godaddy parked-ad copy
    r"hugedomains\.com",
    r"\bafternic\b|\bdan\.com\b|\bsedo\.com\b",
    r"parked domain name on",                        # Hostinger: "Parked Domain name on Hostinger DNS system"
    # platform "domain not connected" stubs (Wix etc.)
    r"parastorage\.com/.{0,60}error-pages",
    r"(?:this )?domain isn'?t connected to a website",
    r"connect it to your wix",
    # for sale
    r"buy this domain",
    r"this domain (?:is|may be) for sale",
    r"the domain .{0,30} is for sale",
    r"domain is for sale|domain name is for sale",
    r"interested in (?:this|the) domain",
    r"(?:make|submit) an offer .{0,20}domain",
    # suspended / disabled host
    r"this account has been suspended",
    r"account has been suspended",
    r"site has been (?:suspended|disabled)",
    r"this (?:site|website) is temporarily unavailable",
)

# CDN/WAF blocks rendered as a 200. Unlike parking, these MIGHT yield to a
# browser/paid engine, so they are RECOVERABLE (routed like antibot_blocked →
# crawl4ai → tavily) rather than terminal. This is stronger than niche_finder,
# which lacked a paid escalation tier and treated these as dead.
CDN_BLOCK_PATTERNS: tuple[str, ...] = (
    r"the request could not be satisfied",
    r"generated by cloudfront",
)

# Placeholder stubs (coming-soon / under-construction). Junk only when the page
# is SHORT — a long real site that merely says "new tours coming soon" is real.
# Terminal: the server returns the same stub to every engine.
PLACEHOLDER_PATTERNS: tuple[str, ...] = (
    r"\bunder construction\b",
    r"\bcoming soon\b",
    r"site is being built",
    r"website (?:is )?launching soon",
    r"we'?ll be (?:right )?back",
    r"check back soon",
    r"page is currently unavailable",
)
PLACEHOLDER_MAX_CHARS = 1500  # above this, treat as a real site mentioning it

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


@dataclass
class CrawlResult:
    """Per-URL result from any crawl engine."""

    url: str
    success: bool
    content: str
    status_code: int | None
    error: str
    bot_blocked: bool
    elapsed_s: float
    engine: str
    # Raw HTML, kept ONLY by engines that fetch it (urllib). Empty from the
    # markdown/text engines — an empty html means "not extractable", never
    # "nothing there". page_record.extract refuses to guess from stripped text.
    html: str = ""
    # The page's meta description, for engines that return it out of band (Jina's
    # ``data.description``); urllib leaves it "" — extract() reads it from the html.
    description: str = ""
    # The site's own name, out of band the same way (Jina's ``metadata.og:site_name`` /
    # ``data.title``). urllib leaves it "" — extract() reads it from the html.
    company_name: str = ""
    # PER-RESULT format override. Normally the ENGINE decides ('urllib'→html,
    # 'jina'→markdown), but jina can return either depending on X-Return-Format, and it
    # asks for raw html on the find-people pages. Empty = derive from the engine.
    fmt: str = ""
    # Where the fetch LANDED after following redirects (urllib only; "" = not recorded or same URL).
    # page_record turns a landing on ANOTHER host into ``website.redirected_to``.
    final_url: str = ""


@dataclass
class DomainCrawl:
    """Per-domain result: homepage + chosen-about-or-none + reason for failure."""

    base: str
    home: CrawlResult
    about: CrawlResult | None
    error: str
    # --find-people only. Pages opened for the JSON record (people + contacts extracted,
    # text discarded); `.about` stays the single slot the LLM merge reads, so a crawl
    # that leaves these empty is byte-identical to one that never looked.
    extra: list[CrawlResult] = field(default_factory=list)
    # --pages N only. More of the site's own pages, followed from the homepage's links, text KEPT.
    more: list[CrawlResult] = field(default_factory=list)
    # {"fetched": [every url tried], "extra": [the people-crawl urls], "groups": {group: url},
    #  "satisfied": bool, "secs": float, "bytes": int} — lands in website.crawl.
    stats: dict = field(default_factory=dict)


# All page-content pattern families compiled once at import. The helpers below
# and home_failure_reason scan these; the bare *_PATTERNS tuples above are kept
# as the readable source of truth and the public/exported surface.
_BOT_RE = [re.compile(p) for p in BOT_CHECK_PATTERNS]
_SOFT_404_RE = [re.compile(p) for p in SOFT_404_PATTERNS]
_PARKED_RE = [re.compile(p) for p in PARKED_PATTERNS]
_CDN_BLOCK_RE = [re.compile(p) for p in CDN_BLOCK_PATTERNS]
_PLACEHOLDER_RE = [re.compile(p) for p in PLACEHOLDER_PATTERNS]


def _matches(low: str, regexes: list) -> bool:
    """True if any compiled regex matches the (already-lowercased) text."""
    return any(rx.search(low) for rx in regexes)


def is_bot_check(text: str) -> bool:
    return bool(text) and _matches(text.lower(), _BOT_RE)


def is_soft_404(text: str) -> bool:
    # Slice before lowering — a soft-404 marker is in the title/head, no need to
    # lowercase the whole body. Large pages are skipped (SOFT_404_MAX_LEN): a
    # served 404 is small, so "404" on a big page is a menu/footer link.
    if not text or len(text) >= SOFT_404_MAX_LEN:
        return False
    return _matches(text[:1500].lower(), _SOFT_404_RE)


def parked_reason(text: str) -> str:
    """'parked' if the page is a parked/for-sale/not-connected/suspended host
    stub, else ''. Length-independent, high precision → caller treats as dead."""
    return "parked" if text and _matches(text.lower(), _PARKED_RE) else ""


def is_cdn_block(text: str) -> bool:
    """A CDN/WAF block rendered as 200 (CloudFront etc.) — recoverable, not dead."""
    return bool(text) and _matches(text.lower(), _CDN_BLOCK_RE)


def placeholder_reason(text: str) -> str:
    """'placeholder' if the page is a coming-soon/under-construction stub, else
    ''. Only fires on SHORT pages — a long real site that mentions it stays real."""
    if not text or len(text) >= PLACEHOLDER_MAX_CHARS:
        return ""
    return "placeholder" if _matches(text[:2000].lower(), _PLACEHOLDER_RE) else ""


def home_failure_reason(result: CrawlResult) -> str:  # pylint: disable=too-many-return-statements
    # Hot path (once per domain): lowercase the page body ONCE, then scan each
    # pattern family against it, instead of re-lowering inside each helper.
    if not result.success:
        return result.error or "home_failed"
    content = result.content
    if not content or len(content) < 50:
        return f"thin_home_{len(content)}c"
    low = content.lower()
    if _matches(low, _PARKED_RE):
        return "lead_dead: parked"
    if result.bot_blocked or _matches(low, _BOT_RE):
        return "bot_check_home"
    if _matches(low, _CDN_BLOCK_RE):
        return "antibot_blocked"
    if len(content) < SOFT_404_MAX_LEN and _matches(low[:1500], _SOFT_404_RE):
        return "soft_404_home"
    if len(content) < PLACEHOLDER_MAX_CHARS and _matches(low[:2000], _PLACEHOLDER_RE):
        return "lead_dead: placeholder"
    return ""


def _content_signature(text: str) -> str:
    if len(text) > 1500:
        return text[1000:1500]
    if len(text) > 200:
        return text[len(text) // 2:]
    return text


def is_viable_about(home: CrawlResult, candidate: CrawlResult) -> bool:
    if not candidate.success or not candidate.content or len(candidate.content) < 50:
        return False
    if candidate.bot_blocked or is_bot_check(candidate.content):
        return False
    if is_soft_404(candidate.content):
        return False
    if home.content and _content_signature(candidate.content) == _content_signature(home.content):
        return False
    return True


def normalize_base(url_or_domain: str) -> str:
    if not url_or_domain:
        return ""
    candidate = url_or_domain.strip()
    # Only a real scheme prefix counts — bare domains that merely START with the
    # letters "http" (httpool.com, http-agency.de) must still get "https://"
    # prepended, else urlparse yields an empty netloc and the domain is
    # unfetchable on every engine.
    if not candidate.startswith(("http://", "https://")):
        candidate = "https://" + candidate
    parsed = urlparse(candidate)
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else candidate.rstrip("/")


def homepage_url(domain: str) -> str:
    base = normalize_base(domain)
    return base + "/" if base else ""


def about_urls(domain: str) -> list[str]:
    base = normalize_base(domain)
    if not base:
        return []
    return [f"{base}/{path}" for path in ABOUT_PATH_CANDIDATES]


def strip_shared_chrome(home_text: str, about_text: str) -> str:
    """Drop the nav/header/footer lines the homepage shares with the about page.

    Boilerplate is what REPEATS: a short line present on BOTH pages of the same site is
    site chrome, not copy. Per-site and evidence-based — no keyword blocklist to maintain
    and nothing niche-specific. Long shared lines are KEPT: a repeated 120+ char line is a
    tagline or mission statement, which is real evidence.

    Measured on 400 cached sites from a second list: cuts the homepage **24% median** and destroyed
    **0 of 2,074** phrases our page_summaries had quoted. Only fires when both pages exist,
    so the no-about case is untouched.
    """
    home_text = (home_text or "").strip()
    if not (home_text and about_text):
        return home_text
    shared = {ln.strip() for ln in about_text.splitlines() if ln.strip()}
    kept = [ln for ln in home_text.splitlines()
            if not (ln.strip() and ln.strip() in shared and len(ln.strip()) < 120)]
    out = "\n".join(kept).strip()
    # Never hand back an empty/gutted homepage — if the pages are near-identical the caller
    # still needs the original text to judge (is_viable_about handles the duplicate case).
    return out if len(out) >= 200 else home_text


def merge_homepage_about(home_text: str, about_text: str, *,
                         home_url: str = "", about_url: str = "",
                         strip_chrome: bool = True) -> str:
    home_text = (home_text or "").strip()
    about_text = (about_text or "").strip()
    if not home_text:
        return ""
    if strip_chrome:
        home_text = strip_shared_chrome(home_text, about_text)
    home_marker = f"=== HOMEPAGE ({home_url}) ===" if home_url else "=== HOMEPAGE ==="
    parts = [home_marker, "", home_text]
    if about_text:
        about_marker = f"=== ABOUT ({about_url}) ===" if about_url else "=== ABOUT ==="
        parts += ["", about_marker, "", about_text]
    return "\n".join(parts)


def cache_path(niche: str, domain: str,
               cache_root: Path = Path("cache")) -> Path:
    """`cache/<project>/pages/<domain>.md`."""
    safe_domain = domain.replace("/", "_").replace(":", "_")
    return cache_root / niche / "pages" / f"{safe_domain}.md"


def write_cache(path: Path, merged: str) -> None:
    if not merged:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(merged, encoding="utf-8")
    os.replace(tmp, path)


def read_cache(path: Path) -> str | None:
    """Text for a cached domain, JSON record first then the legacy ``.md`` blob.

    Both formats coexist forever: a ``.md`` is an old text-only crawl, a ``.json``
    is a new one we also extracted from. Nothing migrates, nothing is rewritten.
    """
    from site_crawler.page_record import read_record, record_text
    rec = read_record(path.with_suffix(".json"))
    if rec:
        return record_text(rec) or None
    if not path.exists():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


# ═══════════════════════════════════════════════════════════════════════════
# 2. Status taxonomy
# ═══════════════════════════════════════════════════════════════════════════


class Status(str, Enum):
    """All known crawl_status values. New codes get added here first."""

    DNS_DEAD = "dns_dead"
    LEAD_DEAD = "lead_dead"
    SOFT_404_HOME = "soft_404_home"
    HTTP_ERROR_404 = "http_error_404"
    EXHAUSTED = "exhausted"

    BROWSER_TIMEOUT = "browser_timeout"
    BROWSER_ABORTED = "browser_aborted"
    BROWSER_CLOSED = "browser_closed"
    # Emitted by the browser tier when the render wedges, by the orchestrator
    # when an engine crashes on a whole batch, and by urllib on a non-HTML body.
    # All three escalate to a DIFFERENT engine (see DEFAULT_POLICY.recovery) —
    # browser_hang/engine_crashed route away from crawl4ai to tavily-extract.
    BROWSER_HANG = "browser_hang"
    ENGINE_CRASHED = "engine_crashed"
    NON_HTML = "non_html"
    CONNECTION_CLOSED = "connection_closed"
    CONNECTION_RESET = "connection_reset"
    CONNECTION_REFUSED = "connection_refused"
    SCRAPY_DROPPED = "scrapy_dropped"
    APIFY_FAILED = "apify_failed"
    APIFY_TIMED_OUT = "apify_timed_out"
    APIFY_ABORTED = "apify_aborted"
    NO_RESULT = "no_result"
    EMPTY = "empty"

    ANTIBOT_BLOCKED = "antibot_blocked"
    BOT_CHECK_PAGE = "bot_check_page"
    BOT_CHECK_HOME = "bot_check_home"
    SSL_ERROR = "ssl_error"

    THIN = "thin"
    THIN_LLM = "thin_llm"
    PAGE_FAILED_LLM = "page_failed_llm"
    HTTP_ERROR = "http_error"

    PROMPT_ERR = "prompt_err"
    TAVILY_ERROR = "tavily_error"
    # Jina transport failure (NOT a bad key / no credits — those raise
    # EngineConfigError and abort the run instead of becoming a status).
    JINA_ERROR = "jina_error"
    RATE_LIMITED = "rate_limited"


class StatusCategory(Enum):
    TERMINAL = "terminal"
    RECOVERABLE_ENGINE = "recoverable_engine"
    RECOVERABLE_DEFENSE = "recoverable_defense"
    RECOVERABLE_CONTENT = "recoverable_content"
    OPERATIONAL = "operational"


_CATEGORY: dict[str, StatusCategory] = {
    "dns_dead": StatusCategory.TERMINAL,
    "lead_dead": StatusCategory.TERMINAL,
    "soft_404_home": StatusCategory.TERMINAL,
    "http_error_404": StatusCategory.TERMINAL,
    "exhausted": StatusCategory.TERMINAL,
    "browser_timeout": StatusCategory.RECOVERABLE_ENGINE,
    "browser_aborted": StatusCategory.RECOVERABLE_ENGINE,
    "browser_closed": StatusCategory.RECOVERABLE_ENGINE,
    "connection_closed": StatusCategory.RECOVERABLE_ENGINE,
    "connection_reset": StatusCategory.RECOVERABLE_ENGINE,
    "connection_refused": StatusCategory.RECOVERABLE_ENGINE,
    "scrapy_dropped": StatusCategory.RECOVERABLE_ENGINE,
    "apify_failed": StatusCategory.RECOVERABLE_ENGINE,
    "apify_timed_out": StatusCategory.RECOVERABLE_ENGINE,
    "apify_aborted": StatusCategory.RECOVERABLE_ENGINE,
    "no_result": StatusCategory.RECOVERABLE_ENGINE,
    "empty": StatusCategory.RECOVERABLE_ENGINE,
    # Browser-tier / engine-crash / wrong-content-type failures. Recoverable via
    # a DIFFERENT engine (see recovery table) — never re-run the same tier that
    # produced them (browser_hang must not re-wedge crawl4ai).
    "browser_hang": StatusCategory.RECOVERABLE_ENGINE,
    "engine_crashed": StatusCategory.RECOVERABLE_ENGINE,
    "non_html": StatusCategory.RECOVERABLE_ENGINE,
    "antibot_blocked": StatusCategory.RECOVERABLE_DEFENSE,
    "bot_check_page": StatusCategory.RECOVERABLE_DEFENSE,
    "bot_check_home": StatusCategory.RECOVERABLE_DEFENSE,
    "ssl_error": StatusCategory.RECOVERABLE_DEFENSE,
    "thin": StatusCategory.RECOVERABLE_CONTENT,
    "thin_llm": StatusCategory.RECOVERABLE_CONTENT,
    "page_failed_llm": StatusCategory.RECOVERABLE_CONTENT,
    "http_error": StatusCategory.RECOVERABLE_CONTENT,
    "prompt_err": StatusCategory.OPERATIONAL,
    "tavily_error": StatusCategory.OPERATIONAL,
    "jina_error": StatusCategory.OPERATIONAL,
    "rate_limited": StatusCategory.OPERATIONAL,
}

_THIN_RE = re.compile(r"^thin_(?:home_)?\d+c?$")


def parse_dynamic(status: str) -> tuple[str, str]:
    """Split `"lead_dead: parked"` -> `("lead_dead", "parked")`."""
    if not status:
        return "", ""
    if ":" in status:
        head, rest = status.split(":", 1)
        return head.strip(), rest.strip()
    return status.strip(), ""


def policy_key(status: str) -> str:
    """Collapse a raw status into the canonical key used by the policy table."""
    if not status:
        return ""
    head, _ = parse_dynamic(status)
    if _THIN_RE.match(head):
        return "thin"
    low = head.lower()
    if low == "timeout":
        return "browser_timeout"
    if low.endswith("error") and ":" in status and low not in _CATEGORY:
        return "http_error"
    return head


def category(status: str) -> StatusCategory | None:
    key = policy_key(status)
    return _CATEGORY.get(key)


def is_terminal(status: str) -> bool:
    return category(status) == StatusCategory.TERMINAL


# ═══════════════════════════════════════════════════════════════════════════
# 3. Policy / waterfall
# ═══════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class EngineStep:
    """One configured engine invocation."""

    engine: str
    kwargs: dict

    def __hash__(self) -> int:
        return hash((self.engine, tuple(sorted(self.kwargs.items()))))


# The stock waterfall. Changes rarely; swapping a tier (or adding a new engine)
# is an edit here plus an entry in _ENGINE_LOADERS. Everything else stays put.
DEFAULT_ENGINES: tuple[str, ...] = ("urllib", "jina-direct", "jina-browser", "tavily-extract")


def disabled_engines() -> set[str]:
    """Recovery engines to skip in the waterfall, from ``CRAWL_DISABLED_ENGINES`` (comma list — e.g.
    bulk sets ``jina-browser`` to avoid the render tier, and ``tavily-extract`` when there's no key).
    The env var is the GLOBAL default; a pipeline config passes its own set per run via
    ``enrich_batch(disable_engines=…)`` and the two are unioned. The seed engine is never disabled."""
    return {e.strip() for e in os.environ.get("CRAWL_DISABLED_ENGINES", "").split(",") if e.strip()}


def validate_engines(names: Iterable[str]) -> frozenset[str]:
    """Normalize + reject unknown engine names. A typo (`crawl4ia`) must fail HERE,
    at config-parse time, not silently leave the paid tier enabled for a whole run."""
    out = {str(n).strip() for n in names if str(n).strip()}
    unknown = out - known_engines()
    if unknown:
        raise ValueError(f"unknown engine(s): {sorted(unknown)}. "
                         f"Known: {sorted(known_engines())}")
    return frozenset(out)


@dataclass
class Policy:
    """A policy = seed engine + per-status recovery waterfall + cap."""

    name: str
    seed_engine: EngineStep
    recovery: dict[str, list[EngineStep]] = field(default_factory=dict)
    max_attempts: int = 3
    terminal_statuses: set[str] = field(default_factory=set)

    def next_step(
        self,
        last_status: str | None,
        engines_tried: Iterable[str],
        disabled: Iterable[str] = (),
    ) -> EngineStep | None:
        if last_status is None:
            return self.seed_engine
        if is_terminal(last_status) or last_status in self.terminal_statuses:
            return None
        key = policy_key(last_status)
        steps = self.recovery.get(key)
        if not steps:
            return None
        tried = set(engines_tried)
        # per-run set (pipeline config) ∪ global env default
        disabled = set(disabled) | disabled_engines()
        for step in steps:
            if step.engine not in tried and step.engine not in disabled:
                return step
        return None


# The two Jina tiers. `direct` is a plain HTTP fetch from Jina's infra (0.6s median,
# no browser); `browser` is a headless render (3.4s). They are separate policy engines
# so a status can route to exactly the one that fixes it.
_JINA_DIRECT = EngineStep("jina-direct", {"timeout_s": 25})
_JINA_BROWSER = EngineStep("jina-browser", {"timeout_s": 30})
_TAVILY = EngineStep("tavily-extract", {})

DEFAULT_POLICY = Policy(
    name="default",
    max_attempts=3,
    terminal_statuses={"dns_dead", "soft_404_home", "lead_dead",
                       "http_error_404", "exhausted"},
    seed_engine=EngineStep("urllib", {"timeout_s": 12}),
    # Routing is measured, not guessed — 80 domains from the ledger where urllib
    # failed (internal Jina eval, 2026-07-21).
    recovery={
        # ── TRANSPORT failures → jina-direct. These are about OUR TLS stack, IP
        # reputation and redirect handling, not about JavaScript, so rendering is
        # pure waste. Measured recovery by direct alone: ssl_error 77% (27/35),
        # http_error 90% (8/10... 1 needed the browser), timeout 75%, reset 100%.
        "ssl_error":          [_JINA_DIRECT, _JINA_BROWSER],
        "http_error":         [_JINA_DIRECT, _JINA_BROWSER],
        "connection_closed":  [_JINA_DIRECT, _JINA_BROWSER],
        "connection_reset":   [_JINA_DIRECT, _JINA_BROWSER],
        "connection_refused": [_JINA_DIRECT, _JINA_BROWSER],
        "no_result":          [_JINA_DIRECT, _JINA_BROWSER],
        # `timeout` from urllib collapses to this key (see policy_key). Most are a
        # slow TLS handshake, not slow JS — direct first.
        "browser_timeout":    [_JINA_DIRECT, _JINA_BROWSER],
        # ── JS-RENDERED / empty bodies → the browser tier. This is the one case a
        # render genuinely earns its cost: on `empty`, direct recovered 1/8 and the
        # browser 5/8. Same story for the thin_* family.
        "empty":              [_JINA_BROWSER, _TAVILY],
        "thin":               [_JINA_BROWSER, _TAVILY],
        "thin_llm":           [_JINA_BROWSER, _TAVILY],
        "page_failed_llm":    [_JINA_BROWSER, _TAVILY],
        # Wrong content-type from urllib (a PDF/octet-stream homepage): render, then pay.
        "non_html":           [_JINA_BROWSER, _TAVILY],
        # ── DEFENCES. A real browser fingerprint clears some bot walls; the rest we pay for.
        "antibot_blocked":    [_JINA_BROWSER, _TAVILY],
        # MEASURED 2026-09-05 over every ledger: jina-browser 0/168 on bot_check_page, tavily 10/13.
        # A render never clears a bot wall we already hit as a browser UA; skip straight to tavily.
        "bot_check_page":     [_TAVILY],
        "bot_check_home":     [_JINA_BROWSER, _TAVILY],
        # ── crawl4ai's own failure modes. It is off DEFAULT_ENGINES now but stays
        # registered, so a custom policy routing to it still has somewhere to escalate.
        # A wedged browser must go to a DIFFERENT engine — re-running it re-wedges.
        "browser_aborted":    [_JINA_BROWSER, _TAVILY],
        "browser_closed":     [_JINA_BROWSER, _TAVILY],
        "browser_hang":       [_TAVILY],
        # An engine that crashed on a whole batch must not be re-entered.
        "engine_crashed":     [_TAVILY],
        # Jina's own transport failure (not a config error — those abort the run).
        "jina_error":         [_JINA_BROWSER, _TAVILY],
        # 429: we exceeded Jina's 500 RPM. Don't hammer it again this run — fall through
        # to the paid tier, which has its own budget.
        "rate_limited":       [_TAVILY],
        "tavily_error":       [_TAVILY],
    },
)


_POLICIES: dict[str, Policy] = {"default": DEFAULT_POLICY}


def load_policy(name: str = "default") -> Policy:
    if name not in _POLICIES:
        raise ValueError(f"unknown policy: {name!r}. Known: {sorted(_POLICIES)}")
    return _POLICIES[name]


# ═══════════════════════════════════════════════════════════════════════════
# 4. Ledger — JSONL attempt log
# ═══════════════════════════════════════════════════════════════════════════


@dataclass
class Attempt:
    """One crawl attempt for one domain."""

    run_id: str
    started_at: str
    csv: str
    domain: str
    engine: str
    engine_kwargs: dict
    status: str
    duration_s: float
    content_chars: int
    cost_usd: float
    error_msg: str
    attempt_n: int

    def to_dict(self) -> dict:
        return asdict(self)


class Ledger:
    """JSONL-backed per-domain attempt history. Thread-safe append."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch()
        self._lock = threading.Lock()
        self._by_domain: dict[str, list[Attempt]] = {}
        self._loaded = False
        self._unsynced = 0
        self._fsync_every = 25

    def _load(self) -> None:
        if self._loaded:
            return
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    a = Attempt(**json.loads(line))
                except (json.JSONDecodeError, TypeError):
                    continue
                self._by_domain.setdefault(a.domain, []).append(a)
        self._loaded = True

    def append(self, attempt: Attempt) -> None:
        with self._lock:
            self._load()
            self._by_domain.setdefault(attempt.domain, []).append(attempt)
            line = json.dumps(attempt.to_dict(), ensure_ascii=False)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
                self._unsynced += 1
                if self._unsynced >= self._fsync_every:
                    f.flush()
                    os.fsync(f.fileno())
                    self._unsynced = 0

    def attempts_for(self, domain: str) -> list[Attempt]:
        with self._lock:
            self._load()
            return list(self._by_domain.get(domain, ()))

    def all_attempts(self) -> list[Attempt]:
        with self._lock:
            self._load()
            return [a for attempts in self._by_domain.values() for a in attempts]

    def engines_tried(self, domain: str) -> set[str]:
        with self._lock:
            self._load()
            return {a.engine for a in self._by_domain.get(domain, ())}

    def attempt_count(self, domain: str) -> int:
        with self._lock:
            self._load()
            return len(self._by_domain.get(domain, ()))

    def last_status(self, domain: str) -> str | None:
        with self._lock:
            self._load()
            attempts = self._by_domain.get(domain, ())
            return attempts[-1].status if attempts else None

    def terminal_status_for(self, domain: str) -> str | None:
        last = self.last_status(domain)
        if last is None:
            return None
        return last if is_terminal(last) else None

    @staticmethod
    def path_for_csv(csv_path: Path,
                     log_root: Path = Path("logs/crawl")) -> Path:
        # Keyed by the run FOLDER + file name. Keyed by the name alone, every `domains.csv` in every batch shared one
        # ledger, and a site that failed once (a JS shell, a bad first fetch) was terminal for every later batch:
        # MEASURED 2026-10-02, 113 travel-agency domains skipped in 0.8 s; a fresh ledger crawled 9 of them to 108 people.
        csv_path = Path(csv_path)
        return log_root / f"{csv_path.parent.name}__{csv_path.stem}.jsonl"


# ═══════════════════════════════════════════════════════════════════════════
# 5. Orchestrator — streaming per-domain waterfall
# ═══════════════════════════════════════════════════════════════════════════


LLM_FAILURE_SENTINELS: dict[str, str] = {
    "page too thin for description": "thin_llm",
    "page crawl failed": "page_failed_llm",
    "lead is dead": "lead_dead",
}


def _lead_dead(reason: str) -> str:
    """`lead_dead`, with a trimmed reason tail when one is given."""
    reason = (reason or "").strip()
    return f"lead_dead: {reason}"[:160] if reason else "lead_dead"


def llm_failure_status(value: str) -> str:
    """Return matching crawl_status for a prose LLM sentinel, or '' if none."""
    if not value:
        return ""
    head = value.strip().lower()[:80]
    for sentinel, status in LLM_FAILURE_SENTINELS.items():
        if head.startswith(sentinel):
            if status == "lead_dead":
                return _lead_dead(value.strip()[len("Lead is dead"):].lstrip(": "))
            return status
    return ""


# Structured-prompt verdict → crawl_status. The `status` token vocabulary here
# is the contract of the structured page-summary prompt (real|thin|error|dead;
# see your own page-summary prompt). real → ok; thin/error →
# recoverable (re-crawl with a stronger engine); dead → terminal lead_dead.
LLM_STATUS_MAP: dict[str, str] = {
    "thin": "thin_llm",
    "error": "page_failed_llm",
    "dead": "lead_dead",
}


def structured_failure_status(output: dict) -> str:
    """For a structured prompt (has a `status` key), return the crawl_status for
    a non-`real` verdict, or '' when real/absent. `dead` carries the reason."""
    if "status" not in output:
        return ""
    status = str(output.get("status", "")).strip().lower()
    if not status or status == "real":
        return ""
    mapped = LLM_STATUS_MAP.get(status)
    if mapped is None:
        # Unknown token (prompt drift): don't silently treat as real — surface it.
        logger.warning("unknown LLM status %r — treating page as real (no gate)", status)
        return ""
    if mapped == "lead_dead":
        return _lead_dead(str(output.get("reason", "")))
    return mapped


def llm_output_status(output: dict) -> tuple[str, str]:
    """Map an LLM output dict to (crawl_status, display_value); '' status = ok.

    Single seam over both prompt shapes: a structured prompt (a `status` output
    column) uses the verdict field; otherwise the prose-sentinel matcher scans
    the values. The orchestrator routes through this and never inspects the
    output shape itself.
    """
    if "status" in output:
        sentinel = structured_failure_status(output)
        value = str(output.get("reason") or output.get("status")) if sentinel else ""
        return sentinel, value
    for value in output.values():
        sentinel = llm_failure_status(str(value))
        if sentinel:
            return sentinel, str(value)
    return "", ""


@dataclass
class DomainResult:
    """Final outcome for one domain after the orchestrator stops."""

    domain: str
    final_status: str
    content: str | None
    llm_output: dict[str, str]
    engines_tried: list[str]
    attempts: int
    total_cost_usd: float


# Every engine the waterfall KNOWS. Adding one = one entry here (+ its name in
# DEFAULT_ENGINES if it should be part of the stock waterfall). Old engines stay
# registered and callable by a custom policy even once they leave the default set.
_ENGINE_LOADERS: dict[str, Callable[[], Any]] = {
    "urllib":          lambda: import_module("site_crawler.engines.urllib_engine"),
    "jina-direct":     lambda: import_module("site_crawler.engines.jina"),
    "jina-browser":    lambda: import_module("site_crawler.engines.jina"),
    "tavily-extract":  lambda: import_module("site_crawler.engines.tavily"),
    "tavily-mapscrap": lambda: import_module("site_crawler.engines.tavily"),
}


def known_engines() -> frozenset[str]:
    """Every registered engine name — the validation target for `disable_engines`."""
    return frozenset(_ENGINE_LOADERS)


def _load_engine(name: str):
    """Lazy import an engine module by registry name."""
    loader = _ENGINE_LOADERS.get(name)
    if loader is None:
        raise ValueError(f"unknown engine: {name}. Known: {sorted(_ENGINE_LOADERS)}")
    return loader()


def _engine_call_kwargs(name: str, kwargs: dict) -> dict:
    out = dict(kwargs)
    if name == "tavily-extract":
        out.setdefault("mode", "extract")
    if name == "tavily-mapscrap":
        out.setdefault("mode", "mapscrap")
    if name == "jina-direct":
        out.setdefault("mode", "direct")
    if name == "jina-browser":
        out.setdefault("mode", "browser")
    return out


def make_run_id() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{ts}_{secrets.token_hex(2)}"


def _merged_or_status(dc: DomainCrawl) -> tuple[str, str]:
    if dc.error:
        return "", dc.error
    reason = home_failure_reason(dc.home)
    if reason:
        return "", reason
    merged = merge_homepage_about(
        dc.home.content,
        dc.about.content if dc.about else "",
        home_url=dc.home.url,
        about_url=dc.about.url if dc.about else "",
    )
    if len(merged) < 500:
        return "", f"thin_{len(merged)}c"
    return merged, ""


# Which engines hand back something extractable, and in what shape. urllib keeps
# raw HTML on the result; jina and tavily return markdown, which still carries
# links, mailto:, tel: and the people layout — just no <script> JSON-LD.
_ENGINE_FORMATS = {"urllib": "html", "jina": "markdown", "tavily": "markdown"}


def engine_format(engine: str) -> str:
    """Extraction format for an engine name ('jina-browser' → 'markdown')."""
    name = (engine or "").split("-")[0].lower()
    return _ENGINE_FORMATS.get(name, "text")


def result_format(r: CrawlResult) -> str:
    """The format of ONE result: its own ``fmt`` if it set one, else its engine's default.

    The engine is no longer the whole story — jina returns markdown for the pages whose text
    becomes ``page_summary`` and raw html for the find-people pages whose text is discarded
    (MEASURED 2026-09-05: html gives +44% emails / +63% socials and carries the JSON-LD that
    markdown drops, at 83× the tokens — worth it only where the text is thrown away anyway).
    See PLAYBOOK.md §X-Return-Format.
    """
    return r.fmt or engine_format(r.engine)


def _extract_result(r: CrawlResult, base: str) -> dict:
    """``extract`` over whatever the engine handed us: urllib carries raw HTML on ``.html``,
    jina/tavily markdown on ``.content``. Memoised in page_record, so repeat calls are free.

    A jina result asked for both formats carries BOTH — extract from each and union, the
    same way ``add_page`` builds the stored entry, so the early-stop check and the record
    agree. MEASURED 2026-09-05: neither format is a superset (socials md 20, html 23,
    union 37)."""
    fmt = result_format(r)
    primary = extract(r.html if fmt == "html" else r.content, base, fmt)
    if r.html and fmt != "html" and (r.content or "").strip():
        merged = {k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
                  for k, v in extract(r.html, base, "html").items()}
        merge_evidence(merged, primary)
        return merged
    return primary


def pooled_people(results: Iterable[CrawlResult | None], base: str) -> list[dict]:
    """People across several pages, personal emails attached ACROSS those pages — the
    same view ``_rollup`` takes of the record, so the early stop and the record agree."""
    people: list[dict] = []
    emails: list[str] = []
    for r in results:
        if r is None or not r.success:
            continue
        got = _extract_result(r, base)
        people += got["people"]
        emails += [e for e in got["emails"] if e not in emails and not is_generic_inbox(e)]
    people = merge_people(people)
    _attach_emails(people, emails)
    return people


def people_satisfied(people: list[dict]) -> bool:
    """The early stop: one COMPLETE contact (name + title + email), else PEOPLE_ENOUGH
    named. Reads ``name`` (per-page evidence) or ``first_name`` (a rolled-up record)."""
    named = [p for p in people if (p.get("first_name") or p.get("name") or "").strip()]
    return (len(named) >= PEOPLE_ENOUGH
            or any(p.get("title") and p.get("email") for p in named))


def in_page_group(url: str, paths: list[str]) -> bool:
    """'/meet-the-team/' belongs to the team group: every token of a group path must
    prefix a token of the URL path ('contact' ⊂ 'contacts', 'about-us' ⊂ '/about-us/').
    A nav link is SHORT — a blog slug like /10-tips-getting-travel-photos-no-people/
    is never a team page, however many group words it carries."""
    toks = [t for t in re.split(r"[^a-z0-9]+", urlparse(url).path.lower()) if t]
    if len(toks) > 4:
        return False
    for path in paths:
        want = [p for p in re.split(r"[^a-z0-9]+", path.lower()) if p]
        if want and all(any(t.startswith(p) for t in toks) for p in want):
            return True
    return False


# A people-crawl fetch that fails like THIS says the host is slow or shut, not that the
# page is missing — every further guess would just burn another timeout.
TRANSPORT_ERRORS = frozenset({"timeout", "connection_refused", "connection_reset",
                              "connection_closed", "ssl_error", "dns_dead"})


def _host(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def same_host(url: str, base: str) -> bool:
    return _host(url) == _host(base)


def page_links(result: CrawlResult, base: str) -> list[str]:
    """The links a fetched page offers, whatever the engine handed us — the reason the
    people crawl is not urllib-only: ``X-Retain-Links: all`` means jina's markdown already
    lists the anchors, so discovery costs no extra request there either."""
    return _extract_result(result, base)["links"]


def find_people(dc: DomainCrawl, groups: list[tuple[str, list[str]]], tried: list[str],
                *, fetch: Callable[[str], CrawlResult], budget: int, t0: float) -> None:
    """Open the pages people live on (team/contact) for the JSON record, within
    ``budget`` extra fetches. ENGINE-AGNOSTIC: ``fetch`` is the caller's one-URL fetcher.

    Seeded from home+about already in hand, so a domain whose homepage names a complete
    contact costs ZERO extra fetches. Per group: the links the homepage actually offers
    (up to the budget), then ONE blind guess — the group's first path; ONE viable page
    per group; stop as soon as `people_satisfied`, or on the first transport error (a
    host that times out on /team times out on /contact too). URLs the about loop already
    tried are skipped for free. The text of these pages is never kept —
    `record_from_crawl` files them under website.scanned.

    MEASURED 2026-09-04 (a Google-Maps travel-agency list, 73 records, urllib): 19 discovered links → 18
    viable (95%); 309 blind guesses → 9 (3%), and every guess hit was a group's FIRST
    path (about 4, about-us 2, contact 2, team 1 — meet-the-team/staff/leadership/
    people/our-people/advisors: 0 in ~250 tries). The all-guesses version cost 4.5 extra
    fetches per domain and one domain 215s. That 95%-vs-3% split is why a PAID engine can
    afford this at all: on a billed tier the caller passes a smaller ``budget``, and the
    discovered links — the ones that actually pay — are tried before any guess.
    """
    base = dc.base
    have: list[CrawlResult] = [dc.home] + ([dc.about] if dc.about else [])
    seen = {u.rstrip("/") for u in (dc.home.url, *tried)}
    hit = {g: r.url for g, paths in groups for r in have if in_page_group(r.url, paths)}
    links = [u for u in page_links(dc.home, base) if same_host(u, base)]
    extra: list[str] = []
    nbytes = sum(len(r.html or r.content) for r in have)
    bail = False
    for g, paths in groups:
        if bail or people_satisfied(pooled_people(have, base)):
            break
        if g in hit:
            continue
        cands = [u for u in links if in_page_group(u, paths)] + [f"{base}/{paths[0]}"]
        for url in cands:
            if url.rstrip("/") in seen:
                continue
            if len(extra) >= budget:
                bail = True
                break
            seen.add(url.rstrip("/"))
            extra.append(url)
            cand = fetch(url)
            nbytes += len(cand.html or cand.content)
            if (cand.error or "").split(":", 1)[0] in TRANSPORT_ERRORS:
                bail = True
                break
            if is_viable_about(dc.home, cand):
                dc.extra.append(cand)
                have.append(cand)
                hit[g] = url
                break
    dc.stats = {"fetched": [dc.home.url, *tried, *extra], "extra": extra, "groups": hit,
                "satisfied": people_satisfied(pooled_people(have, base)),
                "secs": round(time.time() - t0, 2), "bytes": nbytes}


_SKIP_EXT = re.compile(r"\.(?:pdf|jpe?g|png|gif|svg|webp|zip|docx?|xlsx?|pptx?|mp[34]|mov|css|js|xml|ics)$", re.I)


def more_pages(dc: DomainCrawl, n: int, *, fetch: Callable[[str], CrawlResult]) -> None:
    """Follow up to ``n`` of the homepage's own links (in page order, so the nav comes first) and
    keep every viable page's TEXT in ``dc.more``. ENGINE-AGNOSTIC like ``find_people``: ``fetch`` is
    the caller's one-URL fetcher. Skips pages already fetched, files (pdf/images/…), other hosts and
    deep paths (> 4 segments: blog posts, not site sections). Stops on the first transport error.

    ponytail: one hop from the homepage only, ~n fetches max. A full-site spider (sitemap.xml,
    depth > 1) is the upgrade path if one hop proves too shallow."""
    if n <= 0:
        return
    base = dc.base
    have = [dc.home] + ([dc.about] if dc.about else []) + list(dc.extra)
    seen = {r.url.rstrip("/") for r in have} | {u.rstrip("/") for u in dc.stats.get("fetched", [])}
    seen.add(base.rstrip("/"))
    picked: list[str] = []
    for u in page_links(dc.home, base):
        u = u.split("#", 1)[0].split("?", 1)[0].rstrip("/")
        path = urlparse(u).path
        if (not u or u in seen or not same_host(u, base) or _SKIP_EXT.search(path)
                or len([t for t in path.split("/") if t]) > 4):
            continue
        seen.add(u)
        picked.append(u)
        if len(picked) >= n:
            break
    for u in picked:
        cand = fetch(u)
        if (cand.error or "").split(":", 1)[0] in TRANSPORT_ERRORS:
            break
        if not cand.error and (cand.content or "").strip() and not is_bot_check(cand.content):
            dc.more.append(cand)


def redirect_host(domain: str, final_url: str) -> str:
    """The host a homepage fetch landed on when it is ANOTHER site, else "".

    www, a subdomain of the same domain and the same host over http/https are not a move. A rename
    (old brand → new brand) and an acquisition (redirect to the buyer) look identical here, so this is
    a TAG for the filter/judges, never a park."""
    host = urlparse(final_url).netloc.lower().split(":")[0].removeprefix("www.") if final_url else ""
    own = domain.lower().removeprefix("www.")
    if not host or host == own or host.endswith("." + own) or own.endswith("." + host):
        return ""
    return host


def record_from_crawl(domain: str, dc: DomainCrawl) -> dict:
    """DomainCrawl → JSON record. Pages keyed by path, extraction from raw HTML.

    ``strip_shared_chrome`` is still applied to the homepage so the text handed to
    the LLM stays identical to what the old merged .md carried — remove it here when
    merge_homepage_about goes, not before, or every page_summary shifts at once.

    ``dc.extra`` (the people crawl's team/contact pages) and ``dc.more`` (``--pages N``) are
    filed with their text KEPT, so the cache holds every page fetched (for an LLM pass later).
    """
    rec = new_record(domain)
    about_text = dc.about.content if dc.about else ""
    home_text = strip_shared_chrome(dc.home.content, about_text)
    add_page(rec, dc.home.url, text=home_text, html=dc.home.html,
             fmt=result_format(dc.home), status=dc.home.status_code,
             engine=dc.home.engine, key="home", description=dc.home.description,
             company_name=dc.home.company_name)
    moved = redirect_host(domain, getattr(dc.home, "final_url", ""))
    if moved:
        rec["website"]["redirected_to"] = moved
    if dc.about and (dc.about.content or "").strip():
        add_page(rec, dc.about.url, text=about_text, html=dc.about.html,
                 fmt=result_format(dc.about), status=dc.about.status_code,
                 engine=dc.about.engine, description=dc.about.description,
                 company_name=dc.about.company_name)
    for r in [*dc.extra, *dc.more]:
        add_page(rec, r.url, text=r.content, html=r.html, fmt=result_format(r),
                 status=r.status_code, engine=r.engine,
                 description=r.description, company_name=r.company_name)
    if dc.stats:
        rec["website"]["crawl"] = dict(dc.stats)
    return rec


@dataclass
class _DomainState:
    """Per-domain state tracked by the batch orchestrator across rounds."""

    domain: str
    engines_tried: list[str]
    last_status: str | None
    last_merged: str | None
    attempts: int
    prior_attempts: int
    total_cost: float
    llm_output: dict


def _initial_state(domain: str, ledger: Ledger) -> _DomainState | DomainResult:
    last_status = ledger.last_status(domain)
    if last_status is not None and is_terminal(last_status):
        return DomainResult(
            domain=domain, final_status=last_status, content=None,
            llm_output={}, engines_tried=[], attempts=0, total_cost_usd=0.0,
        )
    if last_status == "ok":
        last_status = None
    return _DomainState(
        domain=domain, engines_tried=[], last_status=last_status,
        last_merged=None, attempts=0,
        prior_attempts=ledger.attempt_count(domain),
        total_cost=0.0, llm_output={},
    )


def _finalize(state: _DomainState) -> DomainResult:
    final_status = state.last_status or ""
    if (final_status
            and not is_terminal(final_status)
            and len(state.engines_tried) > 1):
        final_status = f"exhausted: {final_status}"
    return DomainResult(
        domain=state.domain,
        final_status=final_status if not state.llm_output else "",
        content=state.last_merged,
        llm_output=state.llm_output,
        engines_tried=state.engines_tried,
        attempts=state.attempts,
        total_cost_usd=state.total_cost,
    )


def enrich_batch(  # pylint: disable=too-many-arguments,too-many-locals,too-many-branches,too-many-statements
    domains: list[str],
    *,
    policy: Policy,
    ledger: Ledger,
    run_id: str,
    csv_path: Path,
    niche: str,
    timeout_s: int = 12,
    workers: int = 6,
    about_paths: list[str] | None = None,
    disable_engines: Iterable[str] | None = None,
    people_groups: list[tuple[str, list[str]]] | None = None,
    extra_pages: int = 0,
    llm_call_for: Callable[[str], Callable[[str], dict[str, str]] | None] | None = None,
    cache_root: Path = Path("cache"),
    on_result: Callable[[DomainResult], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_progress: Callable[[str, dict], None] | None = None,
) -> dict[str, DomainResult]:
    """Streaming per-domain waterfall.

    One thread pool per engine (sized by the step's ``workers``, else the engine's
    ``DEFAULT_WORKERS``, else ``workers``); a domain is handed to its next engine the
    moment an attempt finishes, so no tier ever waits for a whole round. It used to be
    round-batched (a crawl4ai-era design: one engine call per round for all its domains),
    which let ONE host hanging 150 s on a browser render hold every other domain's next
    tier — MEASURED 2026-09-05 on 200 domains: rounds 5.70 min, no barrier ≈ 3.0 min,
    same reach. Engines expose ``crawl_one`` (urllib, jina — returning ``(dc, units)``
    when billed, and ``log_cost`` for the one ledger row per run); a batch-only engine
    (tavily, crawl4ai) is called as a batch of one.

    ``about_paths`` are the page paths crawled beyond the homepage; ``None``
    keeps the default about/team set (``ABOUT_PATH_CANDIDATES``).

    ``disable_engines`` drops recovery tiers for THIS run (the seed engine is never
    dropped) — e.g. ``["jina-browser", "tavily-extract"]`` for a fast cheap-only pass,
    leaving the failures in the ledger for a later recovery run. Unioned with the
    global ``CRAWL_DISABLED_ENGINES`` env var.

    ``extra_pages`` > 0 also follows that many of the homepage's own links and keeps their text
    (``more_pages``). Same engines as ``people_groups``; tavily returns the homepage only.

    ``people_groups`` (non-``None`` = the --find-people flag is ON; see
    ``people_groups_from``) makes the seed engine also open the team/contact pages for
    the JSON record. Handed only to engines that declare ``SUPPORTS_FIND_PEOPLE``.
    """
    about_paths = list(about_paths) if about_paths else list(ABOUT_PATH_CANDIDATES)
    disabled = validate_engines(disable_engines or ())
    finalized: dict[str, DomainResult] = {}
    states: dict[str, _DomainState] = {}

    for d in domains:
        st = _initial_state(d, ledger)
        if isinstance(st, DomainResult):
            finalized[d] = st
            if on_result is not None:
                on_result(st)
        else:
            states[d] = st

    pools: dict[str, ThreadPoolExecutor] = {}
    engines: dict[str, Any] = {}       # engine name → module, loaded once per run
    counters: dict[str, dict] = {}     # engine → dispatched / done / ok / failed / secs
    units: dict[str, int] = {}         # engine → billed units (engines whose crawl_one returns (dc, n))
    lock = threading.Lock()
    cv = threading.Condition(lock)
    live = {"inflight": len(states), "stopped": False}
    abort: list[BaseException] = []

    def _engine(name: str):
        if name not in engines:
            engines[name] = _load_engine(name)
        return engines[name]

    def _pool(step: EngineStep) -> ThreadPoolExecutor:          # call under `lock`
        pool = pools.get(step.engine)
        if pool is None:
            engine = _engine(step.engine)
            # A step without an explicit count runs at the ENGINE's measured default (jina 32),
            # else the caller's `workers`. Before 2026-09-05 the caller's value (runner default
            # 10) silently overrode jina.DEFAULT_WORKERS=32 in every waterfall run.
            n = int(step.kwargs.get("workers") or getattr(engine, "DEFAULT_WORKERS", None) or workers)
            pool = pools[step.engine] = ThreadPoolExecutor(
                max_workers=max(1, n), thread_name_prefix=f"crawl-{step.engine}")
            counters[step.engine] = {"n": 0, "done": 0, "ok": 0, "failed": 0, "secs": 0.0}
            if on_progress is not None and step == policy.seed_engine:
                on_progress("batch_start", {
                    "round": 1, "engine": step.engine, "n_domains": len(states),
                    "kwargs": {**step.kwargs, "workers": n, "timeout_s": step.kwargs.get("timeout_s", timeout_s)},
                })
        return pool

    def _attempt(domain: str, step: EngineStep) -> tuple[DomainCrawl | None, float]:
        engine = _engine(step.engine)
        kw = _engine_call_kwargs(step.engine, step.kwargs)
        kw.pop("workers", None)
        kw.setdefault("timeout_s", timeout_s)
        # The flag, not the engine name, is the gate: urllib + jina declare
        # SUPPORTS_FIND_PEOPLE; tavily/crawl4ai do not (keyword-only params, no
        # **kwargs — an unconditional kwarg is a TypeError there). Why jina runs it
        # too: PLAYBOOK.md §"Known ceilings"; evidence in an internal run log.
        if people_groups is not None and getattr(engine, "SUPPORTS_FIND_PEOPLE", False):
            kw["people_groups"] = people_groups
        if extra_pages and getattr(engine, "SUPPORTS_FIND_PEOPLE", False):
            kw["extra_pages"] = extra_pages     # same engines: a one-URL fetcher + link discovery
        base = normalize_base(domain)
        t0 = time.time()
        one = getattr(engine, "crawl_one", None)
        if one is not None:
            out = one(base, about_paths, **kw)
            dc, n_units = out if isinstance(out, tuple) else (out, 0)
        else:                                   # batch-only engine: a batch of one
            dc, n_units = engine.crawl_domains([base], about_paths, workers=1, **kw).get(base), 0
        if n_units:
            with lock:
                units[step.engine] = units.get(step.engine, 0) + int(n_units)
        return dc, time.time() - t0

    def _finish(domain: str, final: DomainResult | None) -> None:
        """The domain leaves the run. ``None`` = untouched, left for --resume."""
        with cv:
            if final is not None:
                finalized[domain] = final
            live["inflight"] -= 1
            cv.notify_all()
        if final is not None and on_result is not None:
            on_result(final)

    def _dispatch(domain: str) -> None:
        st = states[domain]
        if live["stopped"] or (should_stop is not None and should_stop()):
            live["stopped"] = True
            _finish(domain, _finalize(st) if st.attempts else None)
            return
        if st.attempts >= policy.max_attempts:
            _finish(domain, _finalize(st))
            return
        step = policy.next_step(st.last_status,
                                set(st.engines_tried) | ledger.engines_tried(domain),
                                disabled)
        if step is None:
            _finish(domain, _finalize(st))
            return
        started_iso = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        with lock:
            pool = _pool(step)
            counters[step.engine]["n"] += 1
            try:
                fut: Future | None = pool.submit(_attempt, domain, step)
            except RuntimeError:                # pool already shut down by a stop
                fut = None
        if fut is None:
            _finish(domain, _finalize(st) if st.attempts else None)
            return
        fut.add_done_callback(
            lambda f, _d=domain, _s=step, _i=started_iso: _on_done(f, _d, _s, _i))

    def _on_done(fut: Future, domain: str, step: EngineStep, started_iso: str) -> None:
        if abort:
            return
        st = states[domain]
        if fut.cancelled():                     # a stop cancelled it before it started
            _finish(domain, _finalize(st) if st.attempts else None)
            return
        try:
            dc, elapsed = fut.result()
        except EngineConfigError as exc:
            # A misconfigured engine (bad key / no credits) can never succeed, and
            # laundering it into `engine_crashed` would escalate every domain into
            # the NEXT paid tier — turning one fixable problem into a whole run of
            # empty descriptions plus a tavily bill. Abort; --resume continues after
            # the fix. (BaseException, so the broad `except` below can't shadow it.)
            with cv:
                abort.append(exc)
                cv.notify_all()
            return
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("Engine %s crashed on %s: %s", step.engine, domain, exc)
            st.engines_tried.append(step.engine)
            st.attempts += 1
            st.last_status = f"engine_crashed: {type(exc).__name__}"
            _dispatch(domain)
            return
        try:
            _settle(domain, step, dc, elapsed, started_iso)
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("Bookkeeping failed on %s: %s", domain, exc)   # never hang the run
            _finish(domain, _finalize(st))

    def _settle(domain: str, step: EngineStep, dc: DomainCrawl | None,
                elapsed: float, started_iso: str) -> None:
        st = states[domain]
        base = normalize_base(domain)
        if dc is None:
            dc = DomainCrawl(
                base=base,
                home=CrawlResult(
                    url=base, success=False, content="", status_code=None,
                    error="no_result", bot_blocked=False,
                    elapsed_s=elapsed, engine=step.engine,
                ),
                about=None, error="no_result",
            )
        merged, status = _merged_or_status(dc)
        st.engines_tried.append(step.engine)
        st.attempts += 1
        content_chars = len(merged)
        error_msg = "" if not status else (dc.home.error or status)[:240]
        # True per-domain crawl time for this engine — the engine records it on the
        # home result. Fall back to the attempt's wall time when an engine didn't time itself.
        crawl_secs = dc.home.elapsed_s or elapsed
        with lock:
            c = counters[step.engine]
            c["done"] += 1
            c["ok" if content_chars > 0 else "failed"] += 1
            c["secs"] += crawl_secs
            i, total = c["done"], c["n"]
        if on_progress is not None:
            on_progress("crawl_done", {"engine": step.engine, "domain": base, "i": i, "total": total})
        ledger.append(Attempt(
            run_id=run_id, started_at=started_iso, csv=str(csv_path),
            domain=domain, engine=step.engine, engine_kwargs=step.kwargs,
            status=status if status else "ok",
            duration_s=round(crawl_secs, 2),
            content_chars=content_chars, cost_usd=0.0,
            error_msg=error_msg, attempt_n=st.prior_attempts + st.attempts,
        ))

        if status:
            st.last_status = status
            if is_terminal(status):
                _finish(domain, _finalize(st))
            else:
                _dispatch(domain)               # straight to the next tier, no barrier
            return

        write_record(record_path(niche, domain, cache_root=cache_root),
                     record_from_crawl(domain, dc))
        st.last_merged = merged

        llm_call = llm_call_for(domain) if llm_call_for else None
        if llm_call is None:
            st.last_status = None
            _finish(domain, DomainResult(
                domain=domain, final_status="", content=merged,
                llm_output={}, engines_tried=st.engines_tried,
                attempts=st.attempts, total_cost_usd=st.total_cost))
            return

        try:
            output = llm_call(merged)
        except Exception as exc:  # pylint: disable=broad-except
            sentinel_status = (f"prompt_err: {type(exc).__name__}: "
                               f"{str(exc)[:120]}")
            ledger.append(Attempt(
                run_id=run_id, started_at=started_iso,
                csv=str(csv_path), domain=domain, engine="llm",
                engine_kwargs={}, status=sentinel_status,
                duration_s=0.0, content_chars=content_chars,
                cost_usd=0.0, error_msg=str(exc)[:240],
                attempt_n=st.prior_attempts + st.attempts,
            ))
            _finish(domain, DomainResult(
                domain=domain, final_status=sentinel_status, content=merged,
                llm_output={}, engines_tried=st.engines_tried,
                attempts=st.attempts, total_cost_usd=st.total_cost))
            return

        sentinel, sentinel_value = llm_output_status(output)
        if sentinel:
            ledger.append(Attempt(
                run_id=run_id, started_at=started_iso,
                csv=str(csv_path), domain=domain, engine="llm",
                engine_kwargs={}, status=sentinel, duration_s=0.0,
                content_chars=content_chars, cost_usd=0.0,
                error_msg=sentinel_value[:240],
                attempt_n=st.prior_attempts + st.attempts,
            ))
            st.last_status = sentinel
            if is_terminal(sentinel):
                _finish(domain, DomainResult(
                    domain=domain, final_status=sentinel, content=merged,
                    llm_output={}, engines_tried=st.engines_tried,
                    attempts=st.attempts, total_cost_usd=st.total_cost))
            else:
                _dispatch(domain)               # e.g. thin_llm → the browser tier
            return
        st.llm_output = output
        _finish(domain, DomainResult(
            domain=domain, final_status="", content=merged,
            llm_output=output, engines_tried=st.engines_tried,
            attempts=st.attempts, total_cost_usd=st.total_cost))

    try:
        for d in list(states):
            _dispatch(d)
        with cv:
            while live["inflight"] > 0 and not abort:
                cv.wait(0.5)
                if not live["stopped"] and should_stop is not None and should_stop():
                    live["stopped"] = True
                    break
        if live["stopped"] or abort:
            # Queued-but-not-started attempts are cancelled (their domains stay untouched
            # for --resume); attempts already running finish and settle normally.
            for pool in pools.values():
                pool.shutdown(wait=False, cancel_futures=True)
        with cv:
            while live["inflight"] > 0 and not abort:
                cv.wait(0.5)
    finally:
        for pool in pools.values():
            pool.shutdown(wait=not abort, cancel_futures=True)
        # One cost row per billed engine per run, even for an aborted run — it still spent.
        for name, n in units.items():
            log_cost = getattr(_engine(name), "log_cost", None)
            if log_cost is not None:
                log_cost(_engine_call_kwargs(name, {}).get("mode", ""), n, counters[name]["n"])
    if abort:
        raise abort[0]
    if on_progress is not None:
        for name, c in counters.items():
            on_progress("batch_done", {
                "engine": name, "round": 1, "ok": c["ok"], "failed": c["failed"],
                "avg_secs": c["secs"] / max(1, c["done"]),
            })
    return finalized


# ═══════════════════════════════════════════════════════════════════════════
# 6. Engine-economics report (cumulative, over the ledger)
# ═══════════════════════════════════════════════════════════════════════════


def engine_report(ledger: Ledger) -> str:
    """Per-engine reach / win / win% / latency over ALL attempts in the ledger.

    Answers the question a single run can't: is each engine earning its place in
    the waterfall? An engine "won" an attempt when its crawl returned `ok`.
    Aggregates the existing per-attempt ledger — no separate log. Paid-engine
    dollar cost is tracked separately in `logs/costs-api.csv` (keyed by
    stage), not here.
    """
    attempts = ledger.all_attempts()
    if not attempts:
        return f"Engine report: ledger empty ({ledger.path})"

    reached: dict[str, int] = {}
    won: dict[str, int] = {}
    lat: dict[str, list[float]] = {}
    for a in attempts:
        reached[a.engine] = reached.get(a.engine, 0) + 1
        lat.setdefault(a.engine, []).append(a.duration_s)
        if a.status == "ok":
            won[a.engine] = won.get(a.engine, 0) + 1

    # Stable order: waterfall first, then anything else (e.g. "llm") seen.
    order = ["urllib", "jina-direct", "jina-browser", "tavily-extract",
             "tavily-mapscrap", "crawl4ai", "apify"]
    engines = [e for e in order if e in reached] + sorted(
        e for e in reached if e not in order)
    runs = len({a.run_id for a in attempts})

    lines = [
        f"ENGINE REPORT — {len(attempts)} attempts over {runs} run(s)",
        f"ledger: {ledger.path}",
        "",
        f"{'engine':<18}{'reached':>9}{'won':>7}{'win%':>7}{'med_s':>8}{'p90_s':>8}",
    ]
    for e in engines:
        samples = sorted(lat.get(e, [0.0]))
        med = statistics.median(samples) if samples else 0.0
        p90 = samples[int(0.9 * (len(samples) - 1))] if samples else 0.0
        rch, wn = reached[e], won.get(e, 0)
        pct = 100.0 * wn / rch if rch else 0.0
        lines.append(f"{e:<18}{rch:>9}{wn:>7}{pct:>6.0f}%{med:>8.2f}{p90:>8.2f}")
    lines.append("")
    lines.append("paid-engine $ → logs/costs-api.csv (by stage)")
    return "\n".join(lines)
