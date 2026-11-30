"""The CLI's own logic: domain cleaning, input reading, and the two output row shapes."""

from site_crawler import cli, page_record


def test_clean_domain():
    assert cli.clean_domain("https://www.Acme.com/about?x=1") == "acme.com"
    assert cli.clean_domain("acme.com") == "acme.com"
    assert cli.clean_domain("  ") == ""


def test_read_domains_csv_dedupes_and_finds_the_column(tmp_path):
    f = tmp_path / "in.csv"
    f.write_text("name,website\nA,https://acme.com\nB,www.acme.com/\nC,\nD,beta.io\n")
    assert cli.read_domains(f, None) == ["acme.com", "beta.io"]


def test_read_domains_txt(tmp_path):
    f = tmp_path / "in.txt"
    f.write_text("acme.com\n\nnot-a-domain\nhttp://beta.io/x\n")
    assert cli.read_domains(f, None) == ["acme.com", "beta.io"]


def test_rows_from_a_record():
    rec = page_record.new_record("acme.com")
    page_record.add_page(rec, "https://acme.com/team", key="home", fmt="html", html=(
        "<html><body><h2>Our Team</h2>"
        "<div><h3>Jane Roe</h3><span>Founder</span></div>"
        '<a href="mailto:jane@acme.com">mail</a><a href="mailto:info@acme.com">info</a>'
        "</body></html>"), text="Our Team Jane Roe Founder")
    row = cli._company_row("acme.com", "", ["urllib"], rec)
    assert row["status"] == "ok" and row["engines"] == "urllib"
    assert "info@acme.com" in row["emails"]
    people = cli._people_rows("acme.com", rec)
    assert [(p["first_name"], p["last_name"], p["email"]) for p in people] == [("Jane", "Roe", "jane@acme.com")]


def _rec_with_people(people):
    rec = page_record.new_record("acme.com")
    rec["people"] = [{"first_name": f, "last_name": l, "title": t, "email": "", "linkedin": "", "source": "text",
                      "info": "", "found_on": "team"} for f, l, t in people]
    return rec


def test_people_ranked_best_first_with_top_and_priority():
    rec = _rec_with_people([("Ann", "A", "Office Manager"), ("Bob", "B", "Cashier"), ("Cy", "C", "Founder & CEO"),
                            ("Di", "D", "Director of Logistics"), ("Ed", "E", "")])
    rows = cli._people_rows("acme.com", rec)
    assert [(r["first_name"], r["rank"]) for r in rows] == [("Cy", 10), ("Di", 20), ("Ann", 30), ("Ed", 50), ("Bob", "never")]
    assert [r["first_name"] for r in cli._people_rows("acme.com", rec, top=2)] == ["Cy", "Di"]
    lifted = cli._people_rows("acme.com", rec, terms=("logistics",), top=1)
    assert [(r["first_name"], r["rank"]) for r in lifted] == [("Di", 0)]


def test_pages_for_keeps_the_named_page_kinds(monkeypatch, tmp_path):
    rec = page_record.new_record("acme.com")
    page_record.add_page(rec, "https://acme.com/", key="home", fmt="html", text="Home. We build boats.",
                         html='<a href="/our-work/case-studies">cs</a><a href="/blog">b</a>')
    body = "We rebuilt a 40-foot ketch for a client in Maine, replacing the keel and rigging. " * 5
    fetched = []
    monkeypatch.setattr(cli, "_fetch_raw", lambda u, t: fetched.append(u) or (body, f"<p>{body}</p>", ""))
    path = tmp_path / "acme.com.json"
    n = cli.add_page_groups({"acme.com": rec}, {"acme.com": path}, [("case-studies", ["case-studies"])],
                            budget=3, timeout_s=5, workers=1)
    assert n == 1 and fetched == ["https://acme.com/our-work/case-studies"]   # the discovered link, no guess needed
    assert "ketch" in rec["website"]["pages"]["evidence-case-studies"]["text"]
    assert path.exists() and "=== EVIDENCE-CASE-STUDIES" in page_record.record_text(rec)
    cli.add_page_groups({"acme.com": rec}, {"acme.com": path}, [("case-studies", ["case-studies"])],
                        budget=3, timeout_s=5, workers=1)
    assert len(fetched) == 1                                                    # cached: never fetched twice
