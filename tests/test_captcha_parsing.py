"""Captcha, URL, parsing, fetch and Tor-probe tests."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlparse

import requests

from darkcrawl import browser, captcha, config, crawler, fetch, parsing
from darkcrawl.db import Database
from darkcrawl.fetch import LightResult, needs_browser
from darkcrawl.urls import canonical_path, is_v3_onion, parse_seed, path_pattern

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.helpers import (  # noqa: E402
    HOST_A,
    HOST_B,
    HOST_C,
    NOW,
    FakeControlPort,
    FakeDriver,
    FakeResponse,
    FakeSession,
    ProbeSession,
)


class TestCaptcha(unittest.TestCase):
    def test_strong_markers(self):
        cases = {
            "recaptcha": '<div class="g-recaptcha" data-sitekey="x"></div>',
            "hcaptcha": '<input name="h-captcha-response">',
            "turnstile": '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js">',
            "cloudflare": "<title>Checking your browser before accessing</title>",
            "anubis": "<h1>Making sure you're not a bot</h1>",
            "text": '<form><input type="text" name="captcha"></form>',
        }
        for expected, html in cases.items():
            info = captcha.detect_captcha(html)
            self.assertIsNotNone(info, expected)
            self.assertEqual(info.kind, expected)
            self.assertGreaterEqual(info.signals, 1)

    def test_weak_markers_need_corroboration(self):
        self.assertIsNone(captcha.detect_captcha("<p>Our captcha policy is described here.</p>"))
        info = captcha.detect_captcha(
            "<p>Please verify you are human and enter the code below.</p>")
        self.assertEqual(info.kind, "generic")
        self.assertGreaterEqual(info.signals, 2)

    def test_browser_clearable_flags(self):
        self.assertTrue(captcha.detect_captcha("<h1>Making sure you're not a bot</h1>")
                        .browser_can_clear)
        self.assertFalse(captcha.detect_captcha('<input name="h-captcha-response">')
                         .browser_can_clear)
        self.assertFalse(captcha.detect_captcha('<input name="captcha">')
                         .browser_can_clear)
        self.assertGreater(config.CAPTCHA_BACKOFF_MAX, config.CAPTCHA_BACKOFF_BASE)

    def test_dom_detection(self):
        class Driver:
            def execute_script(self, script):
                return ["recaptcha", "text"]
        info = captcha.detect_captcha_dom(Driver(), f"http://{HOST_A}/")
        self.assertEqual(info.kind, "recaptcha")
        self.assertEqual(info.signals, 2)

    def test_dom_probe_returns_its_result(self):
        # Selenium wraps scripts in a function: without `return` the result is lost.
        self.assertTrue(captcha._DOM_JS.split("*/", 1)[1].lstrip().startswith("return"))

    def test_readability_heuristic(self):
        gate = '<html><body><h1>Verify you are human</h1><div class="g-recaptcha"></div></body></html>'
        self.assertFalse(captcha.is_readable(gate, 0))
        page = "<p>" + "word " * 200 + "</p><script>" + "x" * 5000 + "</script>"
        self.assertTrue(captcha.is_readable(page, 3))
        self.assertFalse(captcha.is_readable(page, 2))  # too few links
        self.assertLess(captcha.visible_text_length("<script>" + "x" * 900 + "</script>"), 10)

    def test_visible_text_skips_markup_and_stays_linear(self):
        self.assertEqual(parsing.visible_text("<p>a<br>b</p><script>x</script>"), "a b")
        self.assertEqual(parsing.visible_text("<head><title>t</title></head><body>hi"), "hi")
        # Unclosed tags made the old regex scan to the end for every opener
        # (quadratic: a crawled page could stall the crawl). Keep it linear.
        html = "<script>" * 50000
        started = time.monotonic()
        self.assertEqual(parsing.visible_text(html), "")
        self.assertLess(time.monotonic() - started, 2.0)

    def test_proof_of_work_prose_is_not_a_challenge(self):
        self.assertIsNone(captcha.detect_captcha(
            "<p>Bitcoin uses proof of work; proof-of-work mining explained.</p>"))
        info = captcha.detect_captcha(
            '<script src="/.within.website/x/cmd/anubis/static/js/main.mjs"></script>')
        self.assertEqual(info.kind, "anubis")


class TestUrls(unittest.TestCase):
    def test_canonical_path(self):
        self.assertTrue(all(is_v3_onion(h) for h in (HOST_A, HOST_B, HOST_C)))
        self.assertFalse(is_v3_onion("example.onion"))
        a = canonical_path(urlparse(f"http://{HOST_A}/a?b=2&a=1&utm_source=x"))
        b = canonical_path(urlparse(f"http://{HOST_A}/a/?a=1&b=2&fbclid=abc"))
        self.assertEqual(a, b)
        self.assertEqual(canonical_path(urlparse(f"http://{HOST_A}//x//y/")), "/x/y")
        # RFC 3986 dot segments collapse before the page identity is stored.
        self.assertEqual(canonical_path(urlparse(f"http://{HOST_A}/a/../b")), "/b")
        self.assertEqual(canonical_path(urlparse(f"http://{HOST_A}/a/./b")), "/a/b")
        self.assertEqual(canonical_path(urlparse(f"http://{HOST_A}/../x")), "/x")

    def test_canonical_path_keeps_reserved_escapes(self):
        def cp(p):
            return canonical_path(urlparse(f"http://{HOST_A}{p}"))
        self.assertEqual(cp("/a%3fb"), "/a%3Fb")       # not a query string
        self.assertEqual(cp("/a%23b"), "/a%23b")       # not a fragment
        self.assertEqual(cp("/a%2Fb"), "/a%2Fb")       # not a path separator
        self.assertEqual(cp("/caf%C3%A9%20x"), "/café x")  # ordinary escapes decode
        for path in ("/a%2525", "/a%3Fb", "/x%25y"):
            once = cp(path)
            self.assertEqual(cp(once), once)           # idempotent

    def test_canonical_path_is_idempotent_for_params_and_controls(self):
        def cp(p):
            return canonical_path(urlparse(f"http://{HOST_A}{p}"))

        self.assertEqual(cp("/a;b"), "/a;b")  # params folded back, not lost
        for path in ("/a;b", "/a;/", "/a%3Bb", "/x%0Ay", "/x%09y", "/x%0Dy",
                     "/caf%C3%A9%20x", "/a%2525"):
            once = cp(path)
            self.assertEqual(cp(once), once, path)

    def test_canonical_path_is_idempotent_on_random_tokens(self):
        import random
        rng = random.Random(1)
        tokens = ("a", "x", ".", "..", ";", "%2e", "%2f", "%3b", " ", "%0a", "%25",
                  "%", "%2", "%42", "é")
        for _ in range(500):
            path = "/" + "/".join(rng.choice(tokens) for _ in range(rng.randint(1, 5)))
            once = canonical_path(urlparse(f"http://{HOST_A}{path}"))
            self.assertEqual(canonical_path(urlparse(f"http://{HOST_A}{once}")), once, path)

    def test_path_pattern(self):
        self.assertEqual(path_pattern("/page/12345?x=1"), "/page/{id}")
        self.assertEqual(path_pattern("/item/DEADBEEFDEADBEEFDEADBEEF"), "/item/{id}")
        self.assertEqual(path_pattern("/about?x=1"), "/about")

    def test_path_pattern_random_and_paging_segments(self):
        # Random base62 share/file ids collapse into one family (trap cap).
        self.assertEqual(path_pattern("/Download/FDJRa8VGVyGbnX"), "/Download/{id}")
        self.assertEqual(path_pattern("/Download/OSS2Qlj7pu4ZA0"), "/Download/{id}")
        # Pagination suffixes share one family instead of one pattern each.
        self.assertEqual(path_pattern("/whats-new/posts/123/page-3"),
                         "/whats-new/posts/{id}/page-{id}")
        self.assertEqual(path_pattern("/list/pg12"), "/list/page-{id}")
        # Real words with digits or length stay literal.
        self.assertEqual(path_pattern("/files/sha256sums"), "/files/sha256sums")
        self.assertEqual(path_pattern("/Download"), "/Download")
        self.assertEqual(path_pattern("/v2/setup"), "/v2/setup")

    def test_only_the_schemes_own_default_port_is_accepted(self):
        self.assertEqual(parse_seed(f"http://{HOST_A}:80/x"), (HOST_A, "http", "/x"))
        self.assertEqual(parse_seed(f"https://{HOST_A}:443/x"), (HOST_A, "https", "/x"))
        for url in (f"http://{HOST_A}:443/x", f"https://{HOST_A}:80/x"):
            with self.assertRaises(ValueError):
                parse_seed(url)
        # A page link with the wrong default port is dropped, not silently re-routed.
        from darkcrawl.parsing import _canonical_onion_url
        self.assertIsNone(_canonical_onion_url(f"http://{HOST_B}:443/x"))
        self.assertEqual(_canonical_onion_url(f"http://{HOST_B}:80/x"), f"http://{HOST_B}/x")

    def test_parse_seed_validation(self):
        self.assertEqual(parse_seed(f"https://{HOST_A}/x?b=2&a=1"),
                         (HOST_A, "https", "/x?a=1&b=2"))
        with self.assertRaises(ValueError):
            parse_seed("http://example.com/")
        with self.assertRaises(ValueError):
            parse_seed(f"http://{HOST_A}:8080/")


class TestParsing(unittest.TestCase):
    def test_unclosed_anchors_base_href_and_ports(self):
        base = f"http://{HOST_A}/"
        links, _, anchors = parsing.parse_page_links(
            '<a href="/one">one<a href="/two">two', base)
        self.assertIn(f"{base}one", links)
        self.assertIn(f"{base}two", links)
        self.assertEqual(anchors[f"{base}two"], "two")
        links, _, _ = parsing.parse_page_links(
            '<head><base href="/sub/"></head><a href="p">p</a>', base)
        self.assertIn(f"{base}sub/p", links)
        links, _, _ = parsing.parse_page_links(
            f'<a href="http://{HOST_B}:8080/x">x</a><a href="http://{HOST_B}:99999/y">y</a>'
            f'<a href="http://{HOST_B}:80/z">z</a>', base)
        self.assertEqual(links.get(f"http://{HOST_B}/z"), "href")
        self.assertNotIn(f"http://{HOST_B}/x", links)  # :8080 is a different service
        self.assertNotIn(f"http://{HOST_B}/y", links)  # malformed port

    def test_meta_refresh_and_js_redirects(self):
        base = f"http://{HOST_A}/"
        cases = {
            f'<meta http-equiv="refresh" content="0; url=http://{HOST_B}/new">': f"http://{HOST_B}/new",
            f'<script>window.location.href = "http://{HOST_B}/js";</script>': f"http://{HOST_B}/js",
            f"<script>location.replace('http://{HOST_B}/r')</script>": f"http://{HOST_B}/r",
            '<meta http-equiv="refresh" content="0;URL=/moved">': f"{base}moved",
        }
        for html, target in cases.items():
            links, _, _ = parsing.parse_page_links(html, base)
            self.assertEqual(links.get(target), "redirect", html)
        links, _, _ = parsing.parse_page_links('<meta http-equiv="refresh" content="5">', base)
        self.assertNotIn("redirect", links.values())  # a reload is not a redirect

    def test_links_title_provenance_and_bare_onion(self):
        html = (
            "<html><head><title>Hello &amp; World</title></head><body>"
            '<a href="/a">a</a>'
            f'<a href="http://{HOST_B}/b?q=2&z=1">b</a>'
            '<a href="https://clearnet.example/">clear</a>'
            f'<script>var x="{HOST_C}";</script></body></html>'
        )
        links, title, anchors = parsing.parse_page_links(html, f"http://{HOST_A}/")
        self.assertEqual(title, "Hello & World")
        self.assertEqual(links[f"http://{HOST_A}/a"], "href")
        self.assertEqual(links[f"http://{HOST_B}/b?q=2&z=1"], "href")
        self.assertEqual(links[f"http://{HOST_C}/"], "text")
        self.assertFalse(any("clearnet" in link for link in links))
        self.assertEqual(anchors[f"http://{HOST_A}/a"], "a")
        self.assertEqual(anchors[f"http://{HOST_B}/b?q=2&z=1"], "b")
        self.assertNotIn(f"http://{HOST_C}/", anchors)  # bare text link has no anchor

    def test_title_ignores_svg_icon_titles(self):
        html = (
            "<html><head><title>CIA</title></head><body>"
            "<svg><title>Central Intelligence Agency</title></svg>"
            "<svg><title>Button to search CIA content.</title></svg>"
            "<svg><title>Arrow Right Icon</title></svg>"
            "<svg><title>Instagram</title><title>Facebook</title></svg>"
            "</body></html>"
        )
        _, title, _ = parsing.parse_page_links(html, f"http://{HOST_A}/")
        self.assertEqual(title, "CIA")
        # An SVG title before the document title must not claim it.
        _, title, _ = parsing.parse_page_links(
            "<svg><title>Icon</title></svg><title>Real</title>", f"http://{HOST_A}/")
        self.assertEqual(title, "Real")

    def test_dom_and_frame_extraction(self):
        links, _ = parsing.extract_dom_links(FakeDriver(), f"http://{HOST_A}/")
        self.assertEqual(links[f"http://{HOST_C}/from_dom"], "dom")
        self.assertEqual(links[f"http://{HOST_C}/from_frame"], "frame")

    def test_extract_lang(self):
        # Collection keeps the raw declaration; host_langs normalises on read.
        self.assertEqual(parsing.extract_lang('<html lang="en-US"><body>x</body></html>'),
                         "en-US")
        self.assertEqual(parsing.extract_lang("<HTML LANG='fr'>x</HTML>"), "fr")
        self.assertEqual(parsing.extract_lang('<html lang="zh-Hant-TW">'), "zh-Hant-TW")
        self.assertEqual(len(parsing.extract_lang(f'<html lang="{"x" * 200}">')),
                         parsing.MAX_LANG_CHARS)
        self.assertIsNone(parsing.extract_lang("<html><body>x</body></html>"))
        self.assertIsNone(parsing.extract_lang(""))

    def test_escalation_policy(self):
        html = f"<html><body><a href='http://{HOST_B}/'>b</a></body></html>"
        self.assertFalse(needs_browser(LightResult(f"http://{HOST_A}/", html, []), 1))
        self.assertFalse(needs_browser(
            LightResult(f"http://{HOST_A}/", "", [], error="HTTP 400", status_code=400), 0))
        self.assertFalse(needs_browser(
            LightResult(f"http://{HOST_A}/", "", [], error="HTTP 404", status_code=404), 0))
        self.assertFalse(needs_browser(
            LightResult(f"http://{HOST_A}/", "", [], error="HTTP 410", status_code=410), 0))
        self.assertTrue(needs_browser(
            LightResult(f"http://{HOST_A}/", "", [], error="HTTP 503", status_code=503), 0))
        # No HTTP response (connection/timeout/TLS): the browser shares the Tor
        # proxy and cannot reach the host either, so do not escalate.
        self.assertFalse(needs_browser(
            LightResult(f"http://{HOST_A}/", "", [], error="Timeout"), 0))
        self.assertFalse(needs_browser(
            LightResult(f"http://{HOST_A}/", "", [], error="ConnectionError"), 0))
        self.assertFalse(needs_browser(
            LightResult(f"http://{HOST_A}/", "", [], error="ConnectTimeout"), 0))
        self.assertFalse(needs_browser(
            LightResult(f"http://{HOST_A}/", "", [], error="SSLError"), 0))
        self.assertTrue(needs_browser(
            LightResult(f"http://{HOST_A}/", html, [], truncated=True), 1))
        self.assertTrue(needs_browser(
            LightResult(f"http://{HOST_A}/", "<script>x</script>", []), 0))
        self.assertFalse(needs_browser(
            LightResult(f"http://{HOST_A}/", "", [], error="HTTP 503", status_code=503),
            0, browser_tried=True))
        self.assertFalse(needs_browser(
            LightResult(f"http://{HOST_A}/", "", [], error="off onion", blocked=True), 0))


class TestBrowser(unittest.TestCase):
    def test_drain_network_log_skips_malformed_entries(self):
        good = {"message": json.dumps({"message": {
            "method": "Network.responseReceived",
            "params": {"response": {"url": "http://x.onion/", "status": 200},
                       "type": "Document"}}})}
        bad = [
            {"message": json.dumps({"nope": 1})},  # missing 'message'
            {"message": json.dumps({"message": {
                "method": "Network.responseReceived", "params": {}}})},  # no response
            {"message": "not-json"},  # invalid JSON
        ]

        class D:
            def get_log(self, name):
                return [good] + bad

        self.assertEqual(browser.drain_network_log(D()),
                         [("http://x.onion/", 200, "Document")])


class TestFetch(unittest.TestCase):
    def test_clearnet_redirect_is_never_requested(self):
        start, hop = f"http://{HOST_A}/", f"http://{HOST_A}/next"
        session = FakeSession({
            start: FakeResponse(start, 302, {"Location": "/next"}),
            hop: FakeResponse(hop, 301, {"Location": "https://clearnet.example/x"}),
        })
        result = fetch.fetch_light(session, start)
        self.assertTrue(result.blocked)
        self.assertEqual(session.requested, [start, hop])  # clearnet never contacted
        self.assertEqual([r[1] for r in result.responses], [302, 301])

    def test_redirect_to_a_wrong_default_port_is_not_requested(self):
        start, hop = f"http://{HOST_A}/", f"http://{HOST_A}:443/x"
        session = FakeSession({start: FakeResponse(start, 302, {"Location": hop})})
        result = fetch.fetch_light(session, start)
        self.assertTrue(result.blocked)
        self.assertEqual(session.requested, [start])  # :443 on http is a different service

    def test_onion_redirect_is_followed(self):
        start, final = f"http://{HOST_A}/", f"http://{HOST_B}/home"
        session = FakeSession({
            start: FakeResponse(start, 302, {"Location": final}),
            final: FakeResponse(final, 200, {"Content-Type": "text/html"},
                                b"<html><title>ok</title></html>"),
        })
        result = fetch.fetch_light(session, start)
        self.assertIsNone(result.error)
        self.assertEqual(result.final_url, final)
        self.assertIn("<title>ok</title>", result.html)

    def test_quoted_charset_is_honoured(self):
        self.assertEqual(fetch._decode(b"caf\xe9", 'text/html; charset="ISO-8859-1"'), "café")

    def test_redirect_then_failure_reports_the_last_url(self):
        first, second = f"http://{HOST_A}/a", f"http://{HOST_A}/b"

        class Flaky:
            def __init__(self):
                self.urls = []

            def get(self, url, **kwargs):
                self.urls.append(url)
                if len(self.urls) == 1:
                    return FakeResponse(url, 302, {"Location": second})
                raise requests.exceptions.ConnectionError("boom")

        result = fetch.fetch_light(Flaky(), first)
        self.assertEqual(result.error, "ConnectionError")
        self.assertEqual(result.final_url, second)  # not the original URL

    def test_redirect_loop_stops(self):
        url = f"http://{HOST_A}/loop"
        session = FakeSession({url: FakeResponse(url, 302, {"Location": url})})
        result = fetch.fetch_light(session, url)
        self.assertEqual(result.error, "TooManyRedirects")


class TestTorProbe(unittest.TestCase):
    def setUp(self):
        from darkcrawl import fetch
        self.fetch = fetch
        self.tmp = tempfile.TemporaryDirectory()
        self.cookie = os.urandom(32)
        self.cookie_path = os.path.join(self.tmp.name, "control_auth_cookie")
        Path(self.cookie_path).write_bytes(self.cookie)
        self.saved = (config.TOR_CONTROL_PORT, config.TOR_CONTROL_COOKIE)
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.close()
        config.TOR_CONTROL_PORT, config.TOR_CONTROL_COOKIE = self.saved
        self.tmp.cleanup()

    def control(self, cookie=None, circuits="1"):
        server = FakeControlPort(self.cookie if cookie is None else cookie, circuits)
        self.servers.append(server)
        config.TOR_CONTROL_PORT, config.TOR_CONTROL_COOKIE = server.port, self.cookie_path
        return server

    def test_control_port_answers_without_traffic(self):
        server = self.control(circuits="1")
        session = ProbeSession()
        self.assertTrue(self.fetch.tor_ok_light(session, references=lambda: [HOST_A]))
        self.assertEqual(session.requested, [])  # nothing sent over the network
        self.assertIn("GETINFO status/circuit-established", server.commands)

    def test_no_circuits_means_tor_is_not_ready(self):
        self.control(circuits="0")
        session = ProbeSession(answering={HOST_A})
        self.assertFalse(self.fetch.tor_ok_light(session, references=lambda: [HOST_A]))
        self.assertEqual(session.requested, [])  # the control answer is final

    def test_refused_cookie_falls_back_to_reference_hosts(self):
        self.control(cookie=b"\x00" * 32)
        session = ProbeSession(answering={HOST_B})
        self.assertTrue(self.fetch.tor_ok_light(session, references=lambda: [HOST_B]))
        self.assertEqual(session.requested, [f"http://{HOST_B}/"])

    def test_reference_hosts_that_fail_fall_back_to_the_onion_check(self):
        config.TOR_CONTROL_PORT, config.TOR_CONTROL_COOKIE = 1, self.cookie_path  # nothing listens
        session = ProbeSession(answering={config.TOR_ONION_CHECK})
        self.assertTrue(self.fetch.tor_ok_light(session, references=lambda: [HOST_A, HOST_B]))
        self.assertEqual(session.requested[-1], f"http://{config.TOR_ONION_CHECK}/")
        self.assertEqual(len(session.requested), 3)  # 2 references tried, then the fallback

    def test_tor_down_is_reported_when_every_probe_fails(self):
        config.TOR_CONTROL_PORT, config.TOR_CONTROL_COOKIE = 1, os.path.join(self.tmp.name, "none")
        session = ProbeSession()
        self.assertFalse(self.fetch.tor_ok_light(session, references=lambda: [HOST_A]))

    def test_probes_never_reach_the_clearnet(self):
        config.TOR_CONTROL_PORT, config.TOR_CONTROL_COOKIE = 1, os.path.join(self.tmp.name, "none")
        session = ProbeSession()
        self.fetch.tor_ok_light(session, references=lambda: [HOST_A])
        self.assertTrue(session.requested)
        for url in session.requested:
            self.assertTrue(url.startswith("http://") and ".onion/" in url, url)

    def test_reference_hosts_are_sampled_from_recent_successes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "db.sqlite"))
            for host in (HOST_A, HOST_B, HOST_C):
                db.upsert_site(host, None, time.time())
                db.log_attempt(None, db.page_id(db.site_id(host, NOW), "http", "/"),
                               "light", 200, None, 1.0)
            db.commit()
            picked = crawler.reference_hosts(db, count=2)
            self.assertEqual(len(picked), 2)
            self.assertTrue(set(picked) <= {HOST_A, HOST_B, HOST_C})
            db.close()


if __name__ == "__main__":
    unittest.main()


class TestTitles(unittest.TestCase):
    def test_an_unclosed_title_is_capped(self):
        from darkcrawl.parsing import MAX_TITLE_CHARS, parse_page_links
        _, title, _ = parse_page_links("<title>" + "x" * 300000, f"http://{HOST_A}/")
        self.assertEqual(len(title), MAX_TITLE_CHARS)

    def test_keyword_stuffing_is_collapsed_for_matching(self):
        from darkcrawl.parsing import collapse_repeats
        self.assertEqual(collapse_repeats("marketplace " * 5 + "shop"),
                         "marketplace marketplace marketplace shop")
        self.assertEqual(collapse_repeats("buy Buy BUY shop"), "buy Buy BUY shop")

    def test_challenge_error_and_onion_titles_are_not_stored(self):
        from darkcrawl.parsing import stored_title
        for raw in ("Making sure you're not a bot!", "Just a moment...", "502 Bad Gateway",
                    "403", "Not Found", f"{HOST_A}"):
            self.assertIsNone(stored_title(raw), raw)
        self.assertIsNone(stored_title("Thrive Market", status=503))  # an error status

    def test_real_titles_with_error_words_are_kept(self):
        from darkcrawl.parsing import stored_title
        for raw in ("Forbidden Fruit Market", "365 Days Market", "403 Forbidden Area shop",
                    "Bad Gateway - nginx shop", "Thrive Market"):
            self.assertEqual(stored_title(raw), raw)


class TestCaptchaContext(unittest.TestCase):
    LOGIN = ('<form><input type="text" name="user"><input type="password" name="pw">'
             '<button>Log in</button>'
             '<div class="g-recaptcha" data-sitekey="x"></div></form>')
    REGISTER = ('<form><h1>Create your account</h1><input type="password" name="pw">'
                '<input type="password" name="confirm_password"><div class="g-recaptcha"></div></form>')
    SIGNUP_LINK_ON_LOGIN = ('<form><input type="password" name="pw"><button>Sign in</button>'
                            '<a href="/register">Register</a></form>')
    GATE = ('<html><body><h1>Making sure you\'re not a bot!</h1>'
            '<script src="/.within.website/x/cmd/anubis/static/js/main.mjs"></script></body></html>')

    def test_form_kinds(self):
        from darkcrawl.captcha import form_context
        self.assertEqual(form_context(self.LOGIN), "login")
        self.assertEqual(form_context(self.REGISTER), "registration")
        self.assertEqual(form_context(self.SIGNUP_LINK_ON_LOGIN), "login")  # a sign-in form with a link
        self.assertEqual(form_context("<p>no form here</p>"), "none")

    def test_context_of_a_challenge(self):
        from darkcrawl.captcha import CaptchaInfo, context_of
        widget = CaptchaInfo("recaptcha", 2, True)
        self.assertEqual(context_of(self.LOGIN, widget), "login")
        self.assertEqual(context_of(self.REGISTER, widget), "registration")
        self.assertEqual(context_of(self.GATE, widget), "challenge")
        self.assertIsNone(context_of(self.LOGIN, None))  # no challenge, no context

    def test_classification_submits_nothing(self):
        # The classifier only reads HTML: it never needs a driver or a session.
        from darkcrawl.captcha import context_of
        self.assertEqual(context_of(self.LOGIN, object()), "login")
