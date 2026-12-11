# cli.py
"""Command-line interface for DarkCrawl v3."""
import argparse
import logging
import signal
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from . import __version__, config
from . import analyst as analyst_db
from .browser import quit_driver
from .categorize import CATEGORIES, categorize
from .console import emit
from .console import setup_logging as setup_console_logging
from .crawler import crawl, ensure_tor, reference_hosts
from .db import Database
from .exporters import (
    export_analysis,
    export_captchas,
    export_clones,
    export_dynamic,
    export_gexf,
    export_graphml,
    export_html,
    export_json,
    export_langs,
    export_maltego,
    export_pages,
    export_pages_csv,
    export_timeline,
    export_tree,
    print_stats,
    snapshot_exports,
)
from .fetch import make_session
from .runtime import request_stop, stop_event
from .seed_search import default_engines_file, load_engines, run_seeder, state_path_for
from .urls import parse_seed

EXPORT_FLAGS = (
    "export_gexf", "export_graphml", "export_json", "export_pages",
    "export_maltego", "export_tree", "export_timeline", "export_pages_csv",
    "export_dynamic", "export_html", "export_captchas", "export_clones",
    "export_langs", "export_analysis",
)
# Host-graph file exports that honour --graph-top / --graph-min-weight.
FILTERABLE_EXPORTS = {"export_gexf", "export_graphml", "export_json", "export_dynamic"}
EXPORTERS: dict[str, Callable[..., object]] = {
    "export_gexf": export_gexf, "export_graphml": export_graphml,
    "export_json": export_json, "export_pages": export_pages,
    "export_maltego": export_maltego, "export_tree": export_tree,
    "export_timeline": export_timeline, "export_pages_csv": export_pages_csv,
    "export_dynamic": export_dynamic, "export_html": export_html,
    "export_captchas": export_captchas, "export_clones": export_clones,
    "export_langs": export_langs, "export_analysis": export_analysis,
}


def _parse_when(text: str) -> float:
    """Parse a local timestamp like '2026-11-25 21:15' into epoch seconds."""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(
        f"invalid timestamp {text!r}; use 'YYYY-MM-DD HH:MM' (local time)")


# Flags that only configure the seeder / invocation itself: if nothing else
# differs from the defaults, --search-seeds runs standalone (seed and exit).
_SEED_ONLY_FLAGS = {"search_seeds", "search_seeds_full", "search_seeds_max_pages",
                    "search_seeds_max_new", "search_engines", "path", "analyst_db",
                    "debug", "quiet", "color", "config",
                    # Tor settings configure the invocation, not the crawl intent:
                    # seeding with --tor-mode managed must still exit after seeding.
                    "tor_port", "tor_mode", "tor_config", "tor_instances", "tor_direct"}


def _wants_crawl(args) -> bool:
    """True when any flag besides the seeder's own differs from the defaults
    (targets, --workers, --strategy, --max-depth, --triage-every, ...)."""
    base = parse_args([])
    return any(getattr(args, k) != getattr(base, k)
               for k in vars(args) if k not in _SEED_ONLY_FLAGS)


def parse_args(argv: list | None = None):
    # The settings file must be applied before the defaults below are read.
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", metavar="FILE")
    early, _ = pre.parse_known_args(argv)
    if early.config:
        try:
            config.load_overrides(early.config)
        except (OSError, ValueError) as e:  # tomllib.TOMLDecodeError is a ValueError
            print(f"Invalid settings file: {e}", file=sys.stderr)
            raise SystemExit(2)
    parser = argparse.ArgumentParser(
        description="Crawl .onion sites over Tor and index them in SQLite."
    )
    parser.add_argument("--config", metavar="FILE",
                        help="TOML file overriding the numeric tunables of darkcrawl/config.py "
                             "(see config.example.toml).")
    parser.add_argument("-t", "--targets", nargs="+", default=[],
                        help="Starting URLs. Optional when resuming pending URLs from the database "
                             "or when only exporting.")
    parser.add_argument("-p", "--path", default=config.DEFAULT_DB,
                        help=f"Path to the database (default: {config.DEFAULT_DB}).")
    parser.add_argument("--max-hours", type=float, default=0,
                        help="Stop after this many hours (0 = no time limit).")
    parser.add_argument("--max-per-host", type=int, default=config.MAX_PER_HOST,
                        help=f"Max pages stored per host (0 = no limit, "
                             f"default {config.MAX_PER_HOST}). Failures are not counted.")
    parser.add_argument("--max-depth", type=int, default=config.MAX_DEPTH,
                        help=f"Max link depth (0 = unlimited, default {config.MAX_DEPTH}).")
    parser.add_argument("--max-per-pattern", type=int, default=config.MAX_PER_PATTERN,
                        help=f"Max queued pages per templated path family "
                             f"(0 = unlimited, default {config.MAX_PER_PATTERN}).")
    parser.add_argument("--recrawl-days", type=int, default=30,
                        help="Skip pages crawled within this many days.")
    parser.add_argument("--strategy", choices=("shallow", "site-first", "popular", "wiki"),
                        default="shallow",
                        help="Frontier ordering (default: shallow). site-first discovers "
                             "new hosts sooner; popular follows well-linked pages; wiki follows "
                             "link lists and wiki/directory hosts by how many unfetched hosts they "
                             "link to (needs --categorize).")
    tier = parser.add_mutually_exclusive_group()
    tier.add_argument("--no-light", action="store_true",
                      help="Disable the fast requests pass and always use Selenium.")
    tier.add_argument("--light-only", action="store_true",
                      help="Never launch Selenium; use only the fast requests pass. "
                           "Pages that would need a browser are stored as-is or marked failed.")
    parser.add_argument("--workers", type=int, default=1,
                        help="Parallel light fetches (default: 1). The browser runs in its own "
                             "thread, one page at a time.")
    parser.add_argument("--host-cooldown", type=float, default=1.0,
                        help="Minimum seconds between requests to the same host (default: 1).")
    parser.add_argument("--tor-port", type=int, default=config.TOR_SOCKS_PORT,
                        help=f"Local Tor SOCKS port (default: {config.TOR_SOCKS_PORT}, the system "
                             "tor daemon; Tor Browser uses 9150). Also settable via "
                             "DARKCRAWL_TOR_PORT.")
    parser.add_argument("--tor-mode", choices=("external", "managed", "auto"), default="auto",
                        help="external: use the daemon on --tor-port. managed: start Tor "
                             "instances from --tor-config. auto (default): use the external "
                             "daemon when it is healthy, else start managed instances.")
    parser.add_argument("--tor-config", metavar="FILE", default=None,
                        help="Bridge TOML for managed Tor (default: tor_bridges.toml next to "
                             "the database, then the current directory). See "
                             "tor_bridges.example.toml.")
    parser.add_argument("--tor-instances", type=int, default=None, metavar="N",
                        help="Managed Tor processes to start (default: the bridge file's "
                             "instances value, else TOR_INSTANCES = 2). Each instance needs "
                             "a distinct bridge.")
    parser.add_argument("--tor-direct", action="store_true",
                        help="With managed Tor (or auto, where it forces managed): start direct Tor "
                             "instances (no bridges) instead of reading --tor-config. "
                             "Useful to benchmark several Tor processes.")
    parser.add_argument("--tor-check", action="store_true",
                        help="Probe the pluggable transports and bootstrap each configured "
                             "bridge, print a report and exit (no crawl).")
    parser.add_argument("--browser-sandbox", choices=("auto", "on", "off"), default="auto",
                        help="Run the browser tier inside a bubblewrap sandbox that hides your "
                             "files, other processes and the session bus from crawled pages. "
                             "auto (default): when bwrap is installed; on: required; off: never.")
    parser.add_argument("--retry-failed", action="store_true",
                        help="Requeue pages marked failed before the crawl.")
    parser.add_argument("--retry-failed-since", metavar="WHEN", type=_parse_when,
                        default=None,
                        help="Requeue only pages failed at/after this local time "
                             "('YYYY-MM-DD HH:MM'). Scoped outage recovery: pages "
                             "failed outside the window stay failed.")
    parser.add_argument("--retry-failed-until", metavar="WHEN", type=_parse_when,
                        default=None,
                        help="Requeue only pages failed at/before this local time "
                             "(default: now). Pair with --retry-failed-since.")
    parser.add_argument("--refresh-roots", type=int, nargs="?", const=0, default=None, metavar="N",
                        help="Requeue the homepage of crawled hosts that have no excerpt yet "
                             "(crawled before excerpts / identifiers / redirect links existed), "
                             "most linked first; N limits how many (default: all).")
    parser.add_argument("--refresh-langs", type=int, nargs="?", const=0, default=None, metavar="N",
                        help="Requeue the homepage of hosts with a stored language so the raw "
                             "<html lang> declaration is collected again (older rows hold "
                             "normalised values); N limits how many (default: all).")
    parser.add_argument("--search-seeds", metavar="WHAT", default=None,
                        help="Seed the frontier from onion search engines: 'letters' (query "
                             "a-z) or a comma-separated list of terms. Result pages are fetched "
                             "light-only and NOT stored; new onions are queued as depth-0 seeds "
                             "parented to the engine homepage. With no other crawl options "
                             "this runs once and exits; combine with --workers/--strategy/etc. "
                             "to seed and then crawl.")
    parser.add_argument("--search-seeds-full", action="store_true",
                        help="With --search-seeds letters: paginate each letter up to "
                             "--search-seeds-max-pages instead of reading only page 1.")
    parser.add_argument("--search-seeds-max-pages", type=int, default=config.SEED_MAX_PAGES,
                        help="Result pages read per query (default: %(default)s).")
    parser.add_argument("--search-seeds-max-new", type=int, default=config.SEED_MAX_NEW,
                        help="Cap of new hosts queued per query (default: %(default)s).")
    parser.add_argument("--search-seeds-every", type=float, default=0.0, metavar="HOURS",
                        help="While crawling, run a quick seed pass (page 1 of each letter) "
                             "every N hours.")
    parser.add_argument("--search-engines", metavar="FILE", default=None,
                        help="TOML file with the onion search engines (default: "
                             "search_engines.toml next to the database if present, else the "
                             "packaged search_engines.example.toml).")
    parser.add_argument("--retry-network-failures", action="store_true",
                        help="Requeue pages marked failed after a network-level error "
                             "(timeout, unreachable) and lift their hosts' backoff. Use once "
                             "after upgrading: a single timeout used to mark a host down.")
    parser.add_argument("--retry-captcha", action="store_true",
                        help="Requeue pages flagged as CAPTCHA challenges before the crawl.")
    parser.add_argument("--no-captcha-detection", action="store_true",
                        help="Disable CAPTCHA detection (e.g. if a site triggers false positives).")
    parser.add_argument("--stats", action="store_true", help="Print a database summary.")
    parser.add_argument("--analyst-db", metavar="PATH", default=None,
                        help="Analyst data: labels, watchlists, alerts "
                             "(default: analyst.sqlite next to the database).")
    parser.add_argument("--watch", action="append", default=[], metavar="KIND:VALUE",
                        help="Add a watch (repeatable): host:<onion>, identifier:<wallet/key/"
                             "contact>, keyword:<text>, operator:<onion>. Alerts appear after "
                             "--triage and in the web explorer.")
    parser.add_argument("--alerts", action="store_true", help="Print open watchlist alerts.")
    parser.add_argument("--report", metavar="ONION",
                        help="Write a self-contained HTML case report about a host (see -o).")
    parser.add_argument("--report-scope", choices=("host", "operator"), default="host",
                        help="Report on the host only, or on its whole operator cluster.")
    parser.add_argument("-o", "--output", metavar="PATH", help="Output file for --report.")
    parser.add_argument("--enrich-wallets", metavar="HOST:PORT",
                        help="Look up Bitcoin addresses (balance, transactions) on a LOCAL "
                             "Electrum server (electrs / Fulcrum on your own node).")
    parser.add_argument("--allow-remote-electrum", action="store_true",
                        help="Allow a non-loopback Electrum server (reveals the wallets you "
                             "investigate to its operator).")
    parser.add_argument("--watch-recheck", type=float, default=3.0, metavar="HOURS",
                        help="While crawling, re-fetch watched homepages this often (0 = never).")
    parser.add_argument("--triage-every", type=float, default=0.0, metavar="HOURS",
                        help="While crawling, run --triage every N hours (0 = never).")
    parser.add_argument("--categorize", "--triage", action="store_true", dest="categorize",
                        help="Triage run: host categories (titles, homepage excerpts, "
                             "inbound anchors, URL paths, redirects, mirrors, neighbours), "
                             "mirror families, operator clusters (shared wallets / PGP keys "
                             "/ contacts) and phishing suspects. Local; safe while crawling.")

    parser.add_argument("--compact", action="store_true",
                        help="Report what the one-time compaction of the database would change "
                             "(dry run). Add --apply to do it: a backup is kept first, and it "
                             "refuses to run while a crawl is holding the database.")
    parser.add_argument("--apply", action="store_true", help="With --compact: apply the changes.")
    parser.add_argument("--icons", action="store_true",
                        help="Backfill: download the pending site icons now (after triage: "
                             "hosts flagged csam_suspected are never fetched). The crawl "
                             "also fetches icons inline; see --no-inline-icons. Needs Tor.")
    parser.add_argument("--no-inline-icons", action="store_true",
                        help="Do not fetch site icons inline during the crawl "
                             "(ICON_INLINE_SECONDS=0); use --icons only.")
    parser.add_argument("--icons-workers", type=int, default=4, metavar="N",
                        help="Parallel icon downloads (default 4).")
    parser.add_argument("--icons-limit", type=int, default=0, metavar="N",
                        help="Download at most N icons this run (0 = all pending).")
    parser.add_argument("--export-gexf", metavar="PATH",
                        help="Write the styled host graph as GEXF (for Gephi).")
    parser.add_argument("--export-graphml", metavar="PATH",
                        help="Write the host graph as GraphML.")
    parser.add_argument("--export-json", metavar="PATH",
                        help="Write the host graph as node-link JSON.")
    parser.add_argument("--export-pages", metavar="PATH",
                        help="Write the page-level graph with link provenance as GEXF.")
    parser.add_argument("--export-maltego", metavar="PATH",
                        help="Write host edges as CSV (for Maltego).")
    parser.add_argument("--export-tree", metavar="PATH",
                        help="Write the discovery tree as CSV.")
    parser.add_argument("--export-timeline", metavar="PATH",
                        help="Write host edges with first/last seen timestamps as CSV.")
    parser.add_argument("--export-pages-csv", metavar="PATH",
                        help="Write every page (url, site, title, depth, state) as CSV.")
    parser.add_argument("--export-dynamic", metavar="PATH",
                        help="Write a time-enabled GEXF with edge spells (Gephi timeline).")
    parser.add_argument("--export-html", metavar="PATH",
                        help="Write a self-contained offline HTML graph.")
    parser.add_argument("--export-captchas", metavar="PATH",
                        help="Write detected challenges (site, kind, count) as CSV.")
    parser.add_argument("--export-clones", metavar="PATH",
                        help="Write potential clone/mirror clusters (identical content hash) as CSV.")
    parser.add_argument("--export-langs", metavar="PATH",
                        help="Write the primary-language distribution across hosts as CSV.")
    parser.add_argument("--export-analysis", metavar="PATH",
                        help="Write a graph analysis report (JSON, or CSV if *.csv): "
                             "summary stats, top hubs by PageRank, Louvain communities, "
                             "bridges, k-core, degree distribution. Uses igraph when "
                             "available.")
    parser.add_argument("--graph-top", type=int, default=0, metavar="N",
                        help="GEXF/GraphML/JSON/dynamic exports: keep only the N largest "
                             "hosts (0 = all). Desktop tools such as yEd run out of "
                             "memory on the full graph; try 2000-5000.")
    parser.add_argument("--graph-min-weight", type=int, default=1, metavar="W",
                        help="Same exports: drop host links backed by fewer than W page "
                             "links, then hosts left unlinked (default 1 = keep all).")
    parser.add_argument("--snapshot-dir", metavar="DIR",
                        help="Also keep timestamped copies of every export in DIR, "
                             "with a DIR/latest/ link directory.")

    parser.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                        help="Colourise console output (default: auto, only on a TTY). "
                             "Also controlled by NO_COLOR / FORCE_COLOR.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("-d", "--debug", action="store_true", help="Debug output.")
    group.add_argument("-q", "--quiet", action="store_true", help="Errors only.")

    args = parser.parse_args(argv)
    if args.retry_failed and (args.retry_failed_since is not None
                              or args.retry_failed_until is not None):
        parser.error("--retry-failed cannot be combined with "
                     "--retry-failed-since/--retry-failed-until")
    return args


def setup_logging(debug: bool, quiet: bool, color: str = "auto"):
    setup_console_logging(debug, quiet, color=color)


def _apply_retries(db: Database, args) -> None:
    """Requeue pages before the crawl, as requested by the --retry-* flags."""
    if args.retry_failed_since is not None or args.retry_failed_until is not None:
        since = args.retry_failed_since if args.retry_failed_since is not None else 0.0
        until = args.retry_failed_until if args.retry_failed_until is not None else time.time()
        requeued = db.retry_failed_between(since, until)
        db.commit()
        logging.info("Requeued %d page(s) failed between %s and %s.", requeued,
                     datetime.fromtimestamp(since), datetime.fromtimestamp(until))
    elif args.retry_failed:
        requeued = db.retry_failed()
        db.commit()
        logging.info("Requeued %d failed page(s).", requeued)
    if args.refresh_roots is not None:
        n = db.refresh_roots(args.refresh_roots)
        db.commit()
        logging.info("Requeued %d homepage(s) for a refresh.", n)
    if args.refresh_langs is not None:
        n = db.refresh_langs(args.refresh_langs)
        db.commit()
        logging.info("Requeued %d homepage(s) to refresh their language.", n)
    if args.retry_network_failures:
        requeued = db.retry_network_failures(
            config.NETWORK_ERRORS | config.TRANSIENT_REASONS)
        db.commit()
        logging.info("Requeued %d page(s) that failed at network level.", requeued)
    if args.retry_captcha:
        requeued = db.retry_captcha()
        db.commit()
        logging.info("Requeued %d CAPTCHA page(s).", requeued)


def _add_watches(args, analyst_path: Path) -> None:
    if not args.watch:
        return
    an = analyst_db.AnalystDB(analyst_path)
    try:
        for spec in args.watch:
            kind, _, value = spec.partition(":")
            an.add_watch(kind.strip(), value)
            logging.info("Watching %s %s", kind, value)
    finally:
        an.close()


def _prepare_tor(args, db: Database, session, allow_browser: bool = True):
    """Pick external vs managed Tor. Returns (pool, session, socks_port) or None port."""
    from .fetch import control_port_for, tor_ok_light
    from .tor_manager import BridgeConfigError, TorError, TorPool, load_bridge_config

    mode = args.tor_mode
    if args.tor_direct:
        if mode == "auto":
            mode = "managed"  # explicit instances were requested
        elif mode == "external":
            logging.warning("--tor-direct is ignored with --tor-mode external.")
    bridge_cfg = None
    if mode in ("managed", "auto") and not args.tor_direct:
        try:
            bridge_cfg = load_bridge_config(args.tor_config, db_path=args.path)
        except BridgeConfigError as e:
            if mode == "managed":
                logging.error("%s", e)
                return None, None, None
            logging.warning("%s", e)

    if mode == "auto":
        if tor_ok_light(session, references=lambda: reference_hosts(db),
                        control_port=control_port_for(args.tor_port)):
            mode = "external"
        elif bridge_cfg is not None:
            logging.warning("Tor: external daemon on 127.0.0.1:%d is not reachable; "
                            "starting managed instances.", args.tor_port)
            mode = "managed"
        else:
            logging.error("Tor is not reachable on 127.0.0.1:%d and no bridge config was "
                          "found (tor_bridges.toml; see tor_bridges.example.toml).",
                          args.tor_port)
            return None, None, None

    if mode == "managed":
        status_path = Path(str(args.path)).expanduser().parent / "tor_status.json"
        if args.tor_direct:
            wanted = args.tor_instances or config.TOR_INSTANCES
            logging.info("Tor: bootstrapping up to %d direct instance(s); "
                         "this can take 1-2 minutes...", wanted)
        else:
            if bridge_cfg is None:
                logging.error("--tor-mode managed needs --tor-config FILE or --tor-direct "
                              "(see tor_bridges.example.toml).")
                return None, None, None
            wanted = args.tor_instances or bridge_cfg.instances
            logging.info("Tor: bootstrapping up to %d instance(s) from %s (%d bridge(s): %s); "
                         "this can take 1-2 minutes...", wanted, bridge_cfg.source,
                         len(bridge_cfg.bridges), ", ".join(bridge_cfg.transports()))
        try:
            pool = TorPool(None if args.tor_direct else bridge_cfg,
                           count=args.tor_instances, status_path=status_path).start()
        except TorError as e:
            if stop_event.is_set():
                logging.info("Stopped during Tor bootstrap.")
            else:
                logging.error("Could not start a managed Tor instance: %s", e)
            return None, None, None
        primary = pool.primary
        if primary is None:  # start() raises instead; keeps the type narrow
            pool.stop()
            logging.error("Could not start a managed Tor instance.")
            return None, None, None
        port = primary.socks_port
        logging.info("Tor: %d managed instance(s) ready (%s); primary SOCKS 127.0.0.1:%d",
                     len(pool.instances),
                     ", ".join(sorted({i.transport for i in pool.instances})), port)
        if len(pool.instances) < wanted:
            logging.warning("Tor: only %d of %d requested instance(s) bootstrapped.",
                            len(pool.instances), wanted)
        if args.tor_direct:
            if args.workers > 20 * len(pool.instances):
                logging.warning("--workers %d over %d direct Tor instance(s) is %d each; "
                                "add instances or lower --workers.",
                                args.workers, len(pool.instances),
                                args.workers // len(pool.instances))
        elif args.workers > 10 * len(pool.instances):
            logging.warning("--workers %d over %d bridge(s) is %d per bridge; bridged "
                            "circuits prefer at most 10-12 each.",
                            args.workers, len(pool.instances),
                            args.workers // len(pool.instances))
        return pool, make_session(port), port

    if not ensure_tor(session, allow_browser=allow_browser and not args.light_only,
                      tor_port=args.tor_port, references=lambda: reference_hosts(db)):
        logging.error("Tor is not reachable, aborting.")
        return None, None, None
    logging.info("Tor: external daemon ready on 127.0.0.1:%d.", args.tor_port)
    return None, session, args.tor_port


def _ensure_tor_ready(args, db, allow_browser: bool = True):
    """Prepare Tor once per invocation and reuse it (seeding, crawl, icons).

    Returns ``(session, socks_port)``, or ``(None, None)`` when Tor cannot be
    reached. A managed pool is attached to ``args`` and stopped by ``main()``.
    """
    if getattr(args, "tor_ready", False):
        return args.tor_session, args.tor_port
    session = make_session(args.tor_port)
    pool, session, port = _prepare_tor(args, db, session, allow_browser=allow_browser)
    if port is None:
        return None, None
    if pool is not None:
        args.tor_pool = pool
        args.tor_port = port
    args.tor_session = session
    args.tor_ready = True
    return session, port


def _run_crawl(args, db: Database, analyst_path: Path, driver) -> tuple[int | None, object]:
    """Check Tor, then crawl. Returns (exit code or None to go on, browser driver)."""
    if args.targets:
        logging.info("Starting from %d target(s) [%s].", len(args.targets), args.strategy)
    else:
        logging.info("Resuming pending URLs from the database [%s].", args.strategy)

    if args.no_inline_icons:
        config.ICON_INLINE_SECONDS = 0
    from . import browser
    browser.SANDBOX["mode"] = args.browser_sandbox
    if (args.browser_sandbox == "on" and not args.light_only
            and browser.bwrap_path() is None):
        logging.error("--browser-sandbox on, but bubblewrap (bwrap) is not installed.")
        return 1, driver
    logging.info("Runtime: browser tier %s · sandbox %s · CAPTCHA detection %s · "
                 "inline icons %s",
                 "off" if args.light_only else ("only" if args.no_light else "on"),
                 args.browser_sandbox,
                 "off" if args.no_captcha_detection else "on",
                 "off" if config.ICON_INLINE_SECONDS == 0
                 else f"every {config.ICON_INLINE_SECONDS:.0f}s")

    session, tor_port = _ensure_tor_ready(args, db)
    if tor_port is None:
        return (130 if stop_event.is_set() else 1), driver
    tor_pool = getattr(args, "tor_pool", None)

    from .fetch import extended_errors_enabled
    if extended_errors_enabled(session):
        logging.info("Tor reports onion failures in detail (ExtendedErrors): offline "
                     "services are recognised at once.")
    else:
        logging.warning("Tor does not report why onion connections fail, so an offline "
                        "site and a slow one look alike (both retried for ~14 h). Add "
                        "'SocksPort %d ExtendedErrors' to torrc and restart Tor.",
                        tor_port)
    run_id = db.start_run(args.targets)
    db.commit()
    try:
        driver = crawl(
            session, db, args.targets, args.max_hours,
            args.max_per_host, args.max_depth, args.recrawl_days,
            driver=driver, quiet=args.quiet, use_light=not args.no_light,
            workers=max(1, args.workers), host_cooldown=args.host_cooldown,
            strategy=args.strategy, max_per_pattern=args.max_per_pattern,
            run_id=run_id, detect_captchas=not args.no_captcha_detection,
            light_only=args.light_only, tor_port=tor_port,
            analyst_path=analyst_path, watch_recheck_hours=args.watch_recheck,
            triage_every_hours=args.triage_every, search_seeds_every=args.search_seeds_every,
            engines_file=args.search_engines or default_engines_file(args.path),
            tor_pool=tor_pool,
        )
        summary = db.stats()
    except BaseException as e:
        db.finish_run(run_id, {"interrupted": type(e).__name__})
        db.commit()
        raise
    db.finish_run(run_id, summary)
    db.commit()
    logging.info("Database now holds %d distinct link targets", db.count_linked_pages())
    return None, driver



def _print_seed_summary(summary: dict) -> None:
    total = sum(s["new"] for s in summary.values())
    emit("INFO", f"Seed search: {total} new host(s) queued as depth-0 seeds", "ok")
    for domain, s in summary.items():
        emit("DEBUG", f"  {domain}: {s['new']} new, {s['pages']} page(s), {s['errors']} error(s)",
             "dim")


def _print_triage(summary: dict) -> None:
    emit("INFO", f"Categorised {summary['hosts']} hosts in {summary['seconds']}s: "
         f"{summary['by_rules']} by keywords, {summary['by_clones']} as clones, "
         f"{summary['by_neighbours']} from neighbours, {summary['unknown']} unknown", "ok")
    for cat, n in summary["categories"].items():
        emit("DEBUG", f"  {CATEGORIES[cat][0]:<36} {n}", "dim")
    emit("INFO", f"Mirror families: {summary['mirror_families']} "
         f"({summary['near_duplicates']} near-duplicate pairs) · identifiers: "
         f"{summary['identifiers']} · operator clusters: {summary['operator_clusters']} · "
         f"suspected phishing: {summary['phishing_suspected']} · "
         f"unverified copies: {summary['copies_of']} · "
         f"mirrors of known sites: {summary['mirrors_of']}", "info")
    emit("WARNING", f"New watchlist alerts: {summary['new_alerts']}", "warn")
    emit("INFO", f"Mirror-family crawl budget: {summary['budgeted_hosts']} hosts limited to "
         f"their homepage; {summary['budget_skipped_pages']} queued deep pages skipped, "
         f"{summary['budget_reopened_pages']} re-opened", "dim")


def _compact(args) -> int:
    import sqlite3

    from .maintenance import compact
    try:
        report = compact(args.path, apply=args.apply)
    except (OSError, RuntimeError, sqlite3.Error) as e:
        # VACUUM can fail with a locked database even when no writer is active
        # (a reader holds the WAL); report it instead of a traceback.
        logging.error("Compaction stopped: %s", e)
        return 1
    plan = report["plan"]
    mb = lambda n: f"{n / 1e6:.1f} MB"  # noqa: E731
    emit("INFO", f"Database {args.path}: {mb(report['file_before'])}", "heading")
    emit("INFO", f"Redundant path pattern rows: {plan['redundant_pattern_rows']}", "info")
    emit("INFO", f"Redundant index idx_pages_site present: {plan['drop_idx_pages_site']}", "info")
    emit("INFO", f"Stored titles to clean (error, challenge or over-long): {plan['titles_to_clean']}", "info")
    emit("INFO", f"Free pages (reclaimed by the rebuild): {mb(plan['free_bytes'])}", "info")
    if not report["applied"]:
        emit("INFO", "Dry run: nothing changed. Re-run with --compact --apply to apply.", "warn")
        return 0
    emit("INFO", f"Backup kept at {report['backup']}", "ok")
    emit("INFO", f"Now {mb(report['file_after'])} (WAL {mb(report['wal_after'])})", "ok")
    return 0


def _fetch_icons(args, db: Database) -> int | None:
    from .icons import refresh_icons
    # A crawl holds the write lock in batches: wait for it, rather than fail.
    previous_timeout = db.conn.execute("PRAGMA busy_timeout").fetchone()[0]
    db.conn.execute("PRAGMA busy_timeout=60000")
    try:
        session, tor_port = _ensure_tor_ready(args, db, allow_browser=False)
        if session is None:
            logging.error("Tor is not reachable, icons not fetched.")
            return 1
        try:
            counts = refresh_icons(db, tor_port=tor_port, workers=args.icons_workers,
                                   limit=args.icons_limit)
        except RuntimeError as e:
            logging.error(str(e))
            return 2
    finally:
        db.conn.execute(f"PRAGMA busy_timeout={int(previous_timeout)}")
    emit("INFO", f"Icons: {counts.get('ok', 0)} downloaded, {counts.get('none', 0)} without "
         f"a usable image, {counts.get('dropped_flagged', 0)} flagged host(s) dropped.", "ok")
    if counts.get("stopped"):
        emit("WARNING", "Stopped before the end: the icons not yet fetched stay pending; "
             "run --icons again to continue.", "warn")
        return 130
    return None


def _enrich_wallets(args, db: Database) -> int | None:
    from .wallets import enrich_wallets
    host, _, port = args.enrich_wallets.rpartition(":")
    try:
        result = enrich_wallets(db, host or "127.0.0.1", int(port),
                                allow_remote=args.allow_remote_electrum)
    except (ValueError, OSError, RuntimeError) as e:
        logging.error("Wallet enrichment failed: %s", e)
        return 2
    emit("INFO", f"Wallet enrichment: {result['updated']} of {result['candidates']} "
         f"address(es) updated ({result['failed']} failed).", "ok")
    return None


def _write_report(args, db: Database, analyst_path: Path) -> int | None:
    from .report import build_report
    an = analyst_db.AnalystDB(analyst_path)
    try:
        page = build_report(db, args.report.strip().lower(), args.report_scope, an, args.path)
    except ValueError as e:
        logging.error(str(e))
        return 2
    finally:
        an.close()
    out = args.output or f"report-{args.report.split('.')[0][:16]}.html"
    try:
        Path(out).write_text(page, encoding="utf-8")
    except OSError as e:
        logging.error("Could not write the report to %s: %s", out, e)
        return 2
    emit("INFO", f"Wrote {out}", "ok")
    return None


def _print_alerts(analyst_path: Path) -> None:
    an = analyst_db.AnalystDB(analyst_path)
    try:
        for a in an.alerts():
            emit("WARNING", f"[{a['watch']['kind']} {a['watch']['value']}] {a['kind']}: "
                 f"{a['domain']} — {a['detail']}", "warn")
        emit("INFO", f"{an.open_alert_count()} open alert(s).", "info")
    finally:
        an.close()


def _export_all(args, db: Database) -> None:
    written = []
    for flag in EXPORT_FLAGS:
        path = getattr(args, flag)
        if path:
            if flag in FILTERABLE_EXPORTS:
                EXPORTERS[flag](db, path, top=args.graph_top, min_weight=args.graph_min_weight)
            else:
                EXPORTERS[flag](db, path)
            written.append(path)
    if args.snapshot_dir:
        snapshot_exports(written, args.snapshot_dir)


def _startup_banner(args, crawling: bool = True, read_only: bool = False) -> None:
    """Print what this invocation is about to do, before the slow parts."""
    logging.info("DarkCrawl %s · database %s · settings %s", __version__, args.path,
                 args.config or "built-in defaults")
    if not crawling:
        logging.info("Mode: %s", "read-only or auxiliary request (no crawl)" if read_only
                     else "no crawl (nothing pending)")
        return
    tier = ("browser-only" if args.no_light
            else "light-only" if args.light_only else "light+browser")
    logging.info("Crawl: %d worker(s) · %s · strategy %s · depth %s · max hours %s · "
                 "host cooldown %ss", max(1, args.workers), tier, args.strategy,
                 args.max_depth or "unlimited", args.max_hours or "none",
                 args.host_cooldown)
    mode = "managed" if (args.tor_direct and args.tor_mode == "auto") else args.tor_mode
    if mode == "managed":
        source = ("direct instances" if args.tor_direct
                  else f"bridges from {args.tor_config or 'tor_bridges.toml'}")
        tor_line = f"Tor: mode managed · {source}"
    elif mode == "external":
        tor_line = f"Tor: mode external · SOCKS 127.0.0.1:{args.tor_port}"
    else:
        tor_line = (f"Tor: mode auto · external SOCKS 127.0.0.1:{args.tor_port} "
                    "(managed Tor if it fails)")
    logging.info("%s%s", tor_line, " · browser tier off" if args.light_only else "")
    if args.targets:
        logging.info("Targets: %d starting URL(s)", len(args.targets))
    else:
        logging.info("Targets: none (resuming the database frontier)")


def _run_tor_check(args) -> int:
    """``--tor-check``: probe transports and bootstrap every configured bridge."""
    from .tor_manager import (
        BridgeConfigError,
        format_doctor_report,
        load_bridge_config,
        probe_transports,
        run_doctor,
    )
    cfg = None
    if not args.tor_direct:
        try:
            cfg = load_bridge_config(args.tor_config, db_path=args.path)
        except BridgeConfigError as e:
            print(f"Invalid bridge config: {e}", file=sys.stderr)
            return 2
    if cfg is None and not args.tor_direct:
        probe = probe_transports()
        transports = ", ".join(sorted(probe.get("transports") or {})) or (
            probe.get("error") or "none")
        version = f" {probe['version']}" if probe.get("version") else ""
        print("Tor transport check")
        print(f"  binary : {Path(probe['binary']).name}{version} ({transports})")
        print("  no bridge config found (tor_bridges.toml); nothing to bootstrap")
        return 1
    try:
        report = (run_doctor(None, timeout=config.TOR_BOOTSTRAP_TIMEOUT, include_direct=True)
                  if cfg is None
                  else run_doctor(cfg, timeout=cfg.bootstrap_timeout, include_direct=True))
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130
    print(format_doctor_report(report))
    if stop_event.is_set():
        print("Stopped.", file=sys.stderr)
        return 130
    return 0 if report.ok else 1


def main(argv: list | None = None) -> int:
    args = parse_args(argv)
    setup_logging(args.debug, args.quiet, args.color)
    signal.signal(signal.SIGINT, request_stop)

    if args.tor_check:
        return _run_tor_check(args)

    for target in args.targets:
        try:
            parse_seed(target)
        except ValueError as e:
            logging.error(str(e))
            return 2

    if args.compact:
        return _compact(args)
    # --stats and exports are read-only requests: never silently start a
    # crawl just because the database still has pending URLs, and never create
    # an empty database at a typo'd path.
    read_only = (any(getattr(args, flag) for flag in EXPORT_FLAGS) or args.stats or args.icons
                 or args.categorize or args.alerts or bool(args.watch)
                 or bool(args.report) or bool(args.enrich_wallets))
    if read_only and not Path(args.path).exists():
        logging.error("Database not found: %s", args.path)
        return 2
    db = Database(args.path)
    driver = None
    try:
        _apply_retries(db, args)
        analyst_path = (Path(args.analyst_db) if args.analyst_db
                        else analyst_db.default_path(args.path))
        _add_watches(args, analyst_path)
        if args.search_seeds:
            engines_file = args.search_engines or default_engines_file(args.path)
            try:
                engines = load_engines(engines_file)
            except (ValueError, OSError) as e:
                logging.error("Bad engine file %s: %s", engines_file, e)
                return 2
            session, _ = _ensure_tor_ready(args, db, allow_browser=False)
            if session is None:
                return 2
            terms = (None if args.search_seeds == "letters"
                     else [t.strip() for t in args.search_seeds.split(",") if t.strip()])
            logging.info("Seeding from %d engine(s) in %s (runs before the crawl; "
                         "progress is logged per query)...", len(engines), engines_file)
            summary = run_seeder(db, session, engines, terms=terms,
                                 full=args.search_seeds_full,
                                 max_pages=args.search_seeds_max_pages,
                                 max_new=args.search_seeds_max_new,
                                 delay=config.SEED_DELAY,
                                 state_path=state_path_for(args.path))
            db.commit()
            _print_seed_summary(summary)
            if not (_wants_crawl(args) or read_only):
                return 0  # standalone seeding run: queue the seeds and exit
        should_crawl = bool(args.targets) or (not read_only and db.has_pending())
        _startup_banner(args, crawling=should_crawl, read_only=read_only)
        if not should_crawl and not read_only:
            logging.info("Nothing to do: no targets given and no pending URLs in the database.")
            return 0

        if should_crawl:
            code, driver = _run_crawl(args, db, analyst_path, driver)
            if code is not None:
                return code
        if args.categorize:
            _print_triage(categorize(db, analyst_path))
        if args.icons:
            code = _fetch_icons(args, db)
            if code is not None:
                return code
        if args.enrich_wallets:
            code = _enrich_wallets(args, db)
            if code is not None:
                return code
        if args.report:
            code = _write_report(args, db, analyst_path)
            if code is not None:
                return code
        if args.alerts:
            _print_alerts(analyst_path)
        if args.stats:
            print_stats(db)
        _export_all(args, db)
        return 0
    except KeyboardInterrupt:
        logging.warning("Forced stop. Pending URLs are kept for the next run.")
        return 130
    finally:
        tor_pool = getattr(args, "tor_pool", None)
        if tor_pool is not None:
            tor_pool.stop()
        quit_driver(driver)
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
