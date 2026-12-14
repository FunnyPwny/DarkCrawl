"""Offline tests for the read-only web explorer (darkcrawl.web).

Run with: python -m unittest discover -s tests -v
A real server is started on an ephemeral loopback port against a temporary DB.
"""
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from darkcrawl.categorize import categorize  # noqa: E402
from darkcrawl.db import Database  # noqa: E402
from darkcrawl.web import data as store  # noqa: E402
from darkcrawl.web import server as web_server  # noqa: E402
from darkcrawl.web.graph import GraphCache, Snapshot  # noqa: E402
from darkcrawl.web.search import SearchIndex, fts_query  # noqa: E402
from darkcrawl.web.server import Handler, ResponseCache  # noqa: E402

HOSTS = [
    "27m3p2uv7igmj6kvd4ql3cct5h3sdwrsajovkkndeufumzyfhlfev4qd.onion",
    "27zjwyzy2fykq7xwgzi5jjmrzaewvqh2b2447e5mwas5em2b5luseiqd.onion",
    "2bugxw3e257bhppkxk257v5y2fsyv42lgmwhotzbro2gfdkv4hmfstyd.onion",
]
NOW = 1_700_000_000.0


def build_db(path):
    """Three hosts: A <-> B strongly linked, C linked once from A."""
    db = Database(path)
    sites = [db.site_id(h, NOW) for h in HOSTS]
    pages = [db.page_id(s, "http", "/") for s in sites]
    db.add_frontier_many([(p, 0, None) for p in pages])
    db.upsert_site(HOSTS[0], "Alpha", NOW)
    db.set_state(pages[0], "done")
    rows = []
    for k in range(3):  # three distinct A->B page links
        extra = db.page_id(sites[1], "http", f"/b{k}")
        rows.append((pages[0], extra, sites[0], sites[1], NOW, "href"))
    rows.append((pages[1], pages[0], sites[1], sites[0], NOW, "href"))
    rows.append((pages[0], pages[2], sites[0], sites[2], NOW, "href"))
    db.add_links_many(rows)
    db.commit()
    db.close()


class TestWebData(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "db.sqlite")
        build_db(self.path)
        store._memo._values.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def test_host_sort_handles_zero_and_missing_values(self):
        rows = [{"domain": "b", "title": "", "pages": 0, "done": 0, "lang": ""},
                {"domain": "a", "title": "", "pages": 5, "done": 2, "lang": "en"},
                {"domain": "c", "title": "", "pages": 2, "done": 0, "lang": None}]
        for key in ("pages", "done", "lang", "domain"):
            for direction in ("asc", "desc"):
                out = store.filter_hosts(rows, sort=key, direction=direction)
                self.assertEqual(out["total"], 3)
        out = store.filter_hosts(rows, sort="lang", direction="asc")
        self.assertEqual(out["rows"][0]["domain"], "a")  # missing langs go last
        self.assertEqual(store.filter_hosts(rows, page="x", size="y")["page"], 1)

    def test_tor_stats_survives_a_corrupt_status_file(self):
        db = store.ReadOnlyDatabase(self.path)
        try:
            self.assertFalse(store.tor_stats(db)["available"])
            status = Path(self.tmp.name) / "tor_status.json"
            status.write_text("not json", encoding="utf-8")
            self.assertIsNone(store.tor_stats(db)["live"])
            status.write_text(json.dumps({"instances": [{"label": "a"}, "bad"]}),
                              encoding="utf-8")
            out = store.tor_stats(db)
            self.assertEqual([i["label"] for i in out["live"]["instances"]], ["a"])
        finally:
            db.close()

    def test_hosts_page_caches_order_across_pages(self):
        store._order_cache.clear()
        db = store.ReadOnlyDatabase(self.path)
        try:
            p1 = store.hosts_page(db, sort="domain", direction="asc", page=1, size=2)
            p2 = store.hosts_page(db, sort="domain", direction="asc", page=2, size=2)
            self.assertEqual(p1["total"], 3)
            self.assertEqual([r["domain"] for r in p1["rows"] + p2["rows"]], sorted(HOSTS))
            # a page flip must not re-sort: count _filter_sort calls
            calls = []
            orig = store._filter_sort
            def counting(*a, **k):
                calls.append(1)
                return orig(*a, **k)
            store._filter_sort = counting
            try:
                store.hosts_page(db, sort="pages", direction="desc", page=1, size=2)
                store.hosts_page(db, sort="pages", direction="desc", page=2, size=2)
                self.assertEqual(len(calls), 1)  # sorted once, sliced twice
                store._memo._values.clear()      # force host_summary() to rebuild
                store.hosts_page(db, sort="pages", direction="desc", page=1, size=2)
                self.assertEqual(len(calls), 2)  # stale order dropped, re-sorted
            finally:
                store._filter_sort = orig
        finally:
            db.close()

    def test_host_summary_background_rebuild_uses_its_own_connection(self):
        # regression: the stale-while-revalidate thread must not touch the
        # request-scoped connection after it is closed (that segfaulted the
        # whole process, see kernel log "memo-host_summa ... segfault")
        store._memo._values.clear()
        db = store.ReadOnlyDatabase(self.path)
        rows = store.host_summary(db)          # populates the memo
        key = store._key(db, "host_summary")
        self.assertEqual(len(rows), 3)
        db.close()                             # request ends, connection closed
        with store._memo._lock:
            ts, _v = store._memo._values[key]
            store._memo._values[key] = (ts - 999, _v)  # force expiry
        db2 = store.ReadOnlyDatabase(self.path)
        try:
            rows2 = store.host_summary(db2)    # stale -> background rebuild
            self.assertEqual(len(rows2), 3)
            for _ in range(50):                # let the background thread finish
                with store._memo._lock:
                    if not store._memo._refreshing:
                        break
                time.sleep(0.02)
            with store._memo._lock:
                self.assertEqual(store._memo._refreshing, {})
                ts2, v2 = store._memo._values[key]
            self.assertGreater(ts2, ts - 999)  # really rebuilt, not the stale copy
            self.assertEqual(len(v2), 3)
        finally:
            db2.close()
            store._memo._values.clear()

    def test_series_rebuild_after_request_db_closed(self):
        # same regression as host_summary: background series rebuilds must use
        # their own connection, never the closed request one
        for fn in (store.activity_series, store.latency_stats, store.growth_series):
            store._memo._values.clear()
            db = store.ReadOnlyDatabase(self.path)
            first = fn(db)
            db.close()
            key = next(k for k in store._memo._values)  # the key this fn used
            with store._memo._lock:
                ts, v = store._memo._values[key]
                store._memo._values[key] = (ts - 99999, v)  # force expiry
            db2 = store.ReadOnlyDatabase(self.path)
            try:
                again = fn(db2)
                self.assertEqual(again, first)  # stale copy served, rebuild in bg
                for _ in range(100):
                    with store._memo._lock:
                        if not store._memo._refreshing:
                            break
                    time.sleep(0.02)
                with store._memo._lock:
                    self.assertEqual(store._memo._refreshing, {})
                    self.assertGreater(store._memo._values[key][0], ts - 99999)
            finally:
                db2.close()
        store._memo._values.clear()

    def test_graph_cache_skips_rebuild_when_db_unchanged(self):
        import sqlite3
        cache = GraphCache(lambda: store.ReadOnlyDatabase(self.path), refresh_seconds=3600)
        try:
            self.assertEqual(cache._build_once(), "built")
            self.assertIsNotNone(cache.snapshot)
            self.assertEqual(cache._build_once(), "skipped")  # no writes -> no rebuild
            self.assertIn("db_version", cache.status())
            con = sqlite3.connect(self.path)
            con.execute("INSERT INTO wiki (domain, title) VALUES ('newhost.onion', 'N')")
            con.commit()
            con.close()
            self.assertEqual(cache._build_once(), "built")  # data_version bumped
            self.assertEqual(cache.snapshot.n, 4)
        finally:
            store._memo._values.clear()

    def test_graph_version_tracks_triage_changes(self):
        from darkcrawl.web.graph import db_version
        db = Database(self.path)
        try:
            sid = db.conn.execute("SELECT id FROM wiki LIMIT 1").fetchone()[0]
            db.replace_host_categories([(sid, "crypto", 1.0, "rules", None, "{}")], NOW)
            db.commit()
            before = db_version(db)
            # Same count, same rowid (site_id is the pk), different content:
            # a count/max-only detector would miss this triage update.
            db.replace_host_categories([(sid, "market", 1.0, "rules", None, "{}")], NOW + 10)
            db.commit()
            self.assertNotEqual(db_version(db), before)
        finally:
            db.close()

    def test_full_onion_addresses_search_the_domain(self):
        addr = "a" * 56
        # The index stores the label without ".onion": the suffix must not become a term.
        self.assertEqual(fts_query(f"site:{addr}.onion"), f'domain: "{addr}"*')
        self.assertEqual(fts_query(f"http://{addr}.onion/some/path"), f'"{addr}"*')

    def test_cache_keys_do_not_collide_after_decoding(self):
        self.assertNotEqual(web_server.query_key("/api/x", {"q": "a&z=1"}),
                            web_server.query_key("/api/x", {"q": "a", "z": "1"}))

    def test_run_without_attempts_is_not_counted_as_ok(self):
        db = Database(self.path)
        try:
            db.start_run([])
            db.commit()
            row = store.runs_overview(db)[0]
            self.assertEqual((row["attempts"], row["ok"]), (0, 0))
        finally:
            db.close()

    def test_missing_host_text_does_not_hide_the_category(self):
        db = Database(self.path)
        try:
            sid = db.conn.execute("SELECT id FROM wiki LIMIT 1").fetchone()[0]
            db.replace_host_categories([(sid, "market", 1.0, "rules", None, "[]")], NOW)
            db.conn.execute("DROP TABLE host_text")  # an older/newer schema, one table short
            db.commit()
            detail = store.host_detail(db, HOSTS[0], fresh=True)
            self.assertEqual(detail["category"]["key"], "market")
        finally:
            db.close()

    def test_graph_version_sees_frontier_state_changes(self):
        from darkcrawl.web.graph import db_version
        db = Database(self.path)
        try:
            pid = db.conn.execute("SELECT page_id FROM frontier LIMIT 1").fetchone()[0]
            db.set_state(pid, "running")
            db.commit()
            before = db_version(db)
            # Same rows, same ids, only the state changes: no other table moves.
            db.set_state(pid, "pending")
            db.commit()
            self.assertNotEqual(db_version(db), before)
        finally:
            db.close()

    def test_eval_next_wraps_around_from_a_random_start(self):
        db = store.ReadOnlyDatabase(self.path)
        try:
            ids = [r[0] for r in db.conn.execute("SELECT id FROM wiki ORDER BY id")]
            domains = dict(db.conn.execute("SELECT id, domain FROM wiki"))
            labelled = {domains[i] for i in ids[1:]}  # everything but the lowest id
            with mock.patch.object(store.random, "randint", return_value=ids[-1]):
                payload = store.eval_next(db, labelled)
            self.assertEqual(payload["domain"], domains[ids[0]])  # found after wrapping
        finally:
            db.close()

    def test_memo_get_computes_once_for_concurrent_misses(self):
        memo = store._Memo()
        calls = []

        def compute():
            time.sleep(0.1)
            calls.append(1)
            return 42

        results = []
        threads = [threading.Thread(target=lambda: results.append(memo.get("k", 60, compute)))
                   for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(calls, [1])  # single-flight, not four scans
        self.assertEqual(results, [42] * 4)

    def test_graph_version_sees_in_place_page_updates(self):
        from darkcrawl.web.graph import db_version
        db = Database(self.path)
        try:
            pid = db.conn.execute("SELECT id FROM pages LIMIT 1").fetchone()[0]
            db.set_content(pid, "hash", 100, "en")
            db.commit()
            before = db_version(db)
            # Same ids and lengths, only the language changes: MAX(id) cannot see it.
            db.set_content(pid, "hash", 100, "fr")
            db.commit()
            self.assertNotEqual(db_version(db), before)
        finally:
            db.close()

    def test_unknown_category_filter_matches_stored_unknown(self):
        from darkcrawl.web import search as web_search
        db = Database(self.path)
        try:
            sid = db.conn.execute("SELECT id FROM wiki WHERE domain=?", (HOSTS[0],)).fetchone()[0]
            db.replace_host_categories([(sid, "unknown", 0.0, "none", None, "[]")], NOW)
            db.commit()
        finally:
            db.close()
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / "idx.sqlite"
            web_search.build(Path(self.path), index)
            # Triage stores the literal 'unknown': the filter must not look for NULL.
            self.assertTrue(web_search.search(index, "Alpha", category="unknown")["rows"])

    def test_identifiers_survive_a_missing_wallet_table(self):
        db = Database(self.path)
        try:
            sid = db.conn.execute("SELECT id FROM wiki LIMIT 1").fetchone()[0]
            db.add_identifiers(sid, {("btc", "1Abc")}, NOW)
            db.conn.execute("DROP TABLE wallet_info")
            db.commit()
            self.assertTrue(store.identifiers_payload(db)["rows"])
        finally:
            db.close()

    def test_host_detail_identifiers_survive_a_missing_wallet_table(self):
        db = Database(self.path)
        try:
            sid = db.conn.execute("SELECT id FROM wiki LIMIT 1").fetchone()[0]
            db.add_identifiers(sid, {("btc", "1Abc")}, NOW)
            db.conn.execute("DROP TABLE wallet_info")
            db.commit()
            detail = store.host_detail(db, HOSTS[0], fresh=True)
            self.assertEqual([i["value"] for i in detail["identifiers"]], ["1Abc"])
        finally:
            db.close()

    def test_random_hosts_scan_is_bounded(self):
        db = store.ReadOnlyDatabase(self.path)
        try:
            self.assertEqual(len(list(store._random_hosts(db, limit=2))), 2)
        finally:
            db.close()

    def test_allowed_hosts_uses_the_bound_port_and_ipv6(self):
        hosts = web_server._allowed_hosts("127.0.0.1", 4321)
        self.assertIn("127.0.0.1:4321", hosts)
        self.assertIn("[::1]:4321", hosts)
        self.assertNotIn("127.0.0.1:0", hosts)
        self.assertEqual(web_server.ExplorerServerV6.address_family, socket.AF_INET6)
        with mock.patch.object(web_server.socket, "gethostbyname_ex",
                               return_value=("h", [], ["192.168.1.5"])), \
             mock.patch.object(web_server.socket, "getaddrinfo", return_value=[]):
            wildcard = web_server._allowed_hosts("0.0.0.0", 4321)
        self.assertIn("192.168.1.5:4321", wildcard)  # wildcard bind stays usable
        self.assertNotIn("evil.example:4321", wildcard)  # no arbitrary names

    def test_memo_reuses_a_cached_none(self):
        memo = store._Memo()
        memo._values["k"] = (time.monotonic() - 999, None)  # expired, but a valid answer
        memo._refreshing["k"] = threading.Event()  # an in-flight rebuild, no thread needed
        self.assertIsNone(memo.get_stale("k", 30, lambda: "new"))

    def test_host_detail_clone_data_comes_from_one_snapshot(self):
        db = Database(self.path)
        try:
            for host in (HOSTS[0], HOSTS[1]):
                sid = db.site_id(host, NOW)
                db.set_content(db.page_id(sid, "http", "/"), "same", 5000, "en")
            db.commit()
            detail = store.host_detail(db, HOSTS[0], fresh=True)
            self.assertEqual(detail["clone"]["copies"], 2)
            self.assertEqual([s["domain"] for s in detail["clone_siblings"]], [HOSTS[1]])
        finally:
            db.close()

    def test_fts_query_is_safe(self):
        self.assertEqual(fts_query("bitcoin mixer"), '"bitcoin" AND "mixer"*')
        self.assertEqual(fts_query('a"b'), '"a" AND "b"*')
        self.assertEqual(fts_query("  --- "), "")

    def test_fts_query_dorks(self):
        self.assertEqual(fts_query("intitle:bitcoin mixer"),
                         'title: "bitcoin" AND "mixer"*')
        self.assertEqual(fts_query("site:foo.onion"), 'domain: "foo" AND domain: "onion"*')
        self.assertEqual(fts_query('inurl:"my page" intext:wallet'),
                         'domain: "my" AND domain: "page" AND excerpt: "wallet"*')
        self.assertEqual(fts_query("inanchor:escrow id:4AEE18F8"),
                         'anchors: "escrow" AND identifiers: "4AEE18F8"*')
        # unknown prefixes are treated as plain text, not FTS syntax
        self.assertEqual(fts_query("http://x.onion/"), '"http" AND "x" AND "onion"*')
        # a space after the colon is NOT a dork (same as Google): plain words
        self.assertEqual(fts_query('title: "a" OR "b"'), '"title" AND "a" AND "OR" AND "b"*')

    def test_successions(self):
        day = 86400
        def h(d, f, last, cat="market", mf=None):
            return {"domain": d, "first_seen": f, "last_seen": last,
                    "category": cat, "mirror_family": mf}
        moved = store.successions([h("old", 0, 10 * day), h("new", 12 * day, 20 * day)])
        self.assertEqual([(m["old"], m["new"], m["gap_days"]) for m in moved], [("old", "new", 2.0)])
        # overlapping: both live at once, no succession
        self.assertEqual(store.successions([h("a", 0, 10 * day), h("b", 5 * day, 20 * day)]), [])
        # a link list quoting the identifier later is not a successor
        self.assertEqual(store.successions([h("old", 0, day), h("list", 9 * day, 9 * day, "links")]), [])
        # mirrors of one family count as one site
        self.assertEqual(store.successions([h("m1", 0, day, mf=7), h("m2", 5 * day, 9 * day, mf=7)]), [])

    def test_graph_caps_allow_large_views(self):
        # the graph UI offers up to 20k hosts / 100k edges per view
        self.assertGreaterEqual(web_server.GRAPH_MAX_TOP, 20000)
        self.assertGreaterEqual(web_server.GRAPH_MAX_LINKS, 100000)

    def test_edges_among_keeps_only_heaviest(self):
        # add 8 extra hosts linked from A so the candidate set is large enough
        # to take the heap-select path (> 4 * max_links)
        db = Database(self.path)
        con = db.conn
        a = con.execute("SELECT id FROM wiki WHERE domain=?", (HOSTS[0],)).fetchone()[0]
        pa = con.execute("SELECT id FROM pages WHERE site_id=? AND path='/'", (a,)).fetchone()[0]
        rows = []
        for k in range(8):
            dom = f"extra{k}.onion"
            con.execute("INSERT INTO wiki (domain) VALUES (?)", (dom,))
            sid = con.execute("SELECT id FROM wiki WHERE domain=?", (dom,)).fetchone()[0]
            con.execute("INSERT INTO pages (site_id, scheme, path) VALUES (?, 0, '/')", (sid,))
            pid = con.execute("SELECT id FROM pages WHERE site_id=? AND path='/'", (sid,)).fetchone()[0]
            rows.append((pa, pid, a, sid, NOW, "href"))
        db.add_links_many(rows)
        db.commit()
        db.close()
        ro = store.ReadOnlyDatabase(self.path)
        try:
            snap = Snapshot(ro)
            chosen = set(range(snap.n))
            view = snap._edges_among(chosen, 1, 2)
            self.assertEqual(len(view), 2)
            weights = sorted(e["weight"] for e in view)
            self.assertEqual(weights, [1, 3])  # heaviest pair A->B (w3) + one w1 pair
            self.assertEqual(snap._edges_among(chosen, 1, 0), [])
        finally:
            ro.close()

    def test_snapshot_views(self):
        db = store.ReadOnlyDatabase(self.path)
        try:
            snap = Snapshot(db)
        finally:
            db.close()
        self.assertEqual((snap.n, snap.m), (3, 3))
        overview = snap.overview()
        self.assertEqual(sum(n["members"] for n in overview["nodes"]), 3)
        cid = snap.community[snap.vertex[HOSTS[0]]]
        view = snap.community_view(cid, top=10, min_weight=1, max_links=100)
        self.assertIn(HOSTS[0], {n["id"] for n in view["nodes"]})
        host = snap.host_view(HOSTS[0], top=10, max_links=100)
        self.assertEqual(host["meta"]["neighbours"], 2)
        weights = {(e["source"], e["target"]): e["weight"] for e in host["links"]}
        self.assertEqual(weights[(HOSTS[0], HOSTS[1])], 3)
        self.assertIsNone(snap.host_view("missing.onion", 10, 10))
        self.assertIsNone(snap.community_view(999, 10, 1, 10))


class TestWebServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        path = os.path.join(cls.tmp.name, "db.sqlite")
        build_db(path)
        db = Database(path)
        db.upsert_site(HOSTS[1], "Cocaine and MDMA shop", NOW)
        for i in (0, 1):
            db.add_identifiers(db.site_id(HOSTS[i], NOW), {
                ("telegram", "darkshop_bot"),
                ("pgp", "4AEE18F83AFDEB23BBC2D364E8B7E4F2AC7C0BCB")}, NOW)
        db.add_identifiers(db.site_id(HOSTS[2], NOW), {("email", "only@here.onion")}, NOW)
        db.commit()
        categorize(db)
        db.close()
        store._memo._values.clear()  # series memos are global; start fresh for this DB
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.httpd.server_address[1]
        cls.httpd.db_path = Path(path)
        cls.httpd.analyst_path = Path(cls.tmp.name) / "analyst.sqlite"
        cls.httpd.responses = ResponseCache()
        cls.httpd.graph = GraphCache(lambda: store.ReadOnlyDatabase(path), 3600)
        cls.httpd.search = SearchIndex(path, Path(cls.tmp.name) / "db.search.sqlite", 3600)
        cls.httpd.allowed_hosts = {f"127.0.0.1:{cls.port}", f"localhost:{cls.port}"}
        cls.httpd.graph.start()
        cls.httpd.search.start()
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        deadline = time.time() + 20
        while (cls.httpd.graph.snapshot is None or not cls.httpd.search.ready) and time.time() < deadline:
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def get(self, path, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers={"Host": host or f"127.0.0.1:{self.port}"})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, body, resp

    def test_api_endpoints(self):
        for path in ("/api/stats", "/api/hosts?sort=done", "/api/langs", "/api/clones",
                     "/api/runs", "/api/activity", "/api/growth", "/api/errors",
                     "/api/latency", "/api/health", "/api/captchas", "/api/categories", "/api/operators",
                     "/api/changes", "/api/alerts/count", "/api/identifiers",
                     f"/api/host?domain={HOSTS[0]}", "/api/graph/status",
                     "/api/graph/overview", "/api/communities",
                     f"/api/graph/host?domain={HOSTS[0]}",
                     "/api/graph/community?id=0&flat=1"):
            status, body, _ = self.get(path)
            self.assertEqual(status, 200, path)
            json.loads(body)
        status, _, _ = self.get("/api/host?domain=nope.onion")
        self.assertEqual(status, 404)
        status, _, _ = self.get("/api/graph/community?id=abc")  # bad int -> default, no 500
        self.assertIn(status, (200, 404))

    def test_chunked_post_is_refused(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/api/tag")
        conn.putheader("Host", f"127.0.0.1:{self.port}")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("X-DarkCrawl", "1")
        conn.endheaders()
        conn.send(b"5\r\nhello\r\n0\r\n\r\n")
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        # The body framing is not understood: refuse instead of desyncing keep-alive.
        self.assertEqual(resp.status, 411)
        self.assertIn("framing", json.loads(body)["error"])

    def test_non_object_json_body_is_rejected(self):
        for body in ([1, 2], "text", None, 3):
            status, data = self.post("/api/tag", body)
            self.assertEqual(status, 400, body)
            self.assertIn("object", data["error"])

    def test_default_search_index_names_do_not_collide(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "urls.sqlite"
            legacy = Path(tmp) / "urls.search.sqlite"
            legacy.write_text("", encoding="utf-8")
            # An existing index from the old naming scheme is still used.
            self.assertEqual(web_server.default_search_path(db), legacy)
            current = Path(tmp) / "urls.sqlite.search.sqlite"
            current.write_text("", encoding="utf-8")
            self.assertEqual(web_server.default_search_path(db), current)
            self.assertNotEqual(web_server.default_search_path(Path(tmp) / "a.sqlite"),
                                web_server.default_search_path(Path(tmp) / "a.db"))

    def test_response_cache_is_bounded_by_bytes(self):
        cache = web_server.ResponseCache()
        cache.MAX_BYTES = 10
        cache.get(("a",), 60, lambda: (200, b"12345678"))
        cache.get(("b",), 60, lambda: (200, b"12345678"))  # would exceed the cap: evicts
        self.assertLessEqual(cache._bytes, cache.MAX_BYTES)
        # Values are (status, body): the body is what is counted.
        big = cache.get(("big",), 60, lambda: (200, b"x" * 11))
        self.assertEqual(big, (200, b"x" * 11))
        self.assertNotIn(("big",), cache._entries)  # too big to cache at all
        self.assertLessEqual(cache._bytes, cache.MAX_BYTES)

    def test_cache_clear_wins_over_an_in_flight_compute(self):
        cache = web_server.ResponseCache()
        started, release = threading.Event(), threading.Event()

        def compute():
            started.set()
            release.wait(5)
            return (200, b"stale")

        result = []
        thread = threading.Thread(target=lambda: result.append(cache.get(("k",), 60, compute)))
        thread.start()
        started.wait(5)
        cache.clear()
        release.set()
        thread.join()
        self.assertEqual(result[0], (200, b"stale"))
        self.assertNotIn(("k",), cache._entries)  # not re-inserted after the clear

    def test_manual_tag_roundtrip(self):
        # POST /api/tag stores the analyst tag; /api/host then carries it, /api/tags lists it
        status, body = self.post("/api/tag", {"domain": HOSTS[0], "category": "market"})
        self.assertEqual(status, 200)
        self.assertEqual(body["category"], "market")
        status, raw, _ = self.get("/api/tags")
        self.assertEqual(json.loads(raw)["labels"][HOSTS[0]], "market")
        status, raw, _ = self.get(f"/api/host?domain={HOSTS[0]}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["tag"], "market")
        # bad input is refused
        status, _ = self.post("/api/tag", {"domain": HOSTS[0], "category": "nope"})
        self.assertEqual(status, 400)
        status, _ = self.post("/api/tag", {"domain": "not-an-onion", "category": "market"})
        self.assertEqual(status, 400)

    def test_categories_in_api_and_graph(self):
        status, body, _ = self.get("/api/categories")
        data = json.loads(body)
        self.assertTrue(data["categorised"])
        drugs = next(r for r in data["rows"] if r["key"] == "drugs")
        self.assertEqual(drugs["hosts"], 1)
        _, body, _ = self.get("/api/hosts?category=drugs")
        self.assertEqual([r["domain"] for r in json.loads(body)["rows"]], [HOSTS[1]])
        _, body, _ = self.get(f"/api/host?domain={HOSTS[1]}")
        self.assertEqual(json.loads(body)["category"]["key"], "drugs")
        _, body, _ = self.get(f"/api/graph/host?domain={HOSTS[1]}")
        node = next(n for n in json.loads(body)["nodes"] if n["id"] == HOSTS[1])
        self.assertEqual(node["category"], "drugs")

    def post(self, path, body, header=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json"}
        if header:
            headers["X-DarkCrawl"] = "1"
        conn.request("POST", path, body=json.dumps(body), headers=headers)
        resp = conn.getresponse()
        data = json.loads(resp.read() or b"{}")
        conn.close()
        return resp.status, data

    def test_analyst_writes_need_the_header(self):
        status, _ = self.post("/api/eval/label", {"domain": HOSTS[0], "category": "market"}, header=False)
        self.assertEqual(status, 403)  # what a cross-site form could send
        self.assertEqual(self.post("/api/eval/label", {"domain": HOSTS[0], "category": "nope"})[0], 400)
        self.assertEqual(self.post("/api/eval/label", {"domain": HOSTS[0], "category": "market"})[0], 200)
        _, body, _ = self.get("/api/eval/metrics")
        self.assertEqual(json.loads(body)["labelled"], 1)
        _, body, _ = self.get("/api/eval/next")
        self.assertNotEqual(json.loads(body).get("domain"), HOSTS[0])  # labelled hosts are not shown again
        self.assertEqual(self.post("/api/watch/add", {"kind": "host", "value": HOSTS[1]})[0], 200)
        _, body, _ = self.get("/api/watchlist")
        self.assertEqual([w["value"] for w in json.loads(body)["watches"]], [HOSTS[1]])

    def test_report_download(self):
        status, body, resp = self.get(f"/report?host={HOSTS[0]}")
        self.assertEqual(status, 200)
        self.assertIn("attachment", resp.getheader("Content-Disposition"))
        self.assertIn(b"DarkCrawl case report", body)
        self.assertEqual(self.get("/report?host=nope.onion")[0], 404)

    def test_identifier_search_and_detail(self):
        from urllib.parse import quote
        def search(q, kind=""):
            _, body, _ = self.get(f"/api/identifiers?q={quote(q)}&kind={kind}")
            return json.loads(body)
        self.assertEqual([r["value"] for r in search("@DarkShop")["rows"]], ["darkshop_bot"])
        self.assertEqual(search("@DarkShop")["rows"][0]["hosts"], 2)
        spaced = "4AEE 18F8 3AFD EB23 BBC2  D364 E8B7 E4F2 AC7C 0BCB"
        self.assertEqual(search(spaced)["total"], 1)                 # spaces ignored
        self.assertEqual(search("e8b7e4f2ac7c0bcb")["total"], 1)      # long key ID, any case
        self.assertEqual(search("", kind="email")["total"], 1)
        self.assertEqual(search("100%_")["total"], 0)                 # LIKE wildcards escaped
        _, body, _ = self.get("/api/identifier?kind=telegram&value=darkshop_bot")
        detail = json.loads(body)
        self.assertEqual({h["domain"] for h in detail["hosts"]}, {HOSTS[0], HOSTS[1]})
        self.assertIn("independent sites", detail["linking"])
        _, body, _ = self.get("/api/identifier?kind=email&value=only@here.onion")
        self.assertIn("single host", json.loads(body)["linking"])
        self.assertEqual(self.get("/api/identifier?kind=btc&value=nope")[0], 404)

    def test_global_search(self):
        from urllib.parse import quote
        def search(q, category=""):
            status, body, _ = self.get(f"/api/search?q={quote(q)}&category={category}")
            self.assertEqual(status, 200)
            return json.loads(body)
        hit = search("cocaine mdma")
        self.assertEqual([r["domain"] for r in hit["rows"]], [HOSTS[1]])
        self.assertIn("title", hit["rows"][0]["matched"])
        self.assertEqual(search("Cocaïne")["total"], 1)                  # accents ignored
        self.assertEqual(search("coca")["total"], 1)                     # last word is a prefix
        self.assertEqual(search("cocaine unicorn")["total"], 0)          # every word must match
        self.assertEqual(search("darkshop")["total"], 2)                 # identifiers are indexed
        self.assertEqual(search(HOSTS[2][:10])["rows"][0]["domain"], HOSTS[2])  # address prefix
        self.assertEqual(search('OR NEAR( "*')["total"], 0)              # FTS syntax is inert
        self.assertEqual(search("")["total"], 0)
        self.assertEqual(search("cocaine", category="forum")["total"], 0)

    def test_successors_endpoint(self):
        status, body, _ = self.get("/api/successors")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["total"], 0)  # identifiers all seen at the same time
        _, body, _ = self.get("/api/identifier?kind=telegram&value=darkshop_bot")
        self.assertEqual(json.loads(body)["successions"], [])

    def test_rejects_foreign_host_header(self):
        status, _, _ = self.get("/api/stats", host=f"attacker.example:{self.port}")
        self.assertEqual(status, 403)

    def test_static_files_and_traversal(self):
        status, body, resp = self.get("/")
        self.assertEqual(status, 200)
        # graph libs are lazy-loaded by app.js, not in index.html (initial page stays light)
        self.assertNotIn(b"force-graph.min.js", body)
        status, appjs, _ = self.get("/static/app.js")
        self.assertEqual(status, 200)
        for lib in (b"force-graph.min.js", b"three.min.js", b"force-graph-3d.min.js"):
            self.assertIn(lib, appjs)  # listed in GRAPH_LIBS for lazy loading
        csp = resp.getheader("Content-Security-Policy")
        self.assertIn("style-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")
        # the 3d-force-graph bundle injects two <style> blocks: their hashes must be allowed
        self.assertIn("0/4q5IwejFb2zgHlQwwtwmGHS8ZbXE1kmz/TkRFlZ7M=", csp)
        self.assertIn("4lIjf9U5mi7aONUVTDDP7JzyfXOtFyueHQaAl/MDJ5U=", csp)
        for path in ("/static/../server.py", "/../data.py", "/static/missing.js"):
            status, _, _ = self.get(path)
            self.assertEqual(status, 404, path)
        for path in ("/static/three.min.js", "/static/force-graph-3d.min.js"):
            status, body, _ = self.get(path)
            self.assertEqual(status, 200, path)
            self.assertGreater(len(body), 10000, path)  # really the vendored bundle

    def test_static_assets_have_no_inline_styles(self):
        # The CSP blocks style="" attributes: the UI must style through CSS classes.
        static = ROOT / "darkcrawl" / "web" / "static"
        for name in ("app.js", "index.html"):
            self.assertNotIn('style="', (static / name).read_text(encoding="utf-8"), name)

    def test_frontend_escaping_guards(self):
        # Crawled text reaches the page through innerHTML: keep the escaping
        # conventions checkable. Adding an innerHTML site means reviewing its
        # interpolations (esc(), encodeURIComponent() or html`...`) and then
        # updating INNER_HTML_SITES here.
        import re
        js = (ROOT / "darkcrawl" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertNotRegex(js, r"\beval\(|new Function\(|document\.write\(")
        self.assertNotRegex(js, r"\son[a-z]+\s*=\s*[\"'\\]")  # inline event handlers
        self.assertIn("function html(strings, ...values)", js)
        INNER_HTML_SITES = 35
        self.assertEqual(len(re.findall(r"\.innerHTML\s*[+]?=", js)), INNER_HTML_SITES)


if __name__ == "__main__":
    unittest.main()


class TestCsamExcerptWithheld(unittest.TestCase):
    """O-1: /api/host must never serve the excerpt of a csam_suspected host."""

    def test_flagged_excerpt_is_withheld_normal_one_is_served(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "db.sqlite")
            build_db(path)
            store._memo._values.clear()
            db = Database(path)
            sid_ok, _, sid_flagged = (db.site_id(h, NOW) for h in HOSTS)
            db.set_host_text(sid_ok, "legit excerpt", NOW, True)
            db.set_host_text(sid_flagged, "flagged excerpt", NOW, True)
            db.conn.execute(
                "INSERT INTO host_categories (site_id, category, score, method, secondary, terms, updated_at) "
                "VALUES (?, 'csam_suspected', 0.9, 'text', NULL, ?, ?)",
                (sid_flagged, '["csam wording"]', NOW))
            db.commit()
            self.assertEqual(store.host_detail(db, HOSTS[0])["excerpt"]["text"], "legit excerpt")
            detail = store.host_detail(db, HOSTS[2])
            self.assertEqual(detail["category"]["key"], "csam_suspected")
            self.assertIsNone(detail["excerpt"])
            # Matched CSAM terms are withheld like the excerpt itself.
            self.assertEqual(detail["category"]["terms"], [])
            db.close()
