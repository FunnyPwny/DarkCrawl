"""Site icons: candidate discovery, download limits, normalisation, the flagged-host rule."""
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from darkcrawl import config, icons  # noqa: E402
from darkcrawl.db import Database  # noqa: E402
from darkcrawl.parsing import icon_urls  # noqa: E402
from tests.helpers import HOST_A, HOST_B, HOST_C, NOW, FakeResponse  # noqa: E402


def png_bytes(size=(64, 64), colour=(200, 30, 30)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, "PNG")
    return out.getvalue()


class TestIconParsing(unittest.TestCase):
    def test_link_icons_come_first_then_favicon_and_clearnet_is_dropped(self):
        html = ('<head><link rel="icon" href="/img/logo.png">'
                '<link rel="shortcut icon" href="https://clearnet.example/x.ico">'
                f'<link rel="apple-touch-icon" href="http://{HOST_B}/t.png"></head>')
        urls = icon_urls(html, f"http://{HOST_A}/shop/")
        self.assertEqual(urls, [f"http://{HOST_A}/img/logo.png", f"http://{HOST_B}/t.png",
                                f"http://{HOST_A}/favicon.ico"])

    def test_empty_icon_href_is_not_the_page_itself(self):
        self.assertEqual(icon_urls('<link rel="icon"><link rel="icon" href="#">',
                                   f"http://{HOST_A}/"),
                         [f"http://{HOST_A}/favicon.ico"])

    def test_no_icon_link_falls_back_to_favicon(self):
        self.assertEqual(icon_urls("<p>no head</p>", f"http://{HOST_A}/"),
                         [f"http://{HOST_A}/favicon.ico"])

    def test_malformed_html_never_raises(self):
        self.assertTrue(icon_urls("<link rel=icon href=\x00<<<", f"http://{HOST_A}/"))


class TestAcceptance(unittest.TestCase):
    def test_original_bytes_are_kept_unchanged(self):
        original = png_bytes((16, 16))  # small icons stay small: no upscaling
        self.assertEqual(icons.accept_icon(original), original)

    def test_multi_size_ico_is_kept_whole(self):
        buf = io.BytesIO()
        Image.new("RGBA", (32, 32), (0, 128, 255, 255)).save(
            buf, "ICO", sizes=[(16, 16), (32, 32)])
        data = buf.getvalue()
        self.assertEqual(icons.accept_icon(data), data)
        self.assertEqual(icons.sniff_type(data), "image/x-icon")

    def test_gif_is_accepted(self):
        buf = io.BytesIO()
        Image.new("P", (16, 16)).save(buf, "GIF")
        self.assertEqual(icons.sniff_type(buf.getvalue()), "image/gif")
        self.assertIsNotNone(icons.accept_icon(buf.getvalue()))

    def test_svg_and_text_are_refused(self):
        self.assertIsNone(icons.accept_icon(b'<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>'))
        self.assertIsNone(icons.accept_icon(b"not an image at all"))
        self.assertIsNone(icons.accept_icon(b""))

    def test_truncated_image_is_refused(self):
        self.assertIsNone(icons.accept_icon(png_bytes((64, 64))[:40]))

    def test_size_and_pixel_limits_refuse_before_decoding(self):
        big = png_bytes((64, 64))
        with mock.patch.object(config, "ICON_MAX_BYTES", 10):
            self.assertIsNone(icons.accept_icon(big))
        with mock.patch.object(icons, "PIXELS_CAP", 100):
            self.assertIsNone(icons.accept_icon(big))

    def test_identicon_is_deterministic_and_per_host(self):
        a = icons.identicon(HOST_A)
        self.assertEqual(a, icons.identicon(HOST_A))
        self.assertNotEqual(a, icons.identicon(HOST_B))
        with Image.open(io.BytesIO(a)) as im:
            self.assertEqual(im.size, (32, 32))


class FakeSession:
    def __init__(self, answers):
        self.answers, self.requested = answers, []

    def get(self, url, **kwargs):
        assert kwargs.get("allow_redirects") is False
        self.requested.append(url)
        status, body = self.answers.get(url, (404, b""))
        return FakeResponse(url, status, body=body)


class TestFetchIcon(unittest.TestCase):
    def test_first_working_candidate_wins(self):
        first, second = f"http://{HOST_A}/a.ico", f"http://{HOST_A}/favicon.ico"
        session = FakeSession({first: (404, b""), second: (200, png_bytes())})
        found = icons.fetch_icon(session, [first, second])
        self.assertEqual(found[1], second)
        self.assertEqual(session.requested, [first, second])

    def test_oversized_download_is_abandoned(self):
        url = f"http://{HOST_A}/big.png"
        session = FakeSession({url: (200, b"x" * (config.ICON_MAX_BYTES + 10))})
        self.assertIsNone(icons.fetch_icon(session, [url]))

    def test_a_redirect_is_followed_within_the_onion(self):
        first, second = f"http://{HOST_A}/a.ico", f"http://{HOST_A}/real.png"

        class Redirects:
            def __init__(self):
                self.requested = []

            def get(self, url, **kwargs):
                self.requested.append(url)
                if url == first:
                    return FakeResponse(url, 302, {"Location": "/real.png"})
                return FakeResponse(url, 200, body=png_bytes())

        session = Redirects()
        found = icons.fetch_icon(session, [first])
        self.assertEqual(found[1], second)
        self.assertEqual(session.requested, [first, second])

    def test_a_clearnet_redirect_or_candidate_is_never_requested(self):
        first = f"http://{HOST_A}/a.ico"

        class Redirects:
            def __init__(self):
                self.requested = []

            def get(self, url, **kwargs):
                self.requested.append(url)
                return FakeResponse(url, 302, {"Location": "https://clearnet.example/x.png"})

        session = Redirects()
        self.assertIsNone(icons.fetch_icon(session, [first]))
        self.assertEqual(session.requested, [first])
        plain = FakeSession({})
        self.assertIsNone(icons.fetch_icon(plain, ["https://clearnet.example/x.ico"]))
        self.assertEqual(plain.requested, [])

    def test_candidates_are_capped(self):
        urls = [f"http://{HOST_A}/{i}.ico" for i in range(10)]
        session = FakeSession({})
        icons.fetch_icon(session, urls)
        self.assertEqual(len(session.requested), config.ICON_CANDIDATES)


class TestIconStorage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "db.sqlite"))
        self.sites = {}
        for host in (HOST_A, HOST_B, HOST_C):
            sid = self.db.site_id(host, NOW)
            self.sites[host] = sid
            pid = self.db.page_id(sid, "http", "/")
            self.db.add_frontier_many([(pid, 0, None)])
            self.db.set_state(pid, "done")
            self.db.record_icon_candidates(sid, [f"http://{host}/favicon.ico"], NOW)
            self.db.log_attempt(None, pid, "light", 200, None, 1.0)  # alive at the last fetch
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def categorise(self, **cats):
        rows = [(self.sites[h], cats.get(h, "unknown"), 1.0, "rules", None, "[]")
                for h in (HOST_A, HOST_B, HOST_C)]
        self.db.replace_host_categories(rows, NOW)
        self.db.commit()

    def test_flagged_hosts_are_never_queued_or_shown(self):
        self.categorise(**{HOST_B: "csam_suspected"})
        queued = {domain for _sid, domain, _c in self.db.icon_queue()}
        self.assertEqual(queued, {HOST_A, HOST_C})
        self.db.store_icon(self.sites[HOST_B], png_bytes(), f"http://{HOST_B}/favicon.ico", "x", "ok")
        self.db.store_icon(self.sites[HOST_A], png_bytes(), f"http://{HOST_A}/favicon.ico", "y", "ok")
        self.db.commit()
        self.assertIsNone(self.db.icon_png(HOST_B))
        self.assertIsNotNone(self.db.icon_png(HOST_A))

    def test_changed_candidates_requeue_a_host(self):
        sid = self.sites[HOST_A]
        self.categorise()
        self.db.store_icon(sid, png_bytes(), "src", "x", "ok")
        self.db.commit()
        self.assertNotIn(HOST_A, {d for _, d, _ in self.db.icon_queue()})
        # Unchanged candidates keep the ok status: a dead icon is not retried forever.
        self.db.record_icon_candidates(sid, [f"http://{HOST_A}/favicon.ico"], NOW)
        self.db.commit()
        self.assertNotIn(HOST_A, {d for _, d, _ in self.db.icon_queue()})
        # A recrawl that found different candidates queues the host again.
        self.db.record_icon_candidates(sid, [f"http://{HOST_A}/new.ico"], NOW)
        self.db.commit()
        self.assertIn(HOST_A, {d for _, d, _ in self.db.icon_queue()})

    def test_unflagged_host_is_queued_again(self):
        self.categorise(**{HOST_B: "csam_suspected"})
        self.db.store_icon(self.sites[HOST_B], None, None, None, "excluded")
        self.db.commit()
        self.assertNotIn(HOST_B, {d for _, d, _ in self.db.icon_queue()})
        self.categorise()  # triage no longer flags it
        self.assertIn(HOST_B, {d for _, d, _ in self.db.icon_queue()})

    def test_refresh_drops_images_stored_before_a_host_was_flagged(self):
        self.categorise()
        self.db.store_icon(self.sites[HOST_B], png_bytes(), "src", "x", "ok")
        self.db.commit()
        self.categorise(**{HOST_B: "csam_suspected"})  # triage flags it later
        fake = FakeSession({})
        with mock.patch("darkcrawl.fetch.make_session", return_value=fake):
            counts = icons.refresh_icons(self.db, workers=1)
        self.assertEqual(counts["dropped_flagged"], 1)
        self.assertIsNone(self.db.icon_png(HOST_B))
        self.assertNotIn(f"http://{HOST_B}/favicon.ico", fake.requested)

    def test_refresh_refuses_without_triage(self):
        with self.assertRaises(RuntimeError):
            icons.refresh_icons(self.db, workers=1)

    def test_refresh_stores_downloaded_icons(self):
        self.categorise()
        fake = FakeSession({f"http://{HOST_A}/favicon.ico": (200, png_bytes())})
        with mock.patch("darkcrawl.fetch.make_session", return_value=fake):
            counts = icons.refresh_icons(self.db, workers=2)
        self.assertEqual(counts["ok"], 1)
        self.assertEqual(counts["none"], 2)
        self.assertEqual(self.db.icon_png(HOST_A), png_bytes())  # stored as served
        self.assertIsNone(self.db.icon_png(HOST_C))
        self.assertEqual(self.db.icon_queue(), [])  # nothing pending any more


    def test_hosts_triage_has_not_cleared_are_not_queued(self):
        # No triage yet: nothing is cleared, so the queue stays empty.
        self.assertEqual(self.db.icon_queue(), [])
        self.assertFalse(self.db.icon_host_cleared(self.sites[HOST_A]))
        self.categorise(**{HOST_B: "csam_suspected"})
        self.assertTrue(self.db.icon_host_cleared(self.sites[HOST_A]))
        self.assertFalse(self.db.icon_host_cleared(self.sites[HOST_B]))
        queued = {domain for _sid, domain, _c in self.db.icon_queue()}
        self.assertEqual(queued, {HOST_A, HOST_C})

    def test_inline_drainer_fetches_one_batch_of_cleared_hosts_only(self):
        from darkcrawl.crawler import Crawl
        self.categorise(**{HOST_B: "csam_suspected"})
        crawl = Crawl.__new__(Crawl)  # only db/stats are used by _drain_icons_once
        crawl.db = self.db
        crawl.stats = {"icons_ok": 0, "icons_none": 0}
        fetched = []

        def fake_fetch(session, candidates):
            fetched.append(candidates[0])
            return png_bytes(), candidates[0]

        counts = crawl._drain_icons_once(FakeSession({}), fake_fetch)
        self.assertEqual(counts, {"ok": 2})
        self.assertEqual(crawl.stats["icons_ok"], 2)
        self.assertNotIn(f"http://{HOST_B}/favicon.ico", fetched)  # flagged: never fetched
        self.assertEqual(self.db.icon_counts().get("ok"), 2)

    def test_inline_drainer_does_nothing_before_triage(self):
        from darkcrawl.crawler import Crawl
        crawl = Crawl.__new__(Crawl)
        crawl.db = self.db
        crawl.stats = {"icons_ok": 0, "icons_none": 0}
        self.assertEqual(crawl._drain_icons_once(FakeSession({}), None), {})
        self.assertEqual(self.db.icon_counts().get("pending"), 3)  # untouched


def _onion_host(i: int) -> str:
    """A valid v3 onion address, unique per i (checksum included)."""
    import base64
    import hashlib
    pub = hashlib.sha256(str(i).encode()).digest()
    check = hashlib.sha3_256(b".onion checksum" + pub + b"\x03").digest()[:2]
    return base64.b32encode(pub + check + b"\x03").decode().lower() + ".onion"


class SlowSession:
    """Every download takes a while, like a Tor request."""

    def get(self, url, **kwargs):
        import time
        time.sleep(0.2)
        return FakeResponse(url, 200, body=png_bytes())


class TestIconRunControl(TestIconStorage):
    def test_hosts_whose_last_fetch_failed_are_not_queued(self):
        self.categorise()
        down = self.sites[HOST_C]
        pid = self.db.page_id(down, "http", "/")
        self.db.log_attempt(None, pid, "light", None, "ConnectTimeout", 125.0)  # newest attempt
        self.db.commit()
        queued = {domain for _sid, domain, _c in self.db.icon_queue()}
        self.assertEqual(queued, {HOST_A, HOST_B})

    def test_ctrl_c_stops_the_run_quickly(self):
        import threading
        import time

        from darkcrawl.runtime import stop_event
        self.categorise()
        for i in range(60):  # a long queue: the old code downloaded all of it first
            host = _onion_host(i)
            sid = self.db.site_id(host, NOW)
            pid = self.db.page_id(sid, "http", "/")
            self.db.log_attempt(None, pid, "light", 200, None, 1.0)
            self.db.record_icon_candidates(sid, [f"http://{host}/favicon.ico"], NOW)
            # triage has cleared this host too (replace_host_categories wipes the table,
            # so insert directly instead of calling categorise() again)
            self.db.conn.execute(
                "INSERT INTO host_categories (site_id, category, score, method, secondary, terms, updated_at) "
                "VALUES (?, 'unknown', 1.0, 'rules', NULL, '[]', ?)", (sid, NOW))
        self.db.commit()
        timer = threading.Timer(0.5, stop_event.set)
        timer.start()
        started = time.time()
        try:
            with mock.patch("darkcrawl.fetch.make_session", return_value=SlowSession()):
                counts = icons.refresh_icons(self.db, workers=2)
        finally:
            timer.cancel()
            stop_event.clear()
        elapsed = time.time() - started
        self.assertTrue(counts.get("stopped"))
        self.assertLess(elapsed, 5)  # stops at the next check, not after the queue
        self.assertLess(counts.get("ok", 0), 60)
        self.assertTrue(self.db.icon_queue())  # the rest stays pending for the next run


class TestIconLockWaits(TestIconStorage):
    def test_icon_writes_wait_for_a_busy_database(self):
        import sqlite3
        import threading
        self.categorise()
        self.db.commit()
        path = self.db.conn.execute("PRAGMA database_list").fetchone()[2]
        self.db.conn.execute("PRAGMA busy_timeout=50")  # the crawl's lock outlasts this
        holder = sqlite3.connect(path, check_same_thread=False)
        holder.execute("BEGIN IMMEDIATE")  # another process holds the write lock ...
        timer = threading.Timer(0.6, holder.execute, ("ROLLBACK",))  # ... and lets go
        timer.start()
        fake = FakeSession({f"http://{HOST_A}/favicon.ico": (200, png_bytes())})
        try:
            with mock.patch("darkcrawl.fetch.make_session", return_value=fake):
                counts = icons.refresh_icons(self.db, workers=1)
        finally:
            timer.join()
            holder.close()
        self.assertEqual(counts["ok"], 1)
        self.assertEqual(self.db.icon_png(HOST_A), png_bytes())


if __name__ == "__main__":
    unittest.main()

