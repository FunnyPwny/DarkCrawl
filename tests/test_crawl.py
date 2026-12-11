"""Crawl loop tests: escalation, retries, Tor outages, CAPTCHA, workers."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import requests

from darkcrawl import browser, config, crawler, parsing
from darkcrawl.db import STATE_CODES, Database
from darkcrawl.fetch import LightResult

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.helpers import (  # noqa: E402
    HOST_A,
    HOST_B,
    HOST_C,
    NOW,
    FakeDriver,
    seed,
)


class TestCrawl(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "db.sqlite"))
        self.driver = FakeDriver()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def run_crawl(self, light_map, targets, *, use_light=True, workers=1,
                  driver=None, strategy="shallow", max_per_pattern=0, run_id=None,
                  fetch=None, light_only=False, tor_ok=True, tor_wait=True,
                  network_retries=()):
        def fake_fetch(session, url):
            if fetch is not None:
                return fetch(url)
            value = light_map.get(url, LightResult(
                url, "<html><body>leaf</body></html>", [(url, 200, "Document")]))
            if isinstance(value, Exception):
                raise value
            return value

        def fake_wait(*a, **k):
            return SimpleNamespace(until=lambda condition: True)
        with mock.patch.object(crawler, "make_session", return_value=object()), \
             mock.patch.object(crawler, "fetch_light", side_effect=fake_fetch), \
             mock.patch.object(crawler, "restart_after_crash", return_value=driver or self.driver), \
             mock.patch.object(crawler, "driver_alive", return_value=True), \
             mock.patch.object(crawler, "drain_network_log", return_value=[]), \
             mock.patch.object(crawler, "WebDriverWait", side_effect=fake_wait), \
             mock.patch.object(crawler, "tor_ok_light", return_value=tor_ok), \
             mock.patch.object(crawler, "wait_for_tor_light", return_value=tor_wait), \
             mock.patch.object(crawler.stop_event, "wait", return_value=False), \
             mock.patch.object(config, "NETWORK_RETRY_DELAYS", network_retries):
            # Network retries are off by default: a held page would keep the
            # crawl idling (sleeps are mocked); the retry tests enable them.
            crawler.crawl(object(), self.db, targets, 0, 0, 2, 30,
                          quiet=True, use_light=use_light, workers=workers,
                          host_cooldown=0, strategy=strategy,
                          max_per_pattern=max_per_pattern, run_id=run_id,
                          light_only=light_only)

    def row(self, host):
        return self.db.conn.execute(
            "SELECT f.state, f.last_source, f.browser_tried, f.last_error "
            "FROM frontier f JOIN pages p ON p.id=f.page_id "
            "JOIN wiki w ON w.id=p.site_id WHERE w.domain=?", (host,)
        ).fetchone()

    def test_404_is_not_escalated(self):
        seed(self.db, HOST_A)
        self.run_crawl({f"http://{HOST_A}/": LightResult(
            f"http://{HOST_A}/", "", [], error="HTTP 404", status_code=404)},
            [f"http://{HOST_A}/"])
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["failed"])
        self.assertEqual(self.row(HOST_A)[1], "light")
        self.assertEqual(self.driver.visited, [])

    def test_http_error_escalates_once_and_records_history(self):
        seed(self.db, HOST_A)
        run_id = self.db.start_run([f"http://{HOST_A}/"])
        self.db.commit()
        self.run_crawl({f"http://{HOST_A}/": LightResult(
            f"http://{HOST_A}/", "", [], error="HTTP 503", status_code=503, duration=2.5)},
            [f"http://{HOST_A}/"], run_id=run_id)
        state, source, tried, _ = self.row(HOST_A)
        self.assertEqual((state, source, tried), (STATE_CODES["done"], "browser", 0))
        self.assertEqual(self.driver.visited, [f"http://{HOST_A}/"])
        kinds = {row[0] for row in self.db.conn.execute("SELECT kind FROM links")}
        self.assertTrue({"dom", "frame"}.issubset(kinds))
        self.assertIn("href", kinds)
        self.assertGreaterEqual(self.db.stats()["attempts"], 2)
        first = self.db.conn.execute(
            "SELECT source, duration FROM fetch_attempts ORDER BY id LIMIT 1"
        ).fetchone()
        self.assertEqual(first, ("light", 2.5))

    def test_browser_tried_prevents_second_escalation(self):
        pid = seed(self.db, HOST_A)
        self.db.mark_browser_tried(pid)
        self.db.commit()
        self.run_crawl({f"http://{HOST_A}/": LightResult(
            f"http://{HOST_A}/", "", [], error="HTTP 503", status_code=503)},
            [f"http://{HOST_A}/"])
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["failed"])
        self.assertEqual(self.driver.visited, [])

    def test_network_error_is_not_escalated(self):
        seed(self.db, HOST_A)
        self.run_crawl({f"http://{HOST_A}/": LightResult(
            f"http://{HOST_A}/", "", [], error="ConnectionError")},
            [f"http://{HOST_A}/"])
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["failed"])
        self.assertEqual(self.driver.visited, [])

    def test_retry_network_failures_keeps_http_errors(self):
        for host, err in ((HOST_A, "ConnectTimeout"), (HOST_B, "HTTP 404"), (HOST_C, "ReadTimeout")):
            seed(self.db, host)
            pid = self.db.conn.execute("SELECT p.id FROM pages p JOIN wiki w ON w.id=p.site_id "
                                       "WHERE w.domain=?", (host,)).fetchone()[0]
            self.db.record_fetch(pid, "light", None, err, time.time())
            self.db.set_state(pid, "failed")
            self.db.mark_host_failure(host, time.time(), 60, 3600)
        self.assertEqual(self.db.retry_network_failures(config.NETWORK_ERRORS), 2)
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["pending"])
        self.assertEqual(self.row(HOST_B)[0], STATE_CODES["failed"])  # a real 404 stays failed
        self.assertEqual(self.db.conn.execute(
            "SELECT failures FROM wiki WHERE domain=?", (HOST_C,)).fetchone()[0], 0)

    def run_until_held(self, light_map, urls, **kw):
        """Crawl, stopping as soon as a host is held back for a later retry."""
        original = self.db.delay_host
        def delay_then_stop(*args):
            original(*args)
            crawler.stop_event.set()
        try:
            with mock.patch.object(self.db, "delay_host", side_effect=delay_then_stop):
                self.run_crawl(light_map, urls, **kw)
        finally:
            crawler.stop_event.clear()

    def test_network_error_is_retried_later_before_failing(self):
        seed(self.db, HOST_A)
        url = f"http://{HOST_A}/"
        timeout = {url: LightResult(url, "", [], error="ConnectTimeout")}
        self.run_until_held(timeout, [url], network_retries=(900, 7200))
        state, retries, failures, retry_at = self.db.conn.execute(
            "SELECT f.state, f.retries, w.failures, w.next_retry_at FROM frontier f "
            "JOIN pages p ON p.id=f.page_id JOIN wiki w ON w.id=p.site_id WHERE w.domain=?",
            (HOST_A,)).fetchone()
        self.assertEqual((state, retries, failures), (STATE_CODES["pending"], 1, 0))  # not blamed
        self.assertGreater(retry_at, time.time() + 800)
        # Retries exhausted: now it fails and the host is backed off.
        self.db.conn.execute("UPDATE frontier SET retries=2")
        self.db.conn.execute("UPDATE wiki SET next_retry_at=NULL")
        self.run_crawl(timeout, [url], network_retries=(900, 7200))
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["failed"])
        self.assertEqual(self.db.conn.execute(
            "SELECT failures FROM wiki WHERE domain=?", (HOST_A,)).fetchone()[0], 1)

    def test_onion_error_codes_parsed(self):
        import socks

        from darkcrawl.fetch import ONION_ERRORS, onion_error
        def wrapped(code):
            # what requests raises: ConnectionError <- urllib3 NewConnectionError <- SOCKS5Error
            inner = socks.SOCKS5Error(f"{code:#04x}: {socks.SOCKS5_ERRORS.get(code, 'Unknown error')}")
            return requests.exceptions.ConnectionError(
                f"SOCKSHTTPConnectionPool(host='x.onion', port=80): Max retries exceeded "
                f"(Caused by NewConnectionError('Failed to establish a new connection: {inner}'))")
        self.assertEqual(onion_error(wrapped(0xF0)), "onion:offline")
        self.assertEqual(onion_error(wrapped(0xF4)), "onion:auth-required")
        self.assertEqual(len(ONION_ERRORS), 8)
        self.assertIsNone(onion_error(wrapped(0x04)))                # generic: no detail
        self.assertIsNone(onion_error(requests.exceptions.ReadTimeout("read timed out")))
        self.assertIsNone(onion_error(ValueError("0xf0")))           # not a connection error

    def test_onion_offline_fails_at_once_and_private_is_not_blamed(self):
        a, b, c = (f"http://{h}/" for h in (HOST_A, HOST_B, HOST_C))
        for h in (HOST_A, HOST_B):
            seed(self.db, h)
        # Retries enabled: offline / private must still be judged at once.
        self.run_crawl({a: LightResult(a, "", [], error="onion:offline"),
                        b: LightResult(b, "", [], error="onion:auth-required")},
                       [a, b], workers=2, network_retries=(900,))
        seed(self.db, HOST_C)
        self.run_until_held({c: LightResult(c, "", [], error="onion:intro-failed")}, [c],
                            network_retries=(900,))
        def failures(h):
            return self.db.conn.execute(
                "SELECT failures FROM wiki WHERE domain=?", (h,)).fetchone()[0]
        self.assertEqual((self.row(HOST_A)[0], failures(HOST_A)), (STATE_CODES["failed"], 1))
        self.assertEqual((self.row(HOST_B)[0], failures(HOST_B)), (STATE_CODES["failed"], 0))
        self.assertEqual(self.row(HOST_C)[0], STATE_CODES["pending"])  # exists: retried later

    def test_slow_onion_offline_is_retried_not_parked(self):
        """A 0xF0 after a 120 s HSDir wait is not proof the service is gone."""
        seed(self.db, HOST_A)
        url = f"http://{HOST_A}/"
        self.run_until_held(
            {url: LightResult(url, "", [], error="onion:offline", duration=120.0)},
            [url], network_retries=(900,))
        state, retries, failures = self.db.conn.execute(
            "SELECT f.state, f.retries, w.failures FROM frontier f "
            "JOIN pages p ON p.id=f.page_id JOIN wiki w ON w.id=p.site_id "
            "WHERE w.domain=?", (HOST_A,)).fetchone()
        self.assertEqual((state, retries, failures), (STATE_CODES["pending"], 1, 0))

    def test_network_error_with_tor_down_requeues_and_stops(self):
        seed(self.db, HOST_A)
        self.run_crawl({f"http://{HOST_A}/": LightResult(
            f"http://{HOST_A}/", "", [], error="ConnectTimeout")},
            [f"http://{HOST_A}/"], tor_ok=False, tor_wait=False)
        # The page must stay pending (not failed) and the host must not be blamed.
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["pending"])
        failures, retry_at = self.db.conn.execute(
            "SELECT failures, next_retry_at FROM wiki WHERE domain=?", (HOST_A,)
        ).fetchone()
        self.assertEqual(failures, 0)
        self.assertIsNone(retry_at)
        self.assertEqual(self.driver.visited, [])

    def test_network_error_with_tor_recovery_resumes(self):
        seed(self.db, HOST_A)
        calls = []

        def fetch(url):
            calls.append(url)
            if len(calls) == 1:
                return LightResult(url, "", [], error="ConnectTimeout")
            return LightResult(url, "<html><body>back</body></html>",
                               [(url, 200, "Document")])

        self.run_crawl({}, [f"http://{HOST_A}/"], fetch=fetch,
                       tor_ok=False, tor_wait=True)
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["done"])
        self.assertGreaterEqual(len(calls), 2)

    def test_light_only_never_starts_browser(self):
        urls = [f"http://{HOST_A}/", f"http://{HOST_B}/"]
        for host in (HOST_A, HOST_B):
            seed(self.db, host)
        light_map = {
            # Would normally escalate (script, no static links) ...
            urls[0]: LightResult(urls[0], "<html><body><script>var x=1;</script></body></html>",
                                 [(urls[0], 200, "Document")]),
            # ... and a network failure. Neither may start Selenium in light-only.
            urls[1]: LightResult(urls[1], "", [], error="ConnectionError"),
        }
        self.run_crawl(light_map, urls, light_only=True)
        self.assertEqual(self.driver.visited, [])
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["done"])
        self.assertEqual(self.row(HOST_A)[1], "light")
        self.assertEqual(self.row(HOST_B)[0], STATE_CODES["failed"])

    def test_light_captcha_skips_browser_and_backs_off(self):
        seed(self.db, HOST_A)
        self.run_crawl({f"http://{HOST_A}/": LightResult(
            f"http://{HOST_A}/", '<input name="h-captcha-response">',
            [(f"http://{HOST_A}/", 200, "Document")])}, [f"http://{HOST_A}/"])
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["captcha"])
        self.assertEqual(self.driver.visited, [])
        self.assertEqual(self.db.stats()["links"], 0)
        self.assertGreater(self.db.conn.execute(
            "SELECT next_retry_at FROM wiki WHERE domain=?", (HOST_A,)
        ).fetchone()[0], time.time())
        error = self.db.conn.execute(
            "SELECT last_error FROM frontier f JOIN pages p ON p.id=f.page_id "
            "JOIN wiki w ON w.id=p.site_id WHERE w.domain=?", (HOST_A,)
        ).fetchone()[0]
        self.assertEqual(error, "captcha:hcaptcha")

    def readable_html(self, widget):
        prose = "<p>" + ("Market rules, vendor list and forum threads. " * 20) + "</p>"
        links = "".join(f'<a href="http://{h}/">{h[:8]}</a>' for h in (HOST_B, HOST_C))
        return (f"<html><head><title>Forum</title></head><body>{prose}{links}"
                f'<a href="/rules">rules</a><form>{widget}</form></body></html>')

    def captcha_rows(self):
        return self.db.conn.execute("SELECT kind, tier FROM captchas").fetchall()

    def test_readable_page_with_widget_is_indexed_and_flagged(self):
        seed(self.db, HOST_A)
        url = f"http://{HOST_A}/"
        html = self.readable_html('<div class="g-recaptcha" data-sitekey="x"></div>')
        self.run_crawl({url: LightResult(url, html, [(url, 200, "Document")])}, [url])
        state, source, _, error = self.row(HOST_A)
        self.assertEqual((state, source, error), (STATE_CODES["done"], "light", None))
        self.assertEqual(self.captcha_rows(), [("recaptcha", "light")])  # still marked
        self.assertGreater(self.db.stats()["links"], 0)
        self.assertEqual(self.driver.visited, [])  # no browser needed
        failures = self.db.conn.execute(
            "SELECT failures FROM wiki WHERE domain=?", (HOST_A,)).fetchone()[0]
        self.assertEqual(failures, 0)  # no captcha backoff for a readable page

    def test_unreadable_challenge_page_is_still_blocked(self):
        seed(self.db, HOST_A)
        url = f"http://{HOST_A}/"
        html = '<html><body><h1>Verify</h1><input name="h-captcha-response"></body></html>'
        self.run_crawl({url: LightResult(url, html, [(url, 200, "Document")])}, [url])
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["captcha"])
        self.assertEqual(self.captcha_rows(), [("hcaptcha", "light")])

    def test_readable_page_after_browser_is_indexed_and_flagged(self):
        seed(self.db, HOST_A)
        url = f"http://{HOST_A}/"
        self.driver = FakeDriver(captcha_html=self.readable_html(
            '<div class="cf-turnstile"></div><input name="cf-turnstile-response">'))
        self.run_crawl({url: LightResult(url, "<html><body><script>x</script></body></html>",
                                         [(url, 200, "Document")])}, [url])
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["done"])
        self.assertEqual(self.captcha_rows(), [("turnstile", "browser")])

    def test_solvable_pow_escalates_and_clears(self):
        seed(self.db, HOST_A)
        html = ("<html><head><title>Making sure you're not a bot</title></head>"
                "<body><script>pow()</script></body></html>")
        self.run_crawl({f"http://{HOST_A}/": LightResult(
            f"http://{HOST_A}/", html, [(f"http://{HOST_A}/", 200, "Document")])},
            [f"http://{HOST_A}/"])
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["done"])
        self.assertEqual(self.driver.visited, [f"http://{HOST_A}/"])
        self.assertEqual(self.db.stats()["captcha"], 0)

    def test_clearable_challenge_with_a_link_still_escalates(self):
        seed(self.db, HOST_A)
        url = f"http://{HOST_A}/"
        # A challenge interstitial that also has a link and a script: the link
        # count must not make needs_browser() decide it is a normal page.
        html = ("<html><head><title>Making sure you're not a bot</title></head>"
                f'<body><a href="{url}x">x</a><script>pow()</script></body></html>')
        self.run_crawl({url: LightResult(url, html, [(url, 200, "Document")])}, [url])
        self.assertEqual(self.driver.visited, [url])  # browser got the challenge
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["done"])

    def test_browser_captcha_is_flagged(self):
        seed(self.db, HOST_A)
        self.driver = FakeDriver(captcha_html='<html><body><div class="g-recaptcha"></div></body></html>')
        self.run_crawl({f"http://{HOST_A}/": LightResult(
            f"http://{HOST_A}/", "<html><body><script>x</script></body></html>",
            [(f"http://{HOST_A}/", 200, "Document")])}, [f"http://{HOST_A}/"])
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["captcha"])
        self.assertEqual(self.db.stats()["links"], 0)

    def test_parallel_light_workers(self):
        seed(self.db, HOST_A)
        seed(self.db, HOST_B)
        self.run_crawl({}, [f"http://{HOST_A}/", f"http://{HOST_B}/"], workers=2)
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["done"])
        self.assertEqual(self.row(HOST_B)[0], STATE_CODES["done"])
        self.assertEqual(self.driver.visited, [])
        self.assertEqual(self.db.stats()["running"], 0)

    def test_worker_exception_is_isolated(self):
        hosts = (HOST_A, HOST_B, HOST_C)
        urls = [f"http://{h}/" for h in hosts]
        for host in hosts:
            seed(self.db, host)
        # Avoid a browser escalation on the broken page so the assertion is exact.
        self.db.mark_browser_tried(
            self.db.conn.execute(
                "SELECT p.id FROM pages p JOIN wiki w ON w.id=p.site_id "
                "WHERE w.domain=?", (HOST_B,)).fetchone()[0])
        self.db.commit()
        self.run_crawl({urls[1]: RuntimeError("simulated worker crash")},
                       urls, workers=3)
        states = [self.row(h)[0] for h in hosts]
        self.assertEqual(states.count(STATE_CODES["done"]), 2)
        self.assertEqual(states[1], STATE_CODES["failed"])
        self.assertIn("worker:", self.row(HOST_B)[3])
        self.assertEqual(self.db.stats()["running"], 0)
        # An internal worker error is our bug, not the host's: no host backoff.
        failures, retry_at = self.db.conn.execute(
            "SELECT failures, next_retry_at FROM wiki WHERE domain=?", (HOST_B,)
        ).fetchone()
        self.assertEqual(failures, 0)
        self.assertIsNone(retry_at)

    def test_light_fetches_continue_during_browser_pass(self):
        browser_started = threading.Event()
        light_returned = threading.Event()
        host_d = "ciadotgov4sjwlzihbbgxnqg3xiyrg7so2r2o3lt5wz5ypk4sxyjstad.onion"
        hosts = (HOST_A, HOST_B, HOST_C, host_d)
        urls = [f"http://{host}/" for host in hosts]
        pids = []
        for host in hosts:
            pids.append(seed(self.db, host))
        # Force the old batch-based scheduler to pick only A and B. The sliding
        # window must also keep C in flight while A is in the browser.
        for pid, priority in zip(pids, (100, 99, 1, 0)):
            self.db.conn.execute("UPDATE frontier SET priority=? WHERE page_id=?",
                                 (priority, pid))
        self.db.commit()

        class SlowDriver(FakeDriver):
            def get(self, url):
                super().get(url)
                browser_started.set()
                time.sleep(0.1)

        def fetch(url):
            if url == urls[0]:  # forced into the browser tier
                return LightResult(url, "", [], error="HTTP 503", status_code=503)
            if url == urls[2]:  # outside a 2-page batch: proves the window refilled
                browser_started.wait(2)
                light_returned.set()
            return LightResult(url, "<html><body>leaf</body></html>",
                               [(url, 200, "Document")])

        slow_driver = SlowDriver(HOST_C)
        self.run_crawl({}, urls, workers=2, strategy="popular",
                       driver=slow_driver, fetch=fetch)
        self.assertTrue(light_returned.is_set())
        self.assertEqual(slow_driver.visited, [urls[0]])
        self.assertEqual(self.row(HOST_A)[1], "browser")
        self.assertEqual(self.row(HOST_C)[1], "light")
        self.assertEqual([self.row(h)[0] for h in hosts],
                         [STATE_CODES["done"]] * len(hosts))

    def test_browser_thread_does_not_block_light_fetches(self):
        js_url = f"http://{HOST_A}/"
        for host in (HOST_A, HOST_B, HOST_C):
            seed(self.db, host)
        release = threading.Event()
        done_while_browser_blocked = []
        db = self.db

        class SlowDriver(FakeDriver):
            def get(self, url):
                # Block the browser until the light pages of B and C are indexed.
                for _ in range(200):
                    states = [db.conn.execute(
                        "SELECT f.state FROM frontier f JOIN pages p ON p.id=f.page_id "
                        "JOIN wiki w ON w.id=p.site_id WHERE w.domain=?", (h,)).fetchone()[0]
                        for h in (HOST_B, HOST_C)]
                    if all(s == STATE_CODES["done"] for s in states):
                        done_while_browser_blocked.append(True)
                        break
                    release.wait(0.02)
                super().get(url)

        light = {js_url: LightResult(js_url, "<html><body><script>x()</script></body></html>",
                                     [(js_url, 200, "Document")])}
        self.run_crawl(light, [], workers=3, driver=SlowDriver())
        self.assertEqual(done_while_browser_blocked, [True])
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["done"])

    def test_transient_browser_failure_requeues_without_sleeping(self):
        seed(self.db, HOST_A)

        class FlakyDriver(FakeDriver):
            def get(self, url):
                raise TimeoutError("page load timed out")

        url = f"http://{HOST_A}/"
        original_delay = self.db.delay_host

        def delay_then_stop(*args):
            original_delay(*args)
            crawler.stop_event.set()  # end the run once the host is held back

        try:
            with mock.patch.object(crawler, "tor_ok", return_value=True), \
                 mock.patch.object(self.db, "delay_host", side_effect=delay_then_stop):
                self.run_crawl({url: LightResult(url, "", [], error="HTTP 503", status_code=503)},
                               [url], driver=FlakyDriver())
        finally:
            crawler.stop_event.clear()
        state, _src, tried, error = self.row(HOST_A)
        self.assertEqual((state, error), (STATE_CODES["pending"], "timed out"))
        self.assertEqual(tried, 0)  # the retry may use the browser again
        retry_at = self.db.conn.execute(
            "SELECT next_retry_at FROM wiki WHERE domain=?", (HOST_A,)).fetchone()[0]
        self.assertGreater(retry_at, time.time() + 20)  # held back, not slept on

    def _bare_crawl(self):
        return crawler.Crawl(object(), self.db, max_hours=0, max_per_host=0, max_depth=0,
                             recrawl_after_days=30, driver=self.driver, quiet=True,
                             use_light=True, workers=1, host_cooldown=0, strategy="shallow",
                             max_per_pattern=0, run_id=None, detect_captchas=True,
                             light_only=False, tor_port=None, analyst_path=None,
                             watch_recheck_hours=3, triage_every_hours=0)

    def test_tab_crashed_requeues_page_without_blaming_host(self):
        seed(self.db, HOST_A)

        class CrashDriver(FakeDriver):
            def get(self, url):
                raise Exception("tab crashed")  # renderer died, browser lives

        url = f"http://{HOST_A}/"
        try:
            self.run_crawl({url: LightResult(url, "", [], error="HTTP 503", status_code=503)},
                           [url], driver=CrashDriver())
        finally:
            crawler.stop_event.clear()
        failures, next_retry = self.db.conn.execute(
            "SELECT failures, next_retry_at FROM wiki WHERE domain=?", (HOST_A,)).fetchone()
        self.assertEqual(failures, 0)       # a renderer crash is not a host failure
        self.assertIsNone(next_retry)

    def test_browser_crash_clears_browser_tried(self):
        c = self._bare_crawl()
        pid = seed(self.db, HOST_A)
        self.db.mark_browser_tried(pid)
        self.db.set_state(pid, "running")
        self.db.commit()
        item = (pid, "http", HOST_A, "/", 0, f"http://{HOST_A}/")
        c._handle_browser(item, False, {"kind": "crash"})
        state, tried = self.db.conn.execute(
            "SELECT state, browser_tried FROM frontier WHERE page_id = ?", (pid,)).fetchone()
        self.assertEqual((state, tried), (STATE_CODES["pending"], 0))

    def test_single_worker_exception_is_isolated(self):
        hosts = (HOST_A, HOST_B)
        urls = [f"http://{h}/" for h in hosts]
        for host in hosts:
            seed(self.db, host)
        broken = self.db.conn.execute(
            "SELECT p.id FROM pages p JOIN wiki w ON w.id=p.site_id WHERE w.domain=?",
            (HOST_B,)).fetchone()[0]
        self.db.mark_browser_tried(broken)
        self.db.commit()
        # workers=1 runs the fetch on the main thread: it must be guarded too.
        self.run_crawl({urls[1]: RuntimeError("boom")}, urls, workers=1)
        states = [self.row(h)[0] for h in hosts]
        self.assertEqual(states.count(STATE_CODES["done"]), 1)
        self.assertEqual(states[1], STATE_CODES["failed"])
        self.assertEqual(self.db.stats()["running"], 0)

    def test_repeated_tab_crashes_restart_the_browser(self):
        c = self._bare_crawl()

        class CrashDriver(FakeDriver):
            def get(self, url):
                raise Exception("tab crashed")

        c.bstate["driver"] = CrashDriver()
        try:
            with mock.patch.object(crawler, "driver_alive", return_value=True), \
                 mock.patch.object(crawler, "drain_network_log", return_value=[]), \
                 mock.patch.object(crawler, "restart_after_crash",
                                   side_effect=lambda *a: FakeDriver()) as restart, \
                 mock.patch.object(config, "BROWSER_WEDGE_RESTART", 3):
                for _ in range(3):
                    self.assertEqual(c._browser_fetch("http://a/")["kind"], "crash")
                self.assertEqual(restart.call_count, 1)  # wedged: restarted once
        finally:
            crawler.stop_event.clear()

    def test_browser_restart_due_after_page_budget_or_age(self):
        c = self._bare_crawl()
        with mock.patch.object(config, "BROWSER_RESTART_PAGES", 2), \
             mock.patch.object(config, "BROWSER_RESTART_SECONDS", 3600.0):
            c.bstate.update(pages=0, started=time.time())
            self.assertFalse(c._browser_restart_due())
            c.bstate["pages"] = 2
            self.assertTrue(c._browser_restart_due())
            c.bstate.update(pages=0, started=time.time() - 7200)
            self.assertTrue(c._browser_restart_due())

    def test_js_challenge_wait(self):
        class Driver:
            def __init__(self, pages):
                self.pages = pages
            @property
            def page_source(self):
                return self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]
        challenge = "<h1>Making sure you're not a bot</h1>"
        def fake_wait(*a, **k):
            return SimpleNamespace(until=lambda condition: True)
        with mock.patch.object(crawler.stop_event, "wait", return_value=False), \
             mock.patch.object(crawler, "WebDriverWait", side_effect=fake_wait):
            self.assertTrue(crawler.wait_for_js_challenge(
                Driver([challenge, challenge, "<p>real page</p>"]), "x", timeout=5))
            self.assertFalse(crawler.wait_for_js_challenge(Driver([challenge]), "x", timeout=0.2))
            self.assertFalse(crawler.wait_for_js_challenge(
                Driver(['<div class="g-recaptcha"></div>']), "x", timeout=5))  # not self-solving

    def test_secure_cookies_replanted_on_http_onion(self):
        onion = f"http://{HOST_A}/"
        header = ("anubis-auth=; Path=/; Max-Age=0; Secure; SameSite=None; Partitioned\n"
                  "anubis-verify=abc123; Path=/; Max-Age=1800; Secure; SameSite=None; Partitioned\n"
                  "plain=1; Path=/")
        log = [
            {"message": json.dumps({"message": {"method": "Network.requestWillBeSent",
                                                "params": {"requestId": "1", "request": {"url": onion}}}})},
            {"message": json.dumps({"message": {"method": "Network.responseReceivedExtraInfo",
                                                "params": {"requestId": "1", "headers": {"Set-Cookie": header}}}})},
            {"message": json.dumps({"message": {"method": "Network.responseReceived",
                                                "params": {"requestId": "1", "type": "Document",
                                                           "response": {"url": onion, "status": 200}}}})},
        ]

        class Driver:
            def __init__(self):
                self.cdp = []
            def get_log(self, kind):
                return log
            def execute_cdp_cmd(self, cmd, args):
                self.cdp.append((cmd, args))

        d = Driver()
        self.assertEqual(browser.drain_network_log(d), [(onion, 200, "Document")])
        # deletions (Max-Age=0) are not replayed; Secure cookies are re-planted
        self.assertEqual([(c, a["name"]) for c, a in d.cdp], [("Network.setCookie", "anubis-verify")])
        planted = d.cdp[0][1]
        self.assertFalse(browser.take_reload_request(d))  # a 200, not a redirect
        self.assertEqual((planted["value"], planted["secure"], planted["url"]), ("abc123", False, onion))
        # https or clearnet: Chrome handles Secure cookies itself, nothing re-planted
        d2 = Driver()
        self.assertFalse(browser.onion_http("https://example.com/"))
        browser.rescue_secure_cookies(d2, onion, "x=1; Path=/")
        self.assertEqual(d2.cdp, [])

    def test_browser_sandbox_args(self):
        args = browser.sandbox_args("/home/u/.cache/selenium/chromedriver")
        self.assertEqual(args[-1], "/run/chromedriver")
        self.assertIn("--unshare-pid", args)
        self.assertIn("--die-with-parent", args)
        i = args.index("/home")
        self.assertEqual(args[i - 1], "--tmpfs")  # the user's files are hidden
        self.assertNotIn("--bind", args)          # nothing is writable on the host
        # Tor's bridge lines live in /etc/tor: shadowed inside the sandbox.
        with mock.patch.object(browser.os.path, "isdir",
                               side_effect=lambda p: p == "/etc/tor"):
            masked = browser.sandbox_args("/x/chromedriver")
        j = masked.index("/etc/tor")
        self.assertEqual(masked[j - 1], "--tmpfs")
        svc = browser.SandboxedService("/usr/bin/bwrap", "/x/chromedriver", port=4444)
        cmd = svc.command_line_args()
        self.assertEqual(cmd[-1], "--port=4444")  # chromedriver's own args come last
        # Selenium honours SE_CHROMEDRIVER: it must not replace the bwrap wrapper.
        with mock.patch.dict(os.environ, {"SE_CHROMEDRIVER": "/tmp/fake-chromedriver"}):
            svc = browser.SandboxedService("/usr/bin/bwrap", "/x/chromedriver", port=4444)
        self.assertEqual(svc._path, "/usr/bin/bwrap")
        self.assertIsNone(svc.env_path())
        with mock.patch.object(browser, "bwrap_path", return_value=None):
            browser.SANDBOX.update(mode="on")
            try:
                with self.assertRaises(RuntimeError):
                    browser._service(object())
            finally:
                browser.SANDBOX.update(mode="auto")

    def test_crawl_requeues_pages_left_running(self):
        urls = []
        for host in (HOST_A, HOST_B):
            pid = seed(self.db, host)
            self.db.set_state(pid, "running")
            urls.append(f"http://{host}/")
        self.db.commit()
        # Without the startup reset these pages stay `running` and are never
        # selected, so reaching `done` proves the reset ran.
        self.run_crawl({}, urls)
        self.assertEqual([self.row(h)[0] for h in (HOST_A, HOST_B)],
                         [STATE_CODES["done"]] * 2)

    def test_cross_host_redirect_is_recorded(self):
        seed(self.db, HOST_A)
        start, final = f"http://{HOST_A}/", f"http://{HOST_B}/home"
        self.run_crawl({start: LightResult(
            final, '<html><body><a href="/x">x</a></body></html>',
            [(start, 302, "Document"), (final, 200, "Document")])}, [start])
        self.assertEqual(self.row(HOST_A)[0], STATE_CODES["done"])
        kinds = dict(self.db.conn.execute(
            "SELECT ws.domain || '>' || wd.domain, l.kind FROM links l "
            "JOIN wiki ws ON ws.id = l.src_site_id JOIN wiki wd ON wd.id = l.dst_site_id"))
        self.assertEqual(kinds.get(f"{HOST_A}>{HOST_B}"), "redirect")
        self.assertEqual(self.db.redirect_targets(),
                         [(self.db.site_id(HOST_A, NOW), self.db.site_id(HOST_B, NOW), 1)])

    def test_store_page_respects_mirror_budget(self):
        pid = seed(self.db, HOST_A)
        html = f'<a href="http://{HOST_B}/deep">d</a><a href="http://{HOST_B}/">r</a>'
        links, _, anchors = parsing.parse_page_links(html, f"http://{HOST_A}/")
        budget = {self.db.site_id(HOST_B, NOW)}
        queued = crawler.store_page(self.db, parsing.PageData(
            f"http://{HOST_A}/", html, [], None, "light", links, anchors), pid, 0, 3, True, NOW,
            deep_skip=budget)
        self.assertEqual(queued, 1)  # only B's homepage
        paths = {r[0] for r in self.db.conn.execute(
            "SELECT p.path FROM frontier f JOIN pages p ON p.id=f.page_id "
            "JOIN wiki w ON w.id=p.site_id WHERE w.domain=?", (HOST_B,))}
        self.assertEqual(paths, {"/"})
        self.assertEqual(self.db.stats()["links"], 2)  # links are still recorded

    def test_store_page_rejects_wrong_port_and_scheme(self):
        for i, url in enumerate((f"http://{HOST_A}:8080/x", f"ftp://{HOST_A}/x")):
            pid = seed(self.db, HOST_A, f"/p{i}")
            queued = crawler.store_page(self.db, parsing.PageData(
                url, f'<a href="http://{HOST_B}/y">y</a>', [], None, "light", {}, {}),
                pid, 0, 2, True, NOW)
            self.assertEqual(queued, 0)
            state = self.db.conn.execute(
                "SELECT state FROM frontier WHERE page_id = ?", (pid,)).fetchone()[0]
            self.assertEqual(state, STATE_CODES["failed"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM links").fetchone()[0], 0)

    def test_browser_http_error_is_not_stored(self):
        c = self._bare_crawl()
        pid = seed(self.db, HOST_A)
        item = (pid, "http", HOST_A, "/", 0, f"http://{HOST_A}/")
        out = {"kind": "ok", "url": f"http://{HOST_A}/", "title": "T",
               "html": f'<a href="http://{HOST_B}/x">x</a>',
               "responses": [(f"http://{HOST_A}/", 404, "Document")],
               "links": {}, "anchors": {}, "challenge": None, "duration": 1.0,
               "tor_instance": None, "tor_transport": None}
        c._handle_browser(item, False, out)
        state = self.db.conn.execute(
            "SELECT state FROM frontier WHERE page_id = ?", (pid,)).fetchone()[0]
        self.assertEqual(state, STATE_CODES["failed"])
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM links").fetchone()[0], 0)

    def test_store_page_keeps_homepage_excerpt(self):
        pid = seed(self.db, HOST_A, "/about")
        html = "<html><head><title>T</title><style>x{}</style></head><body><p>About us</p></body></html>"
        crawler.store_page(self.db, parsing.PageData(f"http://{HOST_A}/about", html, [], "T", "light",
                                                     {}, {}), pid, 0, 2, True, NOW)
        root = seed(self.db, HOST_A, "/")
        crawler.store_page(self.db, parsing.PageData(f"http://{HOST_A}/", "<p>Welcome home</p>",
                                                     [], None, "light", {}, {}), root, 0, 2, True, NOW)
        other = seed(self.db, HOST_A, "/other")
        crawler.store_page(self.db, parsing.PageData(f"http://{HOST_A}/other", "<p>Later page</p>",
                                                     [], None, "light", {}, {}), other, 0, 2, True, NOW)
        self.assertEqual(list(self.db.host_texts().values()), ["Welcome home"])  # root wins

    def test_store_page_records_content_and_anchor(self):
        html = (f'<html lang="en"><body><a href="http://{HOST_B}/x">the forum</a>'
                "</body></html>")
        page = parsing.PageData(
            f"http://{HOST_A}/", html, [(f"http://{HOST_A}/", 200, "Document")],
            "A", "light", {f"http://{HOST_B}/x": "href"},
            {f"http://{HOST_B}/x": "the forum"})
        crawler.store_page(self.db, page, seed(self.db, HOST_A), 0, 0, True, NOW)
        src = self.db.page_id(self.db.site_id(HOST_A, NOW), "http", "/")
        content_hash, content_bytes, lang = self.db.conn.execute(
            "SELECT content_hash, content_bytes, lang FROM pages WHERE id=?", (src,)
        ).fetchone()
        self.assertIsNotNone(content_hash)
        self.assertEqual(content_bytes, len(html.encode("utf-8")))
        self.assertEqual(lang, "en")
        dst = self.db.page_id(self.db.site_id(HOST_B, NOW), "http", "/x")
        anchor = self.db.conn.execute(
            "SELECT anchor FROM links WHERE dst_page_id=?", (dst,)).fetchone()[0]
        self.assertEqual(anchor, "the forum")

    def test_pattern_cap_limits_templated_queue(self):
        page = parsing.PageData(
            f"http://{HOST_A}/index", "", [(f"http://{HOST_A}/index", 200, "Document")],
            None, "light",
            {f"http://{HOST_A}/page/{i}": "href" for i in range(5)},
        )
        crawler.store_page(self.db, page, seed(self.db, HOST_A, "/index"), 0, 0,
                           True, NOW, max_per_pattern=2)
        queued = self.db.conn.execute("SELECT COUNT(*) FROM frontier").fetchone()[0]
        self.assertEqual(queued, 3)  # the seed plus two capped discoveries
        self.assertEqual(self.db.pattern_count(
            self.db.site_id(HOST_A, NOW), "/page/{id}"), 2)

    def test_query_variants_are_capped_but_plain_paths_are_not_counted(self):
        links = {f"http://{HOST_A}/search?q={i}": "href" for i in range(5)}
        links.update({f"http://{HOST_A}/about{i}": "href" for i in range(5)})
        page = parsing.PageData(f"http://{HOST_A}/index", "", [], None, "light", links)
        crawler.store_page(self.db, page, seed(self.db, HOST_A, "/index"), 0, 0,
                           True, NOW, max_per_pattern=2)
        queued = {r[0] for r in self.db.conn.execute(
            "SELECT p.path FROM frontier f JOIN pages p ON p.id = f.page_id")}
        self.assertEqual(len([p for p in queued if p.startswith("/search")]), 2)  # capped
        self.assertEqual(len([p for p in queued if p.startswith("/about")]), 5)   # never capped
        rows = self.db.conn.execute("SELECT pattern FROM path_patterns").fetchall()
        self.assertEqual(rows, [("/search",)])  # plain paths store no pattern row

    def test_commits_are_batched(self):
        from unittest import mock
        crawl_obj = crawler.Crawl(
            object(), self.db, max_hours=0, max_per_host=0, max_depth=0, recrawl_after_days=30,
            driver=None, quiet=True, use_light=True, workers=1, host_cooldown=0,
            strategy="shallow", max_per_pattern=0, run_id=None, detect_captchas=True,
            light_only=False, tor_port=None, analyst_path=None, watch_recheck_hours=0,
            triage_every_hours=0)
        with mock.patch.object(self.db, "commit") as commit, \
             mock.patch.object(crawler.config, "COMMIT_BATCH", 5), \
             mock.patch.object(crawler.config, "COMMIT_SECONDS", 3600):
            for _ in range(4):
                crawl_obj._commit_soon()
            self.assertEqual(commit.call_count, 0)
            crawl_obj._commit_soon()
            self.assertEqual(commit.call_count, 1)  # the fifth result flushes the batch


if __name__ == "__main__":
    unittest.main()


class TestCommitTiming(unittest.TestCase):
    def test_a_pending_batch_is_committed_while_waiting(self):
        # The write lock must not stay held while the crawl waits for slow results.
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "db.sqlite"))
            crawl_obj = crawler.Crawl(
                object(), db, max_hours=0, max_per_host=0, max_depth=0, recrawl_after_days=30,
                driver=None, quiet=True, use_light=True, workers=1, host_cooldown=0,
                strategy="shallow", max_per_pattern=0, run_id=None, detect_captchas=True,
                light_only=False, tor_port=None, analyst_path=None, watch_recheck_hours=0,
                triage_every_hours=0)
            with mock.patch.object(db, "commit") as commit:
                crawl_obj._commit_soon()                 # one result: batch still open
                crawl_obj._commit_if_due()
                self.assertEqual(commit.call_count, 0)
                crawl_obj._last_commit -= 10              # no result for ten seconds
                crawl_obj._commit_if_due()
                self.assertEqual(commit.call_count, 1)
            db.close()
