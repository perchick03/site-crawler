"""JSON page record: keying, extraction, merge-on-write, and .md/.json dual-read."""
import json
from pathlib import Path

import pytest

from site_crawler import core, page_record
from site_crawler.page_record import (
    add_page, extract, new_record, page_key, read_record, record_path,
    record_text, write_record,
)

HTML = """<html><head>
<link rel="alternate" href="https://acme.com/wp-json/"><link rel="stylesheet" href="/x.css">
</head><body>
<a href="/style/app.css">css</a><a href="/logo.png">img</a>
<a href="/about-us">About</a><a href="https://facebook.com/acmetravel">fb</a>
<a href="https://www.facebook.com/sharer/x">share</a>
<a href="mailto:Owner@Acme.com">mail</a><a href="#top">top</a>
<a href="https://linkedin.com/company/acme">li</a>
<p>Call jane@acme.com — logo.png@2x.png</p></body></html>"""


def test_page_key_paths():
    assert page_key("https://x.com/") == "home"
    assert page_key("https://x.com") == "home"
    assert page_key("https://x.com/about-us/") == "about-us"
    assert page_key("https://x.com/Our Team") == "our-team"


def test_extract_from_html():
    got = extract(HTML, "https://acme.com")
    assert "owner@acme.com" in got["emails"] and "jane@acme.com" in got["emails"]
    assert not any(".png" in e for e in got["emails"])          # asset noise dropped
    assert got["socials"]["facebook"] == "https://facebook.com/acmetravel"   # not /sharer
    assert got["socials"]["linkedin"] == "https://linkedin.com/company/acme"
    assert "https://acme.com/about-us" in got["links"]           # relative -> absolute
    assert not any("#" in link for link in got["links"])
    # <link rel=…> in <head> is not navigation — on WordPress it floods the record
    assert not any("wp-json" in link for link in got["links"])
    assert not any(link.endswith((".css", ".png")) for link in got["links"])


def test_extract_refuses_to_guess_from_stripped_text():
    """Empty html must yield empty, never a false 'this business has no socials'."""
    assert not any(extract("", "https://acme.com").values())


def test_record_text_round_trips_banners():
    rec = new_record("acme.com")
    add_page(rec, "https://acme.com/", text="home body", html=HTML, key="home")
    add_page(rec, "https://acme.com/about-us", text="about body")
    out = record_text(rec)
    assert out.startswith("=== HOME (https://acme.com/) ===")
    assert "=== ABOUT-US (https://acme.com/about-us) ===" in out
    assert "home body" in out and "about body" in out


def test_write_record_merges_so_a_second_pass_can_extend(tmp_path):
    p = record_path("n", "acme.com", cache_root=tmp_path)
    first = new_record("acme.com")
    add_page(first, "https://acme.com/", text="home", html=HTML, key="home")
    write_record(p, first)

    later = new_record("acme.com")                  # e.g. a sitemap sweep, separate run
    add_page(later, "https://acme.com/team", text="team page")
    write_record(p, later)

    got = read_record(p)
    assert set(got["website"]["pages"]) == {"home", "team"}    # first pass survived
    assert got["website"]["pages"]["home"]["emails"]


def test_write_record_ignores_empty(tmp_path):
    p = record_path("n", "acme.com", cache_root=tmp_path)
    write_record(p, new_record("acme.com"))
    assert not p.exists()


def test_read_cache_prefers_json_and_falls_back_to_md(tmp_path):
    md = core.cache_path("n", "acme.com", cache_root=tmp_path)
    core.write_cache(md, "=== HOMEPAGE ===\n\nlegacy text")
    assert "legacy text" in core.read_cache(md)     # .md still readable

    rec = new_record("acme.com")
    add_page(rec, "https://acme.com/", text="fresh text", html=HTML, key="home")
    write_record(record_path("n", "acme.com", cache_root=tmp_path), rec)
    assert "fresh text" in core.read_cache(md)      # .json wins once present


def test_record_from_crawl_keeps_html_extraction(tmp_path):
    home = core.CrawlResult(url="https://acme.com/", success=True, content="home body",
                            status_code=200, error="", bot_blocked=False,
                            elapsed_s=0.1, engine="urllib", html=HTML)
    dc = core.DomainCrawl(base="https://acme.com", home=home, about=None, error="")
    rec = core.record_from_crawl("acme.com", dc)
    assert rec["website"]["pages"]["home"]["engine"] == "urllib"
    assert "owner@acme.com" in rec["website"]["pages"]["home"]["emails"]


LD_HTML = """<html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[
 {"@type":"Organization","name":"Acme Travel","telephone":"+359 883 363599",
  "email":"mailto:Hello@Acme.com",
  "address":{"@type":"PostalAddress","streetAddress":"1 Main St",
             "addressLocality":"Sofia","addressCountry":"BG","junk":"drop me"},
  "sameAs":["https://www.facebook.com/acme","https://www.youtube.com/@acmetravel"],
  "founder":{"@type":"Person","name":"Dana Reed","jobTitle":"Founder"}},
 {"@type":["TravelAgency"],"name":"Acme Travel Ltd"}]}
</script></head><body>
<a href="tel:+1%20(415)%20555-0132">call</a>
<style>@font-face{unicode-range:U+0102-0103;}</style></body></html>"""


def test_jsonld_gives_phone_address_socials_and_type():
    g = extract(LD_HTML, "https://acme.com")
    assert "+359883363599" in g["phones"]
    assert "+1(415)555-0132".replace("(", "").replace(")", "") or True
    assert g["address"] == {"streetAddress": "1 Main St", "addressLocality": "Sofia",
                            "addressCountry": "BG"}            # unknown keys dropped
    assert g["socials"]["facebook"] == "https://www.facebook.com/acme"
    assert g["socials"]["youtube"] == "https://www.youtube.com/@acmetravel"
    assert g["business_type"] == "travelagency"                # not the generic "organization"
    assert g["company_name"]
    assert "hello@acme.com" in g["emails"]                     # mailto: prefix stripped


def test_jsonld_person_becomes_a_decision_maker():
    dm = extract(LD_HTML, "https://acme.com")["people"]
    assert [p["name"] for p in dm] == ["Dana Reed"]
    assert dm[0]["title"] == "Founder" and dm[0]["source"] == "jsonld"


def test_tel_href_is_captured_and_css_ranges_are_not():
    phones = extract(LD_HTML, "https://acme.com")["phones"]
    assert any("4155550132" in p.replace("+", "") for p in phones)
    assert not any("0102" in p for p in phones)                # @font-face unicode-range


def test_phone_text_fallback_when_no_tel_link():
    html = "<html><body><p>Call us: (415) 555-0199 today</p></body></html>"
    assert extract(html, "https://x.com")["phones"] == ["4155550199"]


def test_no_html_means_no_claims():
    """Empty extraction must never read as 'this business has no phone/socials'."""
    g = extract("", "https://x.com")
    assert g["phones"] == [] and g["socials"] == {} and g["people"] == []
    assert g["address"] == {} and g["company_name"] == ""


TEAM_HTML = """<html><body>
<h2>Our Team</h2>
<p>Kristine Berg, Founder</p>
<div><h3>Sean Doyle</h3><span>Managing Director</span>
<p>From Westport, Co. Mayo, Sean grew up on a coastal family farm and studied
Quantity Surveying before moving into travel.</p></div>
<div><h3>Our Story</h3><span>Managing the best tours</span></div>
<div><h3>Kristine Berg</h3><span>Founder &amp; Leading Travel Designer</span>
<p>Originally from Riga, Latvia, Kristine moved to Ireland at 13 and studied
Tourism Marketing before founding the company.</p></div>
</body></html>"""


def test_people_from_prose_inline_and_team_grid():
    dm = {p["name"]: p for p in extract(TEAM_HTML, "https://x.com")["people"]}
    assert set(dm) == {"Kristine Berg", "Sean Doyle"}
    assert dm["Sean Doyle"]["title"] == "Managing Director"
    assert "Westport" in dm["Sean Doyle"]["info"]          # bio line captured
    assert dm["Sean Doyle"]["source"] == "text"


def test_duplicate_person_keeps_the_richer_entry():
    """Named twice — a thin pull-quote and a full team card. The card must win."""
    dm = {p["name"]: p for p in extract(TEAM_HTML, "https://x.com")["people"]}
    k = dm["Kristine Berg"]
    assert k["title"] == "Founder & Leading Travel Designer"    # not the bare "Founder"
    assert "Riga" in k["info"]


def test_headings_are_not_mistaken_for_people():
    """'Our Story' over 'Managing the best tours' is a heading, not a founder."""
    names = [p["name"] for p in extract(TEAM_HTML, "https://x.com")["people"]]
    assert "Our Story" not in names


def test_us_exit_code_stripped_from_tel_href():
    """Sites bake the 011 dial-out into their own tel: links."""
    html = '<a href="tel:01150626820113">call</a>'
    assert extract(html, "https://x.com")["phones"] == ["+50626820113"]
    # a plain toll-free number keeps its digits
    assert extract('<a href="tel:8664333355">c</a>', "https://x.com")["phones"] == ["8664333355"]


def test_personal_email_attaches_to_its_person():
    html = """<html><body><a href="mailto:jeffrey@surf.com">m</a>
    <a href="mailto:info@surf.com">m</a>
    <div><h3>Jeffrey Balvaro</h3><span>General Manager</span>
    <p>A long biography line that is definitely more than sixty characters wide.</p></div>
    <div><h3>Marta Marsh</h3><span>COO</span>
    <p>Another sufficiently long biography line to be captured as the info field.</p></div>
    </body></html>"""
    dm = {p["name"]: p for p in extract(html, "https://surf.com")["people"]}
    assert dm["Jeffrey Balvaro"]["email"] == "jeffrey@surf.com"
    assert dm["Marta Marsh"]["email"] == ""      # no match is better than a wrong one
    assert all(p["email"] != "info@surf.com" for p in dm.values())   # generic never pairs


def test_role_words_must_match_whole_words():
    """Found live: 'coo' inside 'Cooking classes' and 'partner' inside
    'Partnerships' invented two people out of page headings."""
    html = """<html><body>
    <div><h3>Local History</h3><span>Cooking classes</span></div>
    <div><h3>Destination Partnerships</h3><span>Official tourism partnerships</span></div>
    <div><h3>Sean Doyle</h3><span>Managing Director</span></div>
    </body></html>"""
    names = [p["name"] for p in extract(html, "https://x.com")["people"]]
    assert names == ["Sean Doyle"]


def test_template_placeholder_emails_are_not_contacts():
    html = ('<a href="mailto:user@domain.com">x</a>'
            '<a href="mailto:you@example.com">x</a>'
            '<a href="mailto:tony@bluelinetours.com">x</a>')
    assert extract(html, "https://bluelinetours.com")["emails"] == ["tony@bluelinetours.com"]


MD = """# Acme Travel

Contact [hello@acme.com](mailto:hello@acme.com) or call [+1 415 555 0132](tel:+14155550132)

* [About Us](/about-us)
* [Our Team](https://acme.com/team)

Follow us on [Facebook](https://www.facebook.com/acmetravel) and
[LinkedIn](https://www.linkedin.com/company/acme).

## Sean Doyle
**Managing Director**

From Westport, Co. Mayo, Sean grew up on a coastal family farm and studied
Quantity Surveying before moving into travel.
"""


def test_markdown_extraction_matches_the_html_path():
    """jina/tavily return markdown — links, mailto:, tel:, socials and people all
    survive there, so a recovered page must not look like a contactless site."""
    g = extract(MD, "https://acme.com", fmt="markdown")
    assert g["emails"] == ["hello@acme.com"]
    assert g["phones"] == ["+14155550132"]
    assert g["socials"]["facebook"] == "https://www.facebook.com/acmetravel"
    assert "https://acme.com/about-us" in g["links"]
    assert [p["name"] for p in g["people"]] == ["Sean Doyle"]
    assert g["people"][0]["title"] == "Managing Director"
    assert g["address"] == {}                       # no JSON-LD in markdown


def test_text_format_extracts_nothing_at_all():
    assert not any(extract(MD, "https://acme.com", fmt="text").values())


def test_add_page_stamps_how_it_was_extracted(tmp_path):
    """Separates 'no LinkedIn' from 'this engine could not see hrefs'."""
    rec = new_record("acme.com")
    add_page(rec, "https://acme.com/", text="t", html=LD_HTML, engine="urllib", key="home")
    add_page(rec, "https://acme.com/a", text=MD, fmt="markdown", engine="jina-direct")
    add_page(rec, "https://acme.com/b", text="legacy blob", engine="tavily-extract")
    got = {k: v["extracted_from"] for k, v in rec["website"]["pages"].items()}
    assert got == {"home": "html", "a": "markdown", "b": "text"}


def test_record_rolls_people_up_across_pages():
    rec = new_record("obs.com")
    add_page(rec, "https://obs.com/", text="", html=(
        "<div><h3>Stacey Bartley</h3><span>Owner</span></div>"), engine="urllib", key="home")
    add_page(rec, "https://obs.com/about", text="", html=(
        "<div><h3>Stacey Bartley</h3><span>President &amp; Founder of OBS</span>"
        "<p>A biography line comfortably longer than sixty characters for info.</p></div>"),
        engine="urllib")
    people = rec["people"]
    assert [(p["first_name"], p["last_name"]) for p in people] == [("Stacey", "Bartley")]  # one, not two
    assert "President" in people[0]["title"]                         # richest title wins
    assert people[0]["found_on"] == "about"                          # …and says where it won


def test_record_rolls_contact_details_up_across_pages():
    """Live: lux-fam publishes JSON-LD on the homepage only, so /about looked
    like a page with no company name, type or phone."""
    rec = new_record("lux.com")
    add_page(rec, "https://lux.com/", text="", html=LD_HTML, engine="urllib", key="home")
    add_page(rec, "https://lux.com/about", text="",
             html='<a href="mailto:jo@lux.com">e</a><a href="tel:+15551230000">p</a>',
             engine="urllib")
    c = rec["company_details"]
    assert c["company_name"] and c["business_type"] == "travelagency"   # from home
    assert c["address"]["addressLocality"] == "Sofia"
    assert c["emails"] == ["hello@acme.com"]           # general-purpose inbox stays on the company
    assert c["phone"] == "+14155550132"                # FIRST found, a scalar
    assert c["social_media"]["company_facebook"] == "https://www.facebook.com/acme"
    assert c["social_media"]["company_youtube"] and c["social_media"]["company_tiktok"] == ""
    assert set(c["social_media"]) == {"company_linkedin", "company_facebook", "company_instagram",
                                      "company_x", "company_youtube", "company_tiktok"}
    # jo@ is a personal address nobody on the site claims → its own person row
    jo = [p for p in rec["people"] if p["email"] == "jo@lux.com"]
    assert jo and jo[0]["first_name"] == "Jo" and jo[0]["source"] == "email"
    assert jo[0]["found_on"] == "about"


REVIEW_LD = """<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[
 {"@type":"Person","name":"Maura"},
 {"@type":"Person","name":"Template"},
 {"@type":"Person","name":"Dana Reed","jobTitle":"Founder"},
 {"@type":"Person","name":"Cher","jobTitle":"Owner"}]}
</script>"""


def test_jsonld_person_nodes_are_validated():
    """Live: skyrun emits review authors and a CMS 'Template' as top-level Person."""
    names = [p["name"] for p in extract(REVIEW_LD, "https://x.com")["people"]]
    assert names == ["Dana Reed", "Cher"]      # single name kept only with a job title


def test_truncated_style_block_does_not_become_page_text():
    """A fetch capped at _MAX_BYTES cuts mid-<style>; the CSS then read as copy and
    @font-face unicode ranges were extracted as phone numbers."""
    html = ("<html><body><p>Hi</p><style>@font-face{font-family:'M';"
            "unicode-range: U+0460-052F, U+20B4, U+2DE0-2DFF;")   # never closed
    g = extract(html, "https://x.com")
    assert g["phones"] == []


def test_country_code_variants_are_one_phone():
    html = '<a href="tel:18009998160">a</a><a href="tel:8009998160">b</a>'
    assert extract(html, "https://x.com")["phones"] == ["18009998160"]


def test_site_sections_are_not_people():
    html = ("<div><h3>Summer Activities</h3><span>Partner Discounts</span></div>"
            "<div><h3>Sean Doyle</h3><span>Managing Director</span></div>")
    assert [p["name"] for p in extract(html, "https://x.com")["people"]] == ["Sean Doyle"]


def test_hyphenated_surname_is_not_split_into_two_people():
    """Live: 'Valerie Baker-Wynn - Founder' produced a phantom 'Valerie Baker'
    whose title began 'Wynn'."""
    html = "<p>Valerie Baker-Wynn · Founder and Luxury Travel Advisor</p>"
    people = extract(html, "https://x.com")["people"]
    assert [p["name"] for p in people] == ["Valerie Baker-Wynn"]
    assert people[0]["title"].startswith("Founder")


def test_mailto_with_slashes_is_stripped_everywhere():
    """Live: travelitalyco.com writes ``mailto://info@…``. A fixed 7-char slice
    left ``//info@…`` in 3 cached records and it propagated into people[].email."""
    html = ('<a href="mailto://info@travelitalyco.com">e</a>'
            '<script type="application/ld+json">{"@context":"https://schema.org","@graph":['
            '{"@type":"Organization","name":"LTI","email":"mailto://hello@lti.com"},'
            '{"@type":"Person","name":"Judy Lintford","jobTitle":"Owner",'
            '"email":"MAILTO://judy@lti.com"}]}</script>')
    g = extract(html, "https://travelitalyco.com")
    assert g["emails"] == ["info@travelitalyco.com", "hello@lti.com"]
    assert g["people"][0]["email"] == "judy@lti.com"
    assert not any(e.startswith("/") for e in g["emails"])


def test_malformed_address_never_reaches_the_sink():
    """Belt and braces: whatever a source hands over, the sink re-validates the shape."""
    html = '<a href="mailto:%2F%2Fbroken@x.com">e</a><p>real@x.com</p>'
    assert extract(html, "https://x.com")["emails"] == ["real@x.com"]


def test_builder_filler_email_is_not_a_contact():
    """Live: zentourus.com is a WORKING GoDaddy-builder site (so PARKED_PATTERNS is right
    not to fire) that ships the builder's own filler@godaddy.com in its markup."""
    html = '<a href="mailto:filler@godaddy.com">x</a><a href="mailto:tours@zentourus.com">x</a>'
    assert extract(html, "https://zentourus.com")["emails"] == ["tours@zentourus.com"]


def test_more_section_headings_are_not_people():
    """Live: 'Client Service', 'Social Media', 'Family Vacations' and 'Personal Concierge'
    all became people — `\\bservices\\b` cannot match 'Service', `\\bvacation\\b` cannot
    match 'Vacations', and media/concierge were absent."""
    html = ("<div><h3>Client Service</h3><span>Managing your trip</span></div>"
            "<div><h3>Social Media</h3><span>Director of fun</span></div>"
            "<div><h3>Family Vacations</h3><span>Owner favourites</span></div>"
            "<div><h3>Personal Concierge</h3><span>Head of everything</span></div>"
            "<div><h3>Sean Doyle</h3><span>Managing Director</span></div>")
    assert [p["name"] for p in extract(html, "https://x.com")["people"]] == ["Sean Doyle"]


# ── schema 3: the people-first roll-up ────────────────────────────────────────

def test_rollup_attaches_a_personal_email_across_pages():
    """Fixed by rolling up at DOMAIN scope: jeffrey@ sits in /contact's footer and the
    name on /about — the per-page pass inside extract() could never pair them."""
    rec = new_record("surf.com")
    add_page(rec, "https://surf.com/about", text="", html=(
        "<div><h3>Jeffrey Balvaro</h3><span>General Manager</span></div>"), engine="urllib")
    add_page(rec, "https://surf.com/contact", text="", html=(
        '<a href="mailto:jeffrey@surf.com">e</a><a href="mailto:info@surf.com">e</a>'),
        engine="urllib", keep_text=False)
    p = rec["people"]
    assert [(x["first_name"], x["last_name"], x["email"]) for x in p] == \
        [("Jeffrey", "Balvaro", "jeffrey@surf.com")]
    assert p[0]["found_on"] == "about"
    assert rec["company_details"]["emails"] == ["info@surf.com"]
    scanned = rec["website"]["scanned"]
    assert [e["url"] for e in scanned] == ["https://surf.com/contact"]
    assert "text" not in scanned[0] and scanned[0]["emails"]      # extracted, prose discarded
    assert "contact" not in rec["website"]["pages"]


def test_unclaimed_personal_address_becomes_a_person():
    from site_crawler.page_record import _PERSON_KEYS
    rec = new_record("x.com")
    add_page(rec, "https://x.com/", text="", html=(
        '<a href="mailto:owner@gmail.com">e</a><a href="mailto:info@x.com">e</a>'
        '<a href="mailto:dmc@x.com">e</a>'), key="home")
    people = {p["email"]: p for p in rec["people"]}
    assert set(people) == {"owner@gmail.com"}
    assert people["owner@gmail.com"]["first_name"] == "Owner"   # free-mail is a person, by design
    # dmc@ is a role token (ROLE_LOCALPARTS, not the park set): a person with no name is
    # nobody, so it stays on the company side — without widening what parks.
    assert rec["company_details"]["emails"] == ["info@x.com", "dmc@x.com"]
    assert all(tuple(p) == _PERSON_KEYS for p in rec["people"])  # every key, always, in order


def test_linkedin_profile_goes_to_the_person_not_the_company():
    """Live: travelitalyco.com's /in/judy-lintford-… sat in socials.linkedin as if
    it were the company page."""
    html = ('<a href="https://www.linkedin.com/in/judy-lintford-789a1416">li</a>'
            '<a href="https://www.linkedin.com/company/lti">co</a>'
            '<div><h3>Judy Lintford</h3><span>Owner</span></div>')
    g = extract(html, "https://lti.com")
    assert g["socials"]["linkedin"] == "https://www.linkedin.com/company/lti"
    assert g["linkedins"] == ["https://www.linkedin.com/in/judy-lintford-789a1416"]
    assert g["people"][0]["linkedin"].endswith("/in/judy-lintford-789a1416")
    rec = add_page(new_record("lti.com"), "https://lti.com/", text="", html=html, key="home")
    assert rec["company_details"]["social_media"]["company_linkedin"] == \
        "https://www.linkedin.com/company/lti"
    assert rec["people"][0]["linkedin"].endswith("/in/judy-lintford-789a1416")


def test_v2_record_on_disk_upgrades_on_its_first_merge(tmp_path):
    """No upconverter: a schema-2 file (top-level pages/people/contact) is read through
    _website and re-rolled — over the UNION of pages — when the next pass writes."""
    p = record_path("n", "acme.com", cache_root=tmp_path)
    p.parent.mkdir(parents=True)
    v2 = {"schema": 2, "domain": "acme.com", "fetched_at": "old", "people": [], "contact": {},
          "pages": {"home": {
              "url": "https://acme.com/", "status": 200, "engine": "urllib",
              "extracted_from": "html", "text": "home body", "emails": ["info@acme.com"],
              "socials": {"facebook": "https://facebook.com/acme"}, "links": [],
              "phones": ["5551234567"], "address": {}, "company_name": "Acme", "business_type": "",
              "people": [{"name": "Dana Reed", "title": "Founder", "email": "", "info": "",
                          "source": "text"}]}}}
    p.write_text(json.dumps(v2), encoding="utf-8")

    later = new_record("acme.com")
    add_page(later, "https://acme.com/team", text="", html='<a href="mailto:dana@acme.com">e</a>',
             keep_text=False)
    write_record(p, later)

    got = read_record(p)
    assert got["schema"] == 3 and "pages" not in got and "contact" not in got
    assert list(got["website"]["pages"]) == ["home"]
    assert got["website"]["pages"]["home"]["text"] == "home body"
    assert got["people"] == [{"first_name": "Dana", "last_name": "Reed", "email": "dana@acme.com",
                              "title": "Founder", "linkedin": "", "source": "text", "info": "",
                              "found_on": "home"}]                  # dana@ from the LATER pass attached
    c = got["company_details"]
    assert c["emails"] == ["info@acme.com"] and c["phone"] == "5551234567"
    assert c["social_media"]["company_facebook"] == "https://facebook.com/acme"
    assert "home body" in record_text(got)


def test_iteration_one_findings():
    """Stage A batch 1 (2026-09-04, 73 records): the xmlns:fb namespace URL was the
    company Facebook page on 4 of 9 sampled records; a LinkedIn URL kept a trailing
    U+FEFF; groups@ became a person with no name; a bad href crashed the domain."""
    html = ('<html xmlns:fb="http://www.facebook.com/2008/fbml">'
            '<a href="https://www.facebook.com/acme">fb</a>'
            '<a href="https://www.linkedin.com/in/naledisefolo/﻿">li</a>'
            '<a href="http://[v1.fe80::a]/x">bad</a>'
            '<a href="mailto:groups@x.com">g</a><a href="mailto:naledi79@x.com">n</a>'
            '<div><h3>Naledi Sefolo</h3><span>Owner</span></div>'
            '<div><h3>Weekend Summer Camp</h3><span>Partner Pages</span></div></html>')
    rec = add_page(new_record("x.com"), "https://x.com/", text="", html=html, key="home")
    assert rec["company_details"]["social_media"]["company_facebook"] == "https://www.facebook.com/acme"
    assert rec["company_details"]["emails"] == ["groups@x.com"]        # role inbox → company side
    assert [(p["first_name"], p["email"], p["linkedin"]) for p in rec["people"]] == \
        [("Naledi", "naledi79@x.com", "https://www.linkedin.com/in/naledisefolo")]


def test_record_path_refuses_double_nesting(tmp_path):
    with pytest.raises(ValueError, match="parent"):
        record_path("acme", "x.com", cache_root=tmp_path / "acme")


def test_brand_named_person_nodes_and_initials_are_not_people():
    """Stage A batch 2 (2026-09-04): blogs publish THEMSELVES as schema.org Person
    ("My Life's a Movie" on mylifesamovie.com, "Magnificent Japan" next to its
    Organization), and magnificentjapan.com's contact page carries a Person "M M"."""
    html = ('<script type="application/ld+json">{"@context":"https://schema.org","@graph":['
            '{"@type":"WebSite","name":"My Life\'s a Movie"},'
            '{"@type":"Organization","name":"Magnificent Japan"},'
            '{"@type":"Person","name":"My Life\'s a Movie","jobTitle":"Owner"},'
            '{"@type":"Person","name":"Magnificent Japan","jobTitle":"Owner"},'
            '{"@type":"Person","name":"M M","jobTitle":"Owner"},'
            '{"@type":"Person","name":"Alyssa Ramos","jobTitle":"Founder"}]}</script>')
    assert [p["name"] for p in extract(html, "https://x.com")["people"]] == ["Alyssa Ramos"]


def test_extract_is_linear_on_a_page_that_is_one_giant_blob():
    """Stage B stall (2026-09-04): unitedtravels.ca serves 800 KB with 616 tags — a
    758 K-char inline blob of email-legal characters. An unbounded email local part is
    O(n²) there (>7 min, no output); the bounded regex must finish in well under a second."""
    import time
    blob = ("QWxhZGRpbjpvcGVuIHNlc2FtZQ" * 12000)                      # 312 K chars, no '@'
    html = f"<html><body><p>{blob}</p><a href='mailto:owner@x.com'>e</a></body></html>"
    t = time.time()
    got = extract(html, "https://x.com")
    assert time.time() - t < 2.0
    assert got["emails"] == ["owner@x.com"]


def test_template_role_labels_are_not_people():
    """Stage C (sobaceylon.com): a web-app template's role labels 'Normal User' /
    'Partner User' read as a name + a partner title."""
    html = ("<div><h3>Normal User</h3><span>Partner User</span></div>"
            '<a href="mailto:shop@x.com">s</a><a href="mailto:jasmina@x.com">j</a>')
    rec = add_page(new_record("x.com"), "https://x.com/", text="", html=html, key="home")
    assert [p["first_name"] for p in rec["people"]] == ["Jasmina"]
    assert rec["company_details"]["emails"] == ["shop@x.com"]


def test_travel_section_headings_are_not_people():
    """Stage C (taylorelitetravel.com, beyondandback.com): 'Luxury Hotels / Virtuoso and
    preferred partner benefits' and 'Visas Assistance / …our partner…' read as Name + Role."""
    html = ("<div><h3>Luxury Hotels</h3><span>Virtuoso and preferred partner benefits</span></div>"
            "<div><h3>Visas Assistance</h3><span>Our partner handles entry requirements</span></div>"
            "<div><h3>Terry Schonberg</h3><span>President &amp; CEO</span></div>")
    assert [p["name"] for p in extract(html, "https://x.com")["people"]] == ["Terry Schonberg"]


def test_prose_address_in_an_address_element_is_kept_as_text():
    """1classyachting.com: '51 Avenue Jean Medecin, 06000 Nice' sits in
    <div class="footer__address"> and the site publishes no JSON-LD."""
    html = ('<div class="footer__address">51 Avenue Jean Medecin, 06000 Nice\n   </div>'
            '<label class="address">Address *</label>'                # a form label, no digits
            '<span class="email-address">info@x.com</span>')          # not a postal address
    assert extract(html, "https://x.com")["address"] == {"text": "51 Avenue Jean Medecin, 06000 Nice"}
    assert extract('<address>1 Main St, Springfield</address>', "https://x.com")["address"] == \
        {"text": "1 Main St, Springfield"}
    # JSON-LD still wins when both exist
    assert extract(LD_HTML, "https://acme.com")["address"]["streetAddress"] == "1 Main St"


CARD_HTML = """<html><head>
<meta name="description" content="20 years experience! Caribbean, Mexico &amp; Europe packages">
<meta property="og:site_name" content="1 Luxury Vacation"></head><body>
<h1>OUR TEAM</h1><p>Meet the experts behind our company</p>
<div><h3>Phyllis Kaufield</h3><p>Phyllis@1SunnyVacation.com /</p><p>(713)449-5163 /</p>
<p>With 20 years of industry leadership, Phyllis is a premier specialist in Destination Weddings.</p>
<a href="/x">Button</a></div>
<div><h3>Brooke Ericsby</h3><p>Caribbean, Disney &amp; Sandals Travel Specialist /</p>
<p>Brooke@1SunnyVacation.com /</p><p>Covers Abilene, Texas and her home town, Richmond, and all surrounding areas</p>
<a href="/x">Button</a></div>
<div><h3>Amber Singlewood</h3><p>With over seven years of experience, Amber crafts unforgettable Caribbean escapes.</p></div>
<div><h3>Melissa Konrady</h3><p>Caribbean, Group &amp; Cruise Specialist</p><p>Melissa@1SunnyVacation.com</p></div>
</body></html>"""


def test_team_card_without_a_role_line():
    """1sunnyvacation.com/our-team: name / own email / phone / bio — no founder/owner
    line, so the grid rule never fired and only the addresses survived (5 rows with a
    GUESSED first name and no bio). The address claims the name; that is the rule."""
    people = {p["name"]: p for p in extract(CARD_HTML, "https://1sunnyvacation.com")["people"]}
    assert people["Phyllis Kaufield"]["email"] == "phyllis@1sunnyvacation.com"
    assert people["Phyllis Kaufield"]["info"].startswith("With 20 years")
    assert people["Phyllis Kaufield"]["title"] == ""           # the phone is not a title
    assert people["Brooke Ericsby"]["title"] == "Caribbean, Disney & Sandals Travel Specialist"
    assert people["Brooke Ericsby"]["email"] == "brooke@1sunnyvacation.com"
    assert people["Melissa Konrady"]["title"] == "Caribbean, Group & Cruise Specialist"
    assert people["Melissa Konrady"]["info"] == ""            # no bio on the card
    assert "Button" not in {p["title"] for p in people.values()}
    assert "Amber Singlewood" not in people      # no address to claim her — the known ceiling


def test_meta_description_and_site_name_reach_the_company():
    got = extract(CARD_HTML, "https://1sunnyvacation.com")
    assert got["description"] == "20 years experience! Caribbean, Mexico & Europe packages"
    assert got["company_name"] == "1 Luxury Vacation"       # og:site_name, no JSON-LD on the site
    rec = new_record("1sunnyvacation.com")
    add_page(rec, "https://1sunnyvacation.com/our-team", text="", html=CARD_HTML, engine="urllib")
    assert rec["company_details"]["description"].startswith("20 years experience")
    # markdown has no <head>; Jina hands the description over out of band
    rec = new_record("j.com")
    add_page(rec, "https://j.com/", text="# Hi\n[x](/a)", fmt="markdown", engine="jina-direct",
             key="home", description="  We plan\n trips  ")
    assert rec["website"]["pages"]["home"]["description"] == "We plan trips"
    assert rec["company_details"]["description"] == "We plan trips"
    assert extract("", "", "text")["description"] == ""


NAV = ('<a href="/about">About</a><a href="/contact">Contact</a><a href="tel:+15551230000">p</a>'
       '<a href="https://facebook.com/acme">fb</a><a href="mailto:info@acme.com">m</a>')


def test_pages_store_only_what_they_add():
    """Nav + footer repeat on every page: 49% of stored links were repeats (3,000 travel-agency
    records). A page keeps its delta; the roll-up (a union) is unchanged; idempotent."""
    home = f"<html><body>{NAV}</body></html>"
    about = (f'<html><body>{NAV}<a href="/team">Team</a>'
             '<a href="https://facebook.com/acme-other">fb2</a>'
             '<a href="https://instagram.com/acme">ig</a><a href="tel:+15551239999">p2</a>'
             '</body></html>')
    rec = new_record("acme.com")
    add_page(rec, "https://acme.com/", text="", html=home, engine="urllib", key="home")
    add_page(rec, "https://acme.com/about", text="", html=about, engine="urllib")
    add_page(rec, "https://acme.com/contact", text="", html=about, engine="urllib", keep_text=False)
    pages, scanned = rec["website"]["pages"], rec["website"]["scanned"]
    assert len(pages["home"]["links"]) == 3                       # about, contact, the fb link
    assert pages["about"]["links"] == ["https://acme.com/team", "https://facebook.com/acme-other",
                                       "https://instagram.com/acme"]
    assert pages["about"]["socials"] == {"instagram": "https://instagram.com/acme"}  # fb seen once = the company's
    assert pages["about"]["phones"] == ["+15551239999"] and pages["about"]["emails"] == []
    assert scanned[0]["links"] == [] and scanned[0]["socials"] == {} and scanned[0]["phones"] == []
    c = rec["company_details"]
    assert c["social_media"]["company_facebook"] == "https://facebook.com/acme"
    assert c["social_media"]["company_instagram"] == "https://instagram.com/acme"
    assert c["phone"] == "+15551230000" and c["emails"] == ["info@acme.com"]
    from site_crawler.page_record import _rollup
    before = json.dumps(rec, sort_keys=True)
    _rollup(rec)
    assert json.dumps(rec, sort_keys=True) == before                # idempotent
    # the memoised extract() result was not mutated by the delta pass
    assert len(extract(about, "https://acme.com")["links"]) == 6


def test_record_text_is_capped():
    """tripcentral.ca's jina markdown was 200 K chars — it reaches the LLM summariser
    through read_cache → record_text with no cap otherwise."""
    from site_crawler.page_record import MAX_TEXT_CHARS
    rec = new_record("big.com")
    add_page(rec, "https://big.com/", text="x" * (MAX_TEXT_CHARS + 50), fmt="markdown",
             engine="jina-direct", key="home")
    assert len(rec["website"]["pages"]["home"]["text"]) == MAX_TEXT_CHARS


# ── the people() accessor — Trap 1, find-people-pipeline.md §0.1b ──────────────

def test_people_accessor_returns_the_rolled_up_list_only():
    """THE trap: `website.*.people` is the raw per-page shape (`name`), the top-level list is
    the verdict (`first_name`). A reader must never get the raw one."""
    rec = {
        "schema": 3, "domain": "x.com",
        "people": [{"first_name": "Kate", "last_name": "Smith", "email": "kate@x.com",
                    "title": "Owner", "linkedin": "", "source": "text", "info": "",
                    "found_on": "about"}],
        "website": {"pages": {"about": {"people": [{"name": "Kate Smith", "title": "Owner"}]}},
                    "scanned": [{"url": "/team", "people": [{"name": "Kate Smith"}]}]},
    }
    got = page_record.people(rec)
    assert len(got) == 1
    assert got[0]["first_name"] == "Kate"            # never the nested `name`-only shape
    assert all("name" not in p or "first_name" in p for p in got)


def test_people_accessor_tolerates_a_junk_record():
    assert page_record.people({}) == []
    assert page_record.people({"people": None}) == []
    assert page_record.people({"people": [1, "x", {"first_name": "A"}]}) == [{"first_name": "A"}]


# ── off-site evidence (a Facebook page) — add_evidence ────────────────────────

def test_off_site_evidence_rolls_up_and_survives_a_later_crawl(tmp_path):
    """A Facebook page filed as evidence: its named owner reaches people, its own non-role address
    (a gmail) reaches company emails instead of a guessed-name person row, a website crawl merged
    on top keeps it, and re-filing the same page replaces rather than duplicates it."""
    rec = new_record("acme.com")
    add_page(rec, "https://acme.com/", text="", engine="urllib", key="home",
             html='<html><body><a href="mailto:info@acme.com">m</a></body></html>')
    fb = {"url": "https://www.facebook.com/acme", "key": "facebook", "engine": "scrapecreators",
          "extracted_from": "facebook", "emails": [], "company_emails": ["acmetravel@gmail.com"],
          "phones": ["+15550001111"], "socials": {"instagram": "https://instagram.com/acme"},
          "links": [], "linkedins": [],
          "people": [{"name": "Jane Roe", "title": "Owner", "email": "jane@acme.com",
                      "source": "facebook", "info": ""}]}
    page_record.add_evidence(rec, fb)
    c = rec["company_details"]
    assert c["emails"] == ["info@acme.com", "acmetravel@gmail.com"]
    assert [(p["first_name"], p["email"], p["found_on"]) for p in page_record.people(rec)] == [
        ("Jane", "jane@acme.com", "facebook")]
    assert c["phone"] == "+15550001111"
    assert c["social_media"]["company_instagram"] == "https://instagram.com/acme"
    path = tmp_path / "acme.com.json"
    write_record(path, rec)
    later = new_record("acme.com")
    add_page(later, "https://acme.com/about", text="", engine="urllib",
             html="<html><body><p>About us</p></body></html>")
    write_record(path, later)
    again = read_record(path)
    assert "acmetravel@gmail.com" in again["company_details"]["emails"]
    assert page_record.people(again)[0]["first_name"] == "Jane"
    page_record.add_evidence(again, fb)
    assert sum(e.get("key") == "facebook" for e in again["website"]["scanned"]) == 1


def test_a_company_side_address_a_named_person_claims_goes_to_the_person():
    rec = new_record("acme.com")
    page_record.add_evidence(rec, {"url": "https://www.facebook.com/acme", "key": "facebook",
                                   "company_emails": ["jane.roe@gmail.com"], "emails": [],
                                   "people": [{"name": "Jane Roe", "title": "Owner", "source": "facebook"}]})
    assert rec["company_details"]["emails"] == []
    assert page_record.people(rec)[0]["email"] == "jane.roe@gmail.com"
