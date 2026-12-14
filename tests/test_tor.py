"""Managed Tor, bridge configuration and transport diagnostics (offline)."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from darkcrawl import config
from darkcrawl.tor_manager import (
    Bridge,
    BridgeConfig,
    BridgeConfigError,
    DoctorReport,
    TorError,
    TorInstance,
    TorPool,
    _free_port,
    _new_instance,
    _release_ports,
    format_doctor_report,
    load_bridge_config,
    probe_transports,
    redact_bridge,
    run_doctor,
)

BRIDGE_FILE = """
instances = 2
bootstrap_timeout = 90
prefer = ["meek_lite", "obfs4"]

[[bridges]]
transport = "obfs4"
label = "vps"
line = "obfs4 198.51.100.7:443 ABCDEF0123456789ABCDEF0123456789ABCDEF01 cert=SECRET iat-mode=0"

[[bridges]]
transport = "meek_lite"
label = "cdn"
line = "meek_lite 192.0.2.20:80 url=https://cdn.example/ front=www.example utls=HelloRandomizedALPN"
"""


class TestBridgeConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, text, name="tor_bridges.toml"):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_loads_and_orders_bridges(self):
        path = self.write(BRIDGE_FILE)
        cfg = load_bridge_config(path)
        self.assertEqual(cfg.instances, 2)
        self.assertEqual(cfg.bootstrap_timeout, 90.0)
        self.assertEqual([b.transport for b in cfg.ordered_bridges()],
                         ["meek_lite", "obfs4"])
        self.assertEqual(cfg.transports(), ["obfs4", "meek_lite"])
        self.assertEqual(cfg.source, path)

    def test_missing_explicit_file_is_an_error(self):
        with self.assertRaises(BridgeConfigError):
            load_bridge_config(self.dir / "missing.toml")

    def test_no_implicit_file_is_none(self):
        self.assertIsNone(load_bridge_config(None, db_path=self.dir / "urls.sqlite"))

    def test_unknown_transport_is_rejected(self):
        path = self.write("""
[[bridges]]
transport = "carrier-pigeon"
label = "nope"
line = "carrier-pigeon 192.0.2.1:1"
""")
        with self.assertRaises(BridgeConfigError):
            load_bridge_config(path)

    def test_duplicate_labels_are_rejected(self):
        path = self.write("""
[[bridges]]
transport = "obfs4"
label = "same"
line = "obfs4 192.0.2.1:1 FP cert=x"

[[bridges]]
transport = "obfs4"
label = "same"
line = "obfs4 192.0.2.2:2 FP cert=y"
""")
        with self.assertRaises(BridgeConfigError):
            load_bridge_config(path)

    def test_line_must_match_its_transport(self):
        path = self.write("""
[[bridges]]
transport = "obfs4"
label = "wrong"
line = "snowflake 192.0.2.1:1"
""")
        with self.assertRaises(BridgeConfigError):
            load_bridge_config(path)

    def test_duplicate_bridges_can_be_allowed(self):
        path = self.write("""
allow_duplicate_bridges = true
instances = 2

[[bridges]]
transport = "meek_lite"
label = "only"
line = "meek_lite 192.0.2.1:1 url=https://x/"
""")
        cfg = load_bridge_config(path)
        self.assertTrue(cfg.allow_duplicate_bridges)

    def test_numeric_settings_are_strict(self):
        template = ('{setting}\n[[bridges]]\ntransport = "meek_lite"\n'
                    'label = "m"\nline = "meek_lite 192.0.2.1:1 url=https://x/"\n')
        for setting in ('instances = true', 'instances = "2"', 'bootstrap_timeout = "x"'):
            with self.assertRaises(BridgeConfigError):
                load_bridge_config(self.write(template.format(setting=setting)))

    def test_unknown_settings_and_multiline_lines_are_rejected(self):
        bridge = ('[[bridges]]\ntransport = "meek_lite"\nlabel = "m"\n'
                  'line = "meek_lite 192.0.2.1:1 url=https://x/"\n')
        with self.assertRaises(BridgeConfigError):
            load_bridge_config(self.write("instance = 2\n" + bridge))
        with self.assertRaises(BridgeConfigError):
            load_bridge_config(self.write(
                '[[bridges]]\ntransport = "meek_lite"\nlabel = "m"\n'
                'line = "meek_lite 192.0.2.1:1 url=https://x/\\nSocksPort 1"\n'))

    def test_redaction_hides_certificates_and_fronts(self):
        obfs4 = redact_bridge(
            "obfs4 198.51.100.7:443 ABCDEF cert=SECRET iat-mode=0")
        self.assertIn("198.51.100.7:443", obfs4)
        self.assertNotIn("SECRET", obfs4)
        meek = redact_bridge(
            "meek_lite 192.0.2.20:80 url=https://secret.example/ front=www.example")
        self.assertIn("secret.example", meek)
        self.assertNotIn("www.example", meek)


class TestTransportProbe(unittest.TestCase):
    def test_parses_cmethod_lines(self):
        output = (b'VERSION 1\n'
                  b'STATUS TYPE=version IMPLEMENTATION="lyrebird" VERSION="0.10.0"\n'
                  b'CMETHOD obfs4 socks5 127.0.0.1:38837\n'
                  b'CMETHOD snowflake socks5 127.0.0.1:37847\n'
                  b'CMETHODS DONE\n')
        with mock.patch("darkcrawl.tor_manager.subprocess.run",
                        return_value=SimpleNamespace(stdout=output)):
            probe = probe_transports(binary="/bin/true")
        self.assertEqual(probe["version"], "0.10.0")
        self.assertTrue(probe["transports"]["obfs4"])
        self.assertTrue(probe["transports"]["snowflake"])
        self.assertFalse(probe["transports"].get("meek_lite", False))

    def test_missing_binary_is_reported_not_raised(self):
        probe = probe_transports(binary="/nonexistent/lyrebird")
        self.assertEqual(probe["transports"], {})
        self.assertIn("not found", probe["error"])


class TestTorInstance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def instance(self, bridge=None, use_bridges=True):
        return TorInstance("vps", "obfs4", bridge, 19050, 19051, self.dir,
                           use_bridges=use_bridges)

    def test_torrc_enables_extended_errors_and_the_bridge(self):
        bridge = Bridge("obfs4", "vps", "obfs4 198.51.100.7:443 FP cert=SECRET")
        inst = self.instance(bridge)
        inst._write_torrc()
        text = inst.torrc_path.read_text(encoding="utf-8")
        self.assertIn("ExtendedErrors", text)
        self.assertIn("UseBridges 1", text)
        self.assertIn("Bridge obfs4", text)
        self.assertIn("ControlPort 127.0.0.1:19051", text)
        self.assertIn("MaxClientCircuitsPending 128", text)
        self.assertNotIn("RunAsDaemon", text)
        self.assertNotIn("\nUser ", text)

    def test_start_discards_a_previous_bootstrap_log(self):
        inst = self.instance()
        inst.data_dir.mkdir(parents=True, exist_ok=True)
        inst.log_path.write_text("Bootstrapped 100% (done): Done\n", encoding="utf-8")
        fake = SimpleNamespace(poll=lambda: None, pid=123)
        with mock.patch("darkcrawl.tor_manager.TOR_BINARY", "/bin/sh"), \
             mock.patch("darkcrawl.tor_manager.subprocess.Popen", return_value=fake):
            inst.start()
        try:
            # A stale "100%" would make a restarted instance look healthy at once.
            self.assertFalse(inst._bootstrapped())
        finally:
            inst.process = None
            inst._log_fh.close()
            inst._log_fh = None
            _release_ports(inst.socks_port, inst.control_port)

    def test_ok_survives_the_process_being_cleared_mid_check(self):
        class Vanishing(TorInstance):
            @property
            def process(self):
                self.reads = getattr(self, "reads", 0) + 1
                return SimpleNamespace(poll=lambda: None) if self.reads == 1 else None

            @process.setter
            def process(self, value):
                pass

        inst = Vanishing("v", "obfs4", None, _free_port(), _free_port(), Path(self.tmp.name))
        try:
            # Reading self.process twice would hit None.poll(); one read must not.
            self.assertFalse(inst.ok())
        finally:
            _release_ports(inst.socks_port, inst.control_port)

    def test_failure_reason_names_the_stalled_phase(self):
        inst = self.instance()
        inst.last_error = "bootstrap timeout after 120s"
        inst.data_dir.mkdir(parents=True, exist_ok=True)
        inst.log_path.write_text(
            "Dec 08 [notice] Bootstrapped 10% (conn): Connecting to a relay\n"
            "Dec 08 [notice] Bootstrapped 45% (handshake): Handshaking\n",
            encoding="utf-8")
        self.assertEqual(inst.failure_reason(),
                         "bootstrap timeout after 120s; stuck at 45% (handshake)")

    def test_direct_instance_does_not_use_bridges(self):
        inst = self.instance(use_bridges=False)
        inst._write_torrc()
        text = inst.torrc_path.read_text(encoding="utf-8")
        self.assertIn("UseBridges 0", text)
        self.assertNotIn("Bridge ", text)


class TestTorPool(unittest.TestCase):
    def setUp(self):
        from darkcrawl.runtime import stop_event
        stop_event.clear()

    def tearDown(self):
        from darkcrawl.runtime import stop_event
        stop_event.clear()

    def cfg(self):
        return BridgeConfig(
            [Bridge("obfs4", "a", "obfs4 192.0.2.1:1 FP cert=x"),
             Bridge("meek_lite", "b", "meek_lite 192.0.2.2:2 url=https://x/")],
            ["obfs4", "meek_lite"], 2, 10.0)

    def fake(self, label, healthy):
        inst = TorInstance(label, "obfs4", None, 19000, 19001, Path("/tmp/x"))
        inst.healthy = healthy
        return inst

    def test_start_bootstraps_in_parallel_and_keeps_preference(self):
        cfg = BridgeConfig(
            [Bridge("obfs4", "a", "obfs4 192.0.2.1:1 FP cert=x"),
             Bridge("snowflake", "b", "snowflake 192.0.2.2:2"),
             Bridge("meek_lite", "c", "meek_lite 192.0.2.3:3 url=https://x/")],
            ["obfs4", "snowflake", "meek_lite"], 3, 5.0)
        pool = TorPool(cfg, count=2)
        active, max_active = [], 0
        lock = threading.Lock()

        def fake_boot(bridge, stop=None):
            nonlocal max_active
            with lock:
                active.append(bridge.label)
                max_active = max(max_active, len(active))
            time.sleep(0.05)
            with lock:
                active.remove(bridge.label)
            if bridge.label == "b":
                return None  # this bridge does not bootstrap
            inst = TorInstance(bridge.label, bridge.transport, bridge,
                               _free_port(), _free_port(),
                               Path(tempfile.mkdtemp()))
            inst.healthy = True
            return inst

        with mock.patch.object(pool, "_boot_instance", side_effect=fake_boot):
            try:
                pool.start()
                self.assertEqual([i.label for i in pool.instances], ["a", "c"])
                self.assertGreaterEqual(max_active, 2)  # the two slots overlapped
            finally:
                pool.stop()

    def test_duplicate_bridge_runs_when_explicitly_allowed(self):
        cfg = BridgeConfig(
            [Bridge("meek_lite", "only", "meek_lite 192.0.2.3:3 url=https://x/")],
            ["meek_lite"], 2, 5.0, allow_duplicate_bridges=True)
        pool = TorPool(cfg, count=2)

        def fake_boot(bridge, stop=None):
            inst = TorInstance(bridge.label, bridge.transport, bridge,
                               _free_port(), _free_port(),
                               Path(tempfile.mkdtemp()))
            inst.healthy = True
            return inst

        with mock.patch.object(pool, "_boot_instance", side_effect=fake_boot):
            try:
                pool.start()
                self.assertEqual(len(pool.instances), 2)
            finally:
                pool.stop()

    def test_instance_dirs_are_unique_and_label_is_sanitised(self):
        bridge = Bridge("obfs4", "../../escape", "obfs4 192.0.2.9:9 FP cert=x")
        with tempfile.TemporaryDirectory() as tmp:
            a = _new_instance(self.cfg(), bridge, use_bridges=True, directory=Path(tmp))
            b = _new_instance(self.cfg(), bridge, use_bridges=True, directory=Path(tmp))
            try:
                self.assertNotEqual(a.data_dir, b.data_dir)
                self.assertEqual(a.data_dir.parent, Path(tmp))
                self.assertNotIn("..", a.data_dir.name)
            finally:
                _release_ports(a.socks_port, a.control_port, b.socks_port, b.control_port)

    def test_start_is_cancelled_by_the_stop_event(self):
        from darkcrawl.runtime import stop_event
        pool = TorPool(self.cfg(), count=2)

        def slow_boot(bridge, stop=None):
            while stop is not None and not stop.is_set():
                time.sleep(0.01)
            return None

        with mock.patch.object(pool, "_boot_instance", side_effect=slow_boot):
            threading.Timer(0.1, stop_event.set).start()
            started = time.monotonic()
            with self.assertRaises(TorError):
                pool.start()
            self.assertLess(time.monotonic() - started, 5)

    def test_direct_pool_has_one_slot_per_instance(self):
        pool = TorPool(None, count=3)
        self.assertEqual(pool._candidate_bridges(), [None, None, None])
        self.assertEqual(pool.bootstrap_timeout, config.TOR_BOOTSTRAP_TIMEOUT)

    def test_pick_never_returns_an_unhealthy_instance(self):
        pool = TorPool(self.cfg(), count=2)
        good, bad = self.fake("good", True), self.fake("bad", False)
        pool.instances = [bad, good]
        for _ in range(4):
            self.assertIs(pool.pick(), good)
        bad.healthy = False
        good.healthy = False
        self.assertIsNone(pool.pick())
        self.assertEqual(pool.healthy_count(), 0)

    def test_status_snapshot_has_no_bridge_secret(self):
        pool = TorPool(self.cfg(), count=2)
        pool.instances = [self.fake("good", True)]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tor_status.json"
            pool.write_status(path)
            text = path.read_text(encoding="utf-8")
        self.assertIn("good", text)
        self.assertNotIn("cert=", text)
        self.assertNotIn("192.0.2.1", text)


class TestDoctorRuns(unittest.TestCase):
    def test_candidates_run_in_parallel_and_keep_display_order(self):
        cfg = BridgeConfig(
            [Bridge("meek_lite", "meek-b", "meek_lite 192.0.2.2:2 url=https://x/"),
             Bridge("obfs4", "obfs4-a", "obfs4 192.0.2.1:1 FP cert=x")],
            ["obfs4", "meek_lite"], 2, 5.0)
        barrier = threading.Barrier(3)  # direct + two bridges must overlap

        def fake_check(_cfg, bridge, _timeout, _stop=None):
            barrier.wait(timeout=5)  # BrokenBarrierError if the checks are sequential
            transport = bridge.transport if bridge else "direct"
            label = bridge.label if bridge else "direct"
            return {"transport": transport, "label": label, "status": "OK",
                    "detail": "", "seconds": 0.0, "stats": {}}

        probe = {"binary": "lyrebird", "version": "0.10.0",
                 "transports": {"obfs4": True, "meek_lite": True}, "error": None}
        with mock.patch("darkcrawl.tor_manager.probe_transports", return_value=probe), \
             mock.patch("darkcrawl.tor_manager._check_candidate", side_effect=fake_check):
            report = run_doctor(cfg)
        self.assertEqual([r["label"] for r in report.results],
                         ["direct", "obfs4-a", "meek-b"])
        self.assertEqual([b.label for b in report.selected], ["obfs4-a", "meek-b"])

    def test_stall_advice_is_reported_for_a_failed_candidate(self):
        cfg = BridgeConfig([Bridge("obfs4", "a", "obfs4 192.0.2.1:1 FP cert=x")],
                           ["obfs4"], 1, 5.0)

        def fake_check(_cfg, bridge, _timeout, _stop=None):
            return {"transport": bridge.transport, "label": bridge.label,
                    "status": "FAIL",
                    "detail": "bootstrap timeout; stuck at 45% (handshake)",
                    "seconds": 5.0, "stats": {}}

        probe = {"binary": "lyrebird", "version": "0.10.0",
                 "transports": {"obfs4": True}, "error": None}
        with mock.patch("darkcrawl.tor_manager.probe_transports", return_value=probe), \
             mock.patch("darkcrawl.tor_manager._check_candidate", side_effect=fake_check):
            report = run_doctor(cfg, include_direct=False)
        self.assertTrue(any("TLS handshake failed" in problem for problem in report.problems))

    def test_ports_stay_reserved_until_released(self):
        first, second = _free_port(), _free_port()
        try:
            self.assertNotEqual(first, second)
            third = _free_port()
            self.assertNotIn(third, (first, second))
            _release_ports(third)
        finally:
            _release_ports(first, second)


class TestDoctorReport(unittest.TestCase):
    def test_format_lists_statuses_selection_and_problems(self):
        bridge = Bridge("obfs4", "vps", "obfs4 192.0.2.1:1 FP cert=x")
        report = DoctorReport(
            probe={"binary": "/usr/local/bin/lyrebird", "version": "0.10.0",
                   "transports": {"obfs4": True, "snowflake": True}, "error": None},
            results=[
                {"transport": "direct", "label": "direct", "status": "FAIL",
                 "detail": "bootstrap timeout", "seconds": 30.0, "stats": {}},
                {"transport": "obfs4", "label": "vps", "status": "OK",
                 "detail": "bootstrapped 18.4s", "seconds": 18.4,
                 "stats": {"cdn_reset": 2}},
            ],
            selected=[bridge], problems=["only one working bridge"],
            configured=["obfs4"])
        text = format_doctor_report(report)
        self.assertIn("obfs4", text)
        self.assertIn("OK", text)
        self.assertIn("only one working bridge", text)
        self.assertNotIn("SECRET", text)
        self.assertTrue(report.ok)

    def test_direct_ok_does_not_satisfy_a_bridge_check(self):
        report = DoctorReport(
            {"binary": "x", "version": None, "transports": {}, "error": None},
            [{"transport": "direct", "label": "direct", "status": "OK", "detail": "",
              "seconds": 1.0, "stats": {}},
             {"transport": "obfs4", "label": "b", "status": "FAIL", "detail": "",
              "seconds": 1.0, "stats": {}}],
            [], ["no configured bridge bootstrapped"], ["obfs4"])
        self.assertFalse(report.ok)  # bridges were requested and none works

    def test_empty_selection_is_not_ok(self):
        report = DoctorReport({"binary": "x", "version": None, "transports": {},
                               "error": "missing"}, [], [], ["no bridge"], [])
        self.assertFalse(report.ok)
        self.assertIn("no bridge", format_doctor_report(report))


if __name__ == "__main__":
    unittest.main()
