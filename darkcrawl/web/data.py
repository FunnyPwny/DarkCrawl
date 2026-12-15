# data.py
"""Read-only data access for the web explorer.

Reuses the crawler's query layer by subclassing ``darkcrawl.db.Database`` with a
read-only connection (``mode=ro`` + ``PRAGMA query_only``). No writes, no crawls,
no schema changes. The crawler keeps its own writable connection; WAL lets this
reader see live committed data while a crawl runs.

Each request opens its own connection (cheap; WAL readers never block each
other), so one slow query cannot stall the rest of the site.
"""
import bisect
import json
import logging
import random
import sqlite3
import threading
import time
from pathlib import Path

from ..categorize import CATEGORIES, group_name
from ..codes import State
from ..db import STATE_CODES
from ..db import Database as _CrawlerDatabase
from ..operators import KIND_LABELS

PROJECT_ROOT = Path(__file__).resolve().parents[2]   # .../crawler
DEFAULT_DB = PROJECT_ROOT / "urls.sqlite"


class ReadOnlyDatabase(_CrawlerDatabase):
    """A crawler Database opened strictly read-only; inherits all read methods."""

    def __init__(self, path):
        self.path = path  # base __init__ is bypassed; the memo rebuild needs this
        self.lock = threading.RLock()
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        # isolation_level=None (autocommit): a long-lived read transaction would
        # pin the WAL and prevent checkpoints while the 24/7 crawler writes.
        self.conn = sqlite3.connect(uri, uri=True, check_same_thread=False,
                                    isolation_level=None)
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA query_only=ON")
        self.site_cache = {}

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


class _Memo:
    """Tiny thread-safe TTL memo for whole-database lookups shared by views."""

    def __init__(self):
        self._lock = threading.Lock()
        self._values: dict = {}
        self._refreshing: dict = {}  # key -> Event of the in-flight rebuild

    def get(self, key, ttl, compute):
        now = time.monotonic()
        with self._lock:
            hit = self._values.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
            event = self._refreshing.get(key)
            owner = event is None
            if owner:
                event = self._refreshing[key] = threading.Event()
        if not owner and event is not None:
            event.wait(60)  # join the one in-flight computation
            with self._lock:
                hit = self._values.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
        try:
            value = compute()
            with self._lock:
                if len(self._values) > 512:
                    self._values.clear()  # bound memory (per-domain keys)
                self._values[key] = (time.monotonic(), value)
            return value
        finally:
            if owner and event is not None:
                with self._lock:
                    self._refreshing.pop(key, None)
                event.set()

    def get_stale(self, key, ttl, compute):
        """Stale-while-revalidate: an expired-but-present value is returned
        immediately while a background thread rebuilds. A cold key (nothing
        cached yet) waits for the single in-flight rebuild instead of piling
        duplicate full-table scans onto the disk."""
        now = time.monotonic()
        with self._lock:
            hit = self._values.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
            ev = self._refreshing.get(key)
            if ev is None:
                ev = threading.Event()
                self._refreshing[key] = ev
                threading.Thread(target=self._recompute, args=(key, compute, ev),
                                 daemon=True, name=f"memo-{key}").start()
            stale = hit[1] if hit else None
        if hit is not None:
            return stale  # expired but present (even a cached None): never block the request
        deadline = time.monotonic() + 180  # cold key: join the one running rebuild
        while not ev.wait(30) and time.monotonic() < deadline:
            pass
        with self._lock:
            hit = self._values.get(key)
            if hit:
                return hit[1]
        value = compute()  # rebuild failed or timed out: do it ourselves
        with self._lock:
            if len(self._values) > 512:
                self._values.clear()  # bound memory (per-domain keys)
            self._values[key] = (time.monotonic(), value)
        return value

    def _recompute(self, key, compute, ev):
        try:
            value = compute()
            with self._lock:
                if len(self._values) > 512:
                    self._values.clear()
                self._values[key] = (time.monotonic(), value)
        except Exception:
            logging.getLogger(__name__).exception("memo rebuild failed for %s", key)
        finally:
            with self._lock:
                self._refreshing.pop(key, None)
            ev.set()


_memo = _Memo()


def _key(db, name: str) -> str:
    """Memo key scoped to the database: _Memo is process-global and may see several."""
    return f"{db.path}:{name}"


def _bg(db, fn):
    """Memo compute on its OWN read-only connection: a background rebuild may
    run after the requesting connection was closed, and touching a closed
    sqlite3 connection from another thread segfaults the process."""
    def compute():
        d = ReadOnlyDatabase(db.path)
        try:
            return fn(d)
        finally:
            d.close()
    return compute


def _langs(db):
    # whole-DB scan (~25 s cold on 12M pages): rebuilt in the background
    return _memo.get_stale(_key(db, "host_langs"), 60, _bg(db, lambda d: d.host_langs()))


def _clusters(db):
    # whole-DB scan (~25 s cold): rebuilt in the background
    return _memo.get_stale(_key(db, "clone_clusters"), 60, _bg(db, lambda d: d.clone_clusters()))


def _categories(db):
    return _memo.get(_key(db, "host_categories"), 30, db.host_category_map)


def _clone_index(db) -> dict:
    """domain -> (group id, content hash, bytes, copies, members), one snapshot.

    The member list travels with the entry: reading _clusters() again could see a
    newer memo value (different TTLs) and give an out-of-range group id or the
    wrong siblings.
    """
    def build(d):
        index: dict = {}
        for gid, (chash, nbytes, members) in enumerate(_clusters(d)):
            entry = (gid, chash, nbytes, len(members), members)
            for domain, _title in members:
                index.setdefault(domain, entry)
        return index
    return _memo.get(_key(db, "clone_index"), 30, lambda: build(db))


def _clone_map(db):
    clone_of: dict = {}
    for gid, (_hash, _bytes, members) in enumerate(_clusters(db)):
        for domain, _title in members:
            clone_of.setdefault(domain, (gid, len(members)))
    return clone_of


def host_summary(db):
    """One row per host with page/state counts, language and clone membership.

    Stale-while-revalidate: the first caller builds it, later callers get the
    cached rows instantly while a background thread rebuilds after the TTL.
    The background rebuild opens its OWN read-only connection: the caller's
    request-scoped connection is closed when the request ends, and touching a
    closed sqlite3 connection from another thread segfaults the process."""
    return _memo.get_stale(_key(db, "host_summary"), 30, _bg(db, _host_summary))


def prewarm(db):
    """Build every memoized whole-DB lookup once, in the background, so the
    first request after a start never pays the big scans."""
    host_summary(db)
    _langs(db)
    _clusters(db)
    _categories(db)
    activity_series(db)
    latency_stats(db)
    growth_series(db)


def _host_summary(db):
    # Cheaper than one 3-table GROUP BY over every page: done counts are already
    # trigger-maintained in wiki.done_count, page counts come from a single-table
    # index scan, and failed/captcha states from the (state, depth) index.
    rows = db.conn.execute(
        "SELECT w.id, w.domain, w.title, w.first_discovered, w.last_seen, w.failures, "
        "w.done_count FROM wiki w"
    ).fetchall()
    pages = dict(db.conn.execute("SELECT site_id, COUNT(*) FROM pages GROUP BY site_id"))
    states: dict = {}
    for sid, state, n in db.conn.execute(
            "SELECT p.site_id, f.state, COUNT(*) FROM frontier f "
            "JOIN pages p ON p.id = f.page_id WHERE f.state IN (?, ?) "
            "GROUP BY p.site_id, f.state",
            (STATE_CODES[State.FAILED], STATE_CODES[State.CAPTCHA])):
        states.setdefault(sid, {})[state] = n
    langs = _langs(db)
    clone_of = _clone_map(db)
    categories = _categories(db)
    out = []
    for sid, domain, title, first, last, failures, done in rows:
        cg, cs = clone_of.get(domain, (-1, 1))
        st = states.get(sid, {})
        out.append({
            "domain": domain, "title": title or "", "first_seen": first,
            "last_seen": last, "failures": failures or 0, "pages": pages.get(sid, 0),
            "done": done or 0, "failed": st.get(STATE_CODES[State.FAILED], 0),
            "captcha": st.get(STATE_CODES[State.CAPTCHA], 0),
            "lang": langs.get(domain, ""), "clone_group": cg, "clone_size": cs,
            "category": categories.get(domain, ("unknown",))[0],
        })
    return out


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _filter_sort(rows, q="", lang="", clone="", state="", sort="pages",
                 direction="desc", category=""):
    q = (q or "").lower()
    if q:
        rows = [r for r in rows
                if q in r["domain"].lower() or q in r["title"].lower()]
    if lang:
        rows = [r for r in rows if r["lang"] == lang]
    if category:
        rows = [r for r in rows if r.get("category") == category]
    if clone == "1":
        rows = [r for r in rows if r["clone_group"] >= 0]
    if state in ("done", "failed", "captcha"):
        rows = [r for r in rows if r[state] > 0]
    elif state == "reachable":
        rows = [r for r in rows if r["done"] > 0]
    elif state == "unreachable":  # same rule as the red health colour
        rows = [r for r in rows if r["done"] == 0 and r["failed"] > 0]
    key = sort if sort in ("domain", "pages", "done", "failed", "captcha",
                           "last_seen", "lang", "category") else "pages"
    reverse = direction != "asc"
    text = key in ("domain", "lang", "category")
    present = [r for r in rows if r.get(key) not in (None, "")]
    missing = [r for r in rows if r.get(key) in (None, "")]
    present.sort(key=lambda r: r[key].lower() if text else r[key], reverse=reverse)
    return present + missing  # hosts without a value always go last


def _paginate(rows, page=1, size=50):
    total = len(rows)
    size = max(1, min(_int(size, 50), 200))
    page = max(1, _int(page, 1))
    start = (page - 1) * size
    return {"total": total, "page": page, "size": size,
            "rows": rows[start:start + size]}


def filter_hosts(rows, q="", lang="", clone="", state="", sort="pages",
                  direction="desc", page=1, size=50, category=""):
    return _paginate(_filter_sort(rows, q=q, lang=lang, clone=clone, state=state,
                                  sort=sort, direction=direction, category=category),
                     page=page, size=size)


# Ordered-result cache for /api/hosts: key = filter/sort params, value =
# (summary list object, filtered+sorted rows). Sorting ~58k rows costs tens of ms,
# so flipping pages or re-sorting within one view must reuse the ordered list;
# when host_summary() rebuilds (new list object) all cached orders are stale.
_order_cache: dict = {}
_order_lock = threading.Lock()
_ORDER_CACHE_MAX = 32  # one ordered host list per entry; see hosts_page


def hosts_page(db, q="", lang="", clone="", state="", sort="pages",
               direction="desc", page=1, size=50, category=""):
    """Filter + sort + paginate the memoized host summary in one call."""
    rows = host_summary(db)
    key = (q.lower(), lang, category, clone, state, sort, direction)
    with _order_lock:
        hit = _order_cache.get(key)
        if hit is not None and hit[0] is not rows:
            _order_cache.clear()  # summary was rebuilt since; every order is stale
            hit = None
        if hit is None:
            if len(_order_cache) >= _ORDER_CACHE_MAX:
                # Each entry holds a full ordered host list: bound the cache.
                _order_cache.clear()
            hit = (rows, _filter_sort(rows, q=q, lang=lang, clone=clone, state=state,
                                      sort=sort, direction=direction, category=category))
            _order_cache[key] = hit
        ordered = hit[1]
    return _paginate(ordered, page=page, size=size)


def host_detail(db, domain, fresh=False):
    """One host's page. Memoized per domain (big hosts cost ~0.5 s to build);
    after the TTL the rebuild happens in a background thread. Callers that
    must see the latest triage state (e.g. report.py) pass fresh=True."""
    domain = (domain or "").strip().lower()
    if fresh:
        return _host_detail(db, domain)
    return _memo.get_stale(f"{db.path}:host:{domain}", 30,
                           _bg(db, lambda d: _host_detail(d, domain)))


def _host_detail(db, domain):
    wiki = db.conn.execute(
        "SELECT id, domain, title, first_discovered, last_seen, failures, next_retry_at "
        "FROM wiki WHERE domain = ?", (domain,)
    ).fetchone()
    if not wiki:
        return None
    sid, domain, title, first, last, failures, retry_at = wiki
    langs = _langs(db)
    siblings = []
    entry = _clone_index(db).get(domain)
    if entry is not None:
        gid, chash, nbytes, copies, members = entry
        siblings = [{"domain": d, "title": t or ""} for d, t in members if d != domain]
        clone_info = {"group": gid, "hash": chash, "bytes": nbytes, "copies": copies}
    else:
        clone_info = None

    pages = db.conn.execute(
        """
        SELECT p.scheme, p.path, p.content_bytes, p.lang, f.state, f.last_status,
               f.last_source, f.last_error, f.fetched_at, f.depth, p.content_hash
        FROM pages p LEFT JOIN frontier f ON f.page_id = p.id
        WHERE p.site_id = ? ORDER BY p.path LIMIT 500
        """, (sid,)
    ).fetchall()
    page_rows = [{
        "scheme": "https" if s == 1 else "http", "path": path, "bytes": nbytes,
        "lang": lang or "", "state": state, "status": status, "source": source,
        "error": error or "", "fetched_at": fetched, "depth": depth, "hash": chash or "",
    } for s, path, nbytes, lang, state, status, source, error, fetched, depth, chash in pages]

    def neighbors(col, other):
        return db.conn.execute(
            f"""SELECT w.domain, COUNT(*) FROM links l
                JOIN wiki w ON w.id = l.{other}
                WHERE l.{col} = ? AND l.src_site_id != l.dst_site_id
                GROUP BY l.{other} ORDER BY 2 DESC LIMIT 50""", (sid,)
        ).fetchall()

    def redirects(col, other):
        return [d for (d,) in db.conn.execute(
            f"""SELECT DISTINCT w.domain FROM links l JOIN wiki w ON w.id = l.{other}
                WHERE l.{col} = ? AND l.kind = 'redirect' AND l.src_site_id != l.dst_site_id
                LIMIT 50""", (sid,))]

    out_links = [{"domain": d, "weight": n} for d, n in neighbors("src_site_id", "dst_site_id")]
    in_links = [{"domain": d, "weight": n} for d, n in neighbors("dst_site_id", "src_site_id")]

    attempts = db.conn.execute(
        """SELECT a.at, a.source, a.status, a.error, a.duration
           FROM fetch_attempts a JOIN pages p ON p.id = a.page_id
           WHERE p.site_id = ? ORDER BY a.at DESC LIMIT 50""", (sid,)
    ).fetchall()
    attempt_rows = [{"at": at, "source": src, "status": st, "error": err or "",
                     "duration": dur} for at, src, st, err, dur in attempts]

    captchas = db.conn.execute(
        """SELECT c.kind, c.tier, c.signals, c.detected_at
           FROM captchas c JOIN pages p ON p.id = c.page_id
           WHERE p.site_id = ? ORDER BY c.detected_at DESC LIMIT 50""", (sid,)
    ).fetchall()
    captcha_rows = [{"kind": k, "tier": t, "signals": s, "at": at}
                    for k, t, s, at in captchas]

    category = None
    # Separate lookups: a database that predates one table must not hide the other.
    row = (db._optional(
        "SELECT category, score, method, secondary, terms, updated_at "
        "FROM host_categories WHERE site_id = ?", (sid,)) or [None])[0]
    excerpt = (db._optional(
        "SELECT excerpt, from_root, fetched_at FROM host_text WHERE site_id = ?",
        (sid,)) or [None])[0]
    if row and row[0] == "csam_suspected":
        # Never served by the explorer. The excerpt stays in the database only so a
        # false positive can be re-checked from the CLI (docs/SECURITY_ANALYSIS.md §2).
        excerpt = None
    if row:
        cat, score, method, secondary, terms, updated = row
        try:
            parsed_terms = json.loads(terms or "[]")
        except (TypeError, ValueError):  # a corrupt legacy row must not 500 the host page
            parsed_terms = []
        if cat == "csam_suspected":
            # The matched terms are CSAM wording from the host: withhold them too,
            # like the excerpt (docs/SECURITY_ANALYSIS.md §2).
            parsed_terms = []
        category = {"key": cat, "label": CATEGORIES.get(cat, (cat,))[0], "score": score,
                    "method": method, "secondary": secondary,
                    "secondary_label": CATEGORIES.get(secondary, (secondary,))[0] if secondary else None,
                    "terms": parsed_terms, "updated_at": updated}

    return {
        "domain": domain, "title": title or "", "first_seen": first,
        "last_seen": last, "failures": failures or 0, "next_retry_at": retry_at,
        "lang": langs.get(domain, ""), "clone": clone_info, "clone_siblings": siblings,
        "pages": page_rows, "out_links": out_links, "in_links": in_links,
        "attempts": attempt_rows, "captchas": captcha_rows,
        "category": category,
        **_triage_detail(db, sid),
        "history": host_history(db, sid),
        "redirects_to": redirects("src_site_id", "dst_site_id"),
        "redirected_from": redirects("dst_site_id", "src_site_id"),
        "excerpt": ({"text": excerpt[0], "from_root": bool(excerpt[1]), "fetched_at": excerpt[2]}
                    if excerpt else None),
    }


def wallet_summary(confirmed, unconfirmed, txs, first_h, last_h, checked) -> str:
    """One-line Electrum enrichment summary, or "" when the address was never checked."""
    if checked is None:
        return ""
    btc = ((confirmed or 0) + (unconfirmed or 0)) / 1e8
    when = time.strftime("%Y-%m-%d", time.localtime(checked))
    blocks = f" · blocks {first_h}–{last_h}" if first_h else ""
    return f"balance {btc:.8f} BTC · {txs or 0} transaction(s){blocks} · checked {when}"


def _triage_detail(db, sid):
    """Identifiers, operator cluster, mirror family and flags of one host."""
    ident_rows = db._optional(
        "SELECT i.kind, i.value, i.pages, i.first_seen, i.last_seen "
        "FROM identifiers i WHERE i.site_id = ? ORDER BY i.kind, i.value", (sid,))
    wallets: dict = {}
    values = [v for _, v, *_ in ident_rows]
    if values:  # wallet data separately: a missing table must not hide the identifiers
        marks = ",".join("?" for _ in values)
        wallets = {v: rest for v, *rest in db._optional(
            f"SELECT value, confirmed_sat, unconfirmed_sat, tx_count, first_height, "
            f"last_height, checked_at FROM wallet_info WHERE value IN ({marks})", values)}
    idents = [{"kind": k, "label": KIND_LABELS.get(k, k), "value": v, "pages": n,
               "first_seen": f, "last_seen": last,
               "wallet": wallet_summary(*wallets[v]) if v in wallets else ""}
              for k, v, n, f, last in ident_rows]

    def cluster(kind):
        row = db._optional("SELECT cluster_id FROM host_clusters WHERE site_id = ? AND kind = ?",
                           (sid, kind))
        if not row:
            return None
        cid = row[0][0]
        members = db._optional(
            "SELECT w.domain, w.title FROM host_clusters c JOIN wiki w ON w.id = c.site_id "
            "WHERE c.kind = ? AND c.cluster_id = ? AND c.site_id != ? LIMIT 100",
            (kind, cid, sid))
        size = (db._optional(
            "SELECT COUNT(*) FROM host_clusters WHERE kind = ? AND cluster_id = ?",
            (kind, cid)) or [[0]])[0][0]
        return {"id": cid, "size": size,
                "members": [{"domain": d, "title": t or ""} for d, t in members]}

    operator = cluster("operator")
    if operator:
        operator["shared"] = [
            {"kind": k, "label": KIND_LABELS.get(k, k), "value": v, "hosts": n}
            for k, v, n in db._optional(
                "SELECT i.kind, i.value, COUNT(DISTINCT o.site_id) FROM identifiers i "
                "JOIN identifiers o ON o.kind = i.kind AND o.value = i.value "
                "JOIN host_clusters c ON c.site_id = o.site_id AND c.kind = 'operator' "
                "AND c.cluster_id = ? WHERE i.site_id = ? GROUP BY i.kind, i.value "
                "HAVING COUNT(DISTINCT o.site_id) > 1", (operator["id"], sid))]
    flags = [{"flag": f, "related": r, "detail": d, "score": sc}
             for f, r, d, sc in db._optional(
                 "SELECT f.flag, w.domain, f.detail, f.score FROM host_flags f "
                 "LEFT JOIN wiki w ON w.id = f.related_site_id WHERE f.site_id = ?", (sid,))]
    copies = [{"domain": d, "flag": f, "detail": det, "score": sc}
              for d, f, det, sc in db._optional(
                  "SELECT w.domain, f.flag, f.detail, f.score FROM host_flags f "
                  "JOIN wiki w ON w.id = f.site_id WHERE f.related_site_id = ? "
                  "ORDER BY f.flag DESC, f.score DESC LIMIT 100", (sid,))]
    return {"identifiers": idents, "operator": operator, "mirror_family": cluster("mirror"),
            "flags": flags, "copies": copies}


def operators_payload(db):
    """Operator clusters (largest first) and phishing / mirror flags."""
    rows = db._optional(
        "SELECT c.cluster_id, w.domain, w.title, COALESCE(hc.category, 'unknown') "
        "FROM host_clusters c JOIN wiki w ON w.id = c.site_id "
        "LEFT JOIN host_categories hc ON hc.site_id = c.site_id WHERE c.kind = 'operator'")
    clusters: dict = {}
    for cid, domain, title, cat in rows:
        cl = clusters.setdefault(cid, {"id": cid, "hosts": [], "categories": []})
        cl["hosts"].append({"domain": domain, "title": title or "", "category": cat})
        cl["categories"].append(cat)
    shared = db._optional(
        "SELECT c.cluster_id, i.kind, i.value, COUNT(DISTINCT i.site_id) FROM identifiers i "
        "JOIN host_clusters c ON c.site_id = i.site_id AND c.kind = 'operator' "
        "GROUP BY c.cluster_id, i.kind, i.value HAVING COUNT(DISTINCT i.site_id) > 1")
    for cid, kind, value, n in shared:
        if cid in clusters:
            clusters[cid].setdefault("shared", []).append(
                {"kind": kind, "label": KIND_LABELS.get(kind, kind), "value": value, "hosts": n})
    out = []
    for cl in sorted(clusters.values(), key=lambda c: (-len(c["hosts"]), c["id"])):
        cl["size"] = len(cl["hosts"])
        cl["name"] = group_name(cl.pop("categories"))
        cl["hosts"] = cl["hosts"][:30]
        cl["shared"] = sorted(cl.get("shared", []), key=lambda x: -x["hosts"])[:20]
        out.append(cl)
    flags = []
    for flag in ("phishing_suspected", "copy_of", "mirror_of"):  # each listed separately
        flags += [{"domain": d, "title": t or "", "flag": f, "related": r, "related_title": rt or "",
                   "detail": det, "score": sc}
                  for d, t, f, r, rt, det, sc in db._optional(
                      "SELECT w.domain, w.title, f.flag, r.domain, r.title, f.detail, f.score "
                      "FROM host_flags f JOIN wiki w ON w.id = f.site_id "
                      "LEFT JOIN wiki r ON r.id = f.related_site_id WHERE f.flag = ? "
                      "ORDER BY f.score DESC, r.domain LIMIT 300", (flag,))]
    flag_counts = dict(db._optional("SELECT flag, COUNT(*) FROM host_flags GROUP BY flag"))
    counts = dict(db._optional("SELECT kind, COUNT(*) FROM identifiers GROUP BY kind"))
    return {"clusters": out[:200], "cluster_count": len(out), "flags": flags,
            "flag_counts": flag_counts,
            "identifier_counts": {KIND_LABELS.get(k, k): n for k, n in counts.items()}}


def categories_payload(db):
    """Category counts (with labels/colours) and how they were decided."""
    rows = db._optional(
        "SELECT category, method, COUNT(*), MAX(updated_at) FROM host_categories "
        "GROUP BY category, method")  # a missing table is an empty view, a lock is not
    by_cat: dict = {}
    updated = None
    for cat, method, n, at in rows:
        entry = by_cat.setdefault(cat, {"key": cat, "hosts": 0, "methods": {}})
        entry["hosts"] += n
        entry["methods"][method] = n
        updated = max(updated or 0, at or 0)
    out = []
    for key, (label, color) in CATEGORIES.items():
        entry = by_cat.get(key, {"key": key, "hosts": 0, "methods": {}})
        out.append({**entry, "label": label, "color": color})
    out.sort(key=lambda e: (e["key"] == "unknown", -e["hosts"]))
    return {"categorised": bool(rows), "updated_at": updated, "rows": out}


def clones_payload(db):
    return [{"group": gid, "hash": chash, "bytes": nbytes, "copies": len(members),
             "members": [{"domain": d, "title": t or ""} for d, t in members]}
            for gid, (chash, nbytes, members) in enumerate(_clusters(db))]


def langs_payload(db):
    langs = _langs(db)
    counts: dict = {}
    for lang in langs.values():
        counts[lang] = counts.get(lang, 0) + 1
    total = db.conn.execute("SELECT COUNT(*) FROM wiki").fetchone()[0]
    rows = [{"lang": k, "hosts": n} for k, n in
            sorted(counts.items(), key=lambda x: -x[1])]
    unknown = total - len(langs)
    if unknown > 0:
        rows.append({"lang": "(unknown)", "hosts": unknown})
    return {"total_hosts": total, "with_lang": len(langs), "rows": rows}


# ------------------------------------------------------------- run/activity stats

def _bucket_for(span):
    if span <= 3 * 3600:
        return 600          # 10 min
    if span <= 12 * 3600:
        return 1800         # 30 min
    if span <= 2 * 86400:
        return 3600         # 1 h
    if span <= 14 * 86400:
        return 21600        # 6 h
    return 86400            # 1 day


def runs_overview(db):
    rows = db.conn.execute(
        """
        SELECT r.id, r.started_at, r.finished_at, r.targets,
               COUNT(a.id) AS attempts,
               SUM(CASE WHEN a.source = 'light' THEN 1 ELSE 0 END) AS light,
               SUM(CASE WHEN a.source = 'browser' THEN 1 ELSE 0 END) AS browser,
               SUM(CASE WHEN a.id IS NOT NULL AND a.error IS NULL THEN 1 ELSE 0 END) AS ok,
               ROUND(AVG(a.duration), 1) AS avg_dur
        FROM crawl_runs r LEFT JOIN fetch_attempts a ON a.run_id = r.id
        GROUP BY r.id ORDER BY r.id DESC
        """
    ).fetchall()
    out = []
    for rid, started, finished, targets, attempts, light, browser, ok, avg_dur in rows:
        try:
            ntargets = len(json.loads(targets)) if targets else 0
        except (ValueError, TypeError):
            ntargets = 0
        out.append({
            "id": rid, "started": started, "finished": finished,
            "duration": (finished - started) if finished else None,
            "targets": ntargets, "attempts": attempts or 0, "light": light or 0,
            "browser": browser or 0, "ok": ok or 0, "avg_dur": avg_dur,
            "running": finished is None,
        })
    return out


def activity_series(db):
    """Fetch-attempt activity over time. The full fetch_attempts scan runs in a
    background thread (stale-while-revalidate), so requests never wait on it."""
    return _memo.get_stale(_key(db, "activity_series"), 60, _bg(db, _activity_series))


def _activity_series(db):
    first, last = db.conn.execute(
        "SELECT MIN(at), MAX(at) FROM fetch_attempts").fetchone()
    if not first:
        return {"bucket": 3600, "rows": [], "summary": {}}
    bucket = _bucket_for(last - first)
    # One scan instead of two: per-bucket rows, with the grand totals summed
    # from the same rows (COUNT/SUM ignore NULLs, like the old AVG did).
    rows = db.conn.execute(
        """
        SELECT CAST(at / ? AS INTEGER) * ? AS b, COUNT(*),
               SUM(CASE WHEN source = 'light' THEN 1 ELSE 0 END),
               SUM(CASE WHEN source = 'browser' THEN 1 ELSE 0 END),
               SUM(CASE WHEN error IS NULL THEN 1 ELSE 0 END),
               SUM(duration), COUNT(duration)
        FROM fetch_attempts GROUP BY b ORDER BY b
        """, (bucket, bucket)
    ).fetchall()
    attempts = sum(r[1] for r in rows)
    light = sum(r[2] or 0 for r in rows)
    browser = sum(r[3] or 0 for r in rows)
    ok = sum(r[4] or 0 for r in rows)
    dur_n = sum(r[6] or 0 for r in rows)
    avg_dur = round((sum(r[5] or 0 for r in rows)) / dur_n, 1) if dur_n else None
    return {
        "bucket": bucket,
        "rows": [{"t": b, "total": t, "light": li, "browser": br, "ok": o}
                 for b, t, li, br, o, _sd, _dn in rows],
        "summary": {"attempts": attempts, "ok": ok, "fail": attempts - ok,
                    "light": light, "browser": browser,
                    "avg_dur": avg_dur, "first": first, "last": last},
    }


def growth_series(db):
    """Host/link growth over time. The links part scans tens of millions of rows
    (no index on first_seen, and the web may not write to the crawl DB), so it
    is rebuilt in a background thread every 5 min; requests get the cached
    series instantly."""
    return _memo.get_stale(_key(db, "growth_series"), 300, _bg(db, _growth_series))


def _growth_series(db):
    span = db.conn.execute("SELECT MIN(at), MAX(at) FROM fetch_attempts").fetchone()
    bucket = _bucket_for((span[1] - span[0]) if span[0] else 86400)
    hosts = db.conn.execute(
        "SELECT CAST(first_discovered / ? AS INTEGER) * ? b, COUNT(*) "
        "FROM wiki WHERE first_discovered IS NOT NULL GROUP BY b ORDER BY b",
        (bucket, bucket)).fetchall()
    links = db.conn.execute(
        "SELECT CAST(first_seen / ? AS INTEGER) * ? b, COUNT(*) "
        "FROM links WHERE first_seen IS NOT NULL GROUP BY b ORDER BY b",
        (bucket, bucket)).fetchall()
    return {"bucket": bucket,
            "hosts": [{"t": t, "n": n} for t, n in hosts],
            "links": [{"t": t, "n": n} for t, n in links]}


def top_errors(db, limit=12):
    rows = db.conn.execute(
        "SELECT error, COUNT(*) n FROM fetch_attempts WHERE error IS NOT NULL "
        "GROUP BY error ORDER BY n DESC LIMIT ?", (limit,)).fetchall()
    return [{"error": e, "n": n} for e, n in rows]


def run_detail(db, run_id):
    run = db.conn.execute(
        "SELECT id, started_at, finished_at, targets FROM crawl_runs WHERE id=?",
        (run_id,)).fetchone()
    if not run:
        return None
    rid, started, finished, targets = run
    try:
        ntargets = len(json.loads(targets)) if targets else 0
    except (ValueError, TypeError):
        ntargets = 0
    attempts, ok, light, browser, avg_dur, max_dur = db.conn.execute(
        """
        SELECT COUNT(*), SUM(CASE WHEN error IS NULL THEN 1 ELSE 0 END),
               SUM(CASE WHEN source = 'light' THEN 1 ELSE 0 END),
               SUM(CASE WHEN source = 'browser' THEN 1 ELSE 0 END),
               ROUND(AVG(duration), 1), ROUND(MAX(duration), 1)
        FROM fetch_attempts WHERE run_id=?
        """, (rid,)).fetchone()
    attempts = attempts or 0
    ok = ok or 0
    errors = db.conn.execute(
        "SELECT error, COUNT(*) n FROM fetch_attempts WHERE run_id=? AND error IS NOT NULL "
        "GROUP BY error ORDER BY n DESC LIMIT 12", (rid,)).fetchall()
    pages = db.conn.execute(
        """
        SELECT w.domain, p.scheme, p.path, COUNT(*) n,
               SUM(CASE WHEN a.error IS NULL THEN 1 ELSE 0 END) ok
        FROM fetch_attempts a JOIN pages p ON p.id=a.page_id JOIN wiki w ON w.id=p.site_id
        WHERE a.run_id=? GROUP BY a.page_id ORDER BY n DESC LIMIT 100
        """, (rid,)).fetchall()
    recent = db.conn.execute(
        """
        SELECT a.at, a.source, a.status, a.error, a.duration, w.domain, p.path
        FROM fetch_attempts a JOIN pages p ON p.id=a.page_id JOIN wiki w ON w.id=p.site_id
        WHERE a.run_id=? ORDER BY a.at DESC LIMIT 100
        """, (rid,)).fetchall()
    return {
        "run": {"id": rid, "started": started, "finished": finished,
                "duration": (finished - started) if finished else None,
                "targets": ntargets, "running": finished is None},
        "summary": {"attempts": attempts, "ok": ok, "fail": attempts - ok,
                    "light": light or 0, "browser": browser or 0,
                    "avg_dur": avg_dur, "max_dur": max_dur},
        "errors": [{"error": e, "n": n} for e, n in errors],
        "pages": [{"domain": d, "scheme": "https" if s == 1 else "http",
                   "path": pa, "attempts": n, "ok": o or 0} for d, s, pa, n, o in pages],
        "attempts": [{"at": at, "source": src, "status": st, "error": err or "",
                      "duration": dur, "domain": d, "path": pa}
                     for at, src, st, err, dur, d, pa in recent],
    }


def latency_stats(db):
    """Latency stats; several fetch_attempts scans, rebuilt in the background."""
    return _memo.get_stale(_key(db, "latency_stats"), 60, _bg(db, _latency_stats))


def _latency_stats(db):
    first, last = db.conn.execute(
        "SELECT MIN(at), MAX(at) FROM fetch_attempts WHERE duration IS NOT NULL").fetchone()
    if not first:
        return {"bucket": 3600, "over_time": [], "distribution": [], "slow_hosts": [], "tiers": {}}
    bucket = _bucket_for(last - first)
    over = db.conn.execute(
        """
        SELECT CAST(at / ? AS INTEGER) * ? b, ROUND(AVG(duration), 1),
               ROUND(MAX(duration), 1), COUNT(*)
        FROM fetch_attempts WHERE duration IS NOT NULL GROUP BY b ORDER BY b
        """, (bucket, bucket)).fetchall()
    dist = db.conn.execute(
        """
        SELECT SUM(CASE WHEN duration < 1 THEN 1 ELSE 0 END),
               SUM(CASE WHEN duration >= 1 AND duration < 5 THEN 1 ELSE 0 END),
               SUM(CASE WHEN duration >= 5 AND duration < 15 THEN 1 ELSE 0 END),
               SUM(CASE WHEN duration >= 15 AND duration < 30 THEN 1 ELSE 0 END),
               SUM(CASE WHEN duration >= 30 AND duration < 60 THEN 1 ELSE 0 END),
               SUM(CASE WHEN duration >= 60 THEN 1 ELSE 0 END)
        FROM fetch_attempts WHERE duration IS NOT NULL
        """).fetchone()
    labels = ["<1s", "1–5s", "5–15s", "15–30s", "30–60s", "≥60s"]
    slow = db.conn.execute(
        """
        SELECT w.domain, ROUND(AVG(a.duration), 1) avg, COUNT(*) n
        FROM fetch_attempts a JOIN pages p ON p.id=a.page_id JOIN wiki w ON w.id=p.site_id
        WHERE a.duration IS NOT NULL GROUP BY w.domain HAVING n >= 2 ORDER BY avg DESC LIMIT 15
        """).fetchall()
    tiers = db.conn.execute(
        "SELECT source, ROUND(AVG(duration), 1), COUNT(*) FROM fetch_attempts "
        "WHERE duration IS NOT NULL GROUP BY source").fetchall()
    return {
        "bucket": bucket,
        "over_time": [{"t": t, "avg": a, "max": mx, "n": n} for t, a, mx, n in over],
        "distribution": [{"label": label, "n": n or 0} for label, n in zip(labels, dist)],
        "slow_hosts": [{"domain": d, "avg": a, "n": n} for d, a, n in slow],
        "tiers": {src: {"avg": a, "n": n} for src, a, n in tiers},
    }


def health_stats(db):
    now = time.time()
    failing = db.conn.execute(
        "SELECT domain, failures, next_retry_at, last_seen FROM wiki "
        "WHERE failures > 0 ORDER BY failures DESC LIMIT 50").fetchall()
    backoffs = db.conn.execute(
        "SELECT domain, failures, next_retry_at FROM wiki WHERE next_retry_at > ? "
        "ORDER BY next_retry_at LIMIT 50", (now,)).fetchall()
    backoff_count = db.conn.execute(
        "SELECT COUNT(*) FROM wiki WHERE next_retry_at > ?", (now,)).fetchone()[0]
    failing_count = db.conn.execute(
        "SELECT COUNT(*) FROM wiki WHERE failures > 0").fetchone()[0]
    span = db.conn.execute("SELECT MIN(at), MAX(at) FROM fetch_attempts").fetchone()
    bucket = _bucket_for((span[1] - span[0]) if span[0] else 86400)
    trend = db.conn.execute(
        """
        SELECT CAST(at / ? AS INTEGER) * ? b,
               SUM(CASE WHEN error IS NULL THEN 1 ELSE 0 END) ok, COUNT(*) total
        FROM fetch_attempts GROUP BY b ORDER BY b
        """, (bucket, bucket)).fetchall()
    state_names = {code: name for name, code in STATE_CODES.items()}
    states = {state_names.get(s, str(s)): n for s, n in db.conn.execute(
        "SELECT state, COUNT(*) FROM frontier GROUP BY state")}
    return {
        "now": now, "failing_count": failing_count, "backoff_count": backoff_count,
        "failing": [{"domain": d, "failures": f, "next_retry_at": r, "last_seen": ls}
                    for d, f, r, ls in failing],
        "backoffs": [{"domain": d, "failures": f, "next_retry_at": r} for d, f, r in backoffs],
        "bucket": bucket,
        "success_trend": [{"t": t, "ok": o, "total": tt,
                           "rate": round(100 * o / tt, 1) if tt else 0} for t, o, tt in trend],
        "states": states,
    }


def captcha_stats(db):
    first, last = db.conn.execute(
        "SELECT MIN(detected_at), MAX(detected_at) FROM captchas").fetchone()
    kinds = db.conn.execute(
        "SELECT kind, COUNT(*) n FROM captchas GROUP BY kind ORDER BY n DESC").fetchall()
    tiers = db.conn.execute("SELECT tier, COUNT(*) FROM captchas GROUP BY tier").fetchall()
    hosts = db.conn.execute(
        """
        SELECT w.domain, COUNT(*) n FROM captchas c
        JOIN pages p ON p.id=c.page_id JOIN wiki w ON w.id=p.site_id
        GROUP BY w.domain ORDER BY n DESC LIMIT 15
        """).fetchall()
    total = db.conn.execute("SELECT COUNT(*) FROM captchas").fetchone()[0]
    trend, bucket = [], 3600
    if first:
        bucket = _bucket_for(last - first)
        rows = db.conn.execute(
            "SELECT CAST(detected_at / ? AS INTEGER) * ? b, kind, COUNT(*) "
            "FROM captchas GROUP BY b, kind ORDER BY b", (bucket, bucket)).fetchall()
        by: dict = {}
        for b, k, n in rows:
            by.setdefault(b, {})[k] = n
        trend = [{"t": b, "counts": c} for b, c in sorted(by.items())]
    return {"total": total, "bucket": bucket, "trend": trend,
            "kinds": [{"kind": k, "n": n} for k, n in kinds],
            "tiers": {t: n for t, n in tiers},
            "hosts": [{"domain": d, "n": n} for d, n in hosts]}


# ------------------------------------------------------------ evaluation

EVAL_SCAN_LIMIT = 5000  # bound one /api/eval/next request on a huge, mostly labelled DB


def _random_hosts(db, limit: int | None = None):
    """Yield (site id, domain, title) from a random id, wrapping once.

    Cheaper than ``ORDER BY random()``: SQLite would materialise and shuffle the
    whole wiki table on every call. Here a random row is usually eligible at
    once, and the worst case is one sequential pass - bounded by ``limit``.
    """
    lo, hi = db.conn.execute("SELECT MIN(id), MAX(id) FROM wiki").fetchone()
    if lo is None:
        return
    start = random.randint(lo, hi)
    seen = 0
    for sql in ("SELECT id, domain, COALESCE(title, '') FROM wiki WHERE id >= ? ORDER BY id",
                "SELECT id, domain, COALESCE(title, '') FROM wiki WHERE id < ? ORDER BY id"):
        for row in db.conn.execute(sql, (start,)):
            if limit is not None and seen >= limit:
                return
            seen += 1
            yield row


def eval_next(db, labelled: set) -> dict | None:
    """A random not-yet-labelled host, with the evidence an analyst needs to judge it.

    Hosts predicted ``csam_suspected`` are never shown for labelling. The scan is
    bounded: it may return None while a few unlabelled hosts remain far from the
    random start, and the next call starts elsewhere.
    """
    predicted = _categories(db)
    for sid, domain, title in _random_hosts(db, EVAL_SCAN_LIMIT):
        if domain in labelled or predicted.get(domain, ("unknown",))[0] == "csam_suspected":
            continue
        excerpt = db._optional("SELECT excerpt FROM host_text WHERE site_id = ?", (sid,))
        anchors = [a for (a,) in db.conn.execute(
            "SELECT anchor FROM links WHERE dst_site_id = ? AND src_site_id != dst_site_id "
            "AND anchor IS NOT NULL AND anchor != '' GROUP BY anchor "
            "ORDER BY COUNT(DISTINCT src_site_id) DESC LIMIT 12", (sid,))]
        paths = [p for (p,) in db.conn.execute(
            "SELECT path FROM pages WHERE site_id = ? ORDER BY id LIMIT 12", (sid,))]
        cat = predicted.get(domain, ("unknown", 0.0, "none"))
        return {"domain": domain, "title": title or "",
                "excerpt": (excerpt[0][0][:800] if excerpt else ""),
                "anchors": anchors, "paths": paths,
                "predicted": {"category": cat[0], "score": cat[1], "method": cat[2]}}
    return None


def eval_metrics(db, labels: dict) -> dict:
    from ..analyst import evaluation_metrics
    predicted = {d: v[0] for d, v in _categories(db).items()}
    out = evaluation_metrics(labels, predicted)
    for row in out["per_category"]:
        row["label"] = CATEGORIES.get(row["category"], (row["category"],))[0]
    return out


# ------------------------------------------------------------ history

def changes_payload(db) -> dict:
    """What changed between the last two triage runs."""
    runs = db.triage_runs(2)
    if len(runs) < 2:
        return {"runs": [{"id": i, "at": at} for i, at in runs], "enough": False}
    (new_id, new_at), (old_id, old_at) = runs
    new, old = db.history_of_run(new_id), db.history_of_run(old_id)
    names = dict(db.conn.execute("SELECT id, domain FROM wiki"))
    titles = dict(db.conn.execute("SELECT id, COALESCE(title, '') FROM wiki"))
    def host(sid):
        return {"domain": names.get(sid, str(sid)), "title": titles.get(sid, "")}
    out: dict = {"enough": True, "from": {"id": old_id, "at": old_at}, "to": {"id": new_id, "at": new_at},
           "new_hosts": [], "category_changes": [], "offline": [], "online": [], "new_phishing": []}
    for sid, (cat, _op, _mi, phish, alive) in new.items():
        before = old.get(sid)
        if before is None:
            out["new_hosts"].append({**host(sid), "category": cat})
            continue
        ocat, _oop, _omi, ophish, oalive = before
        if ocat != cat and ocat and cat:
            out["category_changes"].append({**host(sid), "from": ocat, "to": cat})
        if oalive == 1 and alive == 0:
            out["offline"].append(host(sid))
        elif oalive == 0 and alive == 1:
            out["online"].append(host(sid))
        if phish and not ophish:
            out["new_phishing"].append({**host(sid), "of": names.get(phish, "")})
    counts: dict = {k: len(v) for k, v in out.items() if isinstance(v, list)}
    for k in counts:
        out[k] = out[k][:300]
    out["counts"] = counts
    return out


def host_history(db, sid) -> list:
    return [{"at": at, "category": cat, "alive": alive, "phishing": bool(ph)}
            for at, cat, alive, ph in db._optional(
                "SELECT r.at, h.category, h.alive, h.phishing_of FROM host_history h "
                "JOIN triage_runs r ON r.id = h.run_id WHERE h.site_id = ? ORDER BY r.id", (sid,))]


# ------------------------------------------------------------ identifiers

def _identifier_query(q: str) -> str:
    """Forgiving search text: no spaces (PGP fingerprints), no leading @ (handles)."""
    return "".join((q or "").split()).lstrip("@")


def identifiers_payload(db, q="", kind="", sort="hosts", page=1, size=50) -> dict:
    """Identifiers (wallets, PGP keys, contacts) with how many hosts publish each."""
    conditions, params = [], []
    if kind:
        conditions.append("i.kind = ?")
        params.append(kind)
    needle = _identifier_query(q)
    if needle:
        conditions.append("i.value LIKE ? ESCAPE '\\'")  # case-insensitive for ASCII
        params.append("%" + needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    order = {"hosts": "hosts DESC, last_seen DESC", "recent": "last_seen DESC",
             "first": "first_seen ASC", "value": "i.kind, i.value"}.get(sort, "hosts DESC, last_seen DESC")
    size = max(1, min(_int(size, 50), 200))
    page = max(1, _int(page, 1))
    rows = db._optional(
        f"SELECT i.kind, i.value, COUNT(DISTINCT i.site_id) AS hosts, SUM(i.pages), "
        f"MIN(i.first_seen) AS first_seen, MAX(i.last_seen) AS last_seen "
        f"FROM identifiers i {where} GROUP BY i.kind, i.value "
        f"ORDER BY {order} LIMIT ? OFFSET ?",
        (*params, size, (page - 1) * size))
    # Wallet data is looked up separately: on a database without wallet_info the
    # identifiers must still be listed (a joined query would lose all of them).
    wallets: dict = {}
    values = [row[1] for row in rows]
    if values:
        marks = ",".join("?" for _ in values)
        wallets = {v: rest for v, *rest in db._optional(
            f"SELECT value, confirmed_sat, unconfirmed_sat, tx_count, first_height, "
            f"last_height, checked_at FROM wallet_info WHERE value IN ({marks})", values)}
    total = db._optional(f"SELECT COUNT(*) FROM (SELECT 1 FROM identifiers i {where} "
                         f"GROUP BY i.kind, i.value)", params)
    counts = dict(db._optional("SELECT kind, COUNT(DISTINCT value) FROM identifiers GROUP BY kind"))
    return {
        "total": total[0][0] if total else 0, "page": page, "size": size,
        "kinds": [{"kind": k, "label": KIND_LABELS.get(k, k), "count": counts.get(k, 0)}
                  for k in KIND_LABELS if counts.get(k)],
        "rows": [{"kind": k, "label": KIND_LABELS.get(k, k), "value": v, "hosts": h, "pages": p or 0,
                  "first_seen": f, "last_seen": last,
                  "wallet": wallet_summary(*wallets[v]) if v in wallets else ""}
                 for k, v, h, p, f, last in rows],
    }


def identifier_detail(db, kind: str, value: str) -> dict | None:
    """Every host publishing one identifier, and whether it links them as an operator."""
    from ..operators import MAX_SHARED_ENTITIES, QUOTING_CATEGORIES
    hosts = db._optional(
        "SELECT w.domain, w.title, i.pages, i.first_seen, i.last_seen, "
        "COALESCE(hc.category, 'unknown'), op.cluster_id, mf.cluster_id "
        "FROM identifiers i JOIN wiki w ON w.id = i.site_id "
        "LEFT JOIN host_categories hc ON hc.site_id = i.site_id "
        "LEFT JOIN host_clusters op ON op.site_id = i.site_id AND op.kind = 'operator' "
        "LEFT JOIN host_clusters mf ON mf.site_id = i.site_id AND mf.kind = 'mirror' "
        "WHERE i.kind = ? AND i.value = ? ORDER BY i.last_seen DESC LIMIT 1000", (kind, value))
    if not hosts:
        return None
    rows = [{"domain": d, "title": t or "", "pages": p, "first_seen": f, "last_seen": last,
             "category": cat, "operator": op, "mirror_family": mf}
            for d, t, p, f, last, cat, op, mf in hosts]
    counting = [r for r in rows if r["category"] not in QUOTING_CATEGORIES]
    entities = {("mirror", r["mirror_family"]) if r["mirror_family"] is not None else ("host", r["domain"])
                for r in counting}
    if len(rows) < 2:
        linking = "Published by a single host: nothing to link yet."
    elif not counting:
        linking = ("Only quoted by link lists, forums, search engines, news sites or archives, which "
                   "repeat other sites' contacts: it does not link operators.")
    elif len(entities) < 2:
        linking = (f"Published only by {len(counting)} mirror(s) of one site (identical or "
                   "near-identical copies): one operator, nothing more to link.")
    elif len(entities) > MAX_SHARED_ENTITIES:
        linking = (f"Published by {len(entities)} independent sites (more than {MAX_SHARED_ENTITIES}): "
                   "too widely shared to be an operator signal (example address, famous donation "
                   "address...), so it is ignored for operator clusters.")
    else:
        linking = (f"Links {len(entities)} independent sites into one operator cluster "
                   "(identical / near-identical mirrors count once).")
    wallet = db._optional("SELECT confirmed_sat, unconfirmed_sat, tx_count, first_height, "
                          "last_height, checked_at FROM wallet_info WHERE value = ?", (value,))
    return {"kind": kind, "label": KIND_LABELS.get(kind, kind), "value": value,
            "hosts": rows, "independent_sites": len(entities), "linking": linking,
            "successions": successions(rows),
            "wallet": wallet_summary(*wallet[0]) if wallet else ""}


# ------------------------------------------------------------ successors

SUCCESSION_GAP = 86400.0  # the new site appears at least a day after the old one stopped


def successions(hosts: list[dict], gap: float = SUCCESSION_GAP) -> list[dict]:
    """Pairs (old -> new) where an identifier stopped on one site and appeared later
    on another: a relaunch on a new domain (after an exit scam, a seizure, a ban).

    ``hosts`` rows need domain, category, mirror_family, first_seen, last_seen.
    Link lists and other quoting sites are ignored; mirrors of one family count
    as one site (its earliest first_seen and latest last_seen).
    """
    from ..operators import QUOTING_CATEGORIES
    sites: dict = {}
    for h in hosts:
        if h["category"] in QUOTING_CATEGORIES:
            continue
        key = ("mirror", h["mirror_family"]) if h["mirror_family"] is not None else ("host", h["domain"])
        site = sites.setdefault(key, {"domain": h["domain"], "first_seen": h["first_seen"],
                                      "last_seen": h["last_seen"], "members": 0})
        site["members"] += 1
        if h["first_seen"] < site["first_seen"]:
            site["first_seen"], site["domain"] = h["first_seen"], h["domain"]
        site["last_seen"] = max(site["last_seen"], h["last_seen"])
    ordered = sorted(sites.values(), key=lambda s: s["first_seen"])
    # Predecessor-by-last_seen query: a Fenwick tree over compressed last_seen
    # values keeps the O(n log n) sweep (the old per-site rescan was O(n²)).
    values = sorted({s["last_seen"] for s in ordered})
    index = {value: i + 1 for i, value in enumerate(values)}
    tree: list = [None] * (len(values) + 1)

    def best_at_or_before(limit: int):
        best = None
        while limit > 0:
            candidate = tree[limit]
            if candidate is not None and (best is None
                                          or candidate["last_seen"] > best["last_seen"]):
                best = candidate
            limit -= limit & -limit
        return best

    def remember(position: int, site: dict):
        while position < len(tree):
            current = tree[position]
            if current is None or site["last_seen"] > current["last_seen"]:
                tree[position] = site
            position += position & -position

    out = []
    for new in ordered:
        slot = bisect.bisect_right(values, new["first_seen"] - gap)
        old = best_at_or_before(slot) if slot else None
        if old is not None:  # the one it most plausibly replaced
            out.append({"old": old["domain"], "new": new["domain"],
                        "old_last_seen": old["last_seen"], "new_first_seen": new["first_seen"],
                        "gap_days": round((new["first_seen"] - old["last_seen"]) / 86400, 1)})
        remember(index[new["last_seen"]], new)
    return out


def successors_payload(db, limit: int = 200) -> dict:
    """Every identifier that moved from one site to a newer one."""
    rows = db._optional(
        "SELECT i.kind, i.value, w.domain, i.first_seen, i.last_seen, "
        "COALESCE(hc.category, 'unknown'), mf.cluster_id "
        "FROM identifiers i JOIN wiki w ON w.id = i.site_id "
        "LEFT JOIN host_categories hc ON hc.site_id = i.site_id "
        "LEFT JOIN host_clusters mf ON mf.site_id = i.site_id AND mf.kind = 'mirror' "
        "WHERE (i.kind, i.value) IN (SELECT kind, value FROM identifiers GROUP BY kind, value "
        "                            HAVING COUNT(*) > 1 AND MAX(first_seen) - MIN(last_seen) >= ?)",
        (SUCCESSION_GAP,))
    by_identifier: dict = {}
    for kind, value, domain, first, last, cat, mf in rows:
        by_identifier.setdefault((kind, value), []).append(
            {"domain": domain, "first_seen": first, "last_seen": last, "category": cat,
             "mirror_family": mf})
    out = []
    for (kind, value), hosts in by_identifier.items():
        for s in successions(hosts):
            out.append({"kind": kind, "label": KIND_LABELS.get(kind, kind), "value": value, **s})
    out.sort(key=lambda r: -r["new_first_seen"])
    return {"rows": out[:limit], "total": len(out), "gap_days": SUCCESSION_GAP / 86400}


def tor_stats(db):
    """Managed Tor health (live JSON written by the crawl) plus 24 h per-instance stats."""
    path = Path(str(db.path)).expanduser().parent / "tor_status.json"
    live = None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    if isinstance(raw, dict):
        # Never trust a hand-edited file: keep the shape the frontend expects.
        instances = raw.get("instances")
        live = dict(raw)
        live["instances"] = ([i for i in instances if isinstance(i, dict)]
                             if isinstance(instances, list) else [])
    cutoff = time.time() - 86400
    rows = db._optional(
        "SELECT tor_instance, tor_transport, COUNT(*), "
        "SUM(CASE WHEN error IS NULL THEN 1 ELSE 0 END), "
        "ROUND(AVG(duration), 1), "
        "SUM(CASE WHEN duration >= 30 THEN 1 ELSE 0 END) "
        "FROM fetch_attempts WHERE at > ? AND tor_instance IS NOT NULL "
        "GROUP BY tor_instance, tor_transport ORDER BY COUNT(*) DESC",
        (cutoff,))  # pre-migration database: no such column -> no rows
    return {
        "available": bool(live or rows),
        "live": live,
        "instances": [
            {"instance": inst, "transport": transport, "attempts": n,
             "ok": ok or 0,
             "success": round(100 * (ok or 0) / n, 1) if n else 0.0,
             "avg_duration": avg, "slow": slow or 0}
            for inst, transport, n, ok, avg, slow in rows
        ],
    }
