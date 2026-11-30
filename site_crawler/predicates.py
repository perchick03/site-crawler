"""Email and name predicates used by page extraction (stdlib `re` only).

Which inboxes are generic/role addresses, placeholder or asset "emails" scraped from a page,
and whether an address belongs to a given person's name.
"""
from __future__ import annotations

import re
import unicodedata

# no empty labels: 'lisa@tipsytrip..com' (a page scrape) passed the old pattern and every paid finder after it
# (2026-10-04: QuickEnrich rejected it → the run's anomaly gate tripped on every retry). 0 of 33K held addresses change.
_EMAIL_PATTERN = re.compile(r"^[a-zA-Z0-9_%+\-]+(?:\.[a-zA-Z0-9_%+\-]+)*"
                            r"@(?:[a-zA-Z0-9](?:[a-zA-Z0-9\-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}$")

GENERIC_LOCALPARTS: frozenset[str] = frozenset({
    "info", "contact", "hello", "hi", "admin", "office", "team", "sales",
    "marketing", "support", "help", "service", "services", "enquiries",
    "enquiry", "inquiries", "inquiry", "booking", "bookings", "reservation",
    "reservations", "reserve", "hr", "jobs", "careers", "press", "media",
    "pr", "legal", "accounts", "accounting", "billing", "finance", "ops",
    "operations", "welcome", "mail", "email", "noreply", "no-reply",
    "general", "main", "all", "everyone", "staff", "feedback", "contactus",
    "tours", "travel", "bookme", "holidays", "reception",
    # MEASURED 2026-09-06 (find_people, 1,000 travel-agency domains): page-record mailboxes that reached
    # decision_makers.csv as people named "Explore", "Book", "Ask", "Kontakt", "Hola", "Biuro" —
    # a call to action or a non-English contact word, never a given name.
    "explore", "book", "ask", "plan", "go", "connect", "vacations", "vacation",
    "kontakt", "contato", "contacto", "hola", "biuro", "gerencia", "reservas", "travelexpert",
})

# ⚠️ TWO role-inbox sets, deliberately NOT merged — they price a false positive differently.
#   GENERIC_LOCALPARTS is the PARK set: `is_generic_inbox` parks a real lead on it
#     (validate.py, deliverability.py), so widening it parks leads that should have shipped.
#   ROLE_LOCALPARTS is the NAME-RECOVERY set: wider, because a false positive here only
#     costs a blank first name (`first_name_from_localpart`), never a lead.
ROLE_LOCALPARTS: frozenset[str] = GENERIC_LOCALPARTS | frozenset({
    "group", "groups", "newsletter", "webmaster", "postmaster", "abuse", "tour", "dmc",
    "holiday", "vacation", "vacations", "incoming", "receptive", "ground", "usa",
    # MEASURED 2026-09-04 (travel-agency page-record backfill, 240 domains): mailboxes that came
    # back as people named "Biz", "Suppliers", "Concierge" — a function, never a given name.
    "biz", "business", "supplier", "suppliers", "vendor", "vendors", "partner", "partners",
    "agent", "agents", "client", "clients", "customer", "customers", "customerservice",
    "customercare", "care", "guest", "guests", "social", "corporate", "event", "events",
    "concierge", "gm", "cruise", "cruises", "trip", "trips", "flight", "flights", "hotel",
    "hotels", "leisure", "vip", "wedding", "weddings", "honeymoon", "honeymoons", "escapes",
    "adventures", "getaways", "journeys", "dream", "dreams", "luxury", "member", "members",
    "safari", "safaris", "us", "eu",          # us@ became a person named "Us" (stage B)
    "shop", "store", "order", "orders",       # shop@ became "Shop" (stage C)
})


def is_generic_inbox(email: str) -> bool:
    """True for role/catch-all inboxes (info@, sales@, bookings@, ...)."""
    local = email.split("@", 1)[0] if "@" in email else ""
    if not local:
        return False
    if local in GENERIC_LOCALPARTS:
        return True
    root = re.split(r"[.\-+]", local, maxsplit=1)[0]
    return root in GENERIC_LOCALPARTS


def first_name_from_localpart(email: str) -> str:
    """Best-effort FIRST name from an email local-part, else '' (never guess blind).
    ``yves@x``→``Yves`` · ``gisa.hanson@x``→``Gisa`` · ``info@x``→``''`` · ``bookings2@x``→``''``.
    First non-role token wins (Western given-name-first order); non-Western order may be
    wrong, which is why every hit is flagged for review."""
    lp = re.sub(r"\d+", "", email.split("@")[0].lower())
    names = [t for t in re.split(r"[._+\-]", lp) if t and t not in ROLE_LOCALPARTS]
    if not names:
        return ""
    cand = names[0]
    if cand.isalpha() and 2 <= len(cand) <= 15 and re.search(r"[aeiou]", cand):
        return cand[:1].upper() + cand[1:]
    return ""


FREE_EMAIL_DOMAINS: frozenset[str] = frozenset({
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com",
    "aol.com", "live.com", "msn.com", "me.com", "mac.com", "protonmail.com",
    "proton.me", "yandex.com", "mail.com", "gmx.com", "gmx.net",
    # US ISP / regional-webmail — personal mailboxes, NEVER a company domain. Without these,
    # domain-recover extracts e.g. owner@bellsouth.net → "bellsouth.net" as a fake practice site.
    "bellsouth.net", "att.net", "sbcglobal.net", "comcast.net", "verizon.net", "cox.net",
    "charter.net", "earthlink.net", "windstream.net", "mindspring.com", "roadrunner.com",
    "frontier.com", "centurylink.net", "optonline.net", "netzero.net", "juno.com",
    "bellsouth.com", "ameritech.net", "pacbell.net", "prodigy.net", "embarqmail.com",
})

# Personal-email PARENT suffixes whose every subdomain is personal (Road Runner ships regionals:
# tampabay.rr.com, cfl.rr.com, …) — matched by suffix, not exact membership.
_PERSONAL_EMAIL_SUFFIXES: tuple[str, ...] = (".rr.com",)


def is_personal_email_domain(dom: str) -> bool:
    """True if ``dom`` is a personal-webmail / ISP host (free-email set OR a personal parent
    suffix) — i.e. never a company website. Use this over a bare ``in FREE_EMAIL_DOMAINS``
    wherever a subdomain'd ISP host (``tampabay.rr.com``) must also be rejected."""
    d = str(dom or "").strip().lower()
    return bool(d) and (d in FREE_EMAIL_DOMAINS or d.endswith(_PERSONAL_EMAIL_SUFFIXES))


# ── email SHAPE — junk that is not a contact at all (`email-shape` stage, T23) ─────────
# Layering: these live HERE, not in page_record.py, because extraction and the pipeline
# stage must share ONE definition. `page_record` imports them (the MIN_DESCRIPTION_CHARS
# triplication lesson). Widened 2026-09-05 from the travel-agency page-cache audit, which found
# 149 rows carrying an address the extraction-time regex let through.

# Local parts and domains that ship with a template and are nobody's contact.
# `filler@godaddy` is a live GoDaddy-builder site — working, so the
# PARKED_PATTERNS crawl check is right not to fire; the address is still not a contact.
_PLACEHOLDER_LOCAL = (r"user|you|your|name|first|firstname|lastname|email|e-?mail|username|"
                      r"example|sample|test|demo|someone|somebody|no-?reply|donotreply|abc|xyz|"
                      r"john\.?doe|jane\.?doe|address|filler|"
                      # MEASURED 2026-09-05 (travel-agency list, 8,704 records): every one of these shipped
                      # as a "person" because the old regex stopped at the line above.
                      r"mymail|myemail|youremail|yourmail|votre|template|placeholder|changeme|yourname")
_PLACEHOLDER_DOMAIN = (r"domain|example|yourdomain|yoursite|email|sentry|test|localhost|sample|"
                       r"godaddy|"
                       r"mailservice|address|adresse|yourcompany|mycompany")
EMAIL_PLACEHOLDER_RE = re.compile(rf"(?i)^(?:{_PLACEHOLDER_LOCAL})@|@(?:{_PLACEHOLDER_DOMAIN})\.")
# Asset filenames and tracking pixels that match the email shape.
EMAIL_ASSET_RE = re.compile(r"\.(png|jpe?g|gif|svg|webp|css|js)$", re.I)

# Social/profile hosts that are never a real company domain. Used by `normalize` (blank a
# social "website" so the gate rejects it as missing-domain), by `domain-recover` (don't
# recover a social URL as a company domain) and by `is_platform_email` below.
SOCIAL_HOSTS: frozenset[str] = frozenset({
    "instagram.com", "facebook.com", "m.facebook.com", "linkedin.com", "twitter.com",
    "x.com", "t.me", "youtube.com", "tiktok.com", "pinterest.com", "wa.me", "threads.net",
})

# Hosts whose mail is the PLATFORM's, never the business's: the socials above plus the
# site builders, monitoring and vocabulary hosts an extractor scrapes out of page chrome.
# Suffix-matched, so `sentry.wixpress.com` and `noreply.shopify.com` are covered.
_PLATFORM_EMAIL_SUFFIXES: tuple[str, ...] = tuple(sorted(SOCIAL_HOSTS)) + (
    "wix.com", "wixpress.com", "squarespace.com", "weebly.com", "wordpress.com",
    "wordpress.org", "godaddy.com", "shopify.com", "webflow.com", "duda.co", "jimdo.com",
    "sentry.io", "schema.org", "w3.org", "gstatic.com", "googleapis.com", "cloudflare.com",
)


# Junk words that are placeholder-y ANYWHERE in the local part, not just as its first token
# (`template.placeholder@gmail.com`). Deliberately tiny and unambiguous — `name` and `first`
# live in _PLACEHOLDER_LOCAL above and must NOT be here, or `name.surname@realco.com` dies.
_PLACEHOLDER_TOKENS: frozenset[str] = frozenset({
    "placeholder", "changeme", "yourname", "youremail", "yourmail", "mymail", "myemail",
    "dummy", "lorem", "ipsum",
})


def is_placeholder_email(email: str) -> bool:
    """True for a template/demo address that is nobody's contact (``youremail@address.com``,
    ``filler@godaddy.com``) or an asset filename read as an address."""
    addr = str(email or "").strip().lower()
    if "@" not in addr:
        return False
    if EMAIL_PLACEHOLDER_RE.search(addr) or EMAIL_ASSET_RE.search(addr):
        return True
    local = addr.split("@", 1)[0]
    return any(tok in _PLACEHOLDER_TOKENS for tok in re.split(r"[._+\-]", local))


def is_platform_email(email: str) -> bool:
    """True when the address belongs to a social network, site builder or monitoring host
    rather than to the business (``x@facebook.com``, ``y@sentry.wixpress.com``)."""
    dom = str(email or "").strip().lower().split("@")[-1]
    if not dom or "@" not in str(email or ""):
        return False
    return dom in SOCIAL_HOSTS or dom.endswith(tuple("." + s for s in _PLATFORM_EMAIL_SUFFIXES)) \
        or dom in _PLATFORM_EMAIL_SUFFIXES


def email_claims_name(name: str, email: str) -> bool:
    """Does this address belong to this name? Local part vs first / last / first+last /
    initial+last / first+initial. Strict — a wrong pairing puts a real person's name on
    someone else's inbox. Shared by page_record's card rule + ``_attach_emails`` and by the
    ``email-shape`` stage's free half of the name↔email check (it narrows what the LLM rung
    is paid to judge; a ``False`` here means "unproven", NOT "wrong")."""
    parts = [x for x in re.split(r"[^a-z]+", str(name or "").lower()) if x]
    if len(parts) < 2:
        return False
    first, last = parts[0], parts[-1]
    local = re.sub(r"[^a-z]", "", str(email or "").split("@", 1)[0].lower())
    return bool(local) and local in {first, last, first + last, last + first,
                                     first[0] + last, first + last[0]}


_NAME_TOKEN = re.compile(r"[\W\d_]+")


def fold_accents(s: str) -> str:
    """``Quiñónez`` → ``Quinonez``. Fold BOTH sides before comparing a name with page/SERP text —
    a folded token cannot match an accented haystack."""
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))


def name_tokens(s: str) -> list[str]:
    """Letter tokens of a name (or any text), accent-folded, lowercased, single letters dropped.

    ⚠️ Accents are FOLDED, never split on. The old `[^A-Za-z]+` split cut `Quiñónez` into
    `['qui', 'nez']` and `Sebastián` into `['sebasti']`, so every phrase/substring check on an
    accented name failed — in `same_person` and in the SERP finder's grounding (MEASURED
    2026-09-11, an internal run log). Letters of other scripts survive as
    tokens (`靜芳 蔡` → `['靜芳']`; single glyphs drop with the single-letter rule, as before).
    """
    return [t for t in _NAME_TOKEN.split(fold_accents(s).lower()) if len(t) > 1]


def same_person(a: str, b: str) -> bool:
    """Surname + first initial: ``Jen BoisClaire`` == ``Jennifer BoisClaire``. Token overlap scored
    that pair as two people in the first find-people bake-off. Shared by the serper finder's
    grounding and by ``people_from_cache``'s cross-source merge."""
    ta, tb = name_tokens(a), name_tokens(b)
    return bool(ta and tb) and ta[-1] == tb[-1] and ta[0][0] == tb[0][0]


# ── decision-maker ranking (ported verbatim from the lead pipeline's predicates) ──

_SENIOR_PATTERN = re.compile(
    r"\b(?:owner|founder|co[- ]?founder|ceo|coo|cmo|cfo|cto|cio|cro|"
    r"president|vp|vice[- ]?president|chairman|chairwoman|chair|"
    r"director|head|chief|principal|partner|executive|"
    r"managing|manager|md|proprietor|entrepreneur|titolare|"
    r"advisor|adviser|consultant|designer|specialist|expert|planner|"
    r"agent|professional|strategist|architect|curator)\b",
    re.IGNORECASE,
)

_HARD_JUNIOR_PATTERN = re.compile(
    r"\b(?:intern|trainee|apprentice|student|volunteer|receptionist|secretary|"
    # not employed → cannot hold budget in ANY niche; same class as the four above.
    r"retired|unemployed|open\s+to\s+work|seeking\s+(?:work|employment|opportunit\w*))\b",
    re.IGNORECASE,
)

_SOFT_JUNIOR_PATTERN = re.compile(
    r"\b(?:junior|jr\.?|assistant|coordinator|associate|analyst|clerk)\b",
    re.IGNORECASE,
)

_EXECUTIVE_ASSISTANT_PATTERN = re.compile(r"\bexecutive\s+assistant\b", re.IGNORECASE)

# ── title normalization (see normalize_title) ────────────────────────────────

# Abbreviation → canonical phrase, expanded token-wise so a caller's term and a lead's
# title meet in ONE form: 'CTO' and 'Chief Technology Officer' both become
# 'chief technology officer', so either one matches the other.
# ⚠️ 'md' is deliberately ABSENT — it is Medical Doctor far more often than Managing
#    Director (861 rows in the 9-niche corpus, all physicians); mapping it would promote
#    every doctor to director rank. Same reason 'it' is absent (the pronoun collides).
_ABBREV: dict[str, str] = {
    "ceo": "chief executive officer", "coo": "chief operating officer",
    "cfo": "chief financial officer", "cto": "chief technology officer",
    "cio": "chief information officer", "cmo": "chief marketing officer",
    "cro": "chief revenue officer", "cpo": "chief product officer",
    "cso": "chief officer", "cxo": "chief officer", "chro": "chief human resources officer",
    "vp": "vice president", "evp": "executive vice president",
    "svp": "senior vice president", "gm": "general manager",
    "mgr": "manager", "dir": "director", "pres": "president", "exec": "executive",
    "supt": "superintendent", "supv": "supervisor", "asst": "assistant",
    "admin": "administrative", "sr": "senior", "snr": "senior", "jr": "junior",
    "ops": "operations", "hr": "human resources", "mktg": "marketing",
    "eng": "engineering", "chmn": "chairman", "svcs": "services",
    # Non-English heads-of-business. Measured in the corpus (our EU + LATAM pulls),
    # where they scored 40 'unranked' and sailed past every filter. Token-wise, so
    # 'gerente general' → 'manager general' (tier 30) — conservative, not exact.
    # ⚠️ 'chef' is deliberately ABSENT: French for 'head' but ALSO a literal cook
    #    (1,670 corpus rows, mostly kitchens) — and 'cook' is a never-contact title.
    "propietario": "owner", "proprietario": "owner", "propriétaire": "owner",
    "proprietaire": "owner", "titolare": "owner", "inhaber": "owner",
    "eigenaar": "owner", "dueno": "owner", "dueño": "owner",
    "gerente": "manager", "jefe": "head", "responsable": "manager",
    "directeur": "director", "direttore": "director", "direccion": "director",
    "geschaftsfuhrer": "managing director", "zaakvoerder": "managing director",
    "amministratore": "managing director",
    "presidente": "president", "president": "president",
    "fundador": "founder", "fondatore": "founder", "fondateur": "founder",
    "grunder": "founder", "socio": "partner",
}

# Phrases where a senior WORD is not a senior ROLE. Deleted before tier matching only —
# a 'Product Owner' is a scrum role, an 'HR Business Partner' is an IC. Measured: 2,340
# corpus rows (Product Owner alone is 452) were ranking as owner/C-suite.
# Priority terms still see the FULL title, so `decision_makers: ["product owner"]` works.
_FALSE_SENIOR = re.compile(
    r"\b(?:product|service|services|program|programme|system|platform|process|data|"
    r"feature|engagement|technical|security|risk|portfolio|backlog|application|"
    r"delivery|solution|project|content|domain|value\s+stream|p\s*l)\s+owner\b"
    r"|\bbusiness\s+partner\b",
    re.IGNORECASE,
)

# Whole-string placeholders that are NOT a title. Exporters write these literally;
# without this they score 40 ('titled but unranked') and are kept — 1,948 rows of the
# literal string 'NULL' in the corpus.
_JUNK_TITLES: frozenset[str] = frozenset({
    "", "null", "none", "n a", "na", "nan", "nil", "unknown", "unspecified",
    "not applicable", "not available", "tbd", "test", "x", "xx", "xxx", "no title",
    # link / widget text a scraper or QuickEnrich's census stored as the title (2026-10-04: 'Profile' on 4 of 69 Maps people)
    "profile", "view profile", "my profile", "bio", "view bio", "read more", "learn more", "call me", "contact me",
    "email me", "our agents", "our team", "meet the team",
})

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize_title(title: str) -> str:
    """Canonical form of a job title: lowercase · punctuation → space · abbreviations
    expanded · placeholders → ``""``.

    Every title-matching path runs through this, on BOTH sides of the comparison, so
    ``CTO`` == ``Chief Technology Officer``, ``Co-Founder`` == ``Cofounder`` ==
    ``Co Founder``, ``C.T.O.`` == ``CTO``, ``VP of Ops`` == ``Vice President of
    Operations``. Without it a caller term is ``re.escape``-d against the raw string and
    none of those pairs match.

    Doubles as the ``seniority_level`` normalizer — that column carries the same drift
    (``C-Suite`` / ``c_suite`` / ``csuite``).
    """
    t = str(title or "").lower().replace(".", "")      # 'c.t.o.' → 'cto', 'sr.' → 'sr'
    # Fold accents to ASCII BEFORE stripping punctuation, or 'Président' becomes the
    # two junk tokens 'pr sident' and scores 40. 2,369 corpus rows carry non-ASCII.
    t = fold_accents(t)
    t = _NON_ALNUM.sub(" ", t).strip()
    t = " ".join(_ABBREV.get(w, w) for w in t.split())
    # 'cofounder' → 'co founder' so the existing `co[-\s]?founder` patterns still fire
    t = re.sub(r"\bco(founder|owner|ceo|president|chair\w*)\b", r"co \1", t)
    t = re.sub(r"\s+", " ", t).strip()
    return "" if t in _JUNK_TITLES else t


def decision_maker_terms(raw) -> tuple[str, ...]:
    """Normalize a config's decision-maker list into ordered match terms.

    Accepts a YAML list (``["founder", "Coordination Manager"]``) or a comma string
    (``"founder, Coordination Manager"``) — both shapes appear in existing pipelines.
    Order is preserved: it IS the priority.
    """
    if raw is None:
        return ()
    items = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
    out = [normalize_title(x) for x in items]
    return tuple(x for x in out if x)


# ── decision-maker ranking (see rank_decision_maker) ──────────────────────────

# Universal non-buyers: the retail/service floor. A B2B purchase decision never sits
# with a cashier, in ANY niche — which is what earns these a place in the global rule.
# Contrast `sales`/`finance`/`hr`: noise for a freight campaign but the literal ICP for
# a fractional-CFO offer, so those stay per-pipeline `also_park`, never global.
_NEVER_TITLE_PATTERN = re.compile(
    r"\b(?:server|waiter|waitress|cashier|barista|bartender|busser|dishwasher|"
    r"host|hostess|line\s+cook|prep\s+cook|cook|crew\s*member|crew|"
    r"delivery\s+driver|driver|courier|janitor|custodian|cleaner|housekeep\w*|"
    r"security\s+guard|valet|greeter|stocker|bagger|packer|picker|"
    r"cart\s+attendant|team\s+member|sales\s+associate)\b",
    re.IGNORECASE,
)

# Buying-authority tiers, best first. Checked in order; first match wins.
_RANK_TIERS: tuple[tuple[int, re.Pattern], ...] = (
    (10, re.compile(r"\b(?:owner|founder|co[-\s]?founder|proprietor|principal|partner|"
                    r"ceo|coo|cfo|cto|cio|cmo|cro|cso|chief|president|"
                    r"vp|vice[-\s]?president|evp|svp|chairman|chairwoman)\b", re.IGNORECASE)),
    (20, re.compile(r"\b(?:director|head|superintendent|general\s+manager|gm)\b", re.IGNORECASE)),
    (30, re.compile(r"\b(?:manager|managing|supervisor|foreman|controller)\b", re.IGNORECASE)),
)

# `seniority_level` fallback, used only when the TITLE yields no rank — sources differ
# on which of the two columns they populate (AI-Ark fills both; Apollo fills neither).
# Keys are stored NORMALIZED (`normalize_title`), so 'C-Suite' / 'c_suite' / 'csuite'
# all collapse to one entry and the lookup below can't miss on punctuation drift.
_SENIORITY_RANK: dict[str, int] = {normalize_title(k): v for k, v in {
    "owner": 10, "founder": 10, "partner": 10, "c_suite": 10, "csuite": 10,
    "c-suite": 10, "c-level": 10, "clevel": 10, "cxo": 10, "executive": 10,
    "vp": 10, "vice president": 10, "evp": 10, "svp": 10,
    "director": 20, "head": 20,
    "manager": 30, "management": 30, "supervisor": 30,
    "senior": 40, "mid": 40, "mid-level": 40, "staff": 40, "individual contributor": 40,
}.items()}
_SENIORITY_NEVER = frozenset(normalize_title(k) for k in
                             {"entry", "entry-level", "junior", "intern", "internship",
                              "trainee", "training"})

# Assigned to a contact carrying neither a title nor a seniority. Kept (the pipeline's
# non-decision-maker stage does NOT park a blank title, so dropping it here would make
# discovery stricter than the pipeline) but ranked last, so it is only ever taken when
# nothing better exists on the domain.
_RANK_UNKNOWN = 50
_RANK_TITLED_UNRANKED = 40


def rank_decision_maker(title: str, seniority: str = "",
                        priority_terms: tuple[str, ...] = ()) -> int | None:
    """Buying-authority rank for one contact. **Lower is better; None means never contact.**

    Scale: ``0..len(priority_terms)-1`` caller terms · ``10`` owner/C-suite ·
    ``20`` director/head · ``30`` manager · ``40`` titled but unranked · ``50`` no title.

    ``priority_terms`` are matched before the base tiers and in the order given, so a
    caller can lift 'logistics' above a CEO for a freight campaign without loosening the
    global rule for every other niche. They cannot resurrect a hard-junior or a
    retail-floor title — 'Supply Chain Intern' stays ``None`` however you rank it.

    ``seniority`` is the ``seniority_level`` column and is a FALLBACK only: it is read
    when the title yields no rank, never to override one.

    Both sides are run through ``normalize_title`` first, so casing, punctuation and
    abbreviations can't cause a miss — pass terms through ``decision_maker_terms``.
    """
    t = normalize_title(title)
    s = normalize_title(seniority)

    if t:
        if _EXECUTIVE_ASSISTANT_PATTERN.search(t) or _HARD_JUNIOR_PATTERN.search(t):
            return None
        if _NEVER_TITLE_PATTERN.search(t):
            return None
        for i, term in enumerate(priority_terms):
            term = normalize_title(term)     # idempotent; tolerates a raw term
            if term and re.search(rf"\b{re.escape(term)}\b", t):
                return i
        # Tiers see the title with false-senior phrases removed, so 'Product Owner'
        # falls through to unranked while 'VP - Product Owner' still ranks on the VP.
        tiered = _FALSE_SENIOR.sub(" ", t)
        for score, pat in _RANK_TIERS:
            if pat.search(tiered):
                return score
        if _SOFT_JUNIOR_PATTERN.search(t) and not _SENIOR_PATTERN.search(t):
            return None

    if s:
        if s in _SENIORITY_NEVER:
            return None
        if s in _SENIORITY_RANK:
            return _SENIORITY_RANK[s]

    return _RANK_TITLED_UNRANKED if t else _RANK_UNKNOWN
