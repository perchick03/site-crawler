"""The JSON page cache — one record per domain, pages keyed by path.

Replaces the flat ``<domain>.md`` blob. The file extension IS the provenance marker:

    <domain>.md    — legacy. Text only, hrefs already destroyed by strip_html.
    <domain>.json  — new. Text PLUS whatever we could extract before stripping.

So a ``.md`` on disk means "old, never extracted" and needs no field to say so.
Old files are never rewritten or migrated — ``read_cache`` reads both.

Shape (schema 3 — people-first; the per-page evidence sits under ``website``)::

    {"schema": 3, "domain": "acme.com", "fetched_at": "...",
     "people": [{"first_name", "last_name", "email", "title", "linkedin",
                 "source", "info", "found_on"}],            # always all 8 keys, "" if unknown
     "company_details": {"emails": [...general-purpose only...], "phone": "...",
                         "address": {...}, "social_media": {"company_linkedin", ...},
                         "company_name": "...", "business_type": "...",
                         "description": "..."},                    # the site's own SEO line
     "website": {"pages":   {"home": {url, status, engine, extracted_from, text, emails,
                                      socials, linkedins, links, phones, address,
                                      company_name, business_type, description, people},
                             "about-us": {...}},
                 "scanned": [ ...the same entries minus ``text`` (team/contact pages)... ],
                 "crawl":   {fetched, extra, groups, satisfied, secs, bytes}}}

``website.crawl`` is present IFF the find-people leg ran — ``record_from_crawl`` writes it from
``dc.stats``, which only ``core.find_people`` assigns (whichever engine ran the leg: urllib, or
jina since 2026-09-05). So it, and not ``scanned``, is the marker for "did we look for people on
this domain": ``scanned`` stays
empty whenever the leg ran and the homepage linked no team/contact page, which is the majority
case (MEASURED 2026-09-05, a travel-agency list's 9,318-domain worklist: ``crawl`` present on 7,109, ``scanned``
non-empty on 3,954). Its ``satisfied`` key is the leg's own early stop (``people_satisfied``) and
was true on only 514 of those 7,109 — "the leg ran" and "the leg worked" are different questions.

THE FINDER CONTRACT (the finder contract) — this record is one of the
per-domain caches that pipeline D writes and pipeline P's ``people_from_cache`` compiles:

  - ONE record per domain, cache-on-miss: a domain with a record costs $0 and is not re-fetched;
    re-fetch is an explicit ``refresh``-style param, never the default.
  - ``<cache>/<project>/<source>/<domain>.json`` — ``pages/`` is this record; every other finder
    (``people/`` = serper) writes the same ``people[]`` shape, the 8 ``_PERSON_KEYS`` above, every
    value a ``str`` (the serper sidecar predates the rule and carries ``full_name``; the compile
    splits it — no fourth shape).
  - The finder stamps ``<source>_people: n`` on the DOMAIN row; it never appends rows, never parks.
  - It grounds what it claims (an email only if seen verbatim, a title only if grounded) and its
    output is deterministic for a given record — ``row_uid`` in pipeline P is a hash of the
    compiled row, so a wobbling record re-identifies a person on every run.
  - READERS USE ``people(record)`` AND NOTHING ELSE: never ``record["people"]`` and never the
    nested ``website.pages[].people`` / ``website.scanned[].people`` evidence, which carries
    ``name`` (no ``first_name``) — a reader that walks it gets an always-empty first name and
    never notices. The roll-up is exact (MEASURED 2026-09-05, 8,704 records: 0 nested people
    missing from the flat list).

Per-page evidence is stored as a DELTA over the pages before it (home first): the nav and
footer repeat on every page, so a page keeps only the links / socials / phones / emails it
ADDED (``_dedupe_pages``). The roll-up is a union, so the verdict is the same; the file is
not. Personal LinkedIn (``/in/``) stays per person, company (``/company/``) per company.

``extract()`` is the per-page EVIDENCE and stays flat (an empty result means "we could
not look"); ``_rollup`` is the domain-level VERDICT and is where the people-first shape
is built. ``website.pages`` is keyed by URL path ("home" for "/"), not by role — a
domain can carry any number of pages and nothing forces the old homepage+about pair.

Schema 2 files (top-level ``pages``/``people``/``contact``) are read through ``_website``
and re-rolled on their next merge; nothing is rewritten in place.

EXTENSIBLE BY CONSTRUCTION: ``add_page`` merges one page into a record and
``write_record`` merges a record into whatever is already on disk. A later pass
(sitemap discovery, a contact-page sweep) just calls ``add_page`` again and writes —
same call or a separate run, no coordination needed.

Layering: the regexes live HERE, in infra, deliberately — ``harvest_site_contacts``
carries near-duplicates but sits above this layer, so it should eventually import
from here rather than the reverse.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from functools import lru_cache
from html import unescape
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

from site_crawler.predicates import (EMAIL_ASSET_RE, EMAIL_PLACEHOLDER_RE, ROLE_LOCALPARTS,
                              email_claims_name, first_name_from_localpart, is_generic_inbox)

SCHEMA = 3
MAX_LINKS = 200          # a nav-heavy page can carry thousands; keep the record sane

# ANCHORS ONLY. A bare `href=` also matches <link rel=…> in <head>, which on any
# WordPress site floods the record with /wp-json/, /feed/ and xmlrpc.php before a
# single nav item is seen.
_HREF_RE = re.compile(r'<a\s[^>]*?href=["\']([^"\']+)["\']', re.I | re.S)
# BOUNDED quantifiers (RFC 5321: local part ≤ 64, domain ≤ 253), not `+`. An unbounded
# local part is O(n²) on a page whose visible text is one blob of email-legal characters:
# one site (800 KB, 616 tags, a 758 K-char inline blob) pinned a CPU for >7 min
# and stalled a 200-domain batch — the phone regex, bounded, took 0.03 s on the same body.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,253}\.[A-Za-z]{2,}")
# `mailto:` with any number of slashes. Found live: one site writes
# ``mailto://info@…``, and a fixed 7-char slice left ``//info@…`` in the record.
_MAILTO_RE = re.compile(r"^\s*mailto:/*", re.I)
# Junk that matches the email shape (asset filenames) and theme/demo addresses that ship
# with a template. BOTH now live in ``site_crawler.predicates`` so this extraction pass and the
# ``email-shape`` pipeline stage can never drift — see that module's "email SHAPE" block.
_EMAIL_BAD = EMAIL_ASSET_RE
_EMAIL_PLACEHOLDER = EMAIL_PLACEHOLDER_RE


def _strip_mailto(value: str) -> str:
    return _MAILTO_RE.sub("", value or "")
_SOCIALS = {
    "facebook":  re.compile(r"https?://(?:www\.|m\.)?facebook\.com/[^\s\"'<>]+", re.I),
    "linkedin":  re.compile(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/company/[^\s\"'<>]+", re.I),
    "instagram": re.compile(r"https?://(?:www\.)?instagram\.com/[^\s\"'<>]+", re.I),
    "twitter":   re.compile(r"https?://(?:www\.)?(?:twitter\.com|x\.com)/[^\s\"'<>]+", re.I),
    "youtube":   re.compile(r"https?://(?:www\.)?youtube\.com/(?:c/|channel/|user/|@)[^\s\"'<>]+", re.I),
    "tiktok":    re.compile(r"https?://(?:www\.)?tiktok\.com/@[^\s\"'<>]+", re.I),
}
# A PERSON's profile, never the company's — routed to `linkedins` and attached to the
# person whose name the slug carries, the way a personal address is.
_LINKEDIN_IN_RE = re.compile(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[^\s\"'<>]+", re.I)
# Social URLs that are the PLATFORM's own chrome, not the business's profile.
# Assets are never a page you would crawl next — a homepage carries dozens of them
# and they crowd out the real nav links inside MAX_LINKS.
_ASSET_RE = re.compile(
    r"\.(css|js|mjs|png|jpe?g|gif|svg|webp|ico|woff2?|ttf|eot|mp4|webm|mp3|zip|pdf)"
    r"(?:\?|$)", re.I)
_SOCIAL_BAD = ("/sharer", "/share", "/intent/", "/plugins/", "/tr?", "/login",
               "/policies", "/privacy", "/terms", "facebook.com/tr",
               # backfill 2026-09-04: the xmlns:fb namespace URL was the "company Facebook
               # page" on 4 of 9 sampled records; Wix templates ship Wix's own handles.
               "/2008/fbml", "twitter.com/wix", "facebook.com/wix", "instagram.com/wix")


_LD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]+)[^)]*\)")
_BARE_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_TEL_RE = re.compile(r'href=["\']tel:([^"\']+)["\']', re.I)
# A phone worth keeping has 7-15 digits. Anything shorter is a year or a price;
# anything longer is a unicode range out of an @font-face block.
_PHONE_OK = re.compile(r"^\+?[\d][\d\s().\-]{5,20}$")
# schema.org types that say nothing useful — keep looking for a specific one.
_GENERIC_TYPES = ("organization", "localbusiness", "corporation", "thing",
                  "webpage", "website", "professionalservice")
_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style)\b[^<]*(?:(?!</\1>)<[^<]*)*</\1>", re.I)
# A fetch capped at _MAX_BYTES cuts a document mid-<script>/<style>. Drop an unclosed
# one from its opening tag to EOF, or its JSON/CSS reads as page copy. PUBLIC: the urllib
# engine's strip_html applies the same rule — it did not until 2026-09-04, and 681 cached
# pages on 537 domains held up to 800 K chars of Wix viewer-model JSON or @font-face CSS
# as "text" (one site: 338 K; the blob that stalled a batch
# was this too). Apply AFTER the closed pairs are removed, so only the cut one is left.
UNCLOSED_RE = re.compile(r"<(?:script|style)\b[^>]*>(?![\s\S]*?</(?:script|style)>)"
                         r"[\s\S]*$", re.I)
# The same cut, inside ANY tag: `<path d="…` SVG data, `<img src="data:…base64,` and an
# Inertia `<div data-page="{…JSON…}">` (one site: 560 K chars of it as "text") have no
# `>` in what we hold, so the tag regex leaves them as copy. Apply LAST, after the tags.
UNCLOSED_TAG_RE = re.compile(r"<[^>]*$")
# No small-business page has this much visible copy; beyond it the text is a leak
# (a giant nav, a listing dump) and it goes to the LLM summariser uncapped otherwise.
MAX_TEXT_CHARS = 100_000
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\u2060\ufeff\u00ad]")
_TAG_RE = re.compile(r"<[^>]+>")
_PHONE_TEXT_RE = re.compile(
    r"(?:\+\d[\d\s().\-]{6,18}\d)|(?:\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4})")
_PERSON_ROLES = ("founder", "owner", "ceo", "cto", "coo", "cfo", "president",
                 "principal", "partner", "director", "manager", "head of",
                 "proprietor", "chairman", "managing")
_ROLE_RE = re.compile(r"\b(?:" + "|".join(_PERSON_ROLES) + r")\b", re.I)
# A person's name: 2-3 capitalised words. Deliberately strict — a loose pattern
# turns every headline and place name on the page into a fake decision maker.
_NAME_RE = re.compile(r"^[A-Z][a-z'\u2019\-]{1,19}(?: [A-Z][a-z'\u2019\-]{1,19}){1,2}$")
# Capitalised pairs that are never people.
_NAME_STOP = re.compile(
    r"(?i)\b(our|the|we|us|your|my|travel|tour|team|contact|about|home|privacy|terms|"
    r"cookie|book|read|learn|view|meet|why|how|what|new|top|best|free|all|more|"
    r"activities|discounts|services?|tours|rentals|deals|offers|specials|packages|"
    r"experiences|destinations|partners|programs|events|reviews|template|gallery|"
    r"blog|news|faq|policy|careers|jobs|vacations?|rates|pricing|gift|search|menu|"
    r"brands|network|evaluated|resources|solutions|options|benefits|features|"
    r"concierge|media|summer|winter|weekend|camps?|pages?|users?|luxury|hotels?|visas?|"
    r"assistance|insurance|flights?|cruises?|resorts?|honeymoons?|weddings?|groups?|adventures?)\b")
# ponytail: a stop-list, not a name model. It kills the section headings seen in
# the wild; a gazetteer or the LLM leg is the upgrade when precision must be exact.
_BLOCK_TAG_RE = re.compile(
    r"</?(p|div|br|li|tr|h[1-6]|section|article|header|footer|td|span)\b[^>]*>", re.I)
# A postal address the site states in prose rather than in schema.org: an <address> element,
# or any element whose class/id says so (`footer__address`, `contact-address`). Found live:
# one site puts "12 Rue Exemple, 06000 Nice" in <div class="footer__address">
# and publishes no JSON-LD. Kept as `address.text` — unparsed, but present.
_ADDRESS_TAG_RE = re.compile(
    r"<(address|div|p|span|li|section)\b(?:[^>]*\b(?:class|id)=[\"'][^\"']*address[^\"']*[\"'])?"
    r"[^>]*>(.*?)</\1>", re.I | re.S)


def _text_address(html: str) -> str:
    """First plausible address block in the markup, '' if none."""
    for m in _ADDRESS_TAG_RE.finditer(html):
        tag, inner = m.group(1).lower(), m.group(0)
        if tag != "address" and "address" not in inner[: inner.find(">")].lower():
            continue
        text = re.sub(r"\s+", " ", _TAG_RE.sub(" ", m.group(2))).strip(" ,")
        if 10 <= len(text) <= 120 and re.search(r"\d", text) and "@" not in text:
            return text
    return ""


# The site's own one-liner — <meta name="description"> / og:description — and its name
# (og:site_name). Written by the business, and the one thing the crawl text (which starts
# at <body>) never carried.
_META_TAG_RE = re.compile(r"<meta\s[^>]*>", re.I)
_ATTR_RE = re.compile(r'\b(name|property|content)\s*=\s*["\']([^"\']*)["\']', re.I)


def _meta(html: str) -> dict[str, str]:
    """``name``/``property`` → ``content`` for every <meta> tag, first one wins."""
    out: dict[str, str] = {}
    for tag in _META_TAG_RE.findall(html):
        attrs = {k.lower(): v for k, v in _ATTR_RE.findall(tag)}
        key = (attrs.get("name") or attrs.get("property") or "").lower()
        val = re.sub(r"\s+", " ", attrs.get("content") or "").strip()
        if key and val and key not in out:
            out[key] = val
    return out


def _visible_lines(html: str) -> list[str]:
    """Rendered text as LINES. Layout matters: team grids put the name on one line,
    the role on the next and the bio after, so a flattened blob loses the pairing."""
    t = UNCLOSED_RE.sub(" ", _SCRIPT_STYLE_RE.sub(" ", html))
    t = _BLOCK_TAG_RE.sub("\n", t)
    t = UNCLOSED_TAG_RE.sub(" ", _TAG_RE.sub(" ", t))
    t = _ZERO_WIDTH_RE.sub("", unescape(t))
    return [re.sub(r"[ \t\u00a0]+", " ", ln).strip() for ln in t.split("\n")]


def _people_from_lines(lines: list[str]) -> list[dict]:
    """Name+role pairs a small site states in prose rather than in schema.org.

    Three shapes cover almost all of them:
      "Kristine Berg, Founder"          — inline, one line
      "Sean Doyle" / "Managing Director"    — team grid, role on the NEXT line
      "Phyllis Kaufield" / "Phyllis@… /" / …  — team card, the person's OWN address
                                                within 4 lines and no role line at all
    The first line over 60 chars after the name is the bio, kept as ``info``.

    Takes prepared lines so HTML and markdown share one implementation.
    """
    # blanks collapsed FIRST — tag-derived newlines put ~14 empty lines between a
    # name and its role, which no fixed lookahead can span.
    lines = [ln for ln in lines if ln]
    out: list[dict] = []
    for i, ln in enumerate(lines):
        if not ln or len(ln) > 120:
            continue
        # inline "Name, Role" / "Name - Role"
        m = re.match(r"^([A-Z][\w'\u2019\-]+(?: [A-Z][\w'\u2019\-]+){1,2})"
                     r"(?:,|\s[\u2013\u2014|\u00b7-])\s*(.{2,60})$", ln)
        if m and _ROLE_RE.search(m.group(2)) and not _NAME_STOP.search(m.group(1)):
            out.append({"name": m.group(1).strip(), "title": m.group(2).strip(),
                        "email": "", "info": "", "source": "text"})
            continue
        if not (_NAME_RE.match(ln) and not _NAME_STOP.search(ln)):
            continue
        # team grid: a name line followed by a role line
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if nxt and len(nxt) <= 80 and _ROLE_RE.search(nxt):
            info = next((lines[j] for j in range(i + 2, min(i + 5, len(lines)))
                         if len(lines[j]) > 60), "")
            out.append({"name": ln, "title": nxt, "email": "",
                        "info": info[:400], "source": "text"})
            continue
        # team card: the address CLAIMS the name (same rule as _attach_emails), so no
        # role line is needed. 1sunnyvacation.com/our-team: "Phyllis Kaufield" /
        # "Phyllis@… /" / "(713)… /" / bio / "Button". The title, if any, is a short
        # non-contact line before the bio ("Caribbean, Disney & Cruise Specialist /").
        block = lines[i + 1:i + 6]
        email = next((e.lower() for b in block[:4] for e in _EMAIL_RE.findall(b)
                      if _claims(ln, e)), "")
        if not email:
            continue
        info = next((b for b in block if len(b) > 60), "")
        head = block[:block.index(info)] if info else block
        # not an address, not a phone ("(713)449-5163" has no separator for
        # _PHONE_TEXT_RE, so count digits), and not a one-word UI label ("Button")
        title = next((b.strip(" /|") for b in head
                      if "@" not in b and len(b) <= 80 and sum(c.isdigit() for c in b) < 7
                      and (len(b.split()) >= 2 or _ROLE_RE.search(b))), "")
        out.append({"name": ln, "title": title, "email": email,
                    "info": info[:400], "source": "text"})
    return out


def _clean_phone(raw: str) -> str:
    """Normalise a tel: value. Returns '' when it isn't plausibly a phone number."""
    v = unquote(raw or "").strip()
    v = re.sub(r"[^\d+]", "", v)
    digits = re.sub(r"\D", "", v)
    if not (7 <= len(digits) <= 15):
        return ""
    # "011" is the US/CA exit code, which sites bake into their own tel: hrefs
    # ("tel:01150626820113" = +506 2682 0113). Keep the number, drop the dial-out.
    if digits.startswith("011") and len(digits) >= 13:
        return "+" + digits[3:]
    return v


def _ld_blocks(html: str) -> list[dict]:
    """Every schema.org object on the page, @graph flattened out.

    Sites publish their own phone, address, socials and business type here. It is
    declared data, so it beats regexing prose — and it is why we parse HTML at all
    rather than the stripped text.
    """
    out: list[dict] = []
    for block in _LD_RE.findall(html or ""):
        try:
            d = json.loads(block.strip())
        except (json.JSONDecodeError, ValueError):
            continue
        for item in (d if isinstance(d, list) else [d]):
            if not isinstance(item, dict):
                continue
            graph = item.get("@graph")
            out.extend(g for g in graph if isinstance(g, dict)) if isinstance(graph, list) \
                else out.append(item)
    return out


def _ld_types(node: dict) -> list[str]:
    t = node.get("@type") or []
    return [str(x).lower() for x in (t if isinstance(t, list) else [t])]


def _person_from(node: dict) -> dict | None:
    """A schema.org Person → our shape, or None if it is not really a person.

    JSON-LD Person nodes are NOT trustworthy on their own: sites emit review
    authors ("Maura") and CMS leftovers ("Template") as top-level people. A real
    contact has a full name, or at minimum a stated job title.
    """
    name = node.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    name = name.strip()
    has_title = bool(node.get("jobTitle"))
    if len(name.split()) < 2 and not has_title:
        return None
    if _NAME_STOP.search(name):
        return None
    # "M M" (seen live) — initials only is a placeholder, not a person.
    if not any(len(re.sub(r"[^a-z]", "", t.lower())) >= 3 for t in name.split()):
        return None
    title = node.get("jobTitle") or node.get("description") or ""
    email = node.get("email") or ""
    same = node.get("sameAs") or []
    linkedin = next((u for u in (same if isinstance(same, list) else [same])
                     if isinstance(u, str) and _LINKEDIN_IN_RE.match(u)), "")
    return {"name": name[:120],
            "title": (title if isinstance(title, str) else "")[:120],
            "email": _strip_mailto(email if isinstance(email, str) else "").strip().lower(),
            "linkedin": linkedin.rstrip("/"), "source": "jsonld"}


def page_key(url: str) -> str:
    """URL → the record key. "/" is "home"; anything else is its slugged path.

    The key is for humans reading and grepping the file; ``url`` inside the entry
    stays authoritative, so collisions between "/a/b" and "/a-b" are cosmetic.
    """
    path = urlparse(url or "").path.strip("/")
    if not path:
        return "home"
    return re.sub(r"[^a-z0-9._-]+", "-", path.lower()).strip("-") or "home"


def _md_lines(md: str) -> list[str]:
    """Markdown → display lines. Link syntax collapses to its label so the team-grid
    people heuristic sees the same shape it sees in rendered HTML."""
    out = []
    for ln in (md or "").splitlines():
        ln = _MD_LINK_RE.sub(r"\1", ln)
        ln = re.sub(r"^[\s>*\-+#]+", "", ln)
        ln = _ZERO_WIDTH_RE.sub("", re.sub(r"[*_`]+", "", ln))
        out.append(re.sub(r"[ \t\u00a0]+", " ", ln).strip())
    return out


def _targets(content: str, fmt: str) -> list[str]:
    """Every href/link target on the page, whatever the source format.

    HTML carries them in ``<a href>``; jina/tavily markdown carries them as
    ``[label](url)`` plus bare URLs. Collecting both into one list means mailto:,
    tel: and ordinary links are picked apart by the same code below.
    """
    if fmt == "html":
        return [m.group(1).strip() for m in _HREF_RE.finditer(content)]
    if fmt == "markdown":
        out = [m.group(2).strip() for m in _MD_LINK_RE.finditer(content)]
        out += _BARE_URL_RE.findall(content)
        return out
    return []


@lru_cache(maxsize=64)
def extract(content: str, base_url: str = "", fmt: str = "html") -> dict:
    """Pull the structured bits out of a page.

    ``fmt`` says what the engine handed us and therefore what is knowable:
      ``html``     — urllib. Everything, including schema.org JSON-LD.
      ``markdown`` — jina / tavily. Links, mailto:, tel:, socials and people; the
                     engines drop <script>, so there is no JSON-LD to read.
      ``text``     — a legacy .md blob. NOTHING is extractable, and an empty result
                     here means "we could not look", never "there is nothing".

    Memoised: the people crawl runs this on a page for its early-stop check and the
    record runs it again in ``add_page`` — same bytes, regex over memory, once. The
    result is shared, so callers copy before they mutate (the roll-up does).
    """
    empty = {"emails": [], "socials": {}, "linkedins": [], "links": [], "phones": [],
             "address": {}, "company_name": "", "business_type": "", "description": "",
             "people": []}
    if not content or fmt == "text":
        return empty
    # Zero-width chars stripped ONCE, up front: they sit inside hrefs too (a LinkedIn
    # URL ending in U+FEFF is not whitespace to the regexes, so it survived into the record).
    raw = _ZERO_WIDTH_RE.sub("", unescape(content))
    targets = _targets(raw, fmt)

    emails, seen_e = [], set()

    def _add_email(value: str) -> None:
        e = (value or "").strip().rstrip(".").lower()
        # The sink is the one place every source passes through, so the shape check
        # lives here: a malformed address (`//info@…`) can then never reach the record.
        if not _EMAIL_RE.fullmatch(e) or _EMAIL_BAD.search(e) or _EMAIL_PLACEHOLDER.search(e):
            return
        if e not in seen_e:
            seen_e.add(e)
            emails.append(e)

    phones, seen_p = [], set()

    def _add_phone(value: str) -> None:
        v = _clean_phone(value)
        if not v:
            return
        # "+18009998160" and "8009998160" are one number, not two.
        tail = re.sub(r"\D", "", v)[-10:]
        if tail in seen_p or v in seen_p:
            return
        seen_p.add(tail)
        seen_p.add(v)
        phones.append(v)

    links, seen_l = [], set()
    for href in targets:
        low = href.lower()
        if low.startswith("mailto:"):
            _add_email(unquote(_strip_mailto(href)).split("?")[0])
            continue
        if low.startswith("tel:"):
            _add_phone(href[4:])
            continue
        if not href or low.startswith(("#", "javascript:", "data:")):
            continue
        try:
            u = urljoin(base_url + "/", href).split("#")[0] if base_url else href
        except ValueError:          # "IPvFuture address is invalid" — one bad href, not a dead site
            continue
        if not u.lower().startswith("http") or u in seen_l or _ASSET_RE.search(u):
            continue
        seen_l.add(u)
        links.append(u)
        if len(links) >= MAX_LINKS:
            break

    lines = _visible_lines(raw) if fmt == "html" else _md_lines(raw)
    body = "\n".join(lines)
    for m in _EMAIL_RE.finditer(body):
        _add_email(m.group(0))

    socials: dict[str, str] = {}
    for name, rx in _SOCIALS.items():
        for m in rx.finditer(raw):
            u = m.group(0).rstrip("/\"'\\").rstrip(")")
            if any(b in u.lower() for b in _SOCIAL_BAD):
                continue
            socials[name] = u
            break
    linkedins: list[str] = []
    for m in _LINKEDIN_IN_RE.finditer(raw):
        u = m.group(0).rstrip("/\"'\\").rstrip(")")
        if u not in linkedins and not any(b in u.lower() for b in _SOCIAL_BAD):
            linkedins.append(u)

    if not phones:
        for m in _PHONE_TEXT_RE.finditer(body):
            _add_phone(m.group(0))
            if len(phones) >= 5:
                break

    address: dict = {}
    company_name = business_type = ""
    people: list[dict] = []
    brand: set[str] = set()
    if fmt == "html":
        for node in _ld_blocks(raw):
            types = _ld_types(node)
            if "person" in types:
                person = _person_from(node)
                if person:
                    people.append(person)
                continue
            if "website" in types and isinstance(node.get("name"), str):
                brand.add(node["name"].strip().lower())
            if not any(t in types for t in
                       ("organization", "localbusiness", "travelagency", "corporation",
                        "store", "professionalservice")) and "address" not in node:
                continue
            if not company_name and isinstance(node.get("name"), str):
                company_name = node["name"].strip()[:200]
            specific = [t for t in types if t not in _GENERIC_TYPES]
            if specific:
                business_type = specific[0]
            elif not business_type and types:
                business_type = types[0]
            addr = node.get("address")
            if isinstance(addr, dict) and not address:
                address = {k: str(v)[:200] for k, v in addr.items()
                           if k in ("streetAddress", "addressLocality", "addressRegion",
                                    "postalCode", "addressCountry") and v}
            tel = node.get("telephone")
            for t in (tel if isinstance(tel, list) else [tel]):
                if isinstance(t, str):
                    _add_phone(t)
            mail = node.get("email")
            if isinstance(mail, str):
                _add_email(_strip_mailto(mail))
            for u in (node.get("sameAs") or []):
                if not isinstance(u, str):
                    continue
                for name_, rx in _SOCIALS.items():
                    if rx.match(u) and name_ not in socials:
                        socials[name_] = u.rstrip("/")
            for field in ("founder", "employee", "member", "owner"):
                val = node.get(field)
                for v in (val if isinstance(val, list) else [val]):
                    if isinstance(v, dict):
                        person = _person_from(v)
                        if person:
                            person["title"] = person["title"] or field
                            people.append(person)

        if not address:
            found = _text_address(raw)
            if found:
                address = {"text": found}
    # JSON-LD names the business; the <head> is the fallback (1sunnyvacation.com publishes
    # no JSON-LD at all) and the only source of the description.
    meta = _meta(raw) if fmt == "html" else {}
    description = (meta.get("description") or meta.get("og:description") or "")[:500]
    company_name = company_name or meta.get("og:site_name", "")[:200]
    # A Person node named like the business is the brand, not a human — blogs publish
    # themselves that way ("My Life's a Movie", "Magnificent Japan", both schema.org Person).
    brand.add(company_name.lower())
    people = [p for p in people if p["name"].lower() not in brand]
    people.extend(_people_from_lines(lines))
    people = merge_people(people)
    _attach_emails(people, emails)
    _attach_linkedin(people, linkedins)

    return {"emails": emails, "socials": socials, "linkedins": linkedins, "links": links,
            "phones": phones, "address": address, "company_name": company_name,
            "business_type": business_type, "description": description, "people": people}


def merge_people(people: list[dict]) -> list[dict]:
    """Dedup on name, keeping the RICHEST entry.

    The same person appears twice on one page (a pull-quote, then the team card)
    and again on every other page with a different title — obsfinancial's owner is
    "Owner & Financial Advisor" on the homepage and "President & Founder" on /about.
    First-wins keeps the thinnest version, so weigh by what each entry carries.
    """
    by_name: dict[str, dict] = {}
    for person in people:
        person = dict(person)
        for k in ("title", "email", "linkedin", "info"):
            person.setdefault(k, "")
        key = person["name"].lower()
        prev = by_name.get(key)
        if prev is None:
            by_name[key] = person
            continue
        weight = lambda x: (len(x.get("info") or ""), len(x.get("title") or ""),
                            x.get("source") == "jsonld")
        if weight(person) > weight(prev):
            for k in ("email", "linkedin"):
                person[k] = person.get(k) or prev.get(k, "")
            by_name[key] = person
        else:
            for k in ("email", "linkedin"):
                prev[k] = prev.get(k) or person.get(k, "")
    return list(by_name.values())


# The name↔address rule lives in ``site_crawler.predicates`` (the ``email-shape`` stage needs the
# same one to stamp ``email_claims_name``); this alias keeps the three call sites below.
_claims = email_claims_name


def _attach_emails(people: list[dict], emails: list[str]) -> None:
    """Point a personal address at the person it belongs to.

    ``jeffrey@safarisurfco.com`` next to "Jeffrey Balvaro" is the cheapest
    decision-maker email there is. Matching is ``_claims``: local part only, strict.
    """
    for person in people:
        if person.get("email"):
            continue
        addr = next((a for a in emails if _claims(person["name"], a)), "")
        if addr:
            person["email"] = addr


def _attach_linkedin(people: list[dict], linkedins: list[str]) -> None:
    """Point a ``/in/`` profile at the person its slug names — same strictness as
    emails: ``/in/judy-lintford-789a1416`` needs BOTH "judy" and "lintford"."""
    for person in people:
        if person.get("linkedin"):
            continue
        parts = [x for x in re.split(r"[^a-z]+", person["name"].lower()) if x]
        if len(parts) < 2:
            continue
        first, last = parts[0], parts[-1]
        for url in linkedins:
            slug = urlparse(url).path.lower().split("/in/", 1)[-1]
            toks = [t for t in re.split(r"[^a-z]+", slug) if t]
            if (first in toks and last in toks) or "".join(toks).startswith(first + last):
                person["linkedin"] = url
                break


# ── the record ────────────────────────────────────────────────────────────────

_SOCIAL_KEYS = {"linkedin": "company_linkedin", "facebook": "company_facebook",
                "instagram": "company_instagram", "twitter": "company_x",
                "youtube": "company_youtube", "tiktok": "company_tiktok"}
_PERSON_KEYS = ("first_name", "last_name", "email", "title", "linkedin", "source",
                "info", "found_on")


def _empty_details() -> dict:
    return {"emails": [], "phone": "", "address": {},
            "social_media": {k: "" for k in _SOCIAL_KEYS.values()},
            "company_name": "", "business_type": "", "description": ""}


def new_record(domain: str) -> dict:
    return {"schema": SCHEMA, "domain": domain,
            "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "people": [], "company_details": _empty_details(),
            "website": {"pages": {}, "scanned": []}}


def _website(record: dict) -> dict:
    """The page store: v3 ``website``, or a v2 record's top-level ``pages`` seen as one.

    v2 page entries are already the right input to the v3 roll-up, so there is no
    upconverter — reading through here IS the migration, and ``write_record``'s merge
    re-rolls whatever it finds on disk. Never mutates the record.
    """
    w = record.get("website")
    if not isinstance(w, dict):
        w = {"pages": dict(record.get("pages") or {}), "scanned": []}
    w.setdefault("pages", {})
    w.setdefault("scanned", [])
    return w


def merge_evidence(entry: dict, other: dict) -> None:
    """Union a second extraction into a page entry, in place. First value wins on scalars,
    order-preserving union on lists — so the primary (html) stays authoritative and the
    secondary only ADDS what it alone saw."""
    for k, v in other.items():
        cur = entry.get(k)
        if isinstance(v, list) and isinstance(cur, list):
            seen = {json.dumps(x, sort_keys=True) for x in cur}
            for item in v:
                sig = json.dumps(item, sort_keys=True)
                if sig not in seen:
                    seen.add(sig)
                    cur.append(item)
        elif isinstance(v, dict) and isinstance(cur, dict):
            for kk, vv in v.items():
                if vv and not cur.get(kk):
                    cur[kk] = vv
        elif v and not cur:
            entry[k] = v


_COPYRIGHT_RE = re.compile(r"(?:©|&copy;|\(c\)|copyright)\s*(?:\(c\)\s*|©\s*)?(?:[A-Za-z][\w&.,'’ -]{0,40}?\s+)?"
                           r"((?:19|20)\d\d)(?:\s*[-–]\s*((?:19|20)\d\d))?", re.I)


def copyright_year(text: str) -> int:
    """The newest © year a page states (``© 2019-2024`` → 2024, ``Copyright (c) Acme 2021`` → 2021), 0 = none.
    Read from the raw HTML: the text the crawl keeps has its footer stripped (MEASURED 2026-10-07, a 20k-domain list:
    4 of 9 abandoned sites that passed a filter had a © ≤2022 footer that page text never showed)."""
    return max((int(y) for m in _COPYRIGHT_RE.findall(text or "") for y in m if y), default=0)


def add_page(record: dict, url: str, *, text: str, html: str = "",
             fmt: str = "", status: int | None = None, engine: str = "",
             key: str = "", keep_text: bool = True, description: str = "",
             company_name: str = "") -> dict:
    """Add/replace one page on a record, extracting whatever the format allows.

    ``extracted_from`` is stamped on every page and is load-bearing: it separates
    "this business has no LinkedIn" from "this engine could not see hrefs". Without
    it a tavily-recovered page is indistinguishable from a site with no contacts.

    ``keep_text=False`` files the page under ``website.scanned``: extracted, text
    discarded. That is the people crawl's deal with team/contact pages — their
    contacts feed the roll-up, their prose never reaches the LLM or the disk.

    ``description`` and ``company_name`` are for engines that hand them over out of band
    (Jina's ``data.description`` and ``metadata.og:site_name`` / ``data.title``) — markdown
    has no <head> to read either from. Both only FILL A BLANK: whatever ``extract`` found in
    the page body wins, because that is evidence and this is the site's own metadata.
    """
    base = ""
    if url:
        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else ""
    if html:
        source, payload = "html", html
    elif fmt == "markdown":
        source, payload = "markdown", text
    else:
        source, payload = "text", ""
    entry = {"url": url, "status": status, "engine": engine,
             "extracted_from": source, "text": (text or "")[:MAX_TEXT_CHARS]}
    entry.update(extract(payload, base, source))
    if source == "html":                       # the footer's © year — a free staleness signal (stage stale_site)
        entry["copyright_year"] = copyright_year(html)
    # BOTH formats in hand (jina `X-Respond-With: markdown,html`) → extract from BOTH and
    # union. Neither is a superset: html carries the attribute data (mailto:/tel:/social
    # hrefs, <script> JSON-LD), markdown the clean prose the name/role parser reads.
    # MEASURED 2026-09-05, 12 domains paired: socials — markdown 20, html 23, UNION 37.
    if source == "html" and fmt == "markdown" and (text or "").strip():
        merge_evidence(entry, extract(text, base, "markdown"))
    if description and not entry["description"]:
        entry["description"] = re.sub(r"\s+", " ", description).strip()[:500]
    if company_name and not entry["company_name"]:
        entry["company_name"] = re.sub(r"\s+", " ", company_name).strip()[:200]
    w = _website(record)
    if keep_text:
        w["pages"][key or page_key(url)] = entry
    else:
        entry.pop("text")
        w["scanned"] = [e for e in w["scanned"] if e.get("url") != url] + [entry]
    record["website"] = w
    _rollup(record)
    return record


def add_evidence(record: dict, entry: dict) -> dict:
    """File an OFF-SITE source (a Facebook page, …) as evidence and re-roll the verdict.

    It goes in ``website.scanned``, keyed by its ``url``: the roll-up unions its people / emails /
    phones / socials like any page, ``write_record``'s merge keeps it across later crawls, and
    ``record_text`` never hands it to the summariser. Re-filing the same url replaces it.
    ``entry["key"]`` names it in ``found_on`` (e.g. ``facebook``). ``entry["company_emails"]`` are
    addresses the SOURCE publishes as the company's contact: they land in
    ``company_details.emails`` even when not a role inbox (``yourtravel@gmail.com`` on the page
    is the company, not a person called "Yourtravel") — unless a named person claims them.
    """
    w = _website(record)
    w["scanned"] = [e for e in w["scanned"] if e.get("url") != entry.get("url")] + [entry]
    record["website"] = w
    _rollup(record)
    return record


def _role_inbox(addr: str) -> bool:
    """Company-side address: the PARK set, plus the wider name-recovery tokens — a
    `groups@`/`dmc@` row with no first name is a person nobody can address (seen live). Widens nothing that parks; this only decides which
    side of the record an address lands on."""
    root = re.split(r"[.\-+]", addr.split("@", 1)[0], maxsplit=1)[0]
    return is_generic_inbox(addr) or root in ROLE_LOCALPARTS


_LIST_FIELDS = ("emails", "phones", "linkedins", "links")
_SCALAR_FIELDS = ("address", "company_name", "business_type", "description")


def _dedupe_pages(entries: list[dict]) -> None:
    """Per-page evidence as a DELTA over the pages before it (home first).

    The nav and footer repeat on every page, so links / socials / phone were stored
    once PER PAGE (MEASURED 2026-09-04, 3,000 travel-agency records: 49% of stored links
    were repeats). A page keeps what it ADDED. The roll-up is a union, so the verdict
    is unchanged and the pass is idempotent. A social seen once is the company's —
    a later page's different handle for the same network is dropped, not kept as
    evidence. Assigns NEW lists/dicts, never mutates: ``extract()`` is memoised and
    ``add_page`` copied its references.
    ponytail: a page re-fetched later REPLACES its entry, so a link that moved off the
    homepage between crawls leaves the union too. Fine — the newer crawl wins anyway.
    """
    seen: dict[str, set] = {f: set() for f in _LIST_FIELDS}
    seen_social: set[str] = set()
    seen_scalar: dict[str, list] = {f: [] for f in _SCALAR_FIELDS}
    for e in entries:
        for f in _LIST_FIELDS:
            e[f] = [v for v in (e.get(f) or []) if v not in seen[f]]
            seen[f].update(e[f])
        e["socials"] = {k: v for k, v in (e.get("socials") or {}).items()
                        if k not in seen_social}
        seen_social.update(e["socials"])
        for f in _SCALAR_FIELDS:
            v = e.get(f)
            if not v:
                continue
            if v in seen_scalar[f]:
                e[f] = type(v)()
            else:
                seen_scalar[f].append(v)


def _split_person(p: dict) -> dict:
    first, _, last = (p.get("name") or "").strip().partition(" ")
    out = {"first_name": first, "last_name": last.strip()}
    out.update((k, p.get(k) or "") for k in _PERSON_KEYS[2:])
    return out


def _rollup(record: dict) -> None:
    """The domain-level VERDICT over per-page evidence — where the v3 shape is built.

    Pages answer "what is on this URL"; consumers ask "who do I email, what is the
    company's phone". So people are merged across pages (richest entry wins) and
    personal addresses are attached at DOMAIN scope: ``jeffrey@`` in /contact's footer
    meets "Jeffrey Balvaro" named on /about, which the per-page pass in ``extract``
    can never pair. A personal address nobody claims becomes its own person row
    (first name from the local part), and only general-purpose inboxes
    (``is_generic_inbox``) stay on the company. ``FREE_EMAIL_DOMAINS`` is deliberately
    NOT consulted — ``owner@gmail.com`` is a person, which is the whole requirement.
    """
    w = _website(record)
    pages = w["pages"]
    order = (["home"] if "home" in pages else []) + [k for k in pages if k != "home"]
    entries = [(k, pages[k]) for k in order] + [(e.get("key") or page_key(e.get("url", "")), e)
                                                for e in w["scanned"]]
    people: list[dict] = []
    emails: list[str] = []
    company_side: set[str] = set()      # addresses an off-site source vouches for as the company's
    linkedins: list[str] = []
    phones: list[str] = []
    found: dict[str, str] = {}
    details = _empty_details()
    for key, e in entries:
        people += [{**p, "found_on": p.get("found_on") or key} for p in (e.get("people") or [])]
        company_side.update(e.get("company_emails") or [])
        for v in (e.get("emails") or []) + (e.get("company_emails") or []):
            if v not in found:
                found[v] = key
                emails.append(v)
        linkedins += [v for v in (e.get("linkedins") or []) if v not in linkedins]
        phones += [v for v in (e.get("phones") or []) if v not in phones]
        for k, v in (e.get("socials") or {}).items():
            col = _SOCIAL_KEYS.get(k)
            if col and not details["social_media"][col]:
                details["social_media"][col] = v
        for f in _SCALAR_FIELDS:
            if not details[f] and e.get(f):
                details[f] = e[f]
    _dedupe_pages([e for _, e in entries])
    people = merge_people(people)
    personal = [a for a in emails if not _role_inbox(a)]
    _attach_emails(people, personal)
    _attach_linkedin(people, linkedins)
    claimed = {p["email"] for p in people if p.get("email")}
    people += [{"name": first_name_from_localpart(a), "email": a, "source": "email",
                "found_on": found[a]} for a in personal if a not in claimed and a not in company_side]
    record["people"] = [_split_person(p) for p in people]
    details["emails"] = [a for a in emails if _role_inbox(a) or (a in company_side and a not in claimed)]
    details["phone"] = phones[0] if phones else ""
    record["company_details"] = details
    record["website"] = w
    record["schema"] = SCHEMA
    record.pop("pages", None)
    record.pop("contact", None)


def people(record: dict) -> list[dict]:
    """The people of a record — **the only people list a reader may use**.

    THERE ARE TWO PEOPLE SHAPES IN THE FILE. This one, ``record["people"]``, is the
    domain-level VERDICT: the 8 ``_PERSON_KEYS``, every value a ``str``, built by
    ``_rollup``/``_split_person``. The other, ``website.pages.<k>.people`` and
    ``website.scanned[].people``, is per-page EVIDENCE in ``extract()``'s raw shape — it
    carries ``name``, NOT ``first_name``/``last_name``, so a reader that walks it gets an
    always-empty first name and never notices.

    Nothing is lost by ignoring the nested lists: ``_rollup`` unions them into this one.
    MEASURED 2026-09-05 over all 8,704 travel-agency records, strict match (exact full name OR
    exact email, no fuzzy fallback): **0 nested people missing here, in 0 records**.
    
    """
    return [p for p in (record.get("people") or []) if isinstance(p, dict)]


def record_text(record: dict) -> str:
    """Flatten back to the banner text shape the LLM stages already consume.

    ``enrich`` strips ``^=== .* ===$`` lines before prompting, so emitting the same
    banners keeps every downstream reader byte-compatible with the old .md blob.
    Home is emitted first; the rest follow in insertion order.
    """
    pages = _website(record or {})["pages"]
    if not pages:
        return ""
    order = (["home"] if "home" in pages else []) + [k for k in pages if k != "home"]
    parts = []
    for k in order:
        e = pages[k] or {}
        if not (e.get("text") or "").strip():
            continue
        url = e.get("url") or ""
        banner = f"=== {k.upper()} ({url}) ===" if url else f"=== {k.upper()} ==="
        parts += [banner, "", e["text"].strip(), ""]
    return "\n".join(parts).strip()


def record_path(niche: str, domain: str, cache_root: Path = Path("cache")) -> Path:
    """``<cache_root>/<niche>/pages/<domain>.json``. ``cache_root`` is the PARENT of the
    niche dir — 44 records once landed at cache/acme/acme/pages/ because a
    script passed both ``cache_root=cache/acme`` and ``niche="acme"``."""
    if Path(cache_root).name == niche:
        raise ValueError(f"record_path: cache_root {cache_root} already ends in niche "
                         f"{niche!r} — pass its parent, or records nest twice")
    safe = domain.replace("/", "_").replace(":", "_")
    return cache_root / niche / "pages" / f"{safe}.json"


def read_record(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return d if isinstance(d, dict) else None


def write_record(path: Path, record: dict) -> None:
    """Atomic write, MERGING pages into any record already on disk.

    The merge is what lets a second pass (sitemap sweep, contact crawl) extend a
    record without re-fetching what the first pass already stored.
    """
    w = _website(record or {})
    if not (w["pages"] or w["scanned"]):     # a failed crawl never leaves a stub on disk
        return
    existing = read_record(path)
    if existing:
        record = _merge_records(existing, record)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _merge_records(old: dict, new: dict) -> dict:
    """Both sides through ``_website`` (a v2 file on disk upgrades on its first merge),
    pages unioned with the new pass winning, then ONE roll-up over the union. The
    previous merge copied the NEW record's roll-up over the MERGED page set."""
    wo, wn = _website(old), _website(new)
    derived = {"pages", "contact", "people", "company_details", "website"}
    merged = {k: v for k, v in old.items() if k not in derived}
    merged.update({k: v for k, v in new.items() if k not in derived})
    pages = {**wo["pages"], **wn["pages"]}
    page_urls = {e.get("url") for e in pages.values()}
    new_urls = {e.get("url") for e in wn["scanned"]}
    scanned = ([e for e in wo["scanned"] if e.get("url") not in page_urls | new_urls]
               + [e for e in wn["scanned"] if e.get("url") not in page_urls])
    merged["website"] = {**wo, **wn, "pages": pages, "scanned": scanned}
    _rollup(merged)
    return merged


# ── catpage — keep the cache greppable ────────────────────────────────────────
# JSON escapes newlines and quotes, so `grep` over the raw file lies about
# multi-line matches. This renders records back to plain text for the terminal.
#
#   python -m site_crawler.page_record cache/<project>/pages/*.json
#   python -m site_crawler.page_record --flat p/*.json | grep -i "owner"
#   python -m site_crawler.page_record --field emails p/*.json

def _main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="catpage", description="print cached pages as text")
    ap.add_argument("paths", nargs="+", help=".json records or legacy .md files")
    ap.add_argument("--flat", action="store_true",
                    help="prefix every line with the domain (pipe this to grep)")
    ap.add_argument("--field", choices=("emails", "socials", "linkedins", "links", "phones", "people"),
                    help="dump one extracted field instead of the text (pages + scanned)")
    a = ap.parse_args(argv)

    for raw in a.paths:
        p = Path(raw)
        if not p.exists():
            continue
        if p.suffix == ".md":                       # legacy: text only, nothing extracted
            rec, text = None, p.read_text(encoding="utf-8", errors="ignore")
        else:
            rec = read_record(p)
            if rec is None:
                continue
            text = record_text(rec)
        dom = (rec or {}).get("domain") or p.stem

        if a.field:
            if rec is None:
                continue                            # a .md has no extracted fields, by definition
            w = _website(rec)
            entries = list(w["pages"].items()) + [(page_key(e.get("url", "")), e)
                                                  for e in w["scanned"]]
            for key, entry in entries:
                val = (entry or {}).get(a.field)
                for v in (val.values() if isinstance(val, dict) else (val or [])):
                    print(f"{dom}\t{key}\t{v}")
            continue

        if a.flat:
            for line in text.splitlines():
                if line.strip():
                    print(f"{dom}\t{line}")
        else:
            print(f"=== {dom} ({p.name}) ===")
            print(text)
            print()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
