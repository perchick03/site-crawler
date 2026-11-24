"""Evidence pages — open the few inner pages that carry a niche's deciding facts (a deals / transactions page,
a listings page) and KEEP their text in the JSON page record, next to home and about.

The find-people leg's discovery pattern (core.find_people), reused: the links the homepage actually offers first,
then ONE blind guess per group (the group's first path), a small fetch budget, stop at the first transport error.
MEASURED for the people leg (travel-agency list, 2026-09-04): discovered links 18/19 viable, blind guesses 9/309 — so the
guess is a single last resort. Unlike the people leg the text is kept (add_page keep_text=True), minus the
lines it shares with the homepage (nav / footer chrome, core.strip_shared_chrome), so a later filter or a
personalization prompt can read it from the cache. Which groups is POLICY: the niche config passes them.

Cache-on-miss: a record whose ``website.evidence`` already names a group is not re-fetched for it.
"""
from __future__ import annotations

from typing import Callable
from urllib.parse import urljoin

from site_crawler.core import TRANSPORT_ERRORS, in_page_group, same_host, strip_shared_chrome
from site_crawler.page_record import add_page

MAX_EVIDENCE_CHARS = 6000


def _home(record: dict) -> dict:
    return ((record.get("website") or {}).get("pages") or {}).get("home") or {}


def evidence_targets(record: dict, groups: list[tuple[str, list[str]]]) -> list[tuple[str, list[str]]]:
    """Per still-missing group: candidate URLs, discovered homepage links first, then one blind guess."""
    home = _home(record)
    base = home.get("url") or ""
    if not base:
        return []
    done = (record.get("website") or {}).get("evidence") or {}
    links = [urljoin(base, u) for u in home.get("links") or []]
    links = [u for u in links if same_host(u, base)]
    root = base.rstrip("/")
    out = []
    for g, paths in groups:
        if g in done:
            continue
        cands = [u for u in links if in_page_group(u, paths)]
        guess = f"{root}/{paths[0].strip('/')}"
        if guess.rstrip("/") not in {c.rstrip("/") for c in cands}:
            cands.append(guess)
        out.append((g, cands))
    return out


def fetch_evidence(record: dict, groups: list[tuple[str, list[str]]],
                   fetch: Callable[[str], tuple[str, str, str]], budget: int = 3) -> dict:
    """Open up to ``budget`` evidence pages and add the viable ones to ``record`` (in place).

    ``fetch(url) -> (text, html, err)``. A page is viable when it has ≥200 chars of its own text after the
    homepage's chrome is cut. Every group that was tried is stamped in ``website.evidence`` (url or ""),
    so a re-run does not fetch it again. Returns ``{group: url}`` of the pages kept."""
    home_text = _home(record).get("text") or ""
    w = record.setdefault("website", {})
    stamp = w.setdefault("evidence", {})
    kept, spent = {}, 0
    for g, cands in evidence_targets(record, groups):
        stamp[g] = ""
        for url in cands:
            if spent >= budget:
                return kept
            spent += 1
            text, html, err = fetch(url)
            if err:
                if err.split(":", 1)[0] in TRANSPORT_ERRORS:
                    return kept
                continue
            own = strip_shared_chrome(text, home_text)
            if len(own.strip()) < 200 or own.strip() == home_text.strip():
                continue
            add_page(record, url, text=own[:MAX_EVIDENCE_CHARS], html=html, key=f"evidence-{g}")
            stamp[g] = kept[g] = url
            break
    return kept


def evidence_text(record: dict, max_chars: int = 3000) -> str:
    """The kept evidence pages as one block, ``[group] text`` per page, capped per page."""
    pages = (record.get("website") or {}).get("pages") or {}
    parts = [f"[{k.removeprefix('evidence-')}] {(v.get('text') or '').strip()[:max_chars]}"
             for k, v in pages.items() if k.startswith("evidence-") and (v.get("text") or "").strip()]
    return "\n\n".join(parts)
