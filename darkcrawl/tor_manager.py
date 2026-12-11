"""Managed Tor instances, bridge configuration and transport diagnostics.

DarkCrawl normally talks to an already running Tor daemon (the system service
on 9050, or Tor Browser on 9150).  This module adds the optional opposite model:
user-space Tor processes that DarkCrawl starts itself, each with its own
``DataDirectory``, SOCKS port, control port and bridge.  Nothing here needs
root, edits ``/etc/tor`` or touches the ``system_tor`` AppArmor profile.

The same module also answers the operator question "which transports actually
work here?": :func:`probe_transports` asks the pluggable transport binary what
it supports in the PT protocol, and :func:`run_doctor` starts a throwaway Tor
instance per configured bridge to see which ones bootstrap.

Nothing in this module writes bridge secrets to logs, the database or the web
explorer: bridge lines stay in memory (and in the 0600 config file), while
:func:`redact_bridge` produces the only form safe to print.
"""
from __future__ import annotations

import atexit
import itertools
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from . import config
from .console import clean_text
from .fetch import control_circuits_ready
from .runtime import stop_event

TOR_BINARY = shutil.which("tor") or "/usr/bin/tor"
LYREBIRD = shutil.which("lyrebird") or shutil.which("obfs4proxy") or "/usr/local/bin/lyrebird"

SUPPORTED_TRANSPORTS = ("obfs4", "snowflake", "meek_lite", "webtunnel")
TRANSPORT_ALIASES = {"meek": "meek_lite", "meek-lite": "meek_lite"}
# Transports a single lyrebird process can serve at once.
PT_TRANSPORTS = "obfs4,snowflake,meek_lite,webtunnel"

STATE_DIR = Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser() / "darkcrawl" / "tor"

LOG_PROBLEMS = {
    "cdn_502": "502",
    "cdn_reset": "reset",
    "cdn_eof": "EOF",
    "hsdir": "No more HSDir",
    "rendezvous": "waiting for rendezvous desc",
    "circuit": "waiting for circuit",
    "timeout_reset": "Resetting timeout",
}


# Candidates bootstrapped at once by --tor-check: enough to keep the check at
# one bootstrap timeout without starting an unbounded number of Tor processes.
TOR_CHECK_PARALLEL = 8


class TorError(RuntimeError):
    """Tor could not be started or reached."""


class BridgeConfigError(ValueError):
    """The bridge configuration file is missing or invalid."""


# --------------------------------------------------------------------- config

def _norm_transport(value) -> str:
    transport = str(value or "").strip().lower()
    return TRANSPORT_ALIASES.get(transport, transport)


def redact_bridge(line: str) -> str:
    """Return a loggable form of a bridge line (never the cert/keys)."""
    parts = str(line or "").split()
    if not parts:
        return ""
    transport = _norm_transport(parts[0])
    if transport == "obfs4" and len(parts) >= 3:
        return f"obfs4 {parts[1]} {parts[2]} cert=<redacted>"
    if transport == "meek_lite":
        url = next((p[4:] for p in parts if p.startswith("url=")), "")
        host = re.sub(r"^[a-z]+://", "", url).split("/", 1)[0]
        return f"meek_lite url={host or '<redacted>'} front=<redacted>"
    return f"{transport or '<redacted>'} <redacted>"


@dataclass
class Bridge:
    transport: str
    label: str
    line: str

    @property
    def redacted(self) -> str:
        return redact_bridge(self.line)


@dataclass
class BridgeConfig:
    bridges: list[Bridge]
    prefer: list[str]
    instances: int
    bootstrap_timeout: float
    source: Path | None = None
    allow_duplicate_bridges: bool = False

    def ordered_bridges(self) -> list[Bridge]:
        """Bridges in preference order, then file order inside one transport."""
        rank = {t: i for i, t in enumerate(self.prefer)}
        return sorted(self.bridges, key=lambda b: (rank.get(b.transport, len(rank)),))

    def transports(self) -> list[str]:
        seen = []
        for bridge in self.bridges:
            if bridge.transport not in seen:
                seen.append(bridge.transport)
        return seen


def _default_bridge_paths(db_path=None) -> list[Path]:
    if db_path:
        return [Path(str(db_path)).expanduser().parent / "tor_bridges.toml"]
    return [Path("tor_bridges.toml")]


def load_bridge_config(path=None, db_path=None) -> BridgeConfig | None:
    """Load ``tor_bridges.toml``; ``None`` when no file exists and none was named."""
    explicit = path is not None
    candidates = [Path(path).expanduser()] if explicit else _default_bridge_paths(db_path)
    found = next((p for p in candidates if p.is_file()), None)
    if found is None:
        if explicit:
            raise BridgeConfigError(f"bridge config not found: {path}")
        return None

    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        raise BridgeConfigError("bridge config needs Python 3.11 or newer (tomllib)") from None

    try:
        with open(found, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, ValueError) as e:
        raise BridgeConfigError(f"{found}: {e}") from None

    known_keys = {"bridges", "prefer", "instances", "bootstrap_timeout",
                  "allow_duplicate_bridges"}
    unknown_keys = set(data) - known_keys
    if unknown_keys:
        raise BridgeConfigError(
            f"{found}: unknown setting(s): {', '.join(sorted(unknown_keys))} "
            f"(accepted: {', '.join(sorted(known_keys))})")

    bridges = []
    for index, item in enumerate(data.get("bridges", []) or [], 1):
        if not isinstance(item, dict):
            raise BridgeConfigError(f"{found}: bridges[{index}] must be a table")
        transport = _norm_transport(item.get("transport"))
        if transport not in SUPPORTED_TRANSPORTS:
            raise BridgeConfigError(
                f"{found}: bridges[{index}].transport must be one of "
                f"{', '.join(SUPPORTED_TRANSPORTS)}")
        line = str(item.get("line") or "").strip()
        if line.lower().startswith("bridge "):
            line = line[7:].strip()
        if not line:
            raise BridgeConfigError(f"{found}: bridges[{index}].line is empty")
        if "\n" in line or "\r" in line:
            raise BridgeConfigError(f"{found}: bridges[{index}].line must be a single line")
        first = _norm_transport(line.split()[0])
        if first != transport:
            raise BridgeConfigError(
                f"{found}: bridges[{index}].line starts with {first!r}, "
                f"not {transport!r}")
        label = clean_text(item.get("label") or f"{transport}-{index}")
        bridges.append(Bridge(transport, label, line))
    if not bridges:
        raise BridgeConfigError(f"{found}: no [[bridges]] entries")

    labels = [b.label for b in bridges]
    if len(set(labels)) != len(labels):
        raise BridgeConfigError(f"{found}: bridge labels must be unique")

    prefer = [_norm_transport(t) for t in (data.get("prefer") or [])]
    if not prefer:
        prefer = []
        for bridge in bridges:
            if bridge.transport not in prefer:
                prefer.append(bridge.transport)
    unknown = [t for t in prefer if t not in SUPPORTED_TRANSPORTS]
    if unknown:
        raise BridgeConfigError(
            f"{found}: unknown transport(s) in prefer: {', '.join(unknown)}")

    raw_instances = data.get("instances", config.TOR_INSTANCES)
    raw_timeout = data.get("bootstrap_timeout", config.TOR_BOOTSTRAP_TIMEOUT)
    if isinstance(raw_instances, bool) or not isinstance(raw_instances, int):
        raise BridgeConfigError(f"{found}: instances must be an integer")
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise BridgeConfigError(f"{found}: bootstrap_timeout must be a number")
    instances, bootstrap_timeout = int(raw_instances), float(raw_timeout)
    if instances < 1:
        raise BridgeConfigError(f"{found}: instances must be >= 1")
    if bootstrap_timeout <= 0:
        raise BridgeConfigError(f"{found}: bootstrap_timeout must be > 0")

    allow_duplicate = data.get("allow_duplicate_bridges", False)
    if not isinstance(allow_duplicate, bool):
        raise BridgeConfigError(f"{found}: allow_duplicate_bridges must be true or false")

    try:
        mode = found.stat().st_mode & 0o777
        if mode & 0o077:
            logging.warning("%s is readable by other users (mode %o); bridge lines are "
                            "sensitive. Run: chmod 600 %s", found, mode, found)
    except OSError:
        pass

    return BridgeConfig(bridges, prefer, instances, bootstrap_timeout, found,
                        allow_duplicate_bridges=allow_duplicate)


# ------------------------------------------------------------------ PT probes

def probe_transports(timeout: float = 5.0, binary: str | None = None) -> dict:
    """Ask the PT binary which transports it advertises (PT protocol, no network)."""
    binary = binary or LYREBIRD
    result: dict = {"binary": binary, "version": None, "transports": {}, "error": None}
    if not binary or not os.path.isfile(binary):
        result["error"] = f"pluggable transport binary not found: {binary}"
        return result

    state = tempfile.mkdtemp(prefix="darkcrawl-pt-")
    env = os.environ.copy()
    env.update({
        "TOR_PT_MANAGED_TRANSPORT_VER": "1",
        "TOR_PT_CLIENT_TRANSPORTS": PT_TRANSPORTS,
        "TOR_PT_STATE_LOCATION": state,
        "TOR_PT_EXIT_ON_STDIN_CLOSE": "1",
    })
    try:
        completed = subprocess.run(
            [binary], input=b"", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=timeout, env=env, check=False)
        output = completed.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as e:
        output = (e.output or b"").decode("utf-8", "replace")
    except OSError as e:
        result["error"] = str(e)
        return result
    finally:
        shutil.rmtree(state, ignore_errors=True)

    version = re.search(r'VERSION="([^"]+)"', output)
    if version:
        result["version"] = version.group(1)
    transports: dict[str, bool] = result["transports"]
    for line in output.splitlines():
        if not line.startswith("CMETHOD "):
            continue
        parts = line.split()
        if len(parts) >= 2:
            transports[_norm_transport(parts[1])] = True
    if not transports and not result["error"]:
        result["error"] = "the PT binary did not advertise any transport"
    return result


# --------------------------------------------------------------- Tor instance

_PORT_LOCK = threading.Lock()
_RESERVED_PORTS: set[int] = set()


def _free_port() -> int:
    """A free loopback port, reserved process-wide until its instance stops.

    Parallel Tor startups would otherwise race: the kernel can hand the same
    just-closed port to two threads before either Tor process binds it.
    """
    with _PORT_LOCK:
        for _ in range(50):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            if port not in _RESERVED_PORTS:
                _RESERVED_PORTS.add(port)
                return port
    raise TorError("could not allocate a free local port")


def _release_ports(*ports) -> None:
    with _PORT_LOCK:
        for port in ports:
            _RESERVED_PORTS.discard(port)


def _q(value) -> str:
    """Quote a torrc path/value that may contain spaces (plain when it cannot)."""
    text = str(value)
    if "#" in text:
        # Tor treats '#' as a comment even inside quotes: the value would be
        # silently truncated. Fail loudly instead.
        raise TorError(f"torrc values cannot contain '#': {text!r}")
    if not any(ch.isspace() or ch in '"\\' for ch in text):
        return text
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


@dataclass
class TorInstance:
    label: str
    transport: str
    bridge: Bridge | None
    socks_port: int
    control_port: int
    data_dir: Path
    use_bridges: bool = True
    process: subprocess.Popen | None = None
    healthy: bool = False
    failures: int = 0
    next_restart: float = 0.0
    started_at: float = 0.0
    last_error: str | None = None
    _log_fh: BinaryIO | None = field(default=None, repr=False)
    _ports_released: bool = field(default=False, repr=False)

    @property
    def cookie_path(self) -> Path:
        return self.data_dir / "control_auth_cookie"

    @property
    def torrc_path(self) -> Path:
        return self.data_dir / "torrc"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "tor.log"

    @property
    def key(self) -> str:
        # The port is part of the key: a restarted instance gets a fresh
        # requests.Session rather than reusing a proxy for a dead listener.
        return f"{self.label}:{self.socks_port}"

    def _write_torrc(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)
        except OSError:
            pass
        lines = [
            f"DataDirectory {_q(self.data_dir)}",
            f"SocksPort 127.0.0.1:{self.socks_port} ExtendedErrors",
            f"ControlPort 127.0.0.1:{self.control_port}",
            "CookieAuthentication 1",
            # With many workers the default (32) saturates and healthy hosts
            # time out inside the local Tor (see README "Tor settings").
            f"MaxClientCircuitsPending {config.TOR_MAX_CIRCUITS_PENDING}",
            # stdout is redirected to log_path by start(): torrc quoting rules
            # do not apply to a Log file path, so a quoted path is taken literally.
            "Log notice stdout",
        ]
        for name in ("/usr/share/tor/geoip", "/usr/share/tor/geoip6"):
            if os.path.isfile(name):
                key = "GeoIPFile" if not name.endswith("6") else "GeoIPv6File"
                lines.append(f"{key} {_q(name)}")
        if self.use_bridges and self.bridge is not None:
            lines += [
                "UseBridges 1",
                f"ClientTransportPlugin {PT_TRANSPORTS} exec {LYREBIRD}",
                f"Bridge {self.bridge.line}",
            ]
        else:
            lines.append("UseBridges 0")
        tmp = self.torrc_path.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.torrc_path)

    def start(self):
        if not os.path.isfile(TOR_BINARY):
            raise TorError(f"tor binary not found: {TOR_BINARY}")
        self._write_torrc()
        self.started_at = time.time()
        self._log_fh = open(self.log_path, "wb", buffering=0)
        try:
            self.process = subprocess.Popen(
                [TOR_BINARY, "-f", str(self.torrc_path)],
                stdin=subprocess.DEVNULL, stdout=self._log_fh,
                stderr=subprocess.STDOUT, start_new_session=True)
        except BaseException:
            self._log_fh.close()
            self._log_fh = None
            raise

    def _log_text(self, tail: int = 64 * 1024) -> str:
        try:
            with open(self.log_path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - tail))
                return fh.read().decode("utf-8", "replace")
        except OSError:
            return ""

    def log_stats(self) -> dict:
        text = self._log_text().lower()
        return {name: text.count(needle.lower()) for name, needle in LOG_PROBLEMS.items()}

    def _bootstrapped(self) -> bool:
        return re.search(r"Bootstrapped 100%", self._log_text()) is not None

    def wait_bootstrapped(self, timeout: float, stop: threading.Event | None = None) -> bool:
        """Wait until Tor says 100% (or the control port confirms circuits).

        ``stop`` (a threading.Event) aborts within half a second: Ctrl+C during a
        1-2 minute bridged bootstrap must not keep the crawler hanging.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            if ((stop is not None and stop.is_set()) or stop_event.is_set()):
                self.last_error = "stopped"
                return False
            process = self.process  # one read: stop() may clear it from another thread
            if process is None:  # stopped from another thread (pool shutdown)
                self.last_error = "stopped"
                return False
            if process.poll() is not None:
                self.last_error = "tor exited before bootstrapping"
                return False
            if self._bootstrapped():
                return True
            if control_circuits_ready(self.control_port, str(self.cookie_path)):
                return True
            time.sleep(0.5)
        self.last_error = f"bootstrap timeout after {timeout:.0f}s"
        return False

    def ok(self) -> bool:
        process = self.process  # one read: stop() may clear it from another thread
        if process is None or process.poll() is not None:
            return False
        ready = control_circuits_ready(self.control_port, str(self.cookie_path))
        if ready is not None:
            return ready
        return self._bootstrapped()

    def stop(self, cleanup: bool = False):
        process, self.process = self.process, None
        if process is not None and process.poll() is None:
            try:
                os.killpg(os.getpgid(process.pid), 15)
            except OSError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(process.pid), 9)
                except OSError:
                    pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except OSError:
                pass
            self._log_fh = None
        self.healthy = False
        reaped = process is None or process.poll() is not None
        if not reaped and process is not None:
            # It survived SIGKILL: keep its ports reserved rather than hand them
            # to a new instance that would collide with a still-running process.
            # Mark them settled so a second stop() does not release them later.
            self._ports_released = True
            logging.warning("Tor process %s did not exit; its ports stay reserved",
                            process.pid)
        elif not self._ports_released:  # stop() is called twice on a pool shutdown
            self._ports_released = True
            _release_ports(self.socks_port, self.control_port)
        if cleanup and reaped:
            shutil.rmtree(self.data_dir, ignore_errors=True)

    def failure_reason(self) -> str:
        """Short, safe explanation of a failed bootstrap (no bridge lines or hosts).

        Tor's own progress line says where it stalled, which is what tells the
        operator whether the bridge address, the TLS handshake or the
        descriptor lookup is the problem.
        """
        base = clean_text(self.last_error or "did not bootstrap")
        text = self._log_text()
        stalls = re.findall(r"Bootstrapped (\d+)% \(([^)]+)\)", text)
        if stalls:
            percent, tag = stalls[-1]
            return f"{base}; stuck at {percent}% ({tag})"
        if re.search(r"Managed proxy .* terminated", text):
            return f"{base}; pluggable transport exited"
        return base

    def status(self) -> dict:
        return {
            "label": self.label,
            "transport": self.transport,
            "socks_port": self.socks_port,
            "control_port": self.control_port,
            "healthy": bool(self.healthy),
            "failures": self.failures,
            "started_at": self.started_at,
            "last_error": clean_text(self.last_error or "") or None,
        }


# ---------------------------------------------------------------------- doctor

@dataclass
class DoctorReport:
    probe: dict
    results: list[dict]
    selected: list[Bridge]
    problems: list[str]
    configured: list[str]

    @property
    def ok(self) -> bool:
        if self.configured:
            # A bridge config was requested: a working direct connection is not
            # a usable bridged crawl (and the crawl would run without bridges).
            return bool(self.selected)
        # Direct-only check (--tor-check --tor-direct).
        return any(result["status"] == "OK" for result in self.results)


_INSTANCE_IDS = itertools.count(1)


def _new_instance(cfg: BridgeConfig | None, bridge: Bridge | None, *, use_bridges: bool,
                  directory: Path | None = None) -> TorInstance:
    transport = bridge.transport if bridge else "direct"
    label = bridge.label if bridge else "direct"
    # The label comes from a user file: keep it out of path traversal and make
    # every slot unique (a counter, not milliseconds, which two parallel
    # workers can share).
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", label).strip("._") or "instance"
    data_dir = (directory or STATE_DIR) / f"{safe}-{os.getpid()}-{next(_INSTANCE_IDS)}"
    socks_port = _free_port()
    try:
        control_port = _free_port()
    except BaseException:
        _release_ports(socks_port)
        raise
    if bridge is None:
        label = f"direct-{socks_port}"  # several direct instances must stay distinct
    return TorInstance(label, transport, bridge, socks_port, control_port, data_dir,
                       use_bridges=use_bridges)


# What a Tor bootstrap stall usually means, by progress tag.
STALL_ADVICE = {
    "conn": "cannot reach the bridge address: wrong/expired line, firewall or network block",
    "conn_done": "connected, but the bridge/transport never answered: stale line or blocked traffic",
    "conn_done_pt": "the pluggable transport connected, but the bridge never answered: "
                    "check the line is current, or the network drops its traffic",
    "handshake": "TLS handshake failed: a TLS-inspecting proxy often blocks this transport",
    "handshake_done": "bridge handshake failed (stale bridge or blocked transport)",
    "requesting_descriptors": "connected, but no bridge descriptor: stale bridge or HSDir blocked",
    "loading_descriptors": "descriptor lookup failed: bridge may be offline",
    "loading_keys": "consensus keys failed: try another bridge",
    "circuits": "bridge reachable but circuits fail: reduce workers",
}


def _stall_tag(detail: str) -> str | None:
    match = re.search(r"stuck at \d+% \(([^)]+)\)", detail or "")
    return match.group(1) if match else None


def _doctor_result(bridge: Bridge | None, instance: TorInstance, ok: bool,
                   seconds: float, stats: dict) -> dict:
    transport = bridge.transport if bridge else "direct"
    label = bridge.label if bridge else "direct"
    if ok:
        detail = f"bootstrapped {seconds:.1f}s"
        status = "OK"
    else:
        detail = instance.failure_reason()
        status = "FAIL"
    return {"transport": transport, "label": label, "status": status,
            "detail": detail, "seconds": seconds, "stats": stats}


def _check_candidate(cfg: BridgeConfig | None, bridge: Bridge | None, timeout: float,
                     stop: threading.Event | None = None) -> dict:
    """Bootstrap one throwaway instance (direct when ``bridge`` is None)."""
    instance = None
    started = time.monotonic()
    try:
        instance = _new_instance(cfg, bridge, use_bridges=bridge is not None)
        instance.start()
        ok = instance.wait_bootstrapped(timeout, stop=stop)
        if ok:
            ok = instance.ok()
        return _doctor_result(bridge, instance, ok, time.monotonic() - started,
                              instance.log_stats())
    except Exception as e:  # noqa: BLE001 - a broken candidate must not hide the others
        transport = bridge.transport if bridge else "direct"
        label = bridge.label if bridge else "direct"
        detail = type(e).__name__
        if instance is not None:
            instance.last_error = detail
            detail = instance.failure_reason()
        return {"transport": transport, "label": label, "status": "FAIL",
                "detail": detail, "seconds": time.monotonic() - started, "stats": {}}
    finally:
        if instance is not None:
            instance.stop(cleanup=True)


def run_doctor(cfg: BridgeConfig | None, *, timeout: float | None = None,
               include_direct: bool = True) -> DoctorReport:
    """Start a throwaway Tor per bridge and report which transports work.

    Candidates run in parallel: the whole check costs about one bootstrap
    timeout, not one per bridge (a bridged bootstrap easily takes 1-2 min).
    """
    timeout = timeout or (cfg.bootstrap_timeout if cfg else config.TOR_BOOTSTRAP_TIMEOUT)
    probe = probe_transports()
    supported = probe["transports"]
    configured = cfg.transports() if cfg else []

    # One slot per line of the report, in display order.
    plan: list[tuple[Bridge | None, dict | None]] = []
    if include_direct:
        plan.append((None, None))
    for bridge in (cfg.ordered_bridges() if cfg else []):
        if supported and bridge.transport not in supported:
            plan.append((bridge, {
                "transport": bridge.transport, "label": bridge.label, "status": "SKIP",
                "detail": "lyrebird does not advertise this transport",
                "seconds": 0.0, "stats": {},
            }))
        else:
            plan.append((bridge, None))

    results: list[dict | None] = [preset for _, preset in plan]
    runnable = [(index, bridge) for index, (bridge, preset) in enumerate(plan)
                if preset is None]
    if runnable:
        cancel = threading.Event()
        pool = ThreadPoolExecutor(max_workers=min(len(runnable), TOR_CHECK_PARALLEL))
        try:
            futures = {
                pool.submit(_check_candidate, cfg, bridge,
                            min(timeout, 30.0) if bridge is None else timeout, cancel): index
                for index, bridge in runnable
            }
            for future, index in futures.items():
                results[index] = future.result()
        except BaseException:
            cancel.set()  # Ctrl+C: stop the bootstraps instead of waiting them out
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        else:
            pool.shutdown(wait=True)

    final = [r for r in results if r is not None]
    selected = [bridge for (bridge, _), result in zip(plan, results)
                if bridge is not None and result is not None and result["status"] == "OK"]

    problems = []
    if cfg is not None:
        if not selected:
            problems.append("no configured bridge bootstrapped; the crawl cannot use Tor")
        elif len(selected) < 2:
            problems.append("only one working bridge; run with --workers 10-16 "
                            "(bridged circuits are slow) and add a second bridge when possible")
    elif not any(r["status"] == "OK" for r in final):
        problems.append("the direct Tor connection did not bootstrap")
    for result in final:
        stats = result.get("stats") or {}
        errors = sum(stats.get(k, 0) for k in ("cdn_502", "cdn_reset", "cdn_eof"))
        if result["status"] == "OK" and errors:
            problems.append(f"{result['label']}: {errors} CDN reset/502/EOF during the probe")
        if result["status"] == "OK" and stats.get("hsdir"):
            problems.append(f"{result['label']}: HSDir lookups failed "
                            f"({stats['hsdir']} 'No more HSDir')")
        if result["status"] == "FAIL":
            tag = _stall_tag(result.get("detail", ""))
            advice = STALL_ADVICE.get(tag) if tag else None
            if advice:
                problems.append(f"{result['label']}: {advice}")
    if cfg is not None:
        for transport in SUPPORTED_TRANSPORTS:
            if transport in supported and transport not in configured:
                problems.append(f"{transport} is supported by lyrebird but has no bridge "
                                f"line in {cfg.source}")
    if not supported and probe.get("error"):
        problems.append(probe["error"])

    return DoctorReport(probe, final, selected, problems, configured)


def format_doctor_report(report: DoctorReport) -> str:
    probe = report.probe
    version = f" {probe['version']}" if probe.get("version") else ""
    transports = ", ".join(sorted(probe.get("transports") or {}))
    lines = ["Tor transport check"]
    if transports:
        lines.append(f"  binary : {Path(probe['binary']).name}{version} ({transports})")
    else:
        lines.append(f"  binary : {Path(probe['binary']).name}{version} "
                     f"({probe.get('error') or 'no transports advertised'})")
    width = max([len(r["transport"]) for r in report.results] + [6])
    for result in report.results:
        label = result["label"] if result["label"] != result["transport"] else ""
        suffix = f" {label}" if label else ""
        lines.append(f"  {result['transport']:<{width}} : {result['status']:<4}"
                     f"{suffix} ({result['detail']})")
    if report.selected:
        chosen = ", ".join(f"{b.transport}/{b.label}" for b in report.selected)
        lines.append(f"  selected: {chosen}")
    elif any(r["status"] == "OK" for r in report.results):
        lines.append("  selected: direct")
    else:
        lines.append("  selected: none")
    if report.problems:
        lines.append("")
        lines.append("Problems:")
        for problem in report.problems:
            lines.append(f"  WARN  {clean_text(problem)}")
    return "\n".join(lines)


# ------------------------------------------------------------------------ pool

class TorPool:
    """A small set of independent Tor processes used by the crawl workers."""

    def __init__(self, cfg: BridgeConfig | None, count: int | None = None,
                 status_path=None):
        self.cfg = cfg
        self.count = max(1, int(count or (cfg.instances if cfg else config.TOR_INSTANCES)))
        self.bootstrap_timeout = (cfg.bootstrap_timeout if cfg
                                  else config.TOR_BOOTSTRAP_TIMEOUT)
        self.status_path = Path(status_path) if status_path else None
        self.instances: list[TorInstance] = []
        self.problems: list[str] = []
        self.primary: TorInstance | None = None
        self._lock = threading.RLock()
        self._rr = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- lifecycle

    def _boot_instance(self, bridge: Bridge | None,
                       stop: threading.Event | None = None) -> TorInstance | None:
        instance = None
        try:
            instance = _new_instance(self.cfg, bridge, use_bridges=bridge is not None)
            instance.start()
            ok = instance.wait_bootstrapped(self.bootstrap_timeout, stop=stop)
            if ok:
                ok = instance.ok()
        except Exception as e:  # noqa: BLE001
            if instance is None:
                self.problems.append(f"{bridge.label if bridge else 'direct'}: "
                                     f"{type(e).__name__}")
                return None
            instance.last_error = type(e).__name__
            ok = False
        if ok:
            instance.healthy = True
            instance.failures = 0
            return instance
        self.problems.append(f"{bridge.label if bridge else 'direct'}: "
                             f"{instance.last_error or 'did not bootstrap'}")
        instance.stop(cleanup=True)
        return None

    def _start_instances(self, ordered: list[Bridge | None]) -> list[TorInstance]:
        """Bootstrap up to ``count`` instances in parallel, in preference order.

        At most ``count`` bootstraps run at once; when ``count`` bridges are
        ready the remaining workers stop taking new ones. Ctrl+C (the shared
        stop event) cancels the bootstraps within half a second.
        """
        lock = threading.Lock()
        pending = iter(enumerate(ordered))
        found: list[tuple[int, TorInstance]] = []
        cancel = threading.Event()

        def worker():
            while not cancel.is_set():
                with lock:
                    if len(found) >= self.count or cancel.is_set():
                        return
                    try:
                        index, bridge = next(pending)
                    except StopIteration:
                        return
                instance = self._boot_instance(bridge, stop=cancel)
                if instance is not None:
                    with lock:
                        keep = not cancel.is_set()
                        if keep:
                            found.append((index, instance))
                    if not keep:
                        # Cancelled while bootstrapping: never leave it running.
                        instance.stop(cleanup=True)
                        return
                    logging.info("Tor instance %s (%s) ready on SOCKS 127.0.0.1:%d",
                                 instance.label, instance.transport, instance.socks_port)

        threads = [threading.Thread(target=worker, daemon=True)
                   for _ in range(min(self.count, len(ordered)))]
        for thread in threads:
            thread.start()
        try:
            for thread in threads:
                while thread.is_alive():
                    if stop_event.is_set():
                        cancel.set()
                        break
                    thread.join(timeout=0.5)
                if cancel.is_set():
                    break
        finally:
            if stop_event.is_set():
                cancel.set()
            deadline = time.monotonic() + 5
            for thread in threads:
                thread.join(max(0.0, deadline - time.monotonic()))
            if cancel.is_set():
                with lock:
                    leftovers, found = found, []
                for _, instance in leftovers:
                    instance.stop(cleanup=True)
        if cancel.is_set():
            raise TorError("stopped while bootstrapping managed Tor")
        found.sort(key=lambda pair: pair[0])
        chosen = [instance for _, instance in found[:self.count]]
        for _, extra in found[self.count:]:  # two workers can finish together
            extra.stop(cleanup=True)
        return chosen

    def _candidate_bridges(self) -> list[Bridge | None]:
        """Bridges in preference order (or N direct slots), de-duplicated."""
        if self.cfg is None:
            return [None] * self.count
        distinct: list[Bridge | None] = []
        seen: set[str] = set()
        for bridge in self.cfg.ordered_bridges():
            if bridge.line not in seen:
                seen.add(bridge.line)
                distinct.append(bridge)
        if not self.cfg.allow_duplicate_bridges or not distinct:
            return distinct
        if self.count > len(distinct):
            logging.warning("allow_duplicate_bridges: %d instance(s) share %d bridge(s); "
                            "this separates circuits but does not add bridge capacity",
                            self.count, len(distinct))
        # Fill the requested slots by cycling the distinct bridges in order.
        return [distinct[i % len(distinct)] for i in range(self.count)]

    def start(self) -> TorPool:
        ordered = self._candidate_bridges()
        if self.count > len(ordered):
            self.problems.append(f"asked for {self.count} instances but only "
                                 f"{len(ordered)} distinct bridge(s) are configured")
            self.count = len(ordered)
        self.instances = self._start_instances(ordered)
        if not self.instances:
            raise TorError("no managed Tor instance bootstrapped"
                           + (f": {'; '.join(self.problems)}" if self.problems else ""))
        self.primary = self.instances[0]
        if self.status_path is not None:
            self.write_status(self.status_path)
        self._thread = threading.Thread(target=self._health_loop, name="tor-health",
                                        daemon=True)
        self._thread.start()
        atexit.register(self.stop)
        return self

    def stop(self):
        self._stop.set()
        with self._lock:
            instances, self.instances = self.instances, []
        # Kill first: a health thread stuck in wait_bootstrapped returns as
        # soon as its process is cleared, instead of keeping us 120 s.
        for instance in instances:
            instance.stop(cleanup=False)
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None
        for instance in instances:
            instance.stop(cleanup=True)
        self.primary = None
        if self.status_path is not None:
            self.write_status(self.status_path)  # no stale "healthy" after shutdown

    # -- selection

    def pick(self, key=None) -> TorInstance | None:
        with self._lock:
            healthy = [i for i in self.instances if i.healthy]
            if not healthy:
                return None
            if key is not None:
                return healthy[hash(key) % len(healthy)]
            self._rr += 1
            return healthy[self._rr % len(healthy)]

    def healthy_count(self) -> int:
        with self._lock:
            return sum(1 for i in self.instances if i.healthy)

    def any_healthy(self) -> bool:
        with self._lock:
            instances = list(self.instances)
        return any(i.ok() for i in instances)

    def status(self) -> list[dict]:
        with self._lock:
            return [i.status() for i in self.instances]

    def write_status(self, path) -> None:
        payload = {"at": time.time(), "healthy": self.healthy_count(),
                   "instances": self.status(), "problems": list(self.problems)}
        path = Path(path)
        # Unique per writer: the health thread and stop() may write at once.
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass

    # -- health

    def _health_loop(self):
        while not self._stop.wait(config.TOR_HEALTH_INTERVAL):
            for instance in list(self.instances):
                if self._stop.is_set():
                    return
                if instance.ok():
                    instance.healthy = True
                    instance.failures = 0
                    instance.next_restart = 0.0
                    instance.last_error = None
                    continue
                instance.healthy = False
                now = time.time()
                if now < instance.next_restart:
                    continue
                instance.failures += 1  # count attempts, not 30 s health ticks
                logging.warning("Tor instance %s is unhealthy (%s); restarting",
                                instance.label, instance.last_error or "no circuits")
                try:
                    instance.stop(cleanup=False)
                    with self._lock:
                        if self._stop.is_set():
                            return
                        socks_port = _free_port()
                        try:
                            control_port = _free_port()
                        except BaseException:  # never leak the first reservation
                            _release_ports(socks_port)
                            raise
                        instance.socks_port, instance.control_port = socks_port, control_port
                        instance._ports_released = False
                        instance.start()
                    ok = instance.wait_bootstrapped(self.bootstrap_timeout)
                    if self._stop.is_set():
                        instance.stop(cleanup=False)
                        return
                    instance.healthy = bool(ok)
                    if ok:
                        instance.failures = 0
                        instance.next_restart = 0.0
                        instance.last_error = None
                        logging.info("Tor instance %s restarted on SOCKS 127.0.0.1:%d",
                                     instance.label, instance.socks_port)
                    else:
                        instance.last_error = "restart did not bootstrap"
                except Exception as e:  # noqa: BLE001
                    instance.healthy = False
                    instance.last_error = type(e).__name__
                finally:
                    # Back off after the attempt, not before it: the bootstrap
                    # timeout itself can outlast a short delay.
                    if not instance.healthy:
                        instance.next_restart = time.time() + min(
                            600, 30 * 2 ** (max(1, instance.failures) - 1))
            if self.status_path is not None:
                self.write_status(self.status_path)
