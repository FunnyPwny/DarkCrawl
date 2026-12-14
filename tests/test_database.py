"""Database schema, frontier and storage tests."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from darkcrawl.db import STATE_CODES, Database

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.helpers import (  # noqa: E402
    HOST_A,
    HOST_B,
    HOST_C,
    NOW,
    seed,
)


class TestDatabase(unittest.TestCase):
    def test_looking_up_an_existing_page_writes_nothing(self):
        sid = self.db.site_id(HOST_A, NOW)
        pid = self.db.page_id(sid, "http", "/x")
        self.db.commit()
        before = self.db.conn.total_changes
        for _ in range(20):
            self.assertEqual(self.db.page_id(sid, "http", "/x"), pid)
        self.assertEqual(self.db.conn.total_changes, before)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "db.sqlite"))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_scheme_specific_directories(self):
        site = self.db.site_id(HOST_A, NOW)
        self.db.record_path(site, "http", "/", 200, NOW)
        self.db.record_path(site, "https", "/", 404, NOW + 10)
        self.assertEqual(self.db.last_crawled(HOST_A, "http", "/"), NOW)
        self.assertEqual(self.db.last_crawled(HOST_A, "https", "/"), NOW + 10)

    def test_fairness_rotates_hosts(self):
        seed(self.db, HOST_A)
        seed(self.db, HOST_B)
        self.assertEqual(self.db.next_pending()[-3], HOST_A)
        self.db.touch_site(HOST_A, NOW)
        self.assertEqual(self.db.next_pending()[-3], HOST_B)

    def test_cooldown_hides_recent_hosts(self):
        seed(self.db, HOST_A)
        seed(self.db, HOST_B)
        self.db.touch_site(HOST_A, NOW)
        self.db.touch_site(HOST_B, NOW)
        self.assertIsNone(self.db.next_pending(cooldown_cutoff=NOW - 1))
        self.assertIsNotNone(self.db.next_pending(cooldown_cutoff=NOW + 99))

    def test_checkpoint_and_new_indexes(self):
        self.assertEqual(len(self.db.checkpoint()), 3)
        self.assertEqual(len(self.db.checkpoint("TRUNCATE")), 3)
        names = {r[0] for r in self.db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertIn("idx_attempts_at", names)
        self.assertIn("idx_frontier_fetched", names)
        self.assertIn("idx_pages_content_hash", names)

    def test_page_state_returns_the_state_name(self):
        pid = seed(self.db, HOST_A)
        self.assertEqual(self.db.page_state(pid), "pending")
        self.db.set_state(pid, "failed")
        self.assertEqual(self.db.page_state(pid), "failed")
        self.assertIsNone(self.db.page_state(pid + 1000))

    def test_requeue_stale_uses_the_frontier_time_without_a_directory_row(self):
        # A redirecting source page is recorded under its destination and has no
        # directories row: --recrawl-days must still bring it back.
        pid = seed(self.db, HOST_A)
        self.db.set_state(pid, "done")
        self.db.conn.execute("UPDATE frontier SET fetched_at = ? WHERE page_id = ?",
                             (NOW - 100, pid))
        self.db.commit()
        self.assertEqual(self.db.requeue_stale(NOW - 10), 1)
        self.assertEqual(self.db.page_state(pid), "pending")

    def test_requeue_stale_respects_a_recent_directory_row(self):
        pid = seed(self.db, HOST_A)
        self.db.set_state(pid, "done")
        self.db.record_path(self.db.page_site(pid), "http", "/", 200, NOW)
        self.db.conn.execute("UPDATE frontier SET fetched_at = ? WHERE page_id = ?",
                             (NOW - 100, pid))
        self.db.commit()
        self.assertEqual(self.db.requeue_stale(NOW - 10), 0)
        self.assertEqual(self.db.page_state(pid), "done")

    def test_latest_attempt_is_maintained_per_host(self):
        pid = seed(self.db, HOST_A)
        sid = self.db.page_site(pid)
        self.db.log_attempt(None, pid, "light", 200, None, 1.0)
        self.assertEqual(self.db.host_liveness(), {sid: 1})
        self.db.log_attempt(None, pid, "light", None, "ConnectTimeout", 1.0)
        self.assertEqual(self.db.host_liveness(), {sid: 0})
        row = self.db.conn.execute(
            "SELECT last_attempt_id, last_attempt_ok FROM wiki WHERE id = ?",
            (sid,)).fetchone()
        self.assertIsNotNone(row[0])
        self.assertEqual(row[1], 0)

    def test_host_backoff(self):
        seed(self.db, HOST_A)
        seed(self.db, HOST_B)
        self.db.mark_host_failure(HOST_A, NOW, 60, 86400)
        self.assertGreater(self.db.conn.execute(
            "SELECT next_retry_at FROM wiki WHERE domain=?", (HOST_A,)
        ).fetchone()[0], NOW)
        self.assertEqual(self.db.next_pending(now=NOW + 1)[-3], HOST_B)
        self.assertEqual(self.db.next_pending(now=NOW + 1000)[-3], HOST_A)
        self.db.mark_host_success(HOST_A)
        self.assertEqual(self.db.next_pending(now=NOW + 1)[-3], HOST_A)

    def test_pending_candidates_homepages_first_and_diverse(self):
        for path in ("/a", "/b", "/c", "/d"):
            seed(self.db, HOST_A, path, depth=1)
        seed(self.db, HOST_B, "/deep", depth=1)
        seed(self.db, HOST_C, "/", depth=3)
        rows = self.db.pending_candidates(10, per_host=2)
        self.assertEqual(rows[0][2:4], (HOST_C, "/"))          # homepage first, even deeper
        self.assertEqual(sum(1 for r in rows if r[2] == HOST_A), 2)  # per-host cap
        self.assertIn(HOST_B, {r[2] for r in rows})

    def test_mirror_budget_skip_and_reopen(self):
        root = seed(self.db, HOST_A, "/")
        deep = seed(self.db, HOST_A, "/deep")
        other = seed(self.db, HOST_B, "/deep")
        site_a = self.db.site_id(HOST_A, NOW)
        self.assertEqual(self.db.apply_mirror_budget({site_a}), (1, 0))
        def state(pid):
            return self.db.conn.execute(
                "SELECT state FROM frontier WHERE page_id=?", (pid,)).fetchone()[0]
        self.assertEqual((state(root), state(deep), state(other)),
                         (STATE_CODES["pending"], STATE_CODES["skipped"], STATE_CODES["pending"]))
        self.assertEqual(self.db.apply_mirror_budget(set()), (0, 1))  # no longer budgeted
        self.assertEqual(state(deep), STATE_CODES["pending"])

    def test_refresh_roots_requeues_hosts_without_excerpt(self):
        pid = seed(self.db, HOST_A)
        site = self.db.site_id(HOST_A, NOW)
        self.db.record_path(site, "http", "/", 200, NOW)
        self.db.set_state(pid, "done")
        with_text = seed(self.db, HOST_B)
        self.db.set_state(with_text, "done")
        self.db.set_host_text(self.db.site_id(HOST_B, NOW), "excerpt", NOW, True)
        self.assertEqual(self.db.refresh_roots(), 1)
        self.assertEqual(self.db.next_pending()[0], pid)
        self.assertEqual(self.db.last_crawled(HOST_A, "http", "/"), 0)  # recrawl window bypassed

    def test_refresh_langs_requeues_only_hosts_with_a_language(self):
        pid = seed(self.db, HOST_A)
        site = self.db.site_id(HOST_A, NOW)
        self.db.record_path(site, "http", "/", 200, NOW)
        self.db.set_state(pid, "done")
        self.db.conn.execute("UPDATE pages SET lang = 'en' WHERE id = ?", (pid,))
        other = seed(self.db, HOST_B)
        self.db.set_state(other, "done")  # no stored language: nothing to refresh
        self.db.commit()
        self.assertEqual(self.db.refresh_langs(), 1)
        self.assertEqual(self.db.next_pending()[0], pid)
        self.assertEqual(self.db.last_crawled(HOST_A, "http", "/"), 0)  # recrawl window bypassed

    def test_browser_tried_and_retry_failed(self):
        pid = seed(self.db, HOST_A)
        self.assertFalse(self.db.browser_tried(pid))
        self.db.mark_browser_tried(pid)
        self.assertTrue(self.db.browser_tried(pid))
        self.db.set_state(pid, "failed")
        self.assertEqual(self.db.retry_failed(), 1)
        self.assertEqual(self.db.next_pending()[0], pid)
        self.assertFalse(self.db.browser_tried(pid))

    def test_retry_failed_between_scopes_window_and_backoff(self):
        pid_a = seed(self.db, HOST_A)
        pid_b = seed(self.db, HOST_B)
        # HOST_A failed inside the outage window, HOST_B long before it.
        self.db.record_fetch(pid_a, "light", None, "ConnectTimeout", NOW + 100)
        self.db.set_state(pid_a, "failed")
        self.db.record_fetch(pid_b, "light", None, "ConnectTimeout", NOW - 100)
        self.db.set_state(pid_b, "failed")
        for host in (HOST_A, HOST_B):
            self.db.mark_host_failure(host, NOW, 60, 86400)
        sid_a = self.db.site_id(HOST_A, NOW)
        self.db.conn.execute(
            "INSERT INTO directories (site_id, scheme, path, last_crawled) "
            "VALUES (?, ?, ?, ?)", (sid_a, 0, "/", NOW + 50))
        self.db.commit()
        self.assertEqual(self.db.retry_failed_between(NOW, NOW + 200), 1)
        # The recrawl window must not re-mark a deliberately retried page as done.
        self.assertIsNone(self.db.conn.execute(
            "SELECT last_crawled FROM directories WHERE site_id = ?", (sid_a,)).fetchone()[0])
        self.assertEqual(self.db.next_pending(now=NOW + 1)[0], pid_a)
        self.assertEqual(self.db.conn.execute(
            "SELECT state FROM frontier WHERE page_id=?", (pid_b,)).fetchone()[0],
            STATE_CODES["failed"])
        # Backoff lifted only for the affected host.
        failures = dict(self.db.conn.execute("SELECT domain, failures FROM wiki"))
        self.assertEqual(failures[HOST_A], 0)
        self.assertEqual(failures[HOST_B], 1)
        self.assertIsNone(self.db.conn.execute(
            "SELECT next_retry_at FROM wiki WHERE domain=?", (HOST_A,)).fetchone()[0])
        self.assertIsNotNone(self.db.conn.execute(
            "SELECT next_retry_at FROM wiki WHERE domain=?", (HOST_B,)).fetchone()[0])

    def test_retry_network_failures_with_no_errors_is_a_noop(self):
        self.assertEqual(self.db.retry_network_failures(set()), 0)

    def test_redirect_provenance_is_not_overwritten(self):
        src = seed(self.db, HOST_A)
        dst = seed(self.db, HOST_B)
        a, b = self.db.site_id(HOST_A, NOW), self.db.site_id(HOST_B, NOW)
        self.db.add_links_many([(src, dst, a, b, NOW, "redirect")])
        self.db.add_links_many([(src, dst, a, b, NOW + 1, "href")])
        self.db.commit()
        kind = self.db.conn.execute(
            "SELECT kind FROM links WHERE src_page_id = ? AND dst_page_id = ?",
            (src, dst)).fetchone()[0]
        self.assertEqual(kind, "redirect")

    def test_fetch_headers_metadata_stats_and_history(self):
        pid = seed(self.db, HOST_A)
        headers = {"Content-Type": "text/html", "ETag": "abc"}
        self.db.record_fetch(pid, "browser", 503, "timed out", NOW, headers=headers)
        row = self.db.conn.execute(
            "SELECT last_source, last_status, last_error, last_headers, fetched_at "
            "FROM frontier WHERE page_id=?", (pid,)
        ).fetchone()
        self.assertEqual(row[:3], ("browser", 503, "timed out"))
        self.assertEqual(json.loads(row[3]), headers)
        run_id = self.db.start_run([f"http://{HOST_A}/"])
        self.db.log_attempt(run_id, pid, "browser", 503, "timed out", 1.25)
        self.db.finish_run(run_id, {"done": 0})
        stats = self.db.stats()
        self.assertEqual(stats["pending"], 1)
        self.assertEqual(stats["escalated"], 1)
        self.assertEqual(stats["runs"], 1)
        self.assertEqual(stats["attempts"], 1)
        self.assertIn(HOST_A, self.db.site_health())

    def test_provenance_and_patterns(self):
        pid = seed(self.db, HOST_A)
        site = self.db.site_id(HOST_B, NOW)
        dst = self.db.page_id(site, "http", "/page/42")
        self.db.add_links_many([(pid, dst, self.db.site_id(HOST_A, NOW), site, NOW, "dom")])
        self.assertEqual(self.db.page_edges()[0][-1], "dom")
        self.assertEqual(self.db.bump_pattern(site, "/page/{id}"), 1)
        self.assertEqual(self.db.bump_pattern(site, "/page/{id}"), 2)

    def test_start_run_column_order(self):
        target = f"http://{HOST_A}/"
        started = time.time()
        run_id = self.db.start_run([target])
        row = self.db.conn.execute(
            "SELECT started_at, targets FROM crawl_runs WHERE id=?", (run_id,)
        ).fetchone()
        self.assertGreaterEqual(row[0], started - 1)
        self.assertEqual(json.loads(row[1]), [target])

    def test_indexed_priority_and_done_count(self):
        pid = seed(self.db, HOST_A)
        site = self.db.site_id(HOST_A, NOW)
        src = seed(self.db, HOST_B, "/from")
        self.db.add_links_many([
            (src, pid, self.db.site_id(HOST_B, NOW), site, NOW, "href")])
        self.db.commit()
        self.assertEqual(self.db.conn.execute(
            "SELECT priority FROM frontier WHERE page_id=?", (pid,)).fetchone()[0], 1)
        # A second *new* link to the same page counts again; a re-seen one does not
        # (the existence check is batched, so this guards the accounting).
        src2 = seed(self.db, HOST_C, "/other")
        self.db.add_links_many([
            (src2, pid, self.db.site_id(HOST_C, NOW), site, NOW, "href"),
            (src, pid, self.db.site_id(HOST_B, NOW), site, NOW, "href")])
        self.db.commit()
        self.assertEqual(self.db.conn.execute(
            "SELECT priority FROM frontier WHERE page_id=?", (pid,)).fetchone()[0], 2)
        self.db.set_state(pid, "done")
        self.assertEqual(self.db.conn.execute(
            "SELECT done_count FROM wiki WHERE id=?", (site,)).fetchone()[0], 1)
        self.db.set_state(pid, "pending")
        self.assertEqual(self.db.conn.execute(
            "SELECT done_count FROM wiki WHERE id=?", (site,)).fetchone()[0], 0)
        # Bulk state changes (retry_failed, requeue_stale, ...) go through the trigger.
        self.db.set_state(pid, "done")
        self.db.conn.execute(
            "UPDATE frontier SET state=? WHERE page_id=?", (STATE_CODES["failed"], pid))
        self.assertEqual(self.db.conn.execute(
            "SELECT done_count FROM wiki WHERE id=?", (site,)).fetchone()[0], 0)

    def test_next_pending_batch_and_popular_order(self):
        hosts = (HOST_A, HOST_B, HOST_C)
        for host in hosts:
            seed(self.db, host)
        rows = self.db.next_pending_batch(8)
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({row[2] for row in rows}), 3)
        popular = self.db.next_pending_batch(8, strategy="popular")
        self.assertEqual(len(popular), 3)
        low = self.db.conn.execute(
            "SELECT page_id FROM frontier f JOIN pages p ON p.id=f.page_id "
            "JOIN wiki w ON w.id=p.site_id WHERE w.domain=?", (HOST_A,)).fetchone()[0]
        self.db.conn.execute("UPDATE frontier SET priority=99 WHERE page_id=?", (low,))
        self.db.commit()
        self.assertEqual(self.db.next_pending(strategy="popular")[0], low)

    def test_captcha_state_history_and_retry(self):
        pid = seed(self.db, HOST_A)
        self.db.mark_captcha(pid, "anubis", 2, "light", now=NOW)
        self.db.commit()
        self.assertEqual(self.db.stats()["captcha"], 1)
        row = self.db.conn.execute(
            "SELECT kind, signals, tier, detected_at FROM captchas WHERE page_id=?", (pid,)
        ).fetchone()
        self.assertEqual(row, ("anubis", 2, "light", NOW))
        self.assertEqual(self.db.captcha_site_counts(), {HOST_A: 1})
        self.assertEqual(self.db.captcha_sites()[0][:2], (HOST_A, "anubis"))
        self.db.mark_host_failure(HOST_A, NOW, 60, 86400)
        self.db.conn.execute("INSERT INTO directories (site_id, scheme, path, last_crawled) "
                             "VALUES (?, 0, '/', ?)", (self.db.site_id(HOST_A, NOW), NOW))
        self.db.commit()
        self.assertIsNone(self.db.next_pending(now=NOW + 1))
        self.assertEqual(self.db.retry_captcha(), 1)
        self.assertIsNone(self.db.conn.execute(
            "SELECT last_crawled FROM directories").fetchone()[0])  # recrawl window lifted
        self.assertIsNotNone(self.db.next_pending(now=NOW + 1))
        self.assertEqual(self.db.stats()["captcha"], 0)

    def test_cap_skipped_pages_reopen_on_the_next_run(self):
        pid = seed(self.db, HOST_A)
        self.db.skip_for_cap(pid)
        self.db.commit()
        self.assertEqual(self.db.conn.execute(
            "SELECT state, last_error FROM frontier WHERE page_id=?", (pid,)).fetchone(),
            (STATE_CODES["skipped"], "max-per-host"))
        self.assertEqual(self.db.reopen_cap_skipped(), 1)
        self.assertEqual(self.db.conn.execute(
            "SELECT state, last_error FROM frontier WHERE page_id=?", (pid,)).fetchone(),
            (STATE_CODES["pending"], None))

    def test_reset_running_lets_the_page_escalate_again(self):
        pid = seed(self.db, HOST_A)
        self.db.set_state(pid, "running")
        self.db.mark_browser_tried(pid)
        self.db.commit()
        self.assertEqual(self.db.reset_running(), 1)
        self.assertEqual(self.db.conn.execute(
            "SELECT state, browser_tried FROM frontier WHERE page_id=?", (pid,)).fetchone(),
            (STATE_CODES["pending"], 0))

    def test_opening_db_does_not_write_and_crawl_requeues_interrupted_pages(self):
        pid = seed(self.db, HOST_A)
        self.db.set_state(pid, "running")
        self.db.close()
        # Read-only consumers must not need a write lock.
        self.db = Database(os.path.join(self.tmp.name, "db.sqlite"))
        self.assertEqual(self.db.stats()["running"], 1)
        self.db.reset_running()
        self.assertEqual(self.db.stats()["running"], 0)
        self.assertEqual(self.db.next_pending()[0], pid)

    def test_host_edge_count_matches_rows(self):
        sa = self.db.site_id(HOST_A, NOW)
        sb = self.db.site_id(HOST_B, NOW)
        pa = self.db.page_id(sa, "http", "/")
        pb = self.db.page_id(sb, "http", "/")
        pc = self.db.page_id(sa, "http", "/x")
        self.db.add_links_many([
            (pa, pb, sa, sb, NOW, "href"),   # A -> B
            (pc, pb, sa, sb, NOW, "href"),   # A -> B again (same host pair)
            (pa, pc, sa, sa, NOW, "href"),   # self-link: excluded from host graph
        ])
        self.assertEqual(self.db.host_edge_count(), len(self.db.host_edges()))
        self.assertEqual(self.db.host_edge_count(), 1)
        self.assertEqual(self.db.stats()["host_edges"], 1)

    def test_link_first_seen_and_anchor_persist(self):
        sa = self.db.site_id(HOST_A, NOW)
        sb = self.db.site_id(HOST_B, NOW)
        pa = self.db.page_id(sa, "http", "/")
        pb = self.db.page_id(sb, "http", "/")
        self.db.add_links_many([(pa, pb, sa, sb, NOW, "href", "read the report")])
        # Re-see later with no anchor: first_seen/anchor persist, seen_at/kind refresh.
        self.db.add_links_many([(pa, pb, sa, sb, NOW + 100, "text")])
        first, seen, anchor, kind = self.db.conn.execute(
            "SELECT first_seen, seen_at, anchor, kind FROM links "
            "WHERE src_page_id=? AND dst_page_id=?", (pa, pb)).fetchone()
        self.assertEqual(first, NOW)
        self.assertEqual(seen, NOW + 100)
        self.assertEqual(anchor, "read the report")
        self.assertEqual(kind, "text")

    def test_set_content_fingerprint(self):
        pid = seed(self.db, HOST_A)
        self.db.set_content(pid, "abc123", 42, "en")
        row = self.db.conn.execute(
            "SELECT content_hash, content_bytes, lang FROM pages WHERE id=?", (pid,)
        ).fetchone()
        self.assertEqual(row, ("abc123", 42, "en"))

    def test_clone_clusters_and_min_bytes(self):
        host_d = "ciadotgov4sjwlzihbbgxnqg3xiyrg7so2r2o3lt5wz5ypk4sxyjstad.onion"
        pa = seed(self.db, HOST_A)
        pb = seed(self.db, HOST_B)
        pc = seed(self.db, HOST_C)
        pd = seed(self.db, host_d)
        self.db.set_content(pa, "shared-big", 5000, "en")
        self.db.set_content(pb, "shared-big", 5000, "en")
        self.db.set_content(pc, "shared-tiny", 10, "en")
        self.db.set_content(pd, "shared-tiny", 10, "en")
        clusters = self.db.clone_clusters()
        self.assertEqual(len(clusters), 1)  # tiny shared stub is filtered out
        content_hash, nbytes, members = clusters[0]
        self.assertEqual(content_hash, "shared-big")
        self.assertEqual({d for d, _ in members}, {HOST_A, HOST_B})
        self.assertEqual(len(self.db.clone_clusters(min_bytes=1)), 2)

    def test_host_langs_prefers_root_then_frequency(self):
        pa = seed(self.db, HOST_A)  # root page
        site_a = self.db.site_id(HOST_A, NOW)
        self.db.set_content(pa, "h1", 100, "en")
        self.db.set_content(self.db.page_id(site_a, "http", "/x"), "h2", 100, "fr")
        self.db.set_content(self.db.page_id(site_a, "http", "/y"), "h3", 100, "fr")
        # fr is more frequent, but the homepage lang (en) wins.
        self.assertEqual(self.db.host_langs()[HOST_A], "en")
        site_b = self.db.site_id(HOST_B, NOW)
        self.db.set_content(self.db.page_id(site_b, "http", "/a"), "h4", 100, "fr")
        self.db.set_content(self.db.page_id(site_b, "http", "/b"), "h5", 100, "fr")
        self.assertEqual(self.db.host_langs()[HOST_B], "fr")

    def test_seconds_until_pending_reflects_backoff(self):
        seed(self.db, HOST_A)
        now = time.time()
        self.assertEqual(self.db.seconds_until_pending(0.0, now), 0.0)
        self.db.mark_host_failure(HOST_A, now, 60, 86400)  # retry in ~60s
        wait = self.db.seconds_until_pending(0.0, now)
        self.assertGreater(wait, 50)
        self.assertLessEqual(wait, 61)


class TestDatabaseOpen(unittest.TestCase):
    def test_reopening_a_complete_database_writes_nothing(self):
        from darkcrawl.db import schema_complete
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "db.sqlite")
            Database(path).close()
            db = Database(path)
            self.assertTrue(schema_complete(db.conn))
            self.assertEqual(db.conn.total_changes, 0)
            db.close()

    def test_pending_migrations_add_missing_columns(self):
        import sqlite3

        from darkcrawl.db_schema import SCHEMA_VERSION
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.sqlite")
            conn = sqlite3.connect(path)
            # A database from before the Tor telemetry columns existed.
            conn.execute("CREATE TABLE fetch_attempts (id INTEGER PRIMARY KEY, run_id INTEGER, "
                         "page_id INTEGER, at REAL NOT NULL, source TEXT NOT NULL, "
                         "status INTEGER, error TEXT, duration REAL)")
            conn.commit()
            conn.close()
            db = Database(path)
            columns = {r[1] for r in db.conn.execute("PRAGMA table_info(fetch_attempts)")}
            self.assertTrue({"tor_instance", "tor_transport"} <= columns)
            wiki_columns = {r[1] for r in db.conn.execute("PRAGMA table_info(wiki)")}
            self.assertTrue({"last_attempt_id", "last_attempt_ok"} <= wiki_columns)
            self.assertEqual(
                db.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            db.close()

    def test_open_does_not_wait_for_a_locked_database(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "locked.sqlite")
            Database(path).close()
            holder = sqlite3.connect(path)
            holder.execute("PRAGMA user_version = 0")  # pretend an old database
            holder.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            try:
                db = Database(path)  # must not raise or wait the 5 s busy timeout
                elapsed = time.monotonic() - started
            finally:
                holder.execute("ROLLBACK")
                holder.close()
            db.close()
            self.assertLess(elapsed, 3)

    def test_failed_migration_is_rolled_back(self):
        import sqlite3
        from unittest import mock

        from darkcrawl import db_schema
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(os.path.join(tmp, "m.sqlite"))
            try:
                conn.execute("CREATE TABLE probe (a INTEGER)")
                conn.commit()

                def boom(c):
                    c.execute("ALTER TABLE probe ADD COLUMN b INTEGER")
                    raise RuntimeError("boom")

                with mock.patch.object(db_schema, "MIGRATIONS", ((1, boom),)):
                    with self.assertRaises(RuntimeError):
                        db_schema.migrate(conn)
                # DDL is transactional: the column and the version are both gone.
                self.assertNotIn("b", {r[1] for r in conn.execute("PRAGMA table_info(probe)")})
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
            finally:
                conn.close()

    def test_read_only_non_wal_database_still_opens(self):
        import sqlite3
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root ignores file permissions")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ro.sqlite")
            Database(path).close()
            conn = sqlite3.connect(path)
            conn.execute("PRAGMA journal_mode=DELETE")  # not WAL
            conn.commit()
            conn.close()
            os.chmod(path, 0o444)
            try:
                db = Database(path)  # must not raise on the WAL switch
                db.close()
            finally:
                os.chmod(path, 0o644)

    def test_read_only_database_missing_objects_still_opens(self):
        import sqlite3
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root ignores file permissions")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ro.sqlite")
            Database(path).close()
            conn = sqlite3.connect(path)
            conn.execute("DROP INDEX idx_attempts_at")
            conn.commit()
            conn.close()
            os.chmod(path, 0o444)
            try:
                db = Database(path)  # DDL is deferred, not fatal
                db.close()
            finally:
                os.chmod(path, 0o644)

    def test_missing_objects_are_created(self):
        from darkcrawl.db import schema_complete
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "db.sqlite")
            db = Database(path)
            db.conn.execute("DROP INDEX idx_attempts_at")
            db.commit()
            self.assertFalse(schema_complete(db.conn))
            db.close()
            db = Database(path)
            self.assertTrue(schema_complete(db.conn))
            db.close()



class TestCompaction(unittest.TestCase):
    def test_dry_run_changes_nothing_and_apply_removes_redundancy(self):
        import sqlite3

        from darkcrawl import maintenance
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.sqlite")
            db = Database(path)
            sid = db.site_id(HOST_A, NOW)
            for i in range(50):
                db.page_id(sid, "http", f"/plain{i}")
                db.conn.execute("INSERT INTO path_patterns (site_id, pattern, count) "
                                "VALUES (?, ?, 1)", (sid, f"/plain{i}"))
            db.conn.execute("CREATE INDEX idx_pages_site ON pages(site_id)")
            db.conn.execute("INSERT INTO path_patterns (site_id, pattern, count) "
                            "VALUES (?, '/page/{id}', 5)", (sid,))  # templated: kept
            db.commit()
            db.close()
            plan = maintenance.compact(path)["plan"]
            self.assertEqual(plan["redundant_pattern_rows"], 50)
            self.assertTrue(plan["drop_idx_pages_site"])
            dry = sqlite3.connect(path)
            try:
                self.assertEqual(dry.execute(
                    "SELECT COUNT(*) FROM path_patterns").fetchone()[0], 51)  # dry run: untouched
            finally:
                dry.close()
            report = maintenance.compact(path, apply=True)
            self.assertTrue(os.path.exists(report["backup"]))
            check = sqlite3.connect(path)
            self.assertEqual(check.execute("SELECT pattern FROM path_patterns").fetchall(),
                             [("/page/{id}",)])
            self.assertIsNone(check.execute(
                "SELECT 1 FROM sqlite_master WHERE name='idx_pages_site'").fetchone())
            self.assertEqual(check.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            check.close()

    def test_apply_refuses_while_the_database_is_locked(self):
        import sqlite3

        from darkcrawl import maintenance
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "busy.sqlite")
            Database(path).close()
            holder = sqlite3.connect(path)
            holder.execute("BEGIN IMMEDIATE")  # a crawl holding the write lock
            try:
                with self.assertRaises(RuntimeError):
                    maintenance.compact(path, apply=True)
            finally:
                holder.execute("ROLLBACK")
                holder.close()


class TestTitleHistory(unittest.TestCase):
    def test_only_changes_are_recorded(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "t.sqlite"))
            sid = db.site_id(HOST_A, NOW)
            for when, title in ((1, "Shop"), (2, "Shop"), (3, "Shop v2"), (4, "Shop v2")):
                db.record_title(sid, title, float(when))
            db.commit()
            history = sqlite3.connect(os.path.join(tmp, "t.sqlite"))
            try:
                rows = history.execute(
                    "SELECT title FROM title_history ORDER BY seen_at").fetchall()
            finally:
                history.close()
            self.assertEqual(rows, [("Shop",), ("Shop v2",)])
            db.close()


class TestTitleCleanup(unittest.TestCase):
    def test_stored_bad_titles_are_cleaned_by_compaction(self):
        import sqlite3

        from darkcrawl import maintenance
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "titles.sqlite")
            db = Database(path)
            bad = db.site_id(HOST_A, NOW)
            long = db.site_id(HOST_B, NOW)
            good = db.site_id(HOST_C, NOW)
            db.conn.execute("UPDATE wiki SET title = ? WHERE id = ?", ("Making sure you're not a bot!", bad))
            db.conn.execute("UPDATE wiki SET title = ? WHERE id = ?", ("x" * 5000, long))
            db.conn.execute("UPDATE wiki SET title = ? WHERE id = ?", ("Thrive Market", good))
            db.commit()
            db.close()
            self.assertEqual(maintenance.compact(path)["plan"]["titles_to_clean"], 2)
            maintenance.compact(path, apply=True)
            titles_conn = sqlite3.connect(path)
            try:
                titles = dict(titles_conn.execute("SELECT domain, title FROM wiki"))
            finally:
                titles_conn.close()
            self.assertIsNone(titles[HOST_A])
            self.assertEqual(len(titles[HOST_B]), 200)
            self.assertEqual(titles[HOST_C], "Thrive Market")


class TestCaptchaContexts(unittest.TestCase):
    def test_contexts_are_stored_and_summarised(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "c.sqlite"))
            pid = db.page_id(db.site_id(HOST_A, NOW), "http", "/login")
            db.record_captcha(pid, "recaptcha", 2, "light", None, NOW, context="login")
            db.record_captcha(pid, "recaptcha", 2, "light", None, NOW + 1, context="login")
            db.record_captcha(pid, "anubis", 1, "browser", None, NOW + 2, context="challenge")
            db.record_captcha(pid, "hcaptcha", 1, "light", None, NOW + 3)  # no context given
            db.commit()
            self.assertEqual(sorted(db.captcha_context_summary()),
                             [(HOST_A, "anubis", "challenge", 1), (HOST_A, "recaptcha", "login", 2)])
            db.close()


if __name__ == "__main__":
    unittest.main()
