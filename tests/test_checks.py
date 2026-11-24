"""checks: MX classification, the Jev status mapping, page-text fitting, and the no-key skip. No network."""

from site_crawler import checks, page_record


def _resp(p, spam=0.0, match=0.95, desc=0.9):
    return {"answers": {"page_kind": {"choice": max(p, key=p.get), "probabilities": p},
                        "contains_injected_spam": {"noul": spam}, "content_matches_domain": {"noul": match},
                        "describes_offering": {"noul": desc}}}


def test_status_of_mapping():
    assert checks.status_of(_resp({"business_website": 0.9}))[0] == "real"
    assert checks.status_of(_resp({"business_website": 0.9}, desc=0.1))[0] == "thin"
    assert checks.status_of(_resp({"domain_parked_or_for_sale": 0.6, "business_website": 0.4}))[0] == "dead"
    assert checks.status_of(_resp({"business_website": 0.9}, spam=0.8))[0] == "dead"        # hacked site
    assert checks.status_of(_resp({"business_website": 0.9}, match=0.1))[0] == "dead"       # unrelated content
    assert checks.status_of(_resp({"error_or_block_page": 0.7, "no_substantive_text": 0.3}))[0] == "error"


def test_mx_classification(monkeypatch):
    cases = {"a.com": ("a.com. 300 in mx 10 aspmx.l.google.com.", True),
             "b.com": ("b.com. 300 in mx 0 b-com.mail.protection.outlook.com.", True),
             "c.com": ("c.com. 300 in mx 10 mx1.pphosted.com.", True),
             "d.com": ("", True), "e.com": ("e.com. 300 in mx 0 .", True), "f.com": ("", False),
             "g.com": ("g.com. 300 in mx 10 mail.sanfrancisco-hosting.com.", True)}
    monkeypatch.setattr(checks, "_mx_hosts", lambda d: cases[d])
    assert {d: checks.mx(d) for d in cases} == {"a.com": "google", "b.com": "microsoft", "c.com": "gateway",
                                                "d.com": "no-mx", "e.com": "no-mx", "f.com": "dns-unknown",
                                                "g.com": "other"}


def test_fit_page_text_drops_boilerplate_and_caps():
    text = "=== HOME (https://a.com/) ===\nWe build boats.\nWe use cookies\nWe build boats.\n" + "x" * 9000
    out = checks.fit_page_text(text)
    assert "We build boats." in out and "cookies" not in out and out.count("We build boats.") == 1
    assert len(out) <= 6000


def test_run_checks_skips_jev_without_key_and_reads_copyright(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPEN_ROUTER_API_KEY", raising=False)
    monkeypatch.setattr(checks, "has_dig", lambda: True)
    monkeypatch.setattr(checks, "mx", lambda d: "google")
    called = []
    monkeypatch.setattr(checks, "_jev_call", lambda *a: called.append(a))
    rec = page_record.new_record("a.com")
    page_record.add_page(rec, "https://a.com/", key="home", fmt="html", text="We build boats.",
                         html="<p>We build boats.</p><footer>© 2019 A Co</footer>")
    out, st = checks.run_checks({"a.com": rec, "dead.com": None})
    assert st["jev_skipped"] and not called
    assert out["a.com"] == {"copyright_year": 2019, "mx": "google"} and rec["checks"]["mx"] == "google"
    assert out["dead.com"] == {"mx": "google"}                 # no website, still MX-checked
