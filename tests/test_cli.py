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
