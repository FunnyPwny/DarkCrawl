"""Search-engine seeder tests: enumeration, dedup, caps, resume, no storage of result pages."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from darkcrawl import seed_search
from darkcrawl.crawler import store_page
from darkcrawl.db import STATE_CODES, Database
from darkcrawl.fetch import LightResult
from darkcrawl.parsing import PageData
from darkcrawl.seed_search import (
    ALPHABET,
    Engine,
    default_engines_file,
    load_engines,
    no_excerpt_hosts,
    run_seeder,
    save_state,
    state_path_for,
)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.helpers import (  # noqa: E402
    HOST_A,
    HOST_B,
    HOST_C,
    NOW,
    seed,
)

ENG = Engine(name="TestSearch", home=f"http://{HOST_C}/",
             query=f"http://{HOST_C}/search/?q={{q}}",
             page_url=f"http://{HOST_C}/search/?q={{q}}&page={{page}}")


def results(*urls):
    return "<html><body>" + "".join(f'<a href="{u}">x</a>' for u in urls) + "</body></html>"


def fake_fetch_factory(pages, calls):
    def fake(session, url):
        calls.append(url)
        v = pages.get(url)
        if v is None:
            return LightResult(url, "", [], error="HTTP 404", status_code=404)
        if isinstance(v, Exception):
            return LightResult(url, "", [], error=str(v))
        return LightResult(url, v, [(url, 200, "Document")])
    return fake


class TestSeeder(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "db.sqlite"))
        self.state = state_path_for(self.db.path)
        seed_search._NO_EXCERPT.clear()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()
        seed_search._NO_EXCERPT.clear()

    def do_run(self, pages, **kw):
        calls = []
        kw.setdefault("full", True)
        kw.setdefault("max_pages", 10)
        kw.setdefault("max_new", 200)
        kw.setdefault("delay", 0.0)
        kw.setdefault("state_path", self.state)
        kw.setdefault("stop", lambda s: False)
        with mock.patch.object(seed_search, "fetch_light",
                               side_effect=fake_fetch_factory(pages, calls)):
            summary = run_seeder(self.db, object(), [ENG], **kw)
        return summary, calls

    def frontier_row(self, host, path="/"):
        return self.db.conn.execute(
            "SELECT f.depth, f.parent_page_id, f.state FROM frontier f "
            "JOIN pages p ON p.id = f.page_id JOIN wiki w ON w.id = p.site_id "
            "WHERE w.domain = ? AND p.path = ?", (host, path)).fetchone()

    def test_state_file_is_private(self):
        save_state(self.state, {"pos": {}, "log": [], "cooldown": {}})
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)

    def test_letters_seed_new_hosts_parented_to_engine_home(self):
        pages = {ENG.query_url("a"): results(f"http://{HOST_A}/x", f"http://{HOST_B}/"),
                 ENG.result_page_url("a", 2): results(f"http://{HOST_A}/x")}  # all known -> stop
        for c in ALPHABET[1:]:
            pages[ENG.query_url(c)] = results()
        summary, calls = self.do_run(pages)
        self.assertEqual(summary[HOST_C]["new"], 3)  # /x and / both: bare onion in href text
        home_pid = self.db.conn.execute(
            "SELECT p.id FROM pages p JOIN wiki w ON w.id = p.site_id "
            "WHERE w.domain = ? AND p.path = '/'", (HOST_C,)).fetchone()[0]
        # engine homepage is an ordinary pending page
        self.assertEqual(self.frontier_row(HOST_C), (0, None, STATE_CODES["pending"]))
        # seeds: depth 0, parent = engine homepage
        self.assertEqual(self.frontier_row(HOST_A, "/x"), (0, home_pid, STATE_CODES["pending"]))
        self.assertEqual(self.frontier_row(HOST_B), (0, home_pid, STATE_CODES["pending"]))
        # result pages are NOT stored: no /search/ pages, no links
        self.assertEqual(self.db.conn.execute(
            "SELECT COUNT(*) FROM pages WHERE path LIKE '/search/%'").fetchone()[0], 0)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM links").fetchone()[0], 0)
        # early stop: page 2 of 'a' was read, pages 3+ were not
        self.assertIn(ENG.result_page_url("a", 2), calls)
        self.assertNotIn(ENG.result_page_url("a", 3), calls)

    def test_second_run_adds_nothing(self):
        pages = {ENG.query_url("a"): results(f"http://{HOST_A}/")}
        for c in ALPHABET[1:]:
            pages[ENG.query_url(c)] = results()
        summary, _ = self.do_run(pages)
        self.assertEqual(summary[HOST_C]["new"], 1)
        summary2, _ = self.do_run(pages)
        self.assertEqual(summary2[HOST_C]["new"], 0)  # deduped

    def test_plain_pass_reads_only_page_one(self):
        pages = {ENG.query_url("a"): results(f"http://{HOST_A}/p1")}
        for n in range(2, 11):
            pages[ENG.result_page_url("a", n)] = results(f"http://{HOST_A}/p{n}")
        for c in ALPHABET[1:]:
            pages[ENG.query_url(c)] = results()
        _, calls = self.do_run(pages, full=False, max_pages=10)
        self.assertEqual(len([u for u in calls if "q=a" in u]), 1)  # --search-seeds-full off

    def test_max_pages_caps_fetches(self):
        pages = {ENG.query_url("a"): results(f"http://{HOST_A}/p1")}
        for n in range(2, 11):
            pages[ENG.result_page_url("a", n)] = results(f"http://{HOST_A}/p{n}")
        for c in ALPHABET[1:]:
            pages[ENG.query_url(c)] = results()
        _, calls = self.do_run(pages, max_pages=3)
        a_calls = [u for u in calls if "q=a" in u]
        self.assertEqual(len(a_calls), 3)

    def test_max_new_hard_cap(self):
        pages = {ENG.query_url("a"): results(f"http://{HOST_A}/1", f"http://{HOST_B}/",
                                                      f"http://{HOST_C}/")}
        for c in ALPHABET[1:]:
            pages[ENG.query_url(c)] = results()
        summary, _ = self.do_run(pages, max_new=1)
        self.assertEqual(summary[HOST_C]["new"], 1)
        # Sliced-off links must not leave wiki/pages rows behind (they would be
        # skipped forever): only the engine home and the one kept seed exist.
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM wiki").fetchone()[0], 2)

    def test_expired_cooldown_does_not_abort_the_pass(self):
        self.state.write_text(json.dumps({"cooldown": {HOST_C: time.time() - 1}}),
                              encoding="utf-8")
        pages = {ENG.query_url(c): results() for c in ALPHABET}
        _, calls = self.do_run(pages)
        self.assertGreater(len(calls), 1)  # not just the first letter

    def test_network_error_keeps_the_page_and_stops_the_engine(self):
        pages = {ENG.query_url("a"): results(f"http://{HOST_A}/")}
        pages[ENG.result_page_url("a", 2)] = Exception("ConnectTimeout")
        for c in ALPHABET[1:]:
            pages[ENG.query_url(c)] = results()
        _, calls = self.do_run(pages)
        self.assertFalse(any("q=b" in u for u in calls))  # stopped, not moved on
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["pos"]["full"][HOST_C], [0, 2])  # retry this page

    def test_state_resume_skips_done_letters(self):
        self.state.write_text(json.dumps({"pos": {HOST_C: [2, 1]}}), encoding="utf-8")
        pages = {ENG.query_url(c): results() for c in ALPHABET}
        pages[ENG.query_url("c")] = results(f"http://{HOST_A}/")
        summary, calls = self.do_run(pages)
        self.assertTrue(all("q=a" not in u and "q=b" not in u for u in calls))
        self.assertEqual(summary[HOST_C]["new"], 1)
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["pos"]["full"][HOST_C][0], len(ALPHABET))  # finished the alphabet
        self.assertTrue(state["log"])  # audit log written

    def test_quick_pass_does_not_advance_the_full_cursor(self):
        self.state.write_text(json.dumps({"pos": {"full": {HOST_C: [2, 1]}}}),
                              encoding="utf-8")
        pages = {ENG.query_url(c): results() for c in ALPHABET}
        self.do_run(pages, full=False, max_pages=1)  # the in-crawl quick pass
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["pos"]["full"][HOST_C], [2, 1])  # untouched
        self.assertIn(HOST_C, state["pos"]["quick"])

    def test_path_style_query_gets_a_query_string_for_pagination(self):
        eng = seed_search.Engine("e", f"http://{ENG.domain}/",
                                 f"http://{ENG.domain}/search/{{q}}")
        self.assertEqual(eng.result_page_url("term", 2),
                         f"http://{ENG.domain}/search/term?page=2")

    def test_audit_log_truncation_keeps_the_callers_alias(self):
        state = {"log": []}
        alias = state["log"]                 # run_seeder keeps appending through its alias
        for i in range(1500):
            alias.append(i)
        save_state(self.state, state)       # first save truncates
        alias.append(1500)
        save_state(self.state, state)       # must not lose the new entry
        log = json.loads(self.state.read_text(encoding="utf-8"))["log"]
        self.assertEqual(log[-1], 1500)
        self.assertEqual(len(log), 1000)

    def test_engine_error_stops_query_without_hammering(self):
        pages = {ENG.query_url("a"): Exception("captcha")}
        for c in ALPHABET[1:]:
            pages[ENG.query_url(c)] = results()
        summary, calls = self.do_run(pages)
        self.assertEqual(summary[HOST_C]["errors"], 1)
        self.assertEqual(len([u for u in calls if "q=a" in u]), 1)  # no page 2 after an error

    def test_retry_after_cools_engine_down_and_skips_it_next_pass(self):
        calls = []

        def fake(session, url):
            calls.append(url)
            if "q=a" in url:
                return LightResult(url, "<html>slow down</html>", [], status_code=429,
                                   headers={"Retry-After": "120"})
            return LightResult(url, results(), [(url, 200, "Document")])

        with mock.patch.object(seed_search, "fetch_light", side_effect=fake):
            run_seeder(self.db, object(), [ENG], full=True, max_pages=2, max_new=200,
                       delay=0, state_path=self.state, stop=lambda s: False)
        # only letter 'a' was tried; the rest of the pass was skipped
        self.assertEqual([u for u in calls if "q=a" in u], [ENG.query_url("a")])
        self.assertTrue(all("q=b" not in u for u in calls))
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertGreater(state["cooldown"][HOST_C], time.time())  # persisted
        self.assertEqual(state["pos"]["full"][HOST_C], [0, 1])  # query a not skipped
        # next pass while cooling: the engine is not queried at all
        calls.clear()
        with mock.patch.object(seed_search, "fetch_light", side_effect=fake):
            run_seeder(self.db, object(), [ENG], full=True, max_pages=2, max_new=200,
                       delay=0, state_path=self.state, stop=lambda s: False)
        self.assertEqual(calls, [])

    def test_captcha_page_cools_engine_down(self):
        def fake(session, url):
            return LightResult(url, "<html><title>Making sure you're not a bot</title></html>",
                               [(url, 200, "Document")])

        with mock.patch.object(seed_search, "fetch_light", side_effect=fake):
            summary = run_seeder(self.db, object(), [ENG], full=True, max_pages=5, max_new=200,
                                 delay=0, state_path=self.state, stop=lambda s: False)
        self.assertEqual(summary[HOST_C]["errors"], 1)  # one letter, then cooled down
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertIn(HOST_C, state["cooldown"])

    def test_custom_terms_mode(self):
        pages = {ENG.query_url("onion markets"): results(f"http://{HOST_A}/")}
        summary, calls = self.do_run(pages, terms=["onion markets"], full=False, max_pages=1)
        self.assertEqual(summary[HOST_C]["new"], 1)
        self.assertEqual(calls, [ENG.query_url("onion markets")])


class TestEngineFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        seed_search._NO_EXCERPT.clear()

    def tearDown(self):
        self.tmp.cleanup()
        seed_search._NO_EXCERPT.clear()

    def write(self, text):
        path = os.path.join(self.tmp.name, "engines.toml")
        Path(path).write_text(text, encoding="utf-8")
        return path

    def test_load_engines_populates_no_excerpt_hosts(self):
        path = self.write(f"""
[[engine]]
name = "T"
home = "http://{HOST_C}/"
query = "http://{HOST_C}/search/?q={{q}}"
page_url = "http://{HOST_C}/search/?q={{q}}&s={{page}}"
page_stride = 30
min_query_len = 2
""")
        engines = load_engines(path)
        self.assertEqual(len(engines), 1)
        self.assertEqual(engines[0].result_page_url("ab", 3),
                         f"http://{HOST_C}/search/?q=ab&s=60")
        self.assertEqual(no_excerpt_hosts(), {HOST_C})

    def test_rejects_clearnet_and_foreign_hosts(self):
        with self.assertRaises(ValueError):
            load_engines(self.write('[[engine]]\nname="x"\nhome="http://example.com/"\n'
                                    'query="http://example.com/?q={q}"\n'))
        with self.assertRaises(ValueError):  # query on another host than home
            load_engines(self.write(f'[[engine]]\nname="x"\nhome="http://{HOST_C}/"\n'
                                    f'query="http://{HOST_A}/?q={{q}}"\n'))
        with self.assertRaises(ValueError):  # non-default port changes the page identity
            load_engines(self.write(f'[[engine]]\nname="x"\nhome="http://{HOST_C}:8080/"\n'
                                    f'query="http://{HOST_C}:8080/?q={{q}}"\n'))

    def test_min_query_len_filters_letters(self):
        db = Database(os.path.join(self.tmp.name, "db.sqlite"))
        try:
            path = self.write(f'[[engine]]\nname="T"\nhome="http://{HOST_C}/"\n'
                              f'query="http://{HOST_C}/search/?q={{q}}"\nmin_query_len = 3\n')
            engines = load_engines(path)
            calls = []
            with mock.patch.object(seed_search, "fetch_light",
                                   side_effect=fake_fetch_factory({}, calls)):
                summary = run_seeder(db, object(), engines, delay=0, stop=lambda s: False)
            self.assertEqual(calls, [])  # no single letter reaches min_query_len 3
            self.assertEqual(summary[HOST_C]["pages"], 0)
        finally:
            db.close()

    def test_default_engines_file(self):
        db_path = os.path.join(self.tmp.name, "urls.sqlite")
        self.assertTrue(default_engines_file(db_path).endswith("search_engines.example.toml"))
        Path(os.path.join(self.tmp.name, "search_engines.toml")).write_text("", encoding="utf-8")
        self.assertTrue(default_engines_file(db_path).endswith("search_engines.toml"))

    def test_packaged_example_file_is_valid(self):
        # guards the shipped template against mistyped onion addresses
        engines = load_engines(seed_search.DEFAULT_ENGINES_FILE)
        self.assertTrue(engines)
        self.assertTrue(all(e.domain in no_excerpt_hosts() for e in engines))


class TestExcerptSkip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "db.sqlite"))
        seed_search._NO_EXCERPT.clear()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()
        seed_search._NO_EXCERPT.clear()

    def store_home(self, host):
        pid = seed(self.db, host)
        url = f"http://{host}/"
        store_page(self.db, PageData(final_url=url, html="<html><body>some visible words here"
                                     "</body></html>", responses=[(url, 200, "Document")],
                                     title="T", source="light", links={}, anchors={}),
                   pid, 0, 0, True, NOW)
        self.db.commit()
        return self.db.conn.execute(
            "SELECT COUNT(*) FROM host_text ht JOIN wiki w ON w.id = ht.site_id "
            "WHERE w.domain = ?", (host,)).fetchone()[0]

    def test_search_engine_gets_no_excerpt_other_hosts_do(self):
        seed_search._NO_EXCERPT.add(HOST_C)
        self.assertEqual(self.store_home(HOST_C), 0)   # search engine: skipped
        self.assertEqual(self.store_home(HOST_A), 1)   # normal host: excerpt stored


if __name__ == "__main__":
    unittest.main()
