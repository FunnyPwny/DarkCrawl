# server.py
"""Local read-only web explorer for the DarkCrawl database.

Dependency-free HTTP (stdlib http.server). Binds to loopback by default, opens
the SQLite DB strictly read-only, serves a self-contained frontend (no CDNs),
and never triggers crawls or writes:

    python -m darkcrawl.web [--path DB] [--port N] [--host ADDR]

Concurrency model: every request gets its own read-only connection (WAL readers
do not block each other or the crawler), heavy whole-database answers are cached
for a few seconds, and the host graph is served from a snapshot rebuilt in the
background (see graph.py), so no request ever waits for a graph build.
"""
import argparse
import ipaddress
import json
import logging
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import analyst as analyst_db
from ..categorize import CATEGORIES
from ..console import emit
from ..console import setup_logging as setup_console_logging
from ..icons import identicon, sniff_type
from ..urls import is_v3_onion
from . import data as store
from .graph import GraphCache
from .search import SearchIndex
from .search import default_path as default_search_path

STATIC = (Path(__file__).resolve().parent / "static").resolve()
CONTENT_TYPES = {".html": "text/html", ".js": "text/javascript",
                 ".css": "text/css", ".svg": "image/svg+xml"}

# Seconds an API answer may be reused. The UI polls every few seconds while a
# crawl runs; without this every open tab re-ran full-table aggregates each time.
API_TTL = {
    "/api/stats": 15, "/api/hosts": 5, "/api/host": 10, "/api/run": 10,
    "/api/runs": 15, "/api/activity": 30, "/api/growth": 30, "/api/errors": 30,
    "/api/latency": 30, "/api/health": 15, "/api/captchas": 30, "/api/tor": 15,
    "/api/clones": 60, "/api/langs": 60, "/api/categories": 30, "/api/operators": 30,
    "/api/changes": 30, "/api/identifiers": 10, "/api/identifier": 10,
    "/api/successors": 60, "/api/search": 5,
}
FORCE_GRAPH_STYLE_HASHES = " ".join(f"'sha256-{h}'" for h in (
    "47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=",
    "jtRRMYY2VbEXuBKbHvqM1/fPT8vazFrEooXdvwUK4y8=",
    "9xjtvxMT1ApHlgn9ohbh2FNfvK5Tqtzy94BjfXBeMSY=",
    "0/4q5IwejFb2zgHlQwwtwmGHS8ZbXE1kmz/TkRFlZ7M=",  # 3d-force-graph injected styles
    "4lIjf9U5mi7aONUVTDDP7JzyfXOtFyueHQaAl/MDJ5U=",
))
GRAPH_MAX_TOP = 20000
GRAPH_MAX_LINKS = 100000


def query_key(path, qs) -> tuple:
    """Stable cache key from decoded query pairs.

    Joining ``k=v`` into one string collides: ``?q=a%26z%3D1`` and ``?q=a&z=1``
    both decode to ``q=a&z=1``.
    """
    return path, tuple(sorted(qs.items()))


class ResponseCache:
    """Caches encoded JSON bodies per key; one computation per key.

    Bounded both by entry count and by total bytes: one graph answer can be
    tens of megabytes, so an entry cap alone would not bound memory.
    """

    LOCKS = 64  # fixed stripes: bounded memory, and a lock is never dropped while held
    MAX_ENTRIES = 512
    MAX_BYTES = 64 * 1024 * 1024

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: dict = {}
        self._bytes = 0
        self._generation = 0
        self._locks = [threading.Lock() for _ in range(self.LOCKS)]

    def clear(self):
        """Drop every cached answer (an analyst write may change any GET payload)."""
        with self._lock:
            self._entries.clear()
            self._bytes = 0
            self._generation += 1

    @staticmethod
    def _size(value) -> int:
        # Values are (status, body) pairs: size the body, not the tuple.
        return len(value[1]) if isinstance(value, tuple) and len(value) == 2 else len(value)

    def get(self, key, ttl, compute):
        with self._lock:
            hit = self._entries.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
            key_lock = self._locks[hash(key) % self.LOCKS]
        with key_lock:  # concurrent pollers wait for one computation
            with self._lock:
                hit = self._entries.get(key)
                if hit and time.monotonic() - hit[0] < ttl:
                    return hit[1]
                generation = self._generation
            value = compute()
            size = self._size(value)
            if size > self.MAX_BYTES:
                return value  # too big to cache: never thrash the whole cache for it
            with self._lock:
                if generation == self._generation:  # a clear() during compute wins
                    old = self._entries.get(key)
                    if old is not None:
                        self._bytes -= self._size(old[1])
                    if (len(self._entries) >= self.MAX_ENTRIES
                            or self._bytes + size > self.MAX_BYTES):
                        self._entries.clear()
                        self._bytes = 0
                    self._entries[key] = (time.monotonic(), value)
                    self._bytes += size
            return value


def _int(qs, name, default, lo, hi):
    try:
        value = int(qs.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


class ExplorerServer(ThreadingHTTPServer):
    """The HTTP server with the explorer's shared state attached."""

    daemon_threads = True
    db_path: Path
    analyst_path: Path
    responses: ResponseCache
    graph: GraphCache
    search: SearchIndex
    allowed_hosts: set
    writes_allowed: bool


class ExplorerServerV6(ExplorerServer):
    """IPv6 variant: http.server's server classes default to AF_INET."""
    address_family = socket.AF_INET6


def _host_header(host: str, port: int) -> str:
    host = host.lower()
    if ":" in host and not host.startswith("["):  # a bare IPv6 literal
        host = f"[{host}]"
    return f"{host}:{port}"


def _local_addresses() -> set:
    """This machine's own addresses (loopback always included)."""
    addrs = {"127.0.0.1", "::1"}
    try:
        addrs.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    try:
        addrs.update(str(info[4][0]) for info in socket.getaddrinfo(socket.gethostname(), None))
    except OSError:
        pass
    return addrs


def _allowed_hosts(host: str, port: int) -> set:
    """Host header values accepted for a server bound to (host, port).

    Literal local addresses only: a hostile DNS name resolving to 127.0.0.1 is
    still rejected (DNS rebinding), while a wildcard bind can be reached by the
    machine's real address.
    """
    names = ["127.0.0.1", "localhost", "[::1]", host.lower()]
    if host.lower() in ("", "0.0.0.0", "::", "[::]"):
        names.extend(_local_addresses())
    allowed = {_host_header(name, port) for name in names}
    if port in (80, 443):  # browsers omit the default port
        allowed |= set(names)
    return allowed


class Handler(BaseHTTPRequestHandler):
    server: ExplorerServer  # type: ignore[assignment]
    server_version = "DarkCrawlWeb"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    def end_headers(self):
        # Self-contained only: no external scripts/styles/fonts/connections. The
        # hashes allow exactly the <style> blocks the vendored force-graph injects.
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self'; "
                         f"style-src 'self' {FORCE_GRAPH_STYLE_HASHES}; "
                         "img-src 'self' data:; connect-src 'self'; "
                         "frame-ancestors 'none'")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def send_body(self, body: bytes, ctype: str, status: int = 200, cache: str = "no-store"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_body(body, "application/json; charset=utf-8", status)

    def host_allowed(self) -> bool:
        """Reject DNS-rebinding: a hostile page resolving its name to 127.0.0.1."""
        return (self.headers.get("Host") or "").lower() in self.server.allowed_hosts

    def do_GET(self):
        if not self.host_allowed():
            return self.send_body(b"Forbidden host", "text/plain; charset=utf-8", 403)
        try:
            parsed = urlparse(self.path)
        except ValueError:
            return self.send_json({"error": "bad request target"}, 400)
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        try:
            if parsed.path.startswith("/api/"):
                self.handle_api(parsed.path, qs)
            elif parsed.path == "/report":
                self.handle_report(qs)
            else:
                self.handle_static(parsed.path)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # surface a clean JSON error, never a traceback page
            logging.exception("Request failed: %s", self.path)
            try:
                self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)
            except Exception:
                pass

    # --------------------------------------------------- analyst (writes)

    def analyst(self):
        return analyst_db.AnalystDB(self.server.analyst_path)

    def do_POST(self):
        """Analyst actions. Writes only to analyst.sqlite, never to the crawl DB.

        Cross-site request forgery: a hostile page can make the browser POST, but
        it cannot add a custom header to a cross-origin request without a CORS
        preflight, which this server never answers. So the header is required.
        """
        # Always consume the body first: on a kept-alive connection, unread bytes
        # would otherwise be parsed as the next request. Only a plain bounded
        # Content-Length body is supported; anything else closes the connection.
        if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length") is None:
            self.close_connection = True
            return self.send_json({"error": "unsupported request framing"}, 411)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= 65536:
            self.close_connection = True
            return self.send_json({"error": "bad or too large body"}, 413)
        raw = self.rfile.read(length)
        if not self.host_allowed():
            return self.send_body(b"Forbidden host", "text/plain; charset=utf-8", 403)
        if not getattr(self.server, "writes_allowed", True):
            return self.send_json({"error": "writes are disabled when the explorer is not "
                                           "bound to loopback"}, 403)
        if self.headers.get("X-DarkCrawl") != "1" or "json" not in (self.headers.get("Content-Type") or ""):
            return self.send_json({"error": "missing X-DarkCrawl header / JSON body"}, 403)
        try:
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                return self.send_json({"error": "JSON body must be an object"}, 400)
            path = urlparse(self.path).path
            an = self.analyst()
            try:
                if path == "/api/eval/label":
                    category = str(body.get("category", ""))
                    if category != "skip" and category not in CATEGORIES:
                        return self.send_json({"error": "unknown category"}, 400)
                    an.set_label(str(body["domain"]).strip().lower(), category,
                                 body.get("predicted"))
                elif path == "/api/tag":
                    # manual tag from a host page: stored in the analyst DB and
                    # re-applied over the keyword rules on every triage run
                    domain = str(body.get("domain", "")).strip().lower()
                    category = str(body.get("category", ""))
                    if not is_v3_onion(domain):
                        return self.send_json({"error": "unknown host"}, 400)
                    if category != "skip" and category not in CATEGORIES:
                        return self.send_json({"error": "unknown category"}, 400)
                    db = store.ReadOnlyDatabase(self.server.db_path)
                    try:
                        row = db.conn.execute(
                            "SELECT c.category FROM host_categories c JOIN wiki w "
                            "ON w.id = c.site_id WHERE w.domain = ?", (domain,)).fetchone()
                        predicted = row[0] if row else None
                    finally:
                        db.close()
                    an.set_label(domain, category, predicted)
                    return self.send_json({"ok": True, "domain": domain,
                                           "category": category, "predicted": predicted})
                elif path == "/api/watch/add":
                    an.add_watch(str(body.get("kind", "")), str(body.get("value", "")),
                                 str(body.get("note", "")))
                elif path == "/api/watch/remove":
                    an.remove_watch(int(body["id"]))
                elif path == "/api/alerts/ack":
                    ids = body.get("ids")
                    if ids is None:
                        an.acknowledge(None)
                    elif isinstance(ids, list) and all(isinstance(i, int) for i in ids):
                        an.acknowledge(ids)
                    else:
                        return self.send_json(
                            {"error": "ids must be a list of integers"}, 400)
                else:
                    return self.send_json({"error": "not found"}, 404)
            finally:
                an.close()
                # A write (tag, watch, label) may change any cached GET payload.
                self.server.responses.clear()
            self.send_json({"ok": True})
        except (KeyError, ValueError, TypeError) as e:
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 400)
        except Exception as e:
            logging.exception("POST failed: %s", self.path)
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)

    def handle_analyst_get(self, path, qs):
        an = None
        db = None
        try:
            an = self.analyst()
            db = store.ReadOnlyDatabase(self.server.db_path)
            if path == "/api/eval/next":
                payload = store.eval_next(db, set(an.labels()))
                return self.send_json(payload or {"done": True})
            if path == "/api/eval/metrics":
                return self.send_json(store.eval_metrics(db, an.labels()))
            if path == "/api/watchlist":
                return self.send_json({"watches": an.watches(),
                                       "alerts": an.alerts(qs.get("all") == "1"),
                                       "open_alerts": an.open_alert_count()})
            if path == "/api/alerts/count":
                return self.send_json({"open": an.open_alert_count()})
            if path == "/api/tags":
                return self.send_json({"labels": an.labels()})
            return self.send_json({"error": "not found"}, 404)
        finally:
            if db is not None:
                db.close()
            if an is not None:
                an.close()

    # ------------------------------------------------------------- graph

    def handle_graph(self, path, qs):
        if "domain" in qs:
            qs["domain"] = qs["domain"].strip().lower()
        cache = self.server.graph
        if path == "/api/graph/status":
            return self.send_json(cache.status())
        snap = cache.snapshot
        if snap is None:
            return self.send_json({"building": True, **cache.status(),
                                   "error": "graph snapshot is still building"}, 503)
        # Slicing a big view (up to 20k hosts / 100k edges) costs seconds, so the
        # encoded body is cached briefly per (snapshot, query); the build time in
        # the key means a rebuilt snapshot never serves stale slices.
        key = (snap.built_at, *query_key(path, qs))
        status, body = self.server.responses.get(key, 10,
                                                 lambda: self._graph_compute(snap, path, qs))
        self.send_body(body, "application/json; charset=utf-8", status)

    def _graph_compute(self, snap, path, qs):
        def enc(obj, status=200):
            return status, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        minw = _int(qs, "minw", 1, 1, 10 ** 9)
        top = _int(qs, "top", 500, 1, GRAPH_MAX_TOP)
        links = _int(qs, "links", 5000, 0, GRAPH_MAX_LINKS)
        if path == "/api/graph/overview":
            return enc(snap.overview(minw))
        if path == "/api/graph/community":
            sub = _int(qs, "sub", -2, -1, 10 ** 9) if "sub" in qs else None
            payload = snap.community_view(_int(qs, "id", 0, -1, 10 ** 9), top, minw, links,
                                          sub=sub, flat=qs.get("flat") == "1")
        elif path == "/api/graph/host":
            payload = snap.host_view(qs.get("domain", ""), top, links)
        elif path == "/api/communities":
            payload = snap.communities()
        else:
            return enc({"error": "not found"}, 404)
        if payload is None:
            return enc({"error": "not in the graph snapshot (yet)"}, 404)
        return enc(payload)

    # --------------------------------------------------------------- api

    def handle_icon(self, qs):
        """The site's icon as PNG: the stored image, else a generated identicon."""
        domain = (qs.get("domain") or "").strip().lower()
        if not is_v3_onion(domain):
            return self.send_json({"error": "unknown host"}, 404)
        db = store.ReadOnlyDatabase(self.server.db_path)
        try:
            png = db.icon_png(domain)
        finally:
            db.close()
        if png is None:
            self.send_body(identicon(domain), "image/png")
        else:
            self.send_body(png, sniff_type(png) or "application/octet-stream")

    def handle_api(self, path, qs):
        if path == "/api/icon":
            return self.handle_icon(qs)
        if path.startswith("/api/graph") or path == "/api/communities":
            return self.handle_graph(path, qs)
        if path.startswith(("/api/eval/", "/api/watchlist", "/api/alerts", "/api/tags")):
            return self.handle_analyst_get(path, qs)
        ttl = API_TTL.get(path)
        if ttl is None:
            return self.send_json({"error": "not found"}, 404)
        key = query_key(path, qs)
        status, body = self.server.responses.get(key, ttl, lambda: self.compute(path, qs))
        self.send_body(body, "application/json; charset=utf-8", status)

    def compute(self, path, qs):
        db = store.ReadOnlyDatabase(self.server.db_path)
        try:
            status, payload = 200, None
            if path == "/api/stats":
                payload = db.stats()
            elif path == "/api/hosts":
                payload = store.hosts_page(
                    db, q=qs.get("q", ""), lang=qs.get("lang", ""),
                    clone=qs.get("clone", ""), state=qs.get("state", ""),
                    sort=qs.get("sort", "pages"), direction=qs.get("dir", "desc"),
                    page=qs.get("page", 1), size=qs.get("size", 50),
                    category=qs.get("category", ""))
            elif path == "/api/host":
                payload = store.host_detail(db, qs.get("domain", ""))
                if payload is None:
                    status, payload = 404, {"error": "unknown host"}
                else:
                    an = analyst_db.AnalystDB(self.server.analyst_path)
                    try:
                        payload["tag"] = an.labels().get(payload["domain"])
                    finally:
                        an.close()
            elif path == "/api/search":
                page = _int(qs, "page", 1, 1, 1000)
                payload = self.server.search.search(qs.get("q", ""), qs.get("category", ""),
                                                    limit=50, offset=(page - 1) * 50)
                payload["page"] = page
            elif path == "/api/successors":
                payload = store.successors_payload(db)
            elif path == "/api/identifiers":
                payload = store.identifiers_payload(
                    db, q=qs.get("q", ""), kind=qs.get("kind", ""), sort=qs.get("sort", "hosts"),
                    page=qs.get("page", 1), size=qs.get("size", 50))
            elif path == "/api/identifier":
                payload = store.identifier_detail(db, qs.get("kind", ""), qs.get("value", ""))
                if payload is None:
                    status, payload = 404, {"error": "unknown identifier"}
            elif path == "/api/run":
                payload = store.run_detail(db, qs.get("id", ""))
                if payload is None:
                    status, payload = 404, {"error": "unknown run"}
            else:
                payload = {
                    "/api/clones": store.clones_payload, "/api/langs": store.langs_payload,
                    "/api/categories": store.categories_payload,
                    "/api/operators": store.operators_payload,
                    "/api/changes": store.changes_payload,
                    "/api/runs": store.runs_overview, "/api/activity": store.activity_series,
                    "/api/growth": store.growth_series, "/api/errors": store.top_errors,
                    "/api/latency": store.latency_stats, "/api/health": store.health_stats,
                    "/api/captchas": store.captcha_stats, "/api/tor": store.tor_stats,
                }[path](db)
        finally:
            db.close()
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        return status, body

    # ------------------------------------------------------------ report

    def handle_report(self, qs):
        from ..report import build_report
        domain = (qs.get("host") or "").strip().lower()
        db = None
        an = None
        try:
            db = store.ReadOnlyDatabase(self.server.db_path)
            an = self.analyst()
            page = build_report(db, domain, qs.get("scope", "host"), an, self.server.db_path)
        except ValueError as e:
            return self.send_json({"error": str(e)}, 404)
        finally:
            if db is not None:
                db.close()
            if an is not None:
                an.close()
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        # Downloaded, not rendered here: the report carries its own <style>.
        base = domain.split(".")[0] if is_v3_onion(domain) else "host"
        self.send_header("Content-Disposition",
                         f'attachment; filename="report-{base[:16]}.html"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------ static

    def handle_static(self, path):
        if path == "/":
            path = "/index.html"
        rel = path.lstrip("/")
        if rel.startswith("static/"):
            rel = rel[len("static/"):]
        target = (STATIC / rel).resolve()
        if not target.is_relative_to(STATIC) or not target.is_file():
            return self.send_json({"error": "not found"}, 404)
        ctype = CONTENT_TYPES.get(target.suffix, "application/octet-stream")
        # Static code (not crawl data) may be cached by the browser briefly.
        self.send_body(target.read_bytes(), ctype + "; charset=utf-8",
                       cache="public, max-age=300")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Local read-only DarkCrawl explorer.")
    parser.add_argument("--path", default=str(store.DEFAULT_DB),
                        help="SQLite database to read (default: the project's urls.sqlite).")
    parser.add_argument("--host", default="127.0.0.1",
                        help="Bind address (default: 127.0.0.1, loopback only).")
    parser.add_argument("--port", type=int, default=8420)
    parser.add_argument("--analyst-db", metavar="PATH", default=None,
                        help="Analyst data (labels, watchlists, alerts); the only database "
                             "the explorer writes to (default: analyst.sqlite next to --path).")
    parser.add_argument("--graph-refresh", type=float, default=600, metavar="SECONDS",
                        help="Rebuild the graph snapshot this often (default: 600). "
                             "For 24/7 crawl+web use a larger value (e.g. 3600) to reduce DB load/WAL pinning.")
    parser.add_argument("--search-index", metavar="PATH", default=None,
                        help="Full-text search index, a derived file rebuilt in the background "
                             "(default: <db>.search.sqlite next to --path).")
    parser.add_argument("--search-refresh", type=float, default=900, metavar="SECONDS",
                        help="Rebuild the search index this often (default: 900). "
                             "For 24/7 crawl+web use a larger value (e.g. 3600) to reduce DB load/WAL pinning.")
    parser.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                        help="Colourise console output (default: auto, only on a TTY).")
    args = parser.parse_args(argv)
    setup_console_logging(False, False, color=args.color)

    db_path = Path(args.path)
    if not db_path.exists():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 2

    try:
        loopback = ipaddress.ip_address(args.host).is_loopback
    except ValueError:
        loopback = args.host in ("localhost",)
    if not loopback:
        print("WARNING: binding a non-loopback address exposes sensitive crawl data "
              "to the network and disables writes to the analyst database. "
              "Use 127.0.0.1 unless you really know what you are doing.", file=sys.stderr)

    server_cls = ExplorerServerV6 if ":" in args.host else ExplorerServer
    try:
        httpd = server_cls((args.host, args.port), Handler)
    except OSError as e:
        print(f"Cannot listen on {args.host}:{args.port}: {e}", file=sys.stderr)
        return 1
    bound_port = httpd.server_address[1]
    try:
        httpd.writes_allowed = loopback
        httpd.db_path = db_path
        httpd.analyst_path = (Path(args.analyst_db) if args.analyst_db
                              else analyst_db.default_path(db_path))
        analyst_db.AnalystDB(httpd.analyst_path).close()  # create the schema once
        httpd.responses = ResponseCache()
        httpd.graph = GraphCache(lambda: store.ReadOnlyDatabase(db_path), args.graph_refresh)
        httpd.allowed_hosts = _allowed_hosts(args.host, bound_port)
        httpd.search = SearchIndex(db_path, Path(args.search_index) if args.search_index
                                   else default_search_path(db_path), args.search_refresh)
        httpd.graph.start()
        httpd.search.start()
    except BaseException:  # never leave the bound socket open on a setup failure
        httpd.server_close()
        raise

    def _prewarm():
        # Build every memoized lookup (host summary, langs, clusters, series)
        # in the background so the first page view never pays the big scans.
        try:
            db = store.ReadOnlyDatabase(db_path)
            try:
                store.prewarm(db)
            finally:
                db.close()
        except Exception:
            logging.getLogger(__name__).exception("prewarm failed")
    threading.Thread(target=_prewarm, name="prewarm", daemon=True).start()

    emit("INFO", f"DarkCrawl web explorer (read-only) on http://{args.host}:{bound_port}/  "
          f"[db: {db_path}]", "heading")
    emit("INFO", "Building the graph snapshot in the background; press Ctrl+C to stop.", "dim")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
