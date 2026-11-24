"""Three post-crawl checks per domain: is the company alive and worth a look?

    mx              no-mx | gateway | microsoft | google | other | dns-unknown   ($0, needs the `dig` CLI)
    copyright_year  the newest (c) year in the homepage footer, 0 = none            ($0, read from the record)
    page_status     real | thin | error | dead, judged by Jev on the page text       (~$0.10 / 1,000 pages,
                    needs OPENROUTER_API_KEY; skipped without it)

Results are stored in the page record under "checks", so a re-run never pays twice. A domain with no record
(the site never loaded) still gets its MX check: a dead website with a live mail server is a live company.

MX rules (ported from a pipeline that once parked 712 good companies on a flaky resolver): only a NOERROR or
NXDOMAIN answer is trusted; a timeout / SERVFAIL is `dns-unknown`, never `no-mx`. A null MX (".") is no-mx.
`gateway` (Proofpoint, Mimecast, ...) means mail to a specific address is filtered hard; the COMPANY is fine.

page_status: `dead` = parked / for sale / closed / hacked or spam / not a company / adult-gambling; `thin` = the
site loads but has no real description; `error` = an error or bot wall. It judges page HEALTH, not whether the
company fits your offer.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from site_crawler import page_status_spec as spec
from site_crawler.costs import log_api
from site_crawler.page_record import record_text
from site_crawler.spend_guard import require_spend

# ── MX ──────────────────────────────────────────────────────────────────────
_GATEWAY = ("mimecast", "pphosted", "ppe-hosted", "proofpoint", "barracuda", "iphmx", "ironport",
            "messagelabs", "symanteccloud", "fortimail", "securence", "mxthunder")
_CISCO_RE = re.compile(r"\bcisco\b")          # bare "cisco" matched every *sanfrancisco* MX host
_DNS_STATUS_RE = re.compile(r"status:\s*([a-z]+)")


def has_dig() -> bool:
    return shutil.which("dig") is not None


def _mx_hosts(domain: str) -> tuple[str, bool]:
    """(lowercased MX answer lines, resolved). resolved=False = DNS never answered: the state is UNKNOWN."""
    delay = 0.0
    for attempt in range(3):
        if delay:
            time.sleep(delay)
        delay = 0.4 * (attempt + 1)
        try:
            out = subprocess.run(["dig", "+noall", "+comments", "+answer", "MX", domain],
                                 capture_output=True, text=True, timeout=8, check=False).stdout.lower()
        except (OSError, subprocess.SubprocessError):
            continue
        st = _DNS_STATUS_RE.search(out)
        if st is None or st.group(1) not in ("noerror", "nxdomain"):
            continue
        hosts = "\n".join(ln for ln in out.splitlines()
                          if not ln.startswith(";") and " mx " in f" {ln} ".replace("\t", " "))
        return hosts, True
    return "", False


def mx(domain: str) -> str:
    hosts, resolved = _mx_hosts(domain)
    if not resolved:
        return "dns-unknown"
    names = [ln.split()[-1] for ln in hosts.splitlines() if ln.strip()]
    if not names or all(h == "." for h in names):
        return "no-mx"
    if any(g in hosts for g in _GATEWAY) or _CISCO_RE.search(hosts):
        return "gateway"
    if "protection.outlook" in hosts or "outlook.com" in hosts:
        return "microsoft"
    if "aspmx.l.google" in hosts or "googlemail" in hosts or "google.com" in hosts:
        return "google"
    return "other"


# ── copyright year ──────────────────────────────────────────────────────────
def copyright_year(rec: dict) -> int:
    pages = ((rec or {}).get("website") or {}).get("pages") or {}
    return int((pages.get("home") or {}).get("copyright_year") or 0)


# ── page status (Jev) ───────────────────────────────────────────────────────
JEV_URL = "https://openrouter.ai/api/alpha/decisions"
_MARKER_RE = re.compile(r"^=== .* ===$", re.MULTILINE)
_BOILER_RE = re.compile(
    r"(you are using an outdated browser|enable javascript|we use cookies|cookie policy|"
    r"accept all cookies|privacy policy|terms (of|and) (use|service|conditions)|"
    r"all rights reserved|skip to (main )?content|back to top|follow us on|©\s*\d{4}|"
    r"subscribe to our newsletter|sign up for our newsletter|this site uses cookies|"
    r"manage consent|your privacy)", re.I)
_PROMPT_CHARS, _HOME_CHARS = 6000, 3500


def _clean(text: str) -> str:
    """Drop lines that ARE boilerplate (not prose ending in it) and repeated nav lines."""
    seen, out = set(), []
    for raw in _MARKER_RE.sub("", text).splitlines():
        line = raw.strip()
        if not line:
            continue
        hit = _BOILER_RE.search(line)
        if hit and (len(line) <= 120 or (hit.end() - hit.start()) / len(line) > 0.4):
            continue
        if line.lower() in seen:
            continue
        seen.add(line.lower())
        out.append(line)
    return "\n".join(out)


def fit_page_text(text: str) -> str:
    """The text Jev was calibrated on: cleaned pages, home first, home capped at 3,500 when others follow, 6,000 total."""
    bodies = [b for b in _MARKER_RE.split(text) if b.strip()]
    home = _clean(bodies[0]) if bodies else ""
    seen = set(home.lower().splitlines())
    rest = "\n".join(ln for ln in _clean("\n".join(bodies[1:])).splitlines() if ln.lower() not in seen)
    home = home[:max(_HOME_CHARS, _PROMPT_CHARS - len(rest) - 1)]
    return (home + ("\n" + rest if rest else ""))[:_PROMPT_CHARS]


def openrouter_key() -> str:
    return os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPEN_ROUTER_API_KEY") or ""


def _jev_call(state: dict, key: str) -> dict:
    body = json.dumps({"model": spec.MODEL, "state": state, "questions": spec.QUESTIONS}).encode()
    for attempt in range(5):
        try:
            req = Request(JEV_URL, data=body, headers={"Authorization": f"Bearer {key}",
                                                       "Content-Type": "application/json"})
            return json.loads(urlopen(req, timeout=60).read())
        except HTTPError as e:
            if (e.code != 429 and e.code < 500) or attempt == 4:
                raise RuntimeError(f"HTTP {e.code}: {e.read()[:200]!r}") from e
        except URLError:
            if attempt == 4:
                raise
        time.sleep(2 ** attempt)
    raise RuntimeError("unreachable")


def status_of(resp: dict, t: dict = spec.THRESHOLDS) -> tuple[str, str]:
    """Jev answers -> (real|thin|error|dead, the top page_kind option). Thresholds fitted on labelled data."""
    a = resp["answers"]
    p = a["page_kind"]["probabilities"]
    top = a["page_kind"]["choice"]
    p_dead = sum(p.get(o, 0) for o in spec.DEAD_OPTIONS)
    if (p_dead >= t["dead"] or a["contains_injected_spam"]["noul"] >= t["spam"]
            or a["content_matches_domain"]["noul"] < t["match"]):
        return "dead", top
    if p.get("business_website", 0) >= t["real"] and a["describes_offering"]["noul"] >= t["desc"]:
        return "real", top
    return ("error" if p.get("error_or_block_page", 0) > p.get("no_substantive_text", 0) else "thin"), top


def page_status(domain: str, rec: dict, key: str) -> tuple[dict, float]:
    """One Jev call -> ({page_status, page_kind, model, version}, cost). Errors raise (caller records nothing)."""
    text = fit_page_text(record_text(rec))
    if not text.strip():
        return {"page_status": "thin", "page_kind": "no_text", "model": "", "version": spec.VERSION}, 0.0
    require_spend("jev", "page-status")
    resp = _jev_call({"domain": domain, "page_text": text}, key)
    st, top = status_of(resp)
    return ({"page_status": st, "page_kind": top, "model": resp.get("model", spec.MODEL), "version": spec.VERSION},
            float((resp.get("usage") or {}).get("cost") or 0))


# ── runner ──────────────────────────────────────────────────────────────────
def run_checks(records: dict[str, dict | None], *, do_mx: bool = True, do_jev: bool = True,
               workers: int = 16) -> tuple[dict[str, dict], dict]:
    """records: {domain: page record or None}. Returns ({domain: checks}, stats). Fills rec["checks"] in place for
    records (the caller writes them back); a check already stored at the current version is reused for $0."""
    key = openrouter_key() if do_jev else ""
    do_mx = do_mx and has_dig()
    stats = {"mx_skipped": not do_mx, "jev_skipped": not key, "jev_calls": 0, "jev_errors": 0, "jev_cost": 0.0}

    def one(item):
        dom, rec = item
        c = dict((rec or {}).get("checks") or {})
        if rec:
            c["copyright_year"] = copyright_year(rec)
        if do_mx and c.get("mx") in (None, "dns-unknown"):   # an unanswered lookup is retried, never cached as fact
            c["mx"] = mx(dom)
        cost, err = 0.0, False
        if key and rec and c.get("page_status_version") != spec.VERSION:
            try:
                got, cost = page_status(dom, rec, key)
                c.update(page_status=got["page_status"], page_kind=got["page_kind"],
                         page_status_model=got["model"], page_status_version=got["version"])
            except Exception:  # noqa: BLE001 - fail closed: no verdict stored, retried next run
                err = True
        if rec is not None:
            rec["checks"] = c
        return dom, c, cost, err, bool(key and rec and not err and cost)

    out = {}
    with ThreadPoolExecutor(workers) as ex:
        for dom, c, cost, err, called in ex.map(one, records.items()):
            out[dom] = c
            stats["jev_cost"] += cost
            stats["jev_errors"] += err
            stats["jev_calls"] += called
    if stats["jev_calls"]:
        log_api(stage="page-status-jev", provider="openrouter", operation="jev-decision",
                units=stats["jev_calls"], unit_label="decisions", cost_usd=stats["jev_cost"],
                notes=f"v{spec.VERSION} errors={stats['jev_errors']}")
    return out, stats
