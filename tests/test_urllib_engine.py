"""Phase 3 — urllib engine: strip_html, error→status mapping, result building,
crawl_domains with a MOCKED _fetch (no network)."""
import socket
import ssl

import site_crawler.engines.urllib_engine as ue


def test_strip_html_drops_script_style_and_collapses():
    html = ("<html><head><style>.x{color:red}</style></head>"
            "<body><script>evil()</script><p>Hello&amp;  World</p>"
            "\n\n\n<div>Two</div></body></html>")
    out = ue.strip_html(html)
    assert "evil" not in out and "color:red" not in out
    assert "Hello& World" in out and "Two" in out


def test_http_error_status():
    assert ue._http_error_status(404) == "http_error_404"
    assert ue._http_error_status(500) == "http_error: 500"


def test_url_error_status_mapping():
    assert ue._url_error_status(ssl.SSLError("bad cert")) == "ssl_error"
    assert ue._url_error_status(socket.gaierror("Name or service not known")) == "dns_dead"
    assert ue._url_error_status(TimeoutError("timed out")) == "timeout"
    assert ue._url_error_status(ConnectionRefusedError("refused")) == "connection_refused"
    assert ue._url_error_status(ConnectionResetError("reset by peer")) == "connection_reset"
    assert ue._url_error_status(OSError("connection aborted")) == "connection_closed"
    assert ue._url_error_status(OSError("something weird")) == "no_result"   # default


def test_make_result_botcheck_empty_good():
    bot = ue._make_result("u", "just a moment... " + "x" * 60, "", 0.1)
    assert bot.error == "bot_check_page" and bot.bot_blocked is True
    empty = ue._make_result("u", "", "", 0.1)
    assert empty.error == "empty" and empty.success is False
    good = ue._make_result("u", "real content here " * 5, "", 0.1)
    assert good.success is True and good.content


def test_make_result_passes_fetch_error():
    r = ue._make_result("u", "", "dns_dead", 0.1)
    assert r.success is False and r.error == "dns_dead"


def test_crawl_domains_mocked_fetch(monkeypatch):
    body = "A genuine company doing genuine work across regions. " * 5

    def fake_fetch(url, timeout_s, *, raw=False):
        return (body, "") if url.endswith("/") else ("", "")   # home good, abouts empty

    monkeypatch.setattr(ue, "_fetch", fake_fetch)
    seen = []
    out = ue.crawl_domains(["x.com"], ["about", "about-us"],
                           workers=2, timeout_s=5, on_done=lambda b, dc: seen.append(b))
    dc = out["https://x.com"]
    assert dc.home.success is True and dc.about is None and dc.error == ""
    assert seen == ["https://x.com"]                        # on_done fired


def test_crawl_domains_empty():
    assert ue.crawl_domains([], ["about"]) == {}


def test_fetch_raw_keeps_markup_default_strips(monkeypatch):
    """raw=True must survive mailto:/href — stripped text finds an email on 35% of
    domains vs 44% raw, so the harvester can't work off the stripped body."""
    html = '<html><a href="mailto:info@x.com">mail</a><p>hello</p></html>'

    class _Resp:
        headers = {"Content-Type": "text/html"}
        def read(self, _n): return html.encode()
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(ue, "urlopen", lambda *a, **k: _Resp())
    raw, err = ue.fetch_page("https://x.com/", 5, raw=True)
    assert err == "" and "mailto:info@x.com" in raw
    text, err = ue.fetch_page("https://x.com/", 5)
    assert err == "" and "mailto:" not in text and "hello" in text


def test_discover_contact_links_finds_and_bounds():
    html = ('<a href="/contact-us">c</a><a href="/blog">no</a>'
            '<a href="https://x.com/our-team#bio">t</a><a href="/about">a</a>'
            '<a href="/staff">s</a><a href="/contact">dup</a>'
            '<a href="https://other.com/about">elsewhere</a>')
    got = ue.discover_contact_links("https://x.com", html)
    assert got[0] == "https://x.com/about"               # about-ish beats contact for the LLM slot
    assert "https://x.com/our-team" in got               # fragment stripped
    assert "https://x.com/blog" not in got               # non-contact link ignored
    assert not any("other.com" in u for u in got)        # same host only
    assert len(got) <= ue.MAX_DISCOVERED_LINKS           # added fetches are bounded


def test_discover_contact_links_matches_path_tokens_not_substrings():
    """Live: /trip-steamboat-colorado was singlestravelservice.com's about page —
    's-TEAM-boat'. A token must match, not a substring."""
    html = '<a href="/trip-steamboat-colorado">t</a><a href="/meet-the-team/">m</a>'
    assert ue.discover_contact_links("https://x.com", html) == ["https://x.com/meet-the-team/"]


def test_about_loop_stops_at_the_first_transport_error(monkeypatch):
    """One slow host spent 12 guesses × 12 s. A timeout on the first candidate ends the
    about loop; the domain still returns its homepage."""
    body = "A genuine company doing genuine work across many regions. " * 5
    seen: list[str] = []

    def fake_fetch(url, timeout_s, *, raw=False):
        seen.append(url)
        return (f"<html>{body}</html>" if raw else body, "") if url.endswith("/") else ("", "timeout")

    monkeypatch.setattr(ue, "_fetch", fake_fetch)
    dc = ue._crawl_one("https://x.com", ["about", "about-us"], 5)
    assert dc.home.success and dc.about is None
    assert seen == ["https://x.com/", "https://x.com/about"]        # about-us never attempted


def test_crawl_domains_caps_concurrency_per_ip(monkeypatch):
    """Six domains on ONE edge IP must never see more than MAX_PER_IP of us at once —
    parallelising by domain got this IP dropped by a shared edge (238 domains)."""
    import threading, time as _t
    body = "A genuine company doing genuine work across many regions. " * 5
    live, peak, lock = {"n": 0}, {"n": 0}, threading.Lock()

    def fake_fetch(url, timeout_s, *, raw=False):
        with lock:
            live["n"] += 1; peak["n"] = max(peak["n"], live["n"])
        _t.sleep(0.05)
        with lock:
            live["n"] -= 1
        return (f"<html>{body}</html>" if raw else body, "")

    monkeypatch.setattr(ue, "_fetch", fake_fetch)
    monkeypatch.setattr(ue, "_resolve_ip", lambda base: "76.223.105.230")
    out = ue.crawl_domains([f"d{i}.com" for i in range(6)], ["about"], workers=6, timeout_s=5)
    assert len(out) == 6 and all(dc.home.success for dc in out.values())
    assert peak["n"] <= ue.MAX_PER_IP


def test_crawl_one_tries_discovered_links_before_guesses(monkeypatch):
    """The measured win: a LINKED contact page carries an email 49% of the time vs
    29% for a guessed path, so discovery must be consulted first."""
    body = "A genuine company doing genuine work across many regions. " * 5
    home = f'<html><a href="/get-in-touch-contact">here</a>{body}</html>'
    seen: list[str] = []

    def fake_fetch(url, timeout_s, *, raw=False):
        seen.append(url)
        if url.endswith("/"):
            return (home if raw else ue.strip_html(home)), ""
        return f"Meet the team behind it all. {body}", ""

    monkeypatch.setattr(ue, "_fetch", fake_fetch)
    dc = ue._crawl_one("https://x.com", ["about", "team"], 5)
    assert dc.about is not None
    assert seen[1] == "https://x.com/get-in-touch-contact"   # discovered beat "about"


def test_crawl_one_falls_back_to_guessed_paths(monkeypatch):
    """No contact links on the page → behaviour is exactly as before."""
    body = "A genuine company doing genuine work across many regions. " * 5

    def fake_fetch(url, timeout_s, *, raw=False):
        if url.endswith("/"):
            return f"<html>{body}</html>" if raw else body, ""
        return (f"About the practice and its people. {body}", "")

    monkeypatch.setattr(ue, "_fetch", fake_fetch)
    dc = ue._crawl_one("https://x.com", ["about"], 5)
    assert dc.about is not None and dc.about.url == "https://x.com/about"


# ── --find-people ─────────────────────────────────────────────────────────────

_BODY = "A genuine company doing genuine work across many regions. " * 5
_TEAM = ('<a href="mailto:sean@x.com">e</a>'
         "<div><h3>Sean Doyle</h3><span>Managing Director</span></div>" + _BODY)


def _site(pages: dict[str, str]):
    """A fake _fetch over a dict of url → raw html; records every URL asked for."""
    seen: list[str] = []

    def fake_fetch(url, timeout_s, *, raw=False):
        seen.append(url)
        html = pages.get(url)
        if html is None:
            return "", "http_error_404"
        return (html if raw else ue.strip_html(html)), ""
    return fake_fetch, seen


def test_find_people_follows_the_team_link_and_files_it_as_extra(monkeypatch):
    fetch, seen = _site({
        "https://x.com/": f'<html><a href="/about">a</a><a href="/meet-the-team/">t</a>{_BODY}</html>',
        "https://x.com/about": f"<html>About the practice and its people. {_BODY}</html>",
        "https://x.com/meet-the-team/": f"<html>{_TEAM}</html>",
    })
    monkeypatch.setattr(ue, "_fetch", fetch)
    groups = [("about", ["about"]), ("team", ["team", "our-team"]), ("contact", ["contact"])]
    dc = ue._crawl_one("https://x.com", ["about"], 5, groups)
    assert dc.about is not None and dc.about.url == "https://x.com/about"   # the LLM slot is untouched
    assert [r.url for r in dc.extra] == ["https://x.com/meet-the-team/"]   # linked page beat the guess
    assert dc.stats["groups"] == {"about": "https://x.com/about",
                                  "team": "https://x.com/meet-the-team/"}
    assert dc.stats["satisfied"] is True                    # name + title + email → contact never opened
    assert "https://x.com/contact" not in seen
    assert dc.stats["extra"] == ["https://x.com/meet-the-team/"]


def test_find_people_costs_nothing_when_home_already_has_a_contact(monkeypatch):
    """The common case: seeded from home+about, so a complete contact on the homepage
    means ZERO extra fetches."""
    fetch, seen = _site({"https://x.com/": f"<html>{_TEAM}</html>",
                         "https://x.com/about": f"<html>About us and the story. {_BODY}</html>"})
    monkeypatch.setattr(ue, "_fetch", fetch)
    dc = ue._crawl_one("https://x.com", ["about"], 5,
                       [("about", ["about"]), ("team", ["team"]), ("contact", ["contact"])])
    assert seen == ["https://x.com/", "https://x.com/about"]
    assert dc.stats["extra"] == [] and dc.stats["satisfied"] is True
    assert dc.stats["fetched"] == seen


def test_find_people_guesses_once_per_group_and_skips_urls_already_tried(monkeypatch):
    """Nothing viable anywhere: the about loop tries its guesses, the people loop must
    not re-fetch them, and it blind-guesses ONE path per group (measured: only a group's
    first path ever hit — 9 hits in 309 guesses)."""
    fetch, seen = _site({"https://x.com/": f"<html>{_BODY}</html>"})
    monkeypatch.setattr(ue, "_fetch", fetch)
    groups = [("about", ["about", "about-us"]),
              ("team", ["team", "our-team", "staff", "people", "leadership", "advisors"]),
              ("contact", ["contact", "contact-us"])]
    dc = ue._crawl_one("https://x.com", ["about", "team"], 5, groups)
    assert dc.about is None and dc.extra == []
    assert len(seen) == len(set(seen))                                   # never the same URL twice
    assert dc.stats["extra"] == ["https://x.com/contact"]                # about+team already tried
    assert dc.stats["satisfied"] is False


def test_find_people_spends_the_budget_on_discovered_links_only(monkeypatch):
    """Homepage offers six people-ish links and none is viable: discovered links are
    tried up to PEOPLE_PAGE_BUDGET, then the loop stops — no guess is added on top.
    ('people' rather than 'team' so the about loop's contact|about|team|staff discovery
    does not consume them first.)"""
    nav = "".join(f'<a href="/people-{i}/">t{i}</a>' for i in range(6))
    fetch, seen = _site({"https://x.com/": f"<html>{nav}{_BODY}</html>",
                         "https://x.com/about": f"<html>About the practice. {_BODY}</html>"})
    monkeypatch.setattr(ue, "_fetch", fetch)
    dc = ue._crawl_one("https://x.com", ["about"], 5,
                       [("about", ["about"]), ("people", ["people"]), ("contact", ["contact"])])
    assert len(dc.stats["extra"]) == ue.PEOPLE_PAGE_BUDGET
    assert all("/people-" in u for u in dc.stats["extra"])
    assert "https://x.com/contact" not in seen


def test_find_people_bails_on_the_first_transport_error(monkeypatch):
    """glattkoshervacations.com: 16 fetches, 215s — a host that times out on /team times
    out on every guess after it. One transport error ends the people crawl."""
    fetch, seen = _site({"https://x.com/": f"<html>{_BODY}</html>",
                         "https://x.com/about": f"<html>About the practice. {_BODY}</html>"})
    real = fetch

    def slow(url, timeout_s, *, raw=False):
        if url.endswith("/team"):
            seen.append(url)
            return "", "timeout"
        return real(url, timeout_s, raw=raw)

    monkeypatch.setattr(ue, "_fetch", slow)
    dc = ue._crawl_one("https://x.com", ["about"], 5,
                       [("about", ["about"]), ("team", ["team"]), ("contact", ["contact"])])
    assert dc.stats["extra"] == ["https://x.com/team"]                  # contact never attempted
    assert dc.about is not None                                          # the LLM slot is unaffected


def test_flag_off_is_the_old_crawl(monkeypatch):
    fetch, seen = _site({"https://x.com/": f'<html><a href="/team">t</a>{_BODY}</html>',
                         "https://x.com/team": f"<html>{_TEAM}</html>"})
    monkeypatch.setattr(ue, "_fetch", fetch)
    dc = ue._crawl_one("https://x.com", ["about"], 5)
    assert dc.extra == [] and dc.stats == {}
    assert dc.about is not None and dc.about.url == "https://x.com/team"  # discovered link, as before


def test_a_script_cut_by_the_byte_cap_does_not_become_page_text():
    """airjordantravel.com: an 835 KB Wix page read up to _MAX_BYTES=800 KB — the cut lands
    inside <script id="wix-viewer-model"> (344 KB of JSON), which has no closing tag in what
    we hold, so 338 K chars of JSON were the page's text. genesisvacations.ca: the same with
    an @font-face <style>, 799 K chars of CSS."""
    body = "<p>I am Kimberly, a certified travel professional.</p>"
    cut_script = body + '<script type="application/json" id="wix-viewer-model">{"seoData":' + '"x"' * 5000
    out = ue.strip_html(cut_script)
    assert "Kimberly" in out and "seoData" not in out and len(out) < 100
    cut_style = body + "<style>@font-face{font-family:Roboto;unicode-range:U+0000-00FF" * 500
    out = ue.strip_html(cut_style)
    assert "Kimberly" in out and "font-face" not in out
    # a properly closed pair before the cut one is still handled by the closed-pair regex
    both = "<script>var a=1;</script>" + cut_script
    assert "var a" not in ue.strip_html(both) and "Kimberly" in ue.strip_html(both)


def test_comments_with_a_gt_inside_are_stripped_whole():
    out = ue.strip_html("<!-- nav > sub --><p>ABOUT | Air Jordan Travel</p><!--[if IE]>x<![endif]-->")
    assert out == "ABOUT | Air Jordan Travel"


def test_a_tag_cut_by_the_byte_cap_does_not_become_page_text():
    """treknirvana.com: an Inertia SPA whose <div data-page="{…}"> attribute is 700 K of JSON;
    the 800 KB read ends inside it, so there is no `>` and 560 K chars of JSON were the text.
    pakaadventures.com / exploreworldwide.com: the cut inside <path d="…"> and a base64 <img src>."""
    body = "<title>Treknirvana | Best Travel Agency</title>"
    assert ue.strip_html(body + '<div id="app" data-page="{&quot;component&quot;:' + '1,' * 3000) \
        == "Treknirvana | Best Travel Agency"
    assert ue.strip_html(body + '<svg><path d="M84.88 167.145C182.765 168.441 ' + '1.1 ' * 3000) \
        == "Treknirvana | Best Travel Agency"


def test_a_gzipped_body_is_decompressed_even_when_we_did_not_ask(monkeypatch):
    """regalairtrip.com gzips regardless of Accept-Encoding; 66 K chars of gzip bytes were
    its page text. Also cut at _MAX_BYTES: a truncated stream must still decode."""
    import gzip, io
    html = "<p>Royal Air Trip</p>" + "<p>filler</p>" * 2000
    gz = gzip.compress(html.encode())

    class _Resp(io.BytesIO):
        headers = {"Content-Type": "text/html", "Content-Encoding": "gzip"}
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(ue, "urlopen", lambda req, timeout: _Resp(gz))
    text, err = ue._fetch("https://regalairtrip.com/", 5)
    assert err == "" and text.startswith("Royal Air Trip")
    monkeypatch.setattr(ue, "urlopen", lambda req, timeout: _Resp(gz[: len(gz) // 2]))   # cut mid-stream
    text, err = ue._fetch("https://regalairtrip.com/", 5)
    assert err == "" and text.startswith("Royal Air Trip") and "\x1f" not in text


def test_copy_behind_megabytes_of_css_is_read_and_the_return_stays_capped(monkeypatch):
    """fltravelco.com (Wix): ~1.9 MB of <style> before the copy, so the old 800 KB read held only
    the <title>. Both the raw and stripped paths must reach the copy, and neither may hand a caller
    more than _MAX_CHARS (the CPU guard)."""
    import io
    css = "<style>" + ".a{color:red}" * 150_000 + "</style>"            # ~1.95 MB
    html = f"<html><title>FTLO Travel</title>{css}<p>Group trips for solo travelers</p></html>"

    class _Resp(io.BytesIO):
        headers = {"Content-Type": "text/html"}
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(ue, "urlopen", lambda req, timeout: _Resp(html.encode()))
    for raw in (False, True):
        text, err = ue._fetch("https://fltravelco.com/", 5, raw=raw)
        assert err == "" and "solo travelers" in text and "color:red" not in text
    huge = "<p>" + "word " * 400_000 + "</p>"                              # 2 MB of real text
    monkeypatch.setattr(ue, "urlopen", lambda req, timeout: _Resp(huge.encode()))
    assert len(ue._fetch("https://x.com/", 5)[0]) <= ue._MAX_CHARS


def test_redirect_to_another_host_is_recorded(monkeypatch):
    """The homepage landing on ANOTHER site is kept on the result and becomes website.redirected_to."""
    from site_crawler.core import record_from_crawl, redirect_host

    class _Resp:
        headers = {"Content-Type": "text/html"}
        def __init__(self, final): self.final = final
        def geturl(self): return self.final
        def read(self, n): return b"<html><body>" + b"Unified ecommerce agency. " * 40 + b"</body></html>"
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(ue, "urlopen", lambda *a, **k: _Resp("https://merged.co/en/"))
    monkeypatch.setattr(ue, "_resolve_ip", lambda base: "")
    dc = ue.crawl_one("https://b2bmerged.com", [], timeout_s=1)
    assert dc.home.final_url == "https://merged.co/en/"
    assert record_from_crawl("b2bmerged.com", dc)["website"]["redirected_to"] == "merged.co"
    # same site is never a move: www, http/https, a subdomain, a path change
    for final in ("https://www.b2bmerged.com/", "http://b2bmerged.com/home", "https://shop.b2bmerged.com/", ""):
        assert redirect_host("b2bmerged.com", final) == ""
