"""Command-line, settings-file and console-output tests."""
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

from darkcrawl import cli, config, crawler, fetch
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


class TestSettingsFile(unittest.TestCase):
    def setUp(self):
        self.saved = {name: getattr(config, name) for name in config.TUNABLES}
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(config, name, value)
        self.tmp.cleanup()

    def write(self, text):
        path = os.path.join(self.tmp.name, "settings.toml")
        Path(path).write_text(text, encoding="utf-8")
        return path

    def test_overrides_reach_the_consumers(self):
        applied = config.load_overrides(self.write("LIGHT_TIMEOUT = 9\nCHALLENGE_WAIT = 12\n"))
        self.assertEqual(applied, {"LIGHT_TIMEOUT": 9, "CHALLENGE_WAIT": 12})
        self.assertEqual(config.LIGHT_TIMEOUT, 9)
        self.assertEqual(config.CHALLENGE_WAIT, 12)
        self.assertIs(type(config.CHALLENGE_WAIT), int)
        # An integer given for a float tunable is accepted and converted.
        config.load_overrides(self.write("COMMIT_SECONDS = 5\n"))
        self.assertIs(type(config.COMMIT_SECONDS), float)

    def test_socks_port_override_updates_the_derived_urls(self):
        saved = (config.TOR_SOCKS_PORT, config.TOR_PROXY, config.TOR_SOCKS_URL)
        try:
            config.load_overrides(self.write("TOR_SOCKS_PORT = 9150\n"))
            self.assertEqual(config.TOR_SOCKS_PORT, 9150)
            self.assertEqual(config.TOR_PROXY, "socks5://127.0.0.1:9150")
            self.assertEqual(config.TOR_SOCKS_URL, "socks5h://127.0.0.1:9150")
        finally:
            config.TOR_SOCKS_PORT, config.TOR_PROXY, config.TOR_SOCKS_URL = saved

    def test_invalid_files_are_refused_without_partial_changes(self):
        before = config.LIGHT_TIMEOUT
        for text in ("LIGHT_TIMEOUT = 9\nTOR_PROXY = 'x'\n",   # not a tunable
                     "LIGHT_TIMEOUT = 'nine'\n",                # wrong type
                     "LIGHT_TIMEOUT = -1\n",                    # negative
                     "LIGHT_TIMEOUT = true\n",                  # bool is not a number
                     "LIGHT_TIMEOUT = [\n"):                    # not TOML
            with self.assertRaises(ValueError, msg=text):
                config.load_overrides(self.write(text))
        self.assertEqual(config.LIGHT_TIMEOUT, before)

    def test_cli_reports_a_bad_file_and_exits(self):
        from darkcrawl import cli
        path = self.write("NOT_A_SETTING = 1\n")
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            cli.parse_args(["--config", path, "--stats"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("unknown or non-tunable", err.getvalue())

    def test_shipped_config_toml_is_valid_and_sets_cli_defaults(self):
        from darkcrawl import cli
        path = os.path.join(ROOT, "config.toml")
        if not os.path.exists(path):
            self.skipTest("config.toml is a local, git-ignored file")
        applied = config.load_overrides(path)
        self.assertEqual(applied["HOST_BACKOFF_MAX"], 604800)   # 7 days: cemetery hosts
        self.assertEqual(applied["MAX_PER_HOST"], 2000)         # starve trap hosts
        self.assertEqual(applied["MAX_DEPTH"], 10)              # keep the frontier finishable
        args = cli.parse_args([])  # no flags: defaults come from the loaded file
        self.assertEqual(args.max_per_host, 2000)
        self.assertEqual(args.max_depth, 10)
        # explicit flags still win over the file
        self.assertEqual(cli.parse_args(["--max-depth", "12"]).max_depth, 12)

    def test_example_file_matches_the_defaults(self):
        import tomllib
        with open(os.path.join(ROOT, "config.example.toml"), "rb") as fh:
            example = tomllib.load(fh)
        self.assertEqual(set(example), set(config.TUNABLES))
        for name, value in example.items():
            self.assertEqual(value, self.saved[name], name)


class TestProgress(unittest.TestCase):
    def test_tag_line_format_and_detail_limit(self):
        from darkcrawl import console
        with self.assertLogs(level="INFO") as logs:
            console.progress("NetFail", f"http://{HOST_A}/", "onion:offline")
            console.progress("CAPTCHA", f"http://{HOST_B}/", "Anubis:solved")
            console.progress("retry", f"http://{HOST_C}/", "x" * 50)
            console.progress("success", f"http://{HOST_C}/", None)
        lines = [r.getMessage() for r in logs.records]
        self.assertEqual(lines[0], f"[NetFail] http://{HOST_A}/ | onion:offline")
        self.assertEqual(lines[1], f"[CAPTCHA] http://{HOST_B}/ | Anubis:solved")
        self.assertEqual(lines[2], f"[retry]   http://{HOST_C}/ | {'x' * 40}")
        self.assertEqual(lines[3], f"[success] http://{HOST_C}/")

    def test_detail_colours_follow_the_content(self):
        from darkcrawl import console
        self.assertEqual(console.detail_role("NetFail", "onion:offline"), "error")
        self.assertEqual(console.detail_role("NetFail", "onion:auth-required"), "magenta")
        self.assertEqual(console.detail_role("NetFail", "onion:intro-failed"), "warning")
        self.assertEqual(console.detail_role("retry", "ConnectTimeout 1/3"), "warning")
        self.assertEqual(console.detail_role("retry", "timed out 1/3"), "warning")
        self.assertEqual(console.detail_role("CAPTCHA", "anubis:solved"), "ok")
        self.assertEqual(console.detail_role("CAPTCHA", "hcaptcha:blocked"), "error")
        self.assertEqual(console.detail_role("skipped", "HTTP 404"), "dim")
        self.assertEqual(console.detail_role("success", "Some site title"), "plain")
        self.assertEqual(console.detail_role("skipped", "Shop"), "plain")
        with self.assertRaises(ValueError):
            console.progress("Nope", f"http://{HOST_A}/")

    def test_explicit_color_mode_wins_over_force_color(self):
        from darkcrawl import console
        try:
            with mock.patch.dict(os.environ, {"FORCE_COLOR": "1"}):
                console.configure("never")
                self.assertFalse(console.enabled())
                console.configure("auto")
                self.assertTrue(console.enabled())
        finally:
            console.configure("auto")

    def test_ctrl_c_does_not_log_each_queued_page(self):
        import logging
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "db.sqlite"))
            pid = seed(db, HOST_A)
            crawl_obj = crawler.Crawl(
                object(), db, max_hours=0, max_per_host=0, max_depth=0, recrawl_after_days=30,
                driver=None, quiet=True, use_light=True, workers=1, host_cooldown=0,
                strategy="shallow", max_per_pattern=0, run_id=None, detect_captchas=True,
                light_only=False, tor_port=None, analyst_path=None, watch_recheck_hours=0,
                triage_every_hours=0)
            item = (pid, "http", HOST_A, "/", 0, f"http://{HOST_A}/")
            db.set_state(pid, "running")
            with self.assertLogs(level="INFO") as logs:
                logging.getLogger().info("marker")
                crawl_obj._handle_browser(item, False, {"kind": "stopped"})
                crawl_obj._handle_browser(item, False, {"kind": "fatal"})
                crawl_obj._handle_browser(item, False, {"kind": "fatal"})
            messages = [r.getMessage() for r in logs.records]
            self.assertFalse(any("[skipped]" in m for m in messages))
            self.assertEqual(sum("cannot reach Tor" in m for m in messages), 1)
            state = db.conn.execute("SELECT state FROM frontier WHERE page_id=?", (pid,)).fetchone()[0]
            self.assertEqual(state, STATE_CODES["pending"])
            db.close()

    def test_control_characters_cannot_reach_the_terminal(self):
        from darkcrawl import console
        from darkcrawl.parsing import parse_page_links
        hostile = "\x1b[2J\x1b]0;pwned\x07Shop\x00\x9b31m\u202e\u200b"
        _, title, _ = parse_page_links(f"<title>{hostile}</title>", f"http://{HOST_A}/")
        self.assertNotRegex(title, r"[\x00-\x1f\x7f-\x9f]")
        self.assertNotIn("\u202e", title)  # bidi override cannot reorder the line
        self.assertNotIn("\u200b", title)
        self.assertIn("Shop", title)
        with self.assertLogs(level="INFO") as logs:
            console.progress("success", f"http://{HOST_A}/\x1b[31m", hostile)
        self.assertNotIn("\x1b", logs.output[0])
        self.assertNotIn("\x07", logs.output[0])

    def test_browser_error_text_is_short_and_url_free(self):
        from darkcrawl.parsing import short_error
        err = RuntimeError("unknown failure at http://" + HOST_A + "/secret?x=1 " + "y" * 300)
        reason = short_error(err)
        self.assertNotIn(HOST_A, reason)
        self.assertLessEqual(len(reason), 80)


class TestCli(unittest.TestCase):
    def test_stats_and_exports_without_crawl(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "db.sqlite")
            db = Database(db_path)
            seed(db, HOST_A)
            db.close()
            out = os.path.join(tmp, "graph.html")
            with mock.patch.object(cli, "setup_logging"), \
                 mock.patch.object(cli.signal, "signal"):
                code = cli.main(["-p", db_path, "--stats", "--export-html", out])
            self.assertEqual(code, 0)
            html = Path(out).read_text(encoding="utf-8")
            self.assertIn("<svg", html)
            for marker in ('id="viewport"', 'addEventListener("wheel"',
                           'addEventListener("pointerdown"', 'id="find"',
                           'id="zin"', 'id="fit"'):
                self.assertIn(marker, html)

    def test_stats_alone_is_read_only_and_prints(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "db.sqlite")
            db = Database(db_path)
            seed(db, HOST_A)  # pending URL must NOT trigger a crawl
            db.close()
            buf = io.StringIO()
            with mock.patch.object(cli, "setup_logging"), \
                 mock.patch.object(cli.signal, "signal"), \
                 mock.patch.object(cli, "ensure_tor",
                                   side_effect=AssertionError("stats crawled")), \
                 redirect_stdout(buf):
                code = cli.main(["-p", db_path, "--stats", "-q"])
            self.assertEqual(code, 0)
            self.assertIn("DB stats:", buf.getvalue())
            self.assertIn("pending=1", buf.getvalue())

    def test_invalid_target_rejected(self):
        with mock.patch.object(cli, "setup_logging"), \
             mock.patch.object(cli.signal, "signal"):
            self.assertEqual(cli.main(["-t", "http://example.com/"]), 2)

    def test_retry_failed_window_flag_parsing(self):
        args = cli.parse_args(["--retry-failed-since", "2026-11-25 21:15",
                               "--retry-failed-until", "2026-11-26 08:00"])
        self.assertLess(args.retry_failed_since, args.retry_failed_until)
        with self.assertRaises(SystemExit):  # full retry + window are exclusive
            cli.parse_args(["--retry-failed", "--retry-failed-since", "2026-11-25"])
        with self.assertRaises(SystemExit):  # unparseable timestamp
            cli.parse_args(["--retry-failed-since", "yesterday"])

    def test_tor_port_flag_and_session_proxy(self):
        self.assertEqual(cli.parse_args([]).tor_port, config.TOR_SOCKS_PORT)
        self.assertEqual(cli.parse_args(["--tor-port", "9150"]).tor_port, 9150)
        self.assertEqual(fetch.make_session(9150).proxies["http"],
                         "socks5h://127.0.0.1:9150")
        self.assertEqual(fetch.make_session().proxies["https"], config.TOR_SOCKS_URL)

    def test_search_seed_flags_parse(self):
        args = cli.parse_args(["--search-seeds", "letters", "--search-seeds-full",
                               "--search-seeds-every", "6", "--search-seeds-max-pages", "3",
                               "--search-seeds-max-new", "50", "--search-engines", "e.toml"])
        self.assertEqual(args.search_seeds, "letters")
        self.assertTrue(args.search_seeds_full)
        self.assertEqual(args.search_seeds_every, 6.0)
        self.assertEqual(args.search_seeds_max_pages, 3)
        self.assertEqual(args.search_seeds_max_new, 50)
        self.assertEqual(args.search_engines, "e.toml")
        args = cli.parse_args(["--search-seeds", "markets, drugs"])
        self.assertEqual(args.search_seeds, "markets, drugs")
        self.assertFalse(args.search_seeds_full)
        self.assertEqual(cli.parse_args([]).search_seeds, None)

    def test_seed_standalone_vs_crawl_intent(self):
        # bare --search-seeds seeds and exits; adding crawl flags means "seed, then crawl"
        self.assertFalse(cli._wants_crawl(cli.parse_args(["--search-seeds", "letters"])))
        self.assertTrue(cli._wants_crawl(
            cli.parse_args(["--search-seeds", "letters", "--workers", "40", "--max-depth", "12"])))
        self.assertTrue(cli._wants_crawl(cli.parse_args(["-t", f"http://{HOST_A}/"])))
        # Tor settings configure the invocation: they must not turn seeding into a crawl.
        self.assertFalse(cli._wants_crawl(
            cli.parse_args(["--search-seeds", "letters", "--tor-mode", "managed",
                            "--tor-instances", "2"])))
        self.assertFalse(cli._wants_crawl(
            cli.parse_args(["--search-seeds", "letters", "--tor-direct"])))
        self.assertTrue(cli.parse_args(["--tor-direct"]).tor_direct)

    def test_tor_is_prepared_once_and_reused(self):
        args = cli.parse_args([])
        session, pool = object(), object()
        with mock.patch.object(cli, "make_session", return_value=session), \
             mock.patch.object(cli, "_prepare_tor",
                               return_value=(pool, session, 1234)) as prepare:
            self.assertEqual(cli._ensure_tor_ready(args, object()), (session, 1234))
            self.assertEqual(cli._ensure_tor_ready(args, object()), (session, 1234))
        prepare.assert_called_once()
        self.assertIs(args.tor_pool, pool)
        self.assertEqual(args.tor_port, 1234)

    def test_read_only_request_refuses_a_missing_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "missing.sqlite")
            with mock.patch.object(cli, "setup_logging"):
                self.assertEqual(cli.main(["-p", path, "--stats"]), 2)
            self.assertFalse(os.path.exists(path))  # no empty DB at a typo'd path

    def test_retry_failed_window_requeues_only_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "db.sqlite")
            db = Database(db_path)
            pid = seed(db, HOST_A)
            db.record_fetch(pid, "light", None, "ConnectTimeout", NOW)
            db.set_state(pid, "failed")
            db.commit()
            db.close()
            fmt = "%Y-%m-%d %H:%M:%S"
            since = datetime.fromtimestamp(NOW - 60).strftime(fmt)
            until = datetime.fromtimestamp(NOW + 60).strftime(fmt)
            with mock.patch.object(cli, "setup_logging"), \
                 mock.patch.object(cli.signal, "signal"), \
                 mock.patch.object(cli, "ensure_tor",
                                   side_effect=AssertionError("window retry crawled")):
                code = cli.main(["-p", db_path, "--retry-failed-since", since,
                                 "--retry-failed-until", until, "--stats", "-q"])
            self.assertEqual(code, 0)
            db = Database(db_path)
            self.assertEqual(db.conn.execute(
                "SELECT state FROM frontier WHERE page_id=?", (pid,)).fetchone()[0],
                STATE_CODES["pending"])
            db.close()


if __name__ == "__main__":
    unittest.main()
