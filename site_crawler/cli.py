"""site-crawler: domains in -> company pages, people and emails out.

    site-crawler crawl domains.csv                    # free tier + Jina (+ Tavily if keyed)
    site-crawler crawl domains.csv --find-people      # also open team/contact pages for people
    site-crawler crawl domains.txt --free-only        # plain fetch only, $0
    site-crawler crawl domains.csv --pages 5          # + up to 5 more of each site's pages (text kept)
    site-crawler crawl domains.csv --no-jev           # skip the paid page-status check (auto-skipped with no key)
    site-crawler show acme.com                        # print one cached record's text
    site-crawler report                               # per-engine win rates over every run

Input: a .txt (one domain per line) or a .csv (column `domain`, `website` or `--column`).
Output (in --out-dir, default ./out):
    companies.csv  one row per domain: crawl status, page_status (Jev), mx, copyright_year, engines, company name, description,
                   general emails, phone, socials, people count, page text
    people.csv     one row per person found on the site (name, title, email, linkedin, page)
Every domain's full record (every fetched page's text + what was extracted) is cached at
<cache-dir>/<project>/pages/<domain>.json; <cache-dir> is $PAGE_CACHE_DIR, else ./cache. A cached
domain is never re-fetched (cost $0) unless --refresh. Dead domains (no DNS, 404, parked) are
remembered in <cache-dir>/<project>/ledger.jsonl and skipped on re-runs.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

from site_crawler import checks, core, page_record, spend_guard
from site_crawler.env import load_env

COMPANY_COLS = ["domain", "status", "page_status", "page_kind", "mx", "copyright_year", "engines", "pages", "company_name", "description", "business_type",
                "emails", "phone", "linkedin", "facebook", "instagram", "people", "redirected_to",
                "text"]
PAID_ENGINES = {"jina-direct", "jina-browser", "tavily-extract"}
PEOPLE_COLS = ["domain", "first_name", "last_name", "title", "email", "linkedin", "found_on", "source"]


def clean_domain(raw: str) -> str:
    """'https://www.Acme.com/about' -> 'acme.com'."""
    raw = (raw or "").strip().lower()
    if not raw:
        return ""
    host = urlparse(raw if "://" in raw else f"http://{raw}").hostname or ""
    return host.removeprefix("www.")


def read_domains(path: Path, column: str | None) -> list[str]:
    if path.suffix.lower() == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            cols = reader.fieldnames or []
            col = column or next((c for c in ("domain", "website", "url") if c in cols), None)
            if col is None:
                sys.exit(f"{path}: no `domain`/`website`/`url` column; pass --column. Columns: {cols}")
            raw = [row.get(col, "") for row in reader]
    else:
        raw = path.read_text(encoding="utf-8").splitlines()
    seen: dict[str, None] = {}
    for r in raw:
        d = clean_domain(r)
        if d and "." in d:
            seen.setdefault(d, None)
    return list(seen)


def _company_row(domain: str, status: str, engines: list[str], rec: dict | None, chk: dict | None = None) -> dict:
    row = {"domain": domain, "status": status or "ok", "engines": ">".join(engines)}
    chk = chk or {}
    row.update(page_status=chk.get("page_status", ""), page_kind=chk.get("page_kind", ""),
               mx=chk.get("mx", ""), copyright_year=chk.get("copyright_year") or "")
    if not rec:
        return row
    cd = rec.get("company_details") or {}
    social = cd.get("social_media") or {}
    row.update(
        company_name=cd.get("company_name", ""), description=cd.get("description", ""),
        business_type=cd.get("business_type", ""), emails="; ".join(cd.get("emails") or []),
        phone=cd.get("phone", ""), linkedin=social.get("company_linkedin", ""),
        facebook=social.get("company_facebook", ""), instagram=social.get("company_instagram", ""),
        people=len(page_record.people(rec)),
        pages=len((rec.get("website") or {}).get("pages") or {}),
        redirected_to=(rec.get("website") or {}).get("redirected_to", ""),
        text=re.sub(r"\n\s*\n+", "\n\n", page_record.record_text(rec)).strip(),
    )
    return row


def _people_rows(domain: str, rec: dict | None) -> list[dict]:
    return [{"domain": domain, **{k: p.get(k, "") for k in PEOPLE_COLS[1:]}}
            for p in page_record.people(rec or {})]


def _write(path: Path, cols: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def cmd_crawl(a: argparse.Namespace) -> int:
    load_env()
    domains = read_domains(Path(a.input), a.column)[: a.limit or None]
    cache_root = Path(a.cache_dir)
    ledger = core.Ledger(cache_root / a.project / "ledger.jsonl")
    cached = {d: page_record.read_record(page_record.record_path(a.project, d, cache_root))
              for d in domains}
    todo = [d for d in domains if a.refresh or cached[d] is None]
    print(f"{len(domains)} domains · {len(domains) - len(todo)} cached ($0) · {len(todo)} to crawl",
          flush=True)

    off = {e.strip() for e in (a.skip or "").split(",") if e.strip()}
    if a.free_only:
        off |= PAID_ENGINES
    if not os.environ.get("JINA_AI_API_KEY") and not off >= {"jina-direct", "jina-browser"}:
        print("no JINA_AI_API_KEY -> skipping the Jina tiers", flush=True)
        off |= {"jina-direct", "jina-browser"}
    if not (os.environ.get("TAVILY_API_KEY") or os.environ.get("TAVILY_DEV_API_KEY")) \
            and "tavily-extract" not in off:
        print("no TAVILY_API_KEY -> skipping the Tavily tier", flush=True)
        off.add("tavily-extract")
    results: dict[str, core.DomainResult] = {}
    if todo:
        results = core.enrich_batch(
            todo, policy=core.DEFAULT_POLICY, ledger=ledger, run_id=core.make_run_id(),
            csv_path=Path(a.input), niche=a.project, timeout_s=a.timeout, workers=a.workers,
            disable_engines=sorted(off), cache_root=cache_root,
            people_groups=core.people_groups_from(None) if a.find_people else None,
            extra_pages=a.pages,
        )

    paths = {d: page_record.record_path(a.project, d, cache_root) for d in domains}
    recs = {d: page_record.read_record(p) for d, p in paths.items()}
    chks: dict[str, dict] = {}
    if not a.no_checks:
        if not a.no_mx and not checks.has_dig():
            print("no `dig` on PATH -> skipping the MX check (brew install bind / apt install dnsutils)", flush=True)
        if not a.no_jev and not checks.openrouter_key():
            print("no OPENROUTER_API_KEY -> skipping the Jev page-status check", flush=True)
        chks, st = checks.run_checks(recs, do_mx=not a.no_mx, do_jev=not a.no_jev, workers=a.workers)
        for d, rec in recs.items():
            if rec is not None:
                page_record.write_record(paths[d], rec)       # checks are cached in the record
        if st["jev_calls"] or st["jev_errors"]:
            print(f"page-status (Jev): {st['jev_calls']} judged · ${st['jev_cost']:.4f} · errors {st['jev_errors']}")

    companies, people = [], []
    for d in domains:
        rec = recs[d]
        r = results.get(d)
        status = r.final_status if r else ("" if rec else (ledger.last_status(d) or "not_crawled"))
        companies.append(_company_row(d, status, r.engines_tried if r else [], rec, chks.get(d)))
        people += _people_rows(d, rec)

    out = Path(a.out_dir)
    _write(out / "companies.csv", COMPANY_COLS, companies)
    _write(out / "people.csv", PEOPLE_COLS, people)
    got = sum(1 for c in companies if c["status"] == "ok")
    print(f"\ngot {got}/{len(domains)} sites · {len(people)} people · "
          f"spent ${spend_guard.spent_usd():.4f} this run")
    print(f"-> {out / 'companies.csv'}\n-> {out / 'people.csv'}")
    return 0


def cmd_show(a: argparse.Namespace) -> int:
    rec = page_record.read_record(
        page_record.record_path(a.project, clean_domain(a.domain), Path(a.cache_dir)))
    if rec is None:
        print(f"no cached record for {a.domain}")
        return 1
    print(json.dumps(rec, indent=2, ensure_ascii=False) if a.json else page_record.record_text(rec))
    return 0


def cmd_report(a: argparse.Namespace) -> int:
    print(core.engine_report(core.Ledger(Path(a.cache_dir) / a.project / "ledger.jsonl")))
    return 0


def main(argv: list[str] | None = None) -> int:
    load_env()          # before argparse: PAGE_CACHE_DIR may come from .env
    p = argparse.ArgumentParser(prog="site-crawler", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cache-dir", default=os.environ.get("PAGE_CACHE_DIR") or "cache",
                   help="where page records live (default $PAGE_CACHE_DIR, else ./cache)")
    p.add_argument("--project", default="default", help="cache namespace, e.g. one per list")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("crawl", help="crawl a list of domains")
    c.add_argument("input", help=".txt (one domain per line) or .csv")
    c.add_argument("--column", help="CSV column holding the domain/website")
    c.add_argument("--out-dir", default="out")
    c.add_argument("--find-people", action="store_true",
                   help="also open about/team/contact pages to find people")
    c.add_argument("--pages", type=int, default=0, metavar="N",
                   help="also follow up to N of the homepage's own links per site and keep their text")
    c.add_argument("--no-checks", action="store_true", help="skip the MX / copyright / page-status checks")
    c.add_argument("--no-mx", action="store_true", help="skip the MX (mail server) check")
    c.add_argument("--no-jev", action="store_true", help="skip the Jev page-status check (~$0.10 / 1,000 pages)")
    c.add_argument("--free-only", action="store_true", help="plain fetch only, no Jina/Tavily")
    c.add_argument("--skip", help="comma list of engines to skip: jina-direct,jina-browser,tavily-extract")
    c.add_argument("--refresh", action="store_true", help="re-fetch domains already cached")
    c.add_argument("--limit", type=int, default=0, help="crawl only the first N domains")
    c.add_argument("--workers", type=int, default=16)
    c.add_argument("--timeout", type=int, default=12, help="seconds per plain fetch")
    c.set_defaults(fn=cmd_crawl)

    s = sub.add_parser("show", help="print one cached domain")
    s.add_argument("domain")
    s.add_argument("--json", action="store_true", help="the full record instead of the text")
    s.set_defaults(fn=cmd_show)

    r = sub.add_parser("report", help="per-engine win rates over every run in this project")
    r.set_defaults(fn=cmd_report)

    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
