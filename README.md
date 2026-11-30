# site-crawler

Give it a list of company domains; get back each site's text, company details (name, description,
general emails, phone, socials) and the **people** listed on it (name, title, email, LinkedIn).
Standard library only: no browser, no Playwright, nothing to `pip install` beyond the package.

It never fights a CAPTCHA itself. It **sidesteps** them: plain request from your machine first,
and only what fails goes up a ladder of hosted services that run real browsers on good IPs.

```
urllib (free, your IP)  ->  Jina direct  ->  Jina browser  ->  Tavily
   ~87% of sites           TLS / IP / redirect       JS-only sites      hard bot walls
                           failures                  and soft blocks    (last resort, ~200x Jina)
```

On ~180,000 domains of our own crawl logs: **74.7% returned a page; bot protection blocked 6.3% at
least once, and the ladder recovered about half — only 3.2% stayed lost to bot walls.** Most of
what never comes back is dead (no DNS, 404, parked). What this costs: Jina is ~$0.04 per 1,000
domains that reach it; Tavily ~1.5 cents per domain that reaches it.

## Install

```bash
pip install git+https://github.com/perchick03/site-crawler.git
# or, from a clone:  pip install -e '.[test]'
```

Python 3.10+. Put your keys in a `.env` in the folder you run from (see `.env.example`):

```
JINA_AI_API_KEY=...      # https://jina.ai  — the recovery tier (strongly recommended)
TAVILY_API_KEY=...       # https://tavily.com — optional last resort
OPENROUTER_API_KEY=...   # optional: the Jev page-status check (https://openrouter.ai)
PAGE_CACHE_DIR=...       # optional: where page records are stored (default ./cache)
```

A missing key just skips that tier or check (it says so when the run starts). The MX check needs the
`dig` command (`brew install bind` / `apt install dnsutils`); without it, it is skipped.

## Use

```bash
site-crawler crawl domains.csv                    # page text + company details
site-crawler crawl domains.csv --find-people      # also open about/team/contact pages for people
site-crawler crawl domains.txt --free-only        # $0: plain fetch only
site-crawler crawl domains.csv --pages 5          # + up to 5 more of each site's own pages (services, pricing…)
site-crawler crawl domains.csv --pages-for "case-studies,clients;pricing"   # open THOSE page kinds, keep their text
site-crawler crawl domains.csv --find-people --top 3                        # people.csv: 3 best decision-makers per site
site-crawler crawl domains.csv --find-people --rank-first "operations,logistics"  # your titles outrank the CEO
site-crawler crawl domains.csv --find-people --skip tavily-extract   # people runs: Tavily finds no people
site-crawler show acme.com                        # the cached text of one site (--json for everything)
site-crawler report                               # per-engine win rate / latency over all runs
```

Input: a `.txt` (one domain or URL per line) or a `.csv` with a `domain`, `website` or `url` column
(or `--column NAME`). URLs are cleaned to bare domains and de-duplicated.

Output in `./out/`:

| file | one row per | columns |
|---|---|---|
| `companies.csv` | domain | status, page_status, page_kind, mx, copyright_year, engines tried, pages fetched, company_name, description, business_type, emails (general inboxes), phone, linkedin / facebook / instagram, people count, page text |
| `people.csv` | person found, best decision-maker first | domain, rank, first_name, last_name, title, email, linkedin, found_on (page), source |

`status` is `ok` or why it failed: `dns_dead`, `http_error_404`, `parked`, `bot_check_page`,
`exhausted: <last failure>` (every engine tried), … — the full list is `core.Status`.

**Re-runs are free.** Every site's full record is cached at
`$PAGE_CACHE_DIR/<project>/pages/<domain>.json` (default `./cache/…`) and never fetched again unless
`--refresh`; dead domains are remembered in the ledger and skipped. Use `--project NAME` to keep
separate lists apart.

## Is the company alive? Three checks

Run on every domain after the crawl (skip all with `--no-checks`), stored in the page record under `checks`,
so a re-run never pays twice:

| column | what | cost |
|---|---|---|
| `mx` | `no-mx` (cannot receive email: treat as dead) · `google` · `microsoft` · `gateway` (Proofpoint, Mimecast…: mail to a person is filtered hard, the company is fine) · `other` · `dns-unknown` (DNS did not answer: retried next run, never read as no-mx) | $0, needs `dig` |
| `copyright_year` | newest © year in the homepage footer, blank = none. An old year (≤ 2-3 years back) flags an abandoned site | $0 |
| `page_status` | `real` · `thin` (loads, no real description) · `error` (error page or bot wall) · `dead` (parked / for sale, closed or acquired, hacked or spam, not a company, adult / gambling). `page_kind` says which | ~$0.10 / 1,000 pages, needs `OPENROUTER_API_KEY`; `--no-jev` skips |

The MX check also runs on domains whose website never loaded: a dead site with a live mail server is usually
a live company. `page_status` judges page HEALTH only, not whether the company fits your offer.

**How good is `page_status`?** It is a Jev decision model (`typesafe/jev-1.14-20261014`, 4 questions),
built to replace an LLM prompt that cost 8× more. On 451 labelled pages: **89% correct vs the LLM's 92%**
(held-out slice, n=175, ±~5 pts), with only ~1% of real sites called dead. Its main miss: a page that is
only a title and menus can come back `real` instead of `thin`. Do not edit the questions in
`page_status_spec.py` without re-labelling: the thresholds were fitted to them.

## The page cache — for your own LLM pass or extraction later

The record keeps **the text of every page fetched** (homepage, about page, the team/contact pages
`--find-people` opened, the extra pages `--pages N` followed), plus what was extracted from each:

```json
{"domain": "acme.com", "fetched_at": "...",
 "people": [{"first_name", "last_name", "email", "title", "linkedin", "source", "info", "found_on"}],
 "company_details": {"emails", "phone", "address", "social_media", "company_name", "business_type", "description"},
 "website": {"pages": {"home":     {"url", "engine", "text", "emails", "phones", "links", "people", ...},
                       "about-us": {...}, "services": {...}},
             "crawl": {"fetched", "secs", ...}}}
```

So a later step never re-crawls: loop over the folder, hand `record_text(rec)` (all pages, one
`=== PAGE (url) ===` banner each) to your model, or read `website.pages.<page>.links` / `.emails`
for more fields. Text is capped per page; raw HTML is not stored.

```python
import json, pathlib
from site_crawler import page_record
for f in pathlib.Path("cache/default/pages").glob("*.json"):
    rec = json.loads(f.read_text())
    text = page_record.record_text(rec)        # -> your LLM prompt
```

**`--pages-for "case-studies,clients;pricing"`** opens the page KINDS you name on each site and keeps their
text as `evidence-<kind>` pages (`;` between kinds, `,` between alternative paths for one kind). It uses the
links the homepage offers first, then one guessed path per kind, at most `--pages-budget` (3) fetches per
site, free (plain fetch). A kind already tried on a site is remembered and not fetched again. Use it when
your filter or your copy needs one specific page (deals, listings, case studies, pricing). Sites only
Jina/Tavily could read may not open on a plain fetch.

**`--pages N`** follows up to N of the homepage's own links, in page order (so the menu comes
first): same site only, no files (pdf/images), no deep paths like blog posts, stops if the host
starts timing out. It works on the free tier and both Jina tiers; a Tavily-recovered site gets its
homepage only. On Jina every extra page is billed (~770 tokens, ~$0.00004 each).

**Spend is capped at $2 per run** by default. `CRAWL_SPEND_CAP=10` raises it,
`CRAWL_ALLOW_SPEND=1` removes it. Every paid call is logged to `logs/costs-api.csv`.

## What the people list is (and isn't)

**Ranked by buying authority** (`rank`, lower is better): your `--rank-first` terms (0, 1, …) · 10 owner /
founder / C-suite / partner / VP · 20 director / head · 30 manager · 40 another title · 50 no title ·
`never` = a title that never buys (intern, cashier, driver, executive assistant…, sorted last and dropped by
`--top`). Abbreviations and other languages are normalised (`CTO` = `Chief Technology Officer`,
`Propietario` = owner), and "Product Owner" / "Business Partner" are not counted as owners. The same rule
picks who we contact in our own pipeline.

People come from the page itself, no LLM: schema.org `Person` data, team-grid layouts (name with
the role next to it), `mailto:` links matched strictly to a name (`jane@acme.com` next to
"Jane Roe"). It is **raw evidence** — expect some noise on busy pages (a heading read as a name, which can rank
high when its "title" contains President; a
regulator's email in a footer). Filter it before you send anything: require a first name, drop
emails on other domains, and verify emails before use.

## Why it works this way

**[PLAYBOOK.md](PLAYBOOK.md)** has every setting, why it has its value, and the measurement behind
it. The ones that matter most if you build your own:

1. **Send a real browser User-Agent.** Cloudflare bans the default Python one outright:
   0 of 30 domains without it, 26 of 30 with it.
2. **First request from your own IP, not a datacenter.** A plain fetch from a home/office line gets
   ~87% of small-business sites for free.
3. **Max 3 requests at a time per hosting IP.** GoDaddy fronts hundreds of small sites behind two
   IPs; hit it with 16 workers and it silently drops you (0% answered after 03:30 one night).
4. **Recognise a block page** (`Just a moment...`, `Verifying you are human`, `Performance &
   security by Cloudflare`) and escalate, instead of saving the wall as the site's text.
5. **Route each failure to the tier that fixes it.** SSL/timeout errors are about your network, so
   Jina's plain fetch fixes them (77-90%); a render is wasted there. Empty JS pages need the browser.
   A hard bot-check page that a browser already hit needs Tavily (10/13 vs the browser's 0/168).
6. **Ask Jina for `markdown` plus `html`** and keep the footer: that is where small businesses put
   their email, phone and socials.

We used to run our own headless browser (crawl4ai/Playwright, stealth mode) as a tier. It won 26%
of its attempts against Jina's 75%, was 7× slower and kept hanging, so it was dropped.

## Library use

```python
from pathlib import Path
from site_crawler import core, page_record

ledger = core.Ledger(Path("cache/default/ledger.jsonl"))
results = core.enrich_batch(["acme.com"], policy=core.DEFAULT_POLICY, ledger=ledger,
                            run_id=core.make_run_id(), csv_path=Path("x"), niche="default",
                            cache_root=Path("cache"), people_groups=core.people_groups_from(None))
rec = page_record.read_record(page_record.record_path("default", "acme.com", Path("cache")))
page_record.people(rec)            # the people list (always read it through this function)
page_record.record_text(rec)       # the page text
```

## Tests

```bash
pip install -e '.[test]' && pytest -q      # no network, no keys needed
```
