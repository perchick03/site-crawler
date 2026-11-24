# Crawl engines — the configuration playbook

**How the crawl is configured, engine by engine, and why each value is what it is.**
Every number here was MEASURED on our own crawl logs (small-business and B2B company websites,
mostly US, 2026) unless tagged otherwise. `MEASURED` (+ date) · `DOCS` (vendor's word) ·
`UNVERIFIED` (an assumption a constant rests on). Symbols, not line numbers.

---

## 0. The one rule

**There is ONE fetch path: the ladder.** `urllib → jina-direct → jina-browser → tavily-extract`
(`core.DEFAULT_ENGINES`). Never run the free tier alone and call the rest dead:

**MEASURED 2026-09-05:** a urllib-only pass over 130 domains that jina had previously
recovered got **5 (3.8%)** — failing on `empty` 43 · `http_error` 33 · `ssl_error` 18 ·
`bot_check_page` 11 · `timeout` 5, every one of which `DEFAULT_POLICY` routes to jina.

Over ~180,000 domains of our own logs: **74.7% got a page; bot protection blocked 6.3% at least once,
and the ladder recovered about half of those — only 3.2% of all domains stayed lost to bot walls.**
Most of what is never fetched is dead (no DNS, 404, parked), which no engine can fix.

---

## 1. The ladder (`core.DEFAULT_POLICY`)

`max_attempts=3`. Terminal (never retried): `dns_dead · soft_404_home · lead_dead ·
http_error_404 · exhausted`.

**The orchestrator STREAMS.** One thread pool per engine; a domain is handed to its next engine the
moment an attempt finishes. Running in rounds (all urllib, then all jina…) let ONE host hanging
150 s on a browser render hold every other domain. **MEASURED, same 200 domains, people-finding on:**
rounds 5.70 min, streaming 3.0 min, identical reach (166/200).

Routing is measured, not guessed — 80 domains where urllib failed:

| urllib failure | routes to | why |
|---|---|---|
| `ssl_error` `http_error` `timeout` `connection_*` `no_result` | jina-direct → jina-browser | **TRANSPORT.** About our TLS stack / IP reputation / redirects, not JavaScript — rendering is waste. Recovery: ssl_error 77%, http_error 90%, timeout 75% |
| `empty` `thin*` `antibot_blocked` `bot_check_home` `non_html` | jina-browser → tavily | **JS-RENDERED.** The one case a render earns its cost: on `empty`, direct recovered 1/8, browser 5/8 |
| `bot_check_page` | tavily | **MEASURED 2026-09-05: jina-browser 0/168, tavily 10/13.** A wall we already hit as a browser is not cleared by a render |

**`ssl_error` alone was 950 of 4,038 urllib failures** — jina-direct carries most of the win.

**The second browser hop (transport failure → direct failed → browser) recovers 11%** and it is a
run's entire tail — 96-155 s renders. Kept, because streaming makes it cost only the run's last
minutes; skip it (`--skip jina-browser`) if a run must end sooner.

Turn a tier off: `site-crawler crawl … --skip tavily-extract`, or `CRAWL_DISABLED_ENGINES=tavily-extract`
(env, global). The two are unioned; **the seed (urllib) is never disabled**.

---

## 2. urllib — the seed. Free, and wins ~87% of a normal list

| knob | value | why |
|---|---|---|
| `workers` | 16 (`--workers`) | with `MAX_PER_IP` below, not the binding constraint |
| `timeout_s` | **12** | measured 3/5/8 s below — kept |
| `MAX_PER_IP` | **3** | **MEASURED 2026-09-04:** GoDaddy fronts hundreds of small-business sites behind **two IPs**. At 16 workers over ~6,000 domains that edge answered 100% until 03:30 UTC and **0% after** — 238 domains, 61% of that day's timeouts. It had dropped *us*, not the internet. The engine resolves every domain up front, keeps one semaphore per IP, and submits round-robin so a shared-host cluster is spread through the batch |
| `PEOPLE_PAGE_BUDGET` | **5** | fetches are free here |
| `MAX_DISCOVERED_LINKS` | 4 | |
| `_MAX_BYTES` / `_MAX_CHARS` | 4,000,000 read / **800,000 returned** | the return cap is the CPU guard: one live site had a 758 K-char email-legal blob that pinned a CPU >7 min. Wix puts ~1.9 MB of `<style>` ahead of the copy, so an 800 KB *read* cap held only the `<title>`. `<style>` is dropped before the return cap |
| `USER_AGENT` | a real browser UA | the default `Python-urllib/3.x` is banned outright by Cloudflare (see §3) |

**Why it stays the seed even though jina wins more often per attempt:** across 8,568 page records,
**86.9% were produced by urllib** (jina 12.8%, tavily 0.2%). It is free, it runs from YOUR IP (a home
or office IP is trusted far more than a datacenter's), and it returns **raw HTML** — the only engine
whose format carries schema.org JSON-LD natively.

**`timeout_s` 12 → 5 or 3 — MEASURED, NOT applied.** Over 11,363 urllib attempts: P(ok | home fetch
> 3 s) = **55%**, > 5 s = 36-38%, > 8 s = 17-21%. Wins lost by cutting: 3 s → **19%** of urllib wins,
5 s → 7%, 8 s → 2.5%. Since the orchestrator streams, urllib's tail delays nothing else. Kept at 12.

---

## 3. jina — the recovery tier. `$0.05 per 1M tokens` (MEASURED over 19.2M tokens)

Two engines, one API (`r.jina.ai`): `X-Engine: direct` (0.6 s median) and `browser` (3.4 s).
**`direct` is both faster AND more successful** (65% vs 55% on the same 20 domains) — it beats
urllib because Jina's TLS stack and IP reputation are better, not because it renders JS.
Cost: ~770 tokens per domain ≈ **$0.04 per 1,000 domains** reaching it.

### Headers we send (`jina._headers`), and what each is worth

| header | value | MEASURED effect |
|---|---|---|
| `User-Agent` | browser UA | ⚠️ Cloudflare 1010-bans `Python-urllib/3.x` on r.jina.ai. **0/30 domains without it, 26/30 with.** The 403 reads like an auth problem and isn't. Never drop |
| **`X-Respond-With`** | **`markdown`** (`markdown,html` when `FETCH_HTML`) | ⬅ **the biggest win.** The default is `content`, a FILTERED rendering. `markdown` explicitly: **+48% characters, socials 11→20, phones 5→12, and FASTER (1.78 s → 1.01 s)** for 1.5× tokens |
| **`X-Remove-Selector`** | `script:not([type='application/ld+json']),style,svg,noscript,link[rel='stylesheet'],iframe` | html tokens **47,078 → 18,677 (−60%) with identical extraction** |
| `X-Retain-Links` | `all` | `text` keeps anchor text but DROPS URLs → a page reads as "no Facebook, no phone". Also what lets the people crawl discover links |
| `X-Retain-Images` | `none` | image markup is pure token cost |
| `X-Timeout` | 25 direct / 30 browser | max 180; long tails aren't worth the wall-clock |
| `X-Respond-Timing` | `visible-content` *(browser only)* | 4.3 s → 1.6 s median, no quality loss |

### ⚠️ Three things that must never change without new evidence

1. **A bare `script` in `X-Remove-Selector`** would drop the `ld+json` block — the only reason to
   fetch html at all.
2. **`header,nav,footer` must NOT be added** to it. Tried: socials **26→9**, linkedins **2→0**.
   A small business puts its contact details in the footer.
3. **html is ADDITIVE, never substitutive.** `FETCH_HTML=True` asks for `markdown,html` and the
   record extracts the UNION. Per half: **socials markdown 20 · html 23 · UNION 37**. html carries
   attribute data (`mailto:`, `tel:`, social hrefs, JSON-LD); markdown carries the prose the
   name/role parser reads. html *instead of* markdown measured **people 17 → 15 (worse)**.

### Other jina constants

| constant | value | why |
|---|---|---|
| `DEFAULT_WORKERS` | **32** | 12 → 100.8 domains/min, **32 → 176.6 (1.75×), zero `rate_limited`**. Above ~48 you just collect `rate_limited` |
| `MAX_ABOUT_FETCHES` | 3 | every about-page guess is BILLED here (urllib's are free); the homepage alone summarises at parity |
| `PEOPLE_PAGE_BUDGET` | **3** | vs urllib's 5, same reason |
| `FETCH_HTML` | `True` | $1.39 vs $0.09 per 1,000 domains — a rounding error on the ~13% of a list that reaches jina |
| `JINA_NO_CACHE=1` (env) | unset | sends `X-No-Cache: true`. **Benchmarks only.** Jina serves its own cache by default (billed in full), so a repeat A/B lies without it |

**`https://` → `http://` fallback** (`_fetch_home`): the http retry alone recovered **7 of 10**
otherwise-dead domains. Second-largest reach lever after engine choice.

**Free fields read from the JSON response:** `data.description` → `company_details.description`,
`data.title` / `og:site_name` → `company_details.company_name`. Without that, **100% of 1,098
jina-fetched records had an empty company_name** — markdown has no `<head>`.

**Rejected (do not re-add):** `X-Md-Link-Style: referenced` (loses socials 17→11) · `X-Preset: index`
(byte-identical to our config) · `X-Engine: cf-browser-rendering` (flat 4,000 tokens, ~7×, for
*worse* results — 45% vs 65%) · `X-Proxy` (0 recoveries on 10 failures).

**Full option list: `https://r.jina.ai/openapi.json`** — 48 header params; the source of truth over
the public docs. Invalid values make the API enumerate the valid ones.

---

## 4. tavily — the last resort. ~200× jina's cost

`tavily-extract` only. Reached on the JS/bot branch after jina-browser, and the ONLY engine that
clears a hard bot-check page (10/13 vs jina-browser 0/168).

⚠️ **It returns page text but no people** — `core` only hands the people-page groups to engines that
declare `SUPPORTS_FIND_PEOPLE`. MEASURED: on a 60-domain pilot its 14 recovered records found no
people at $0.016/domain. **A run whose output is people should `--skip tavily-extract`.** So should
a cheap company-qualification pass: MEASURED 70 calls, $0.57, text for 18 of 1,921 kept companies =
$0.031 per kept company, 6× the run's average.

Cost basis is partly **UNVERIFIED** (the $/credit rate in `tavily_api.USD_PER_CREDIT`). Check your
Tavily dashboard before planning spend on it.

## 5. crawl4ai — RETIRED, not shipped

We ran a local headless browser (crawl4ai / Playwright, with its stealth "magic" mode) as a tier until
2026-07-21: **26% win rate over 3,593 attempts vs jina's 75%**, 4.89 s median, needed a local
browser and wedged often enough to need its own `browser_hang` status. Jina replaced it at ~7× the
throughput. A few status names (`browser_*`, `engine_crashed`) and their routes remain in the policy.

---

## 6. Extra pages (`core.more_pages`, `--pages N`)

One hop from the homepage: the first N same-host links in page order (nav first), skipping pages
already fetched, files, other hosts and paths deeper than 4 segments. Text is KEPT, as it is for
the people pages. Engines: urllib and both Jina tiers (the ones with a one-URL fetcher); on Jina each
page is billed. MEASURED 2026-11-24, 5 sites at `--pages 4`: 4-7 pages per site, no off-site or
file links. Upgrade path if one hop is too shallow: read `sitemap.xml`, or follow depth 2.

## 7. Reading the ledger

Every attempt is appended to `<cache-dir>/<project>/ledger.jsonl`:
`{run_id, domain, engine, engine_kwargs, status, duration_s, content_chars, cost_usd, attempt_n}`.
`duration_s` is the HOME fetch only; the whole domain's time (about + people pages) is
`website.crawl.secs` in the record. Paid calls are also in `logs/costs-api.csv`.

```bash
site-crawler report        # per-engine reach / win% / latency over every run in this project
```

⚠️ **A cluster of `timeout`s is a question, not a verdict.** If they share a hosting IP, re-probe from
another vantage (jina) before calling those companies dead — see §2's `MAX_PER_IP` story.
