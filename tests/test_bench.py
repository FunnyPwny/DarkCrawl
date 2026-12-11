"""Benchmark matrix helpers (pure logic, no Tor, no crawl)."""
import argparse
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from darkcrawl.db import Database
from tools import bench


class TestBenchHelpers(unittest.TestCase):
    def test_flags_for_tiers_and_tor_modes(self):
        light = bench.flags_for(bench.Settings(workers=20, tor_mode="external"))
        self.assertIn("--light-only", light)
        self.assertIn("--no-inline-icons", light)
        self.assertIn("--tor-mode", light)
        full = bench.flags_for(bench.Settings(workers=20, browser=True, icons=True))
        self.assertNotIn("--light-only", full)
        self.assertNotIn("--no-inline-icons", full)
        direct = bench.flags_for(bench.Settings(tor_mode="managed", instances=3))
        self.assertIn("--tor-direct", direct)
        self.assertIn("3", direct)

    def test_config_for_sets_circuit_cap_only_for_managed(self):
        self.assertEqual(bench.config_for(bench.Settings(tor_mode="external")),
                         {"PREFETCH_PER_WORKER": 8})
        managed = bench.config_for(bench.Settings(tor_mode="managed", circuits=256))
        self.assertEqual(managed["TOR_MAX_CIRCUITS_PENDING"], 256)

    def test_best_prefers_healthy_then_keeps_the_fallback(self):
        runs = [bench.Run("a", bench.Settings(workers=20), 60),
                bench.Run("b", bench.Settings(workers=40), 60)]
        fallback = bench.Run("base", bench.Settings(workers=60), 60)
        results = {"a": bench.Result("a", pages_h=10, success=0.95, exit=0),
                   "b": bench.Result("b", pages_h=50, success=0.50, exit=0)}
        self.assertEqual(bench._best(runs, results, fallback).name, "a")
        results["a"].success = 0.1  # nothing healthy any more
        self.assertEqual(bench._best(runs, results, fallback).name, "base")
        results["a"].success = 0.95
        results["a"].forced = True  # stopped by hand/hard timeout: never a winner
        self.assertEqual(bench._best(runs, results, fallback).name, "base")

    def test_resume_compares_seed_minutes_and_settings(self):
        run = bench.Run("a", bench.Settings(workers=20), 60)
        stored = bench.Result("a", seed="s", minutes=60,
                              settings=bench.json.dumps(run.settings.__dict__, sort_keys=True))
        self.assertTrue(bench._same_run(stored, run, "s"))
        self.assertFalse(bench._same_run(stored, run, "other-seed"))
        stored.minutes = 5
        self.assertFalse(bench._same_run(stored, run, "s"))

    def test_results_round_trip(self):
        original = {"a": bench.Result(
            "a", seed="s", minutes=60, elapsed_min=61.5, exit=0, attempts=100,
            pages_h=12.5, attempts_h=30.0, success=0.95, p50=2.0, p90=None,
            errors={"ok": 95, "ConnectTimeout": 5}, peak_rss_mb=123.0,
            avg_cpu=40.0, peak_cpu=90.0, tor_read=10, tor_written=20,
            db_mb=3.0, wal_peak_mb=1.0, sites=4, links=5,
            settings='{"workers": 20}', config="{}", note="=not a formula")}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "results.csv"
            bench._write_results(path, original)
            loaded = bench._load_results(path)
        row = loaded["a"]
        self.assertEqual((row.seed, row.minutes, row.exit, row.attempts),
                         ("s", 60, 0, 100))
        self.assertEqual(row.errors, {"ok": 95, "ConnectTimeout": 5})
        self.assertIsNone(row.p90)
        self.assertEqual(row.p50, 2.0)
        self.assertTrue(row.note.startswith("'="))  # neutralised for spreadsheets

    def test_db_metrics_percentiles_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.sqlite"
            db = Database(str(path))
            run_id = db.start_run([])
            pid = db.page_id(db.site_id("a.onion", 1.0), "http", "/")
            for i, duration in enumerate((1.0, 2.0, 3.0, 4.0, 5.0)):
                db.log_attempt(run_id, pid, "light", 200 if i else None,
                               None if i else "ConnectTimeout", duration)
            db.commit()
            db.finish_run(run_id, {})
            db.commit()
            db.close()
            metrics = bench._db_metrics(path)
        self.assertEqual((metrics["attempts"], metrics["ok"]), (5, 4))
        self.assertEqual(metrics["p50"], 3.0)
        self.assertEqual(metrics["p90"], 5.0)
        self.assertEqual(metrics["errors"]["ConnectTimeout"], 1)
        self.assertIsNotNone(metrics["crawl_seconds"])
        self.assertGreater(metrics["db_mb"], 0)
        self.assertEqual(bench._db_metrics(Path("/nonexistent/x.sqlite")), {})

    def test_tor_endpoints_scope_to_the_crawl_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "darkcrawl" / "tor"
            for name, port in (("alpha-123-1", 1111), ("beta-999-2", 2222)):
                directory = cache / name
                directory.mkdir(parents=True)
                (directory / "torrc").write_text(f"ControlPort 127.0.0.1:{port}\n")
                (directory / "control_auth_cookie").write_bytes(b"x" * 32)
            with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
                endpoints = bench._tor_endpoints("managed", pid=123)
        self.assertEqual([port for port, _cookie in endpoints], [1111])

    def test_check_broken_only_for_the_first_run_of_a_phase(self):
        run = bench.Run("r", bench.Settings(), 60)
        results = {"r": bench.Result("r", exit=1, attempts=0)}
        self.assertTrue(bench._check_broken(run, results, True))
        self.assertFalse(bench._check_broken(run, results, False))
        results["r"].attempts = 3
        self.assertFalse(bench._check_broken(run, results, True))

    def test_winner_filters_seed_minutes_and_forced_runs(self):
        results = {
            "old": bench.Result("old", seed="s1", minutes=60, exit=0, success=0.95,
                                pages_h=100, settings=json.dumps(bench.Settings(workers=80).__dict__)),
            "cur": bench.Result("cur", seed="s2", minutes=60, exit=0, success=0.95,
                                pages_h=10, settings=json.dumps(bench.Settings(workers=20).__dict__)),
            "forced": bench.Result("forced", seed="s2", minutes=60, exit=0, success=0.99,
                                   pages_h=999, forced=True, settings="{}"),
        }
        self.assertEqual(bench._winner(results, "s2", 60).workers, 20)
        self.assertIsNone(bench._winner(results, "s3", 60))

    def test_positive_arguments(self):
        self.assertEqual(bench._positive_int("3"), 3)
        self.assertEqual(bench._positive_float("0.5"), 0.5)
        for bad in ("0", "-1"):
            with self.assertRaises(argparse.ArgumentTypeError):
                bench._positive_int(bad)
        with self.assertRaises(argparse.ArgumentTypeError):
            bench._positive_float("0")


if __name__ == "__main__":
    unittest.main()
