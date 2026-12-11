#!/usr/bin/env python3
"""Automated crawl benchmark for DarkCrawl.

Starts from one seed, runs a matrix of configurations on fresh databases and
records throughput, quality and resource use for each point. One command:

    .venv/bin/python tools/bench.py --minutes 60 --out bench-results

Phases (each point runs sequentially, one factor at a time):
  workers   20/40/60/80 against the external Tor daemon, light-only
  prefetch  4/6/8 per worker at the best worker count
  tor       external vs 1/2/3 managed direct instances and circuit caps
  browser   light-only vs light+browser at the current best configuration
  icons     inline icons off vs on (triage every 15 min so hosts get cleared)
  endurance the overall winner for --endurance-minutes

Every run gets a fresh database, a log and a row in results.csv. Runs below
90% success (or stopped by hand / by the hard timeout) are kept but never
selected as the winner. Ctrl+C stops the current crawl cleanly and the matrix.

Note on the icons phase: triage first runs 15 minutes in, so inline icons are
drained only for the last three quarters of that run; it compares on/off with
the same bias.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV_PYTHON = ROOT / ".venv" / "bin" / "python"
PYTHON = VENV_PYTHON if VENV_PYTHON.exists() else Path(sys.executable)
SEED = "http://uhwikitmfsnevzekjiejyyke3v62c6w2m4eqt542wegr4j2auku3owad.onion/"
CLK_TCK = os.sysconf("SC_CLK_TCK")
COOKIE_PATHS = ("/var/lib/tor/control_auth_cookie", "/run/tor/control.authcookie")
STOP = False


# ------------------------------------------------------------------ settings

@dataclass
class Settings:
    workers: int = 40
    prefetch: int = 8
    tor_mode: str = "external"       # external | managed
    instances: int = 1
    circuits: int = 128
    browser: bool = False            # False = --light-only
    icons: bool = False
    triage_every: float = 0.0         # hours
    tor_port: int = 9050             # external daemon
    control_port: int = 9051


@dataclass
class Run:
    name: str
    settings: Settings
    minutes: int


@dataclass
class Result:
    run: str
    seed: str = ""
    minutes: int = 0
    elapsed_min: float = 0.0
    exit: int | None = None
    forced: bool = False
    pages_h: float = 0.0
    attempts_h: float = 0.0
    success: float = 0.0
    attempts: int = 0
    p50: float | None = None
    p90: float | None = None
    errors: dict = field(default_factory=dict)
    peak_rss_mb: float = 0.0
    avg_cpu: float = 0.0
    peak_cpu: float = 0.0
    tor_read: int = 0
    tor_written: int = 0
    db_mb: float = 0.0
    wal_peak_mb: float = 0.0
    sites: int = 0
    links: int = 0
    settings: str = ""
    config: str = ""
    note: str = ""

    def row(self) -> dict:
        out = dict(self.__dict__)
        # No sort_keys: the SQL returns errors by descending count and the
        # summary shows the first one.
        out["errors"] = json.dumps(self.errors)
        # Neutralise spreadsheet formulas in free text, like every other export.
        return {key: ("'" + value if isinstance(value, str)
                      and value.startswith(("=", "+", "-", "@", "\t", "\r")) else value)
                for key, value in out.items()}


def flags_for(settings: Settings) -> list[str]:
    flags = ["--workers", str(settings.workers), "--strategy", "shallow",
             "--max-depth", "10", "--max-per-host", "2000",
             "--max-per-pattern", "50", "--host-cooldown", "1",
             "--color", "never"]
    if not settings.browser:
        flags.append("--light-only")
    if not settings.icons:
        flags.append("--no-inline-icons")
    if settings.tor_mode == "external":
        flags += ["--tor-mode", "external", "--tor-port", str(settings.tor_port)]
    else:
        flags += ["--tor-mode", "managed", "--tor-direct",
                  "--tor-instances", str(settings.instances)]
    if settings.triage_every:
        flags += ["--triage-every", str(settings.triage_every)]
    return flags


def config_for(settings: Settings) -> dict:
    cfg = {"PREFETCH_PER_WORKER": settings.prefetch}
    if settings.tor_mode != "external":
        cfg["TOR_MAX_CIRCUITS_PENDING"] = settings.circuits
    return cfg


# ------------------------------------------------------------------ process tree

def _proc_table() -> dict:
    """pid -> (ppid, cpu ticks, rss bytes, comm) from /proc."""
    table = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            rest = stat.rsplit(") ", 1)[1].split()
            comm = stat[stat.index("(") + 1:stat.rindex(")")]
            ppid, ticks = int(rest[1]), int(rest[11]) + int(rest[12])
            rss = 0
            try:  # PSS: shared pages are not double-counted across processes
                for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
                    if line.startswith("Pss:"):
                        rss = int(line.split()[1]) * 1024
                        break
            except OSError:
                pass
            if not rss:
                for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                    if line.startswith("VmRSS:"):
                        rss = int(line.split()[1]) * 1024
                        break
            table[pid] = (ppid, ticks, rss, comm)
        except (OSError, ValueError, IndexError):
            continue
    return table


def _signal_group(proc, sig) -> None:
    """Signal the child's process group; it may have exited meanwhile."""
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError):
        pass


def _descendants(table: dict, root: int) -> set:
    children: dict = {}
    for pid, (ppid, *_rest) in table.items():
        children.setdefault(ppid, []).append(pid)
    found, todo = set(), [root]
    while todo:
        pid = todo.pop()
        if pid in found:
            continue
        found.add(pid)
        todo.extend(children.get(pid, ()))
    return found


# ------------------------------------------------------------------ Tor traffic

def _read_cookie(paths) -> bytes | None:
    for path in paths:
        try:
            return Path(path).read_bytes()[:64]
        except OSError:
            continue
    return None


def _tor_traffic(endpoints: list) -> dict:
    """port -> (read, written) cumulative bytes, best effort."""
    out = {}
    for port, cookie in endpoints:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
                with sock.makefile("rb") as reader:
                    def command(text):
                        sock.sendall(text.encode() + b"\r\n")
                        lines = []
                        while True:
                            line = reader.readline().decode("ascii", "replace").rstrip("\r\n")
                            lines.append(line)
                            if len(line) >= 4 and line[3] == " ":
                                return lines
                    if not command("AUTHENTICATE " + cookie.hex())[-1].startswith("250"):
                        continue
                    read = written = 0
                    for line in command("GETINFO traffic/read traffic/written"):
                        match = re.match(r"250-(?:traffic/(read|written))=(\d+)", line)
                        if match:
                            if match.group(1) == "read":
                                read = int(match.group(2))
                            else:
                                written = int(match.group(2))
                    out[port] = (read, written)
        except (OSError, ValueError):
            continue
    return out


def _tor_endpoints(mode: str, pid: int | None = None, control_port: int = 9051) -> list:
    """(control port, cookie bytes) for the Tor processes of this run."""
    if mode == "external":
        try:  # reuse the crawler's own cookie logic and configured port
            from darkcrawl.fetch import _read_control_cookie
            port = control_port
            cookie = _read_control_cookie(None)
        except Exception:  # outside the venv: best effort
            port, cookie = control_port, _read_cookie(COOKIE_PATHS)
        return [(port, cookie)] if cookie else []
    endpoints = []
    cache = Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser() / "darkcrawl" / "tor"
    for torrc in cache.glob("*/torrc"):
        if pid is not None and f"-{pid}-" not in torrc.parent.name:
            continue  # another session's instance (or a stale directory)
        try:
            text = torrc.read_text(encoding="utf-8", errors="replace")
            cookie = (torrc.parent / "control_auth_cookie").read_bytes()[:64]
        except OSError:
            continue
        match = re.search(r"^ControlPort 127\.0\.0\.1:(\d+)", text, re.M)
        if match:
            endpoints.append((int(match.group(1)), cookie))
    return endpoints


# ------------------------------------------------------------------ db metrics

def _db_metrics(path: Path) -> dict:
    if not path.exists():
        return {}
    # The crawl has exited: immutable=1 reads a WAL database even when the
    # -shm file is gone (a plain mode=ro open fails there).
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    try:
        try:
            from darkcrawl.codes import State
            from darkcrawl.db import STATE_CODES
            done = STATE_CODES[State.DONE]
        except Exception:  # outside the project: the current schema value
            done = 1
        run_id = conn.execute("SELECT MAX(id) FROM crawl_runs").fetchone()[0]
        where, params = ("WHERE run_id = ?", (run_id,)) if run_id is not None else ("", ())
        run_row = conn.execute("SELECT started_at, finished_at FROM crawl_runs WHERE id = ?",
                               (run_id,)).fetchone() if run_id is not None else None
        crawl_seconds = ((run_row[1] or time.time()) - run_row[0]
                         if run_row and run_row[0] else None)
        attempts, ok = conn.execute(
            f"SELECT COUNT(*), SUM(CASE WHEN error IS NULL THEN 1 ELSE 0 END) "
            f"FROM fetch_attempts {where}", params).fetchone()
        duration_where = (f"{where} AND duration IS NOT NULL" if where
                          else "WHERE duration IS NOT NULL")
        durations = conn.execute(
            f"SELECT COUNT(*) FROM fetch_attempts {duration_where}", params).fetchone()[0]

        def percentile(share):
            if not durations:
                return None
            offset = min(durations - 1, int(durations * share))
            return conn.execute(
                f"SELECT duration FROM fetch_attempts {duration_where} "
                "ORDER BY duration LIMIT 1 OFFSET ?", (*params, offset)).fetchone()[0]

        errors = dict(conn.execute(
            f"SELECT COALESCE(error, 'ok'), COUNT(*) FROM fetch_attempts {where} "
            "GROUP BY 1 ORDER BY 2 DESC LIMIT 12", params))
        p50, p90 = percentile(0.5), percentile(0.9)
        pages = conn.execute("SELECT COUNT(*) FROM frontier WHERE state = ?",
                             (done,)).fetchone()[0]
        sites = conn.execute("SELECT COUNT(*) FROM wiki").fetchone()[0]
        links = conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]
    finally:
        conn.close()
    file_bytes = path.stat().st_size
    return {"attempts": attempts or 0, "ok": ok or 0, "durations": durations,
            "p50": p50, "p90": p90, "errors": errors,
            "pages": pages, "sites": sites, "links": links,
            "crawl_seconds": crawl_seconds, "db_mb": file_bytes / 1e6}


# ------------------------------------------------------------------ one run

def _write_config(path: Path, config: dict) -> Path | None:
    if not config:
        return None
    path.write_text("".join(f"{k} = {v}\n" for k, v in config.items()), encoding="utf-8")
    return path


def _same_run(stored: Result, run: Run, seed: str) -> bool:
    return (stored.seed == seed and stored.minutes == run.minutes
            and stored.settings == json.dumps(run.settings.__dict__, sort_keys=True))


def run_one(run: Run, args, results: dict) -> None:
    if run.name in results and not args.force:
        if _same_run(results[run.name], run, args.seed):
            print(f"[skip] {run.name}: already in results")
            return
        print(f"[rerun] {run.name}: stored row was a different seed/minutes/settings")
    db_path = args.out / "dbs" / f"{run.name}.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if args.keep_dbs and db_path.exists():  # do not lose the previous run's DB
        db_path.replace(db_path.with_suffix(".prev.sqlite"))
    for suffix in ("", "-wal", "-shm"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)
    config_path = _write_config(args.out / "configs" / f"{run.name}.toml", config_for(run.settings))
    cmd = [str(PYTHON), "-m", "darkcrawl", "-p", str(db_path), "-t", args.seed,
           "--max-hours", str(run.minutes / 60.0), *flags_for(run.settings)]
    if config_path is not None:
        cmd += ["--config", str(config_path)]
    log_path = args.out / "logs" / f"{run.name}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"\n[run] {run.name} ({run.minutes} min) · {run.settings}")
    print("      " + " ".join(cmd))
    if args.dry_run:
        return

    result = Result(run=run.name, seed=args.seed, minutes=run.minutes,
                    settings=json.dumps(run.settings.__dict__, sort_keys=True),
                    config=json.dumps(config_for(run.settings), sort_keys=True))
    started = time.monotonic()
    hard_stop = False
    hard_deadline = None
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True)
        first_ticks = last_ticks = None
        first_at = last_sample = started
        peak_rss = peak_cpu = 0.0
        traffic_previous: dict = {}
        traffic_total: dict = {}
        last_traffic = 0.0
        wal_peak = 0.0
        try:
            while proc.poll() is None and not STOP:
                now = time.monotonic()
                table = _proc_table()
                pids = _descendants(table, proc.pid)
                if run.settings.tor_mode == "external":
                    pids |= {pid for pid, entry in table.items() if entry[3] == "tor"}
                ticks = sum(table[p][1] for p in pids if p in table)
                rss = sum(table[p][2] for p in pids if p in table) / 1e6
                peak_rss = max(peak_rss, rss)
                if first_ticks is None:
                    first_ticks, first_at = ticks, now
                if last_ticks is not None and now > last_sample:
                    share = max(0, ticks - last_ticks) / CLK_TCK / (now - last_sample)
                    peak_cpu = max(peak_cpu, share * 100)
                last_ticks, last_sample = ticks, now
                if now - last_traffic >= 30:
                    endpoints = _tor_endpoints(run.settings.tor_mode, proc.pid,
                                               run.settings.control_port)
                    for port, (rd, wr) in _tor_traffic(endpoints).items():
                        previous = traffic_previous.get(port)
                        if previous is None:
                            # External daemon: ignore its lifetime counters.
                            # A managed instance started with this run: count it.
                            traffic_total[port] = ((0, 0) if run.settings.tor_mode == "external"
                                                   else (rd, wr))
                        else:
                            # Accumulate deltas so a restart (counter reset) does not
                            # make the total collapse.
                            lost = traffic_total.get(port, (0, 0))
                            traffic_total[port] = (
                                lost[0] + (rd - previous[0] if rd >= previous[0] else rd),
                                lost[1] + (wr - previous[1] if wr >= previous[1] else wr))
                        traffic_previous[port] = (rd, wr)
                    last_traffic = now
                wal = db_path.with_name(db_path.name + "-wal")
                if wal.exists():
                    wal_peak = max(wal_peak, wal.stat().st_size / 1e6)
                if now - started > run.minutes * 60 + 600 and not hard_stop:  # hard stop
                    hard_stop = True
                    hard_deadline = now + 120
                    _signal_group(proc, signal.SIGINT)  # once: a second forces quit
                elif hard_deadline is not None and now > hard_deadline:
                    _signal_group(proc, signal.SIGKILL)
                    hard_deadline = None
                time.sleep(args.sample)
        except BaseException:
            _signal_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
            raise
        if proc.poll() is None:
            hard_stop = True
            _signal_group(proc, signal.SIGINT)
            try:
                proc.wait(timeout=120)
            except subprocess.TimeoutExpired:
                _signal_group(proc, signal.SIGKILL)
                proc.wait(timeout=30)
        result.exit = proc.returncode
        result.forced = hard_stop or STOP
        elapsed = max(1e-6, time.monotonic() - started)
        result.elapsed_min = round(elapsed / 60, 1)
        if first_ticks is not None and last_ticks is not None:
            window = max(1e-6, time.monotonic() - first_at)
            result.avg_cpu = (last_ticks - first_ticks) / CLK_TCK / window * 100
    result.peak_cpu, result.peak_rss_mb = peak_cpu, peak_rss
    result.tor_read = sum(v[0] for v in traffic_total.values())
    result.tor_written = sum(v[1] for v in traffic_total.values())
    try:
        metrics = _db_metrics(db_path)
    except (sqlite3.Error, OSError) as e:
        metrics = {}
        result.note = f"metrics failed: {type(e).__name__}: {e}"
    # Charge crawl time, not Tor bootstrap/shutdown: they differ per Tor mode.
    hours = max(1e-6, (metrics.get("crawl_seconds") or elapsed) / 3600)
    result.pages_h = round(metrics.get("pages", 0) / hours, 1)
    result.attempts_h = round(metrics.get("attempts", 0) / hours, 1)
    attempts = metrics.get("attempts", 0)
    result.attempts = attempts
    result.success = round(metrics.get("ok", 0) / attempts, 4) if attempts else 0.0
    result.p50, result.p90 = metrics.get("p50"), metrics.get("p90")
    result.errors = metrics.get("errors", {})
    result.db_mb, result.wal_peak_mb = metrics.get("db_mb", 0), wal_peak
    result.sites, result.links = metrics.get("sites", 0), metrics.get("links", 0)
    results[run.name] = result
    print(f"[done] {run.name}: {result.pages_h} pages/h · {result.success:.1%} success · "
          f"p90 {result.p90}s · peak {result.peak_rss_mb:.0f} MB / {result.peak_cpu:.0f}% CPU")
    if not args.keep_dbs:
        for suffix in ("", "-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)
    _write_results(args.out / "results.csv", results)


# ------------------------------------------------------------------ phases

def _best(runs: list[Run], results: dict, fallback: Run) -> Run:
    """Best healthy run of a phase, or the incoming configuration."""
    scored = [r for r in runs if r.name in results]
    healthy = [r for r in scored
               if results[r.name].success >= 0.9 and results[r.name].exit == 0
               and not results[r.name].forced]
    if healthy:
        return max(healthy, key=lambda r: results[r.name].pages_h)
    if scored:
        print(f"[warn] no healthy run in this phase; keeping {fallback.name}")
    return fallback


def _check_broken(run: Run, results: dict, first: bool) -> bool:
    """True when the very first run produced nothing: the setup is broken."""
    result = results.get(run.name)
    if first and result is not None and result.exit not in (0, 130) and result.attempts == 0:
        print(f"[abort] {run.name} exited {result.exit} with no attempts: "
              "check the seed, Tor and the flags", file=sys.stderr)
        return True
    return False


def _unique(runs: list[Run], previous: Settings) -> list[Run]:
    """Drop points identical to the incoming configuration or to each other."""
    seen = {tuple(sorted(previous.__dict__.items()))}
    out = []
    for run in runs:
        key = tuple(sorted(run.settings.__dict__.items()))
        if key not in seen:
            seen.add(key)
            out.append(run)
    return out or runs


def _phase(name: str, runs: list[Run], args, results: dict, fallback: Run) -> Run:
    global STOP
    print(f"\n===== phase {name}: {len(runs)} run(s) =====")
    matrix_first = not results
    first = True  # each phase aborts on its first broken run
    for run in runs:
        if STOP:
            break
        run_one(run, args, results)
        if _check_broken(run, results, first):
            if matrix_first:  # nothing works at all: stop the whole matrix
                STOP = True
            break
        first = False
    best = _best(runs, results, fallback)
    print(f"===== phase {name}: best = {best.name} =====")
    return best


def _winner(results: dict, seed: str, minutes: int) -> Settings | None:
    healthy = [r for r in results.values()
               if r.exit == 0 and not r.forced and r.success >= 0.9
               and r.seed == seed and r.minutes == minutes]
    if not healthy:
        return None
    return Settings(**json.loads(max(healthy, key=lambda r: r.pages_h).settings))


def _matrix(args) -> None:
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "configs").mkdir(exist_ok=True)
    (args.out / "logs").mkdir(exist_ok=True)
    results = _load_results(args.out / "results.csv") if args.resume else {}
    minutes = args.minutes
    base = Settings(tor_port=args.tor_port, control_port=args.tor_control_port)
    try:
        if "workers" in args.phases:
            points = (20, 40, 60, 80) if not args.quick else (20, 40, 60)
            runs = _unique([Run(f"workers-{w}", Settings(**{**base.__dict__, "workers": w}), minutes)
                    for w in points], base)
            base = _phase("workers", runs, args, results, Run("base", base, minutes)).settings

        if "prefetch" in args.phases:
            runs = _unique([Run(f"prefetch-{p}", Settings(**{**base.__dict__, "prefetch": p}), minutes)
                    for p in ((4, 6, 8) if not args.quick else (4, 8))], base)
            base = _phase("prefetch", runs, args, results, Run("base", base, minutes)).settings

        if "tor" in args.phases:
            variants = [("external", 1, 128), ("managed", 1, 128), ("managed", 2, 128),
                        ("managed", 2, 256), ("managed", 3, 128)]
            if args.quick:
                variants = variants[:3]
            runs = _unique([Run(f"tor-{mode}-{n}inst-{circ}",
                        Settings(**{**base.__dict__, "tor_mode": mode, "instances": n,
                                    "circuits": circ}), minutes)
                    for mode, n, circ in variants], base)
            base = _phase("tor", runs, args, results, Run("base", base, minutes)).settings

        if "browser" in args.phases:
            runs = _unique([Run("browser-off", Settings(**{**base.__dict__, "browser": False}), minutes),
                            Run("browser-on", Settings(**{**base.__dict__, "browser": True}), minutes)], base)
            _phase("browser", runs, args, results, Run("base", base, minutes))  # isolated on purpose

        if "icons" in args.phases:
            common = {**base.__dict__, "triage_every": 0.25}
            runs = _unique([Run("icons-off", Settings(**{**common, "icons": False}), minutes),
                            Run("icons-on", Settings(**{**common, "icons": True}), minutes)], base)
            _phase("icons", runs, args, results, Run("base", base, minutes))  # isolated on purpose

        if "endurance" in args.phases and not args.quick:
            winner = _winner(results, args.seed, args.minutes) or base
            _phase("endurance", [Run("endurance", winner, args.endurance_minutes)],
                   args, results, Run("base", winner, args.endurance_minutes))
    finally:
        _write_summary(args.out / "summary.md", results)


# ------------------------------------------------------------------ output

RESULT_FIELDS = list(Result("x").row())


def _write_results(path: Path, results: dict) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=RESULT_FIELDS)
        writer.writeheader()
        for result in results.values():
            writer.writerow(result.row())
    os.replace(tmp, path)  # a kill mid-write must not lose the resume history


def _load_results(path: Path) -> dict:
    if not path.exists():
        return {}
    ints = {"minutes", "tor_read", "tor_written", "sites", "links", "attempts"}
    floats = {"pages_h", "attempts_h", "success", "peak_rss_mb", "avg_cpu", "peak_cpu",
              "db_mb", "wal_peak_mb", "elapsed_min"}
    out = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            result = Result(run=row["run"])
            for key, value in row.items():
                if key == "errors":
                    result.errors = json.loads(value or "{}")
                elif key in ints:
                    setattr(result, key, int(value or 0))
                elif key in floats:
                    setattr(result, key, float(value or 0))
                elif key in ("p50", "p90"):
                    setattr(result, key, float(value) if value else None)
                elif key == "exit":
                    result.exit = int(value) if value else None
                elif key == "forced":
                    result.forced = value == "True"
                elif hasattr(result, key):
                    setattr(result, key, value)
            out[result.run] = result
    return out


def _fmt(value) -> str:
    return "—" if value is None else str(value)


def _write_summary(path: Path, results: dict) -> None:
    lines = ["# DarkCrawl benchmark", "",
             "| run | exit | min | pages/h | success | p50 | p90 | peak RSS | avg CPU | peak CPU | DB | WAL peak | Tor read | Tor written | note |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
    for result in results.values():
        top_error = next(iter(result.errors), "")
        note = result.note or top_error
        lines.append(
            f"| {result.run} | {_fmt(result.exit)} | {result.elapsed_min} | {result.pages_h} | "
            f"{result.success:.1%} | {_fmt(result.p50)} | {_fmt(result.p90)} | "
            f"{result.peak_rss_mb:.0f} MB | {result.avg_cpu:.0f}% | {result.peak_cpu:.0f}% | "
            f"{result.db_mb:.0f} MB | {result.wal_peak_mb:.0f} MB | "
            f"{result.tor_read / 1e6:.0f} MB | {result.tor_written / 1e6:.0f} MB | {note} |")
    lines += ["", "A run is a winner only when it exited cleanly, was not stopped by hand "
                  "or by the hard timeout, and reached at least 90% success."]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ------------------------------------------------------------------ main

def _positive_int(text: str) -> int:
    value = int(text)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def _positive_float(text: str) -> float:
    value = float(text)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive number")
    return value


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--seed", default=SEED, help=f"starting URL (default: {SEED})")
    parser.add_argument("--out", type=Path, default=ROOT / "bench-results",
                        help="results directory (default: bench-results/)")
    parser.add_argument("--minutes", type=_positive_int, default=60,
                        help="minutes per point (default 60)")
    parser.add_argument("--endurance-minutes", type=_positive_int, default=240,
                        help="length of the final endurance run (default 240)")
    parser.add_argument("--phases", default="workers,prefetch,tor,browser,icons,endurance",
                        help="comma-separated phases to run")
    parser.add_argument("--sample", type=_positive_float, default=5.0,
                        help="sampling interval (s)")
    parser.add_argument("--tor-port", type=int, default=9050,
                        help="external Tor SOCKS port (default 9050)")
    parser.add_argument("--tor-control-port", type=int, default=9051,
                        help="external Tor control port (default 9051)")
    parser.add_argument("--quick", action="store_true", help="fewer points")
    parser.add_argument("--dry-run", action="store_true", help="print commands only")
    parser.add_argument("--resume", action="store_true", help="skip runs already in results.csv")
    parser.add_argument("--force", action="store_true", help="re-run even with --resume")
    parser.add_argument("--keep-dbs", action="store_true", help="keep each run's database")
    args = parser.parse_args(argv)
    args.phases = {p.strip() for p in args.phases.split(",") if p.strip()}
    known = {"workers", "prefetch", "tor", "browser", "icons", "endurance"}
    unknown = args.phases - known
    if unknown:
        parser.error(f"unknown phase(s): {', '.join(sorted(unknown))} "
                     f"(known: {', '.join(sorted(known))})")

    def on_stop(_signum, _frame):
        global STOP
        STOP = True
        print("\nStop requested: finishing the current run...")
    signal.signal(signal.SIGINT, on_stop)

    if not PYTHON.exists():
        print(f"missing Python interpreter: {PYTHON}", file=sys.stderr)
        return 2
    _matrix(args)
    print(f"\nResults in {args.out}/results.csv and {args.out}/summary.md")
    return 130 if STOP else 0


if __name__ == "__main__":
    raise SystemExit(main())
