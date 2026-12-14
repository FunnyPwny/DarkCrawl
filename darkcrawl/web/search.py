# search.py
"""Global full-text search over hosts (SQLite FTS5), kept in its own file.

The crawl database stays read-only: the index is a derived, disposable file
(``<db>.search.sqlite`` by default) rebuilt in a background thread into a
temporary file and swapped in atomically, so searches never wait on a build.

One document per host: domain, title, page excerpt, the anchor text other sites
use when linking to it (often the best description of a hidden service), and
the identifiers it publishes. Excerpts of hosts flagged ``csam_suspected`` are
never indexed and no snippet is shown for them.
"""
import logging
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from pathlib import Path

ANCHORS_PER_HOST = 40
ANCHOR_MAX_CHARS = 120
CSAM = "csam_suspected"
# bm25 column weights: domain, title, excerpt, anchors, identifiers
WEIGHTS = (10.0, 5.0, 1.0, 2.0, 8.0)
# Same split as FTS5's unicode61 tokenizer: an e-mail "x@proton.me" is three
# tokens, so "proton" finds it.
TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
# A full v3 address, with or without scheme/path: the index stores the label
# without ".onion", so keep only the 56-character host part.
ONION_ADDR = re.compile(r"(?:https?://)?\b([a-z2-7]{56})\.onion\b(?:[/?#]\S*)?", re.I)


def default_path(db_path) -> Path:
    db_path = Path(db_path)
    # The full file name, not its stem: a.sqlite and a.db would collide.
    current = db_path.with_name(db_path.name + ".search.sqlite")
    # Older versions used <stem>.search.sqlite: keep using an existing index
    # instead of silently rebuilding a new one and orphaning the old file.
    legacy = db_path.with_name(db_path.stem + ".search.sqlite")
    if not current.exists() and legacy.exists():
        return legacy
    return current


# Google-dork-style field prefixes mapped to the FTS columns (the index is one
# document per host: domain, title, excerpt, anchors, identifiers).
DORK_FIELDS = {
    "intitle": "title", "title": "title",
    "site": "domain", "domain": "domain", "inurl": "domain", "url": "domain",
    "intext": "excerpt", "text": "excerpt", "body": "excerpt", "excerpt": "excerpt",
    "inanchor": "anchors", "anchor": "anchors", "link": "anchors",
    "id": "identifiers", "identifier": "identifiers", "wallet": "identifiers",
}
DORK_RE = re.compile(r'(?i)\b([a-z]+):(?:"([^"]+)"|([^\s]+))')


def fts_query(text: str) -> str:
    """User text -> a safe FTS5 query.

    Plain words must all match (the last as a prefix). A dork prefix restricts
    its words to one column: ``intitle:bitcoin`` -> ``title: "bitcoin"``,
    ``inurl:``/``site:`` -> domain, ``intext:`` -> excerpt, ``inanchor:`` ->
    anchors, ``id:`` -> identifiers. Everything is quoted, so FTS syntax typed
    by the user is matched literally instead of raising a syntax error.
    """
    pairs: list = []  # (column or None, word)
    # site:<addr>.onion and pasted http://<addr>.onion/path must search the host,
    # not the meaningless "onion" token (the domain column omits the suffix).
    text = ONION_ADDR.sub(r"\1", text or "")

    def add(col, raw):
        pairs.extend((col, w) for w in TOKEN.findall(raw))

    rest, pos = [], 0
    for m in DORK_RE.finditer(text):
        field = m.group(1).lower()
        if field in DORK_FIELDS:
            add(DORK_FIELDS[field], m.group(2) or m.group(3) or "")
            rest.append(text[pos:m.start()])
            pos = m.end()
    rest.append(text[pos:])
    pairs.extend((None, w) for w in TOKEN.findall(" ".join(rest)))
    pairs = pairs[:12]
    if not pairs:
        return ""
    clauses = []
    for col, w in pairs:
        q = '"' + w.replace('"', '""') + '"'
        clauses.append(f"{col}: {q}" if col else q)
    clauses[-1] += "*"
    return " AND ".join(clauses)


def build(db_path, out_path) -> dict:
    """Build the index into ``out_path`` (overwritten). Returns counts."""
    started = time.time()
    # autocommit: avoid pinning the crawl DB WAL for the whole rebuild (a 24/7
    # crawler needs checkpoints to be able to progress).
    src = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True,
                          isolation_level=None)
    src.execute("PRAGMA busy_timeout=5000")
    tmp = Path(str(out_path) + f".{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    out = sqlite3.connect(tmp)
    ok = False
    try:
        out.executescript("""
            PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
            CREATE TABLE meta (key TEXT PRIMARY KEY, value);
            CREATE TABLE docs (rowid INTEGER PRIMARY KEY, domain TEXT NOT NULL,
                               category TEXT, hidden INTEGER NOT NULL DEFAULT 0);
            CREATE VIRTUAL TABLE fts USING fts5(
                domain, title, excerpt, anchors, identifiers,
                content='', tokenize='unicode61 remove_diacritics 2', prefix='2 3');
            CREATE TABLE text (rowid INTEGER PRIMARY KEY, title TEXT, excerpt TEXT,
                               anchors TEXT, identifiers TEXT);
        """)

        def optional(sql):
            try:
                return src.execute(sql).fetchall()
            except sqlite3.OperationalError as e:
                message = str(e).lower()
                if "no such table" in message or "no such column" in message:
                    return []  # table not created yet on an older database
                raise  # a locked/busy/IO error must not produce a silently partial index

        categories = dict(optional("SELECT site_id, category FROM host_categories"))
        excerpts = dict(optional("SELECT site_id, excerpt FROM host_text"))
        idents = defaultdict(list)
        for site, value in optional("SELECT site_id, value FROM identifiers"):
            idents[site].append(value)
        anchors: dict = defaultdict(list)
        # Stream the cursor instead of fetchall(): on a large crawl this table is
        # tens of millions of rows and materialising it spikes memory.
        for dst, anchor in src.execute(
                "SELECT DISTINCT dst_site_id, anchor FROM links WHERE anchor IS NOT NULL "
                "AND anchor != '' AND src_site_id != dst_site_id"):
            bucket = anchors[dst]
            if len(bucket) < ANCHORS_PER_HOST:
                bucket.append(" ".join(anchor.split())[:ANCHOR_MAX_CHARS])
        hosts = src.execute("SELECT id, domain, COALESCE(title, '') FROM wiki").fetchall()
        src.close()  # release the crawl DB read snapshot before the slow index write
        src = None  # type: ignore[assignment]  # closed above

        rows = 0
        for site, domain, title in hosts:
            category = categories.get(site)
            hidden = category == CSAM
            excerpt = "" if hidden else (excerpts.get(site) or "")
            anchor_text = " · ".join(anchors.get(site, ()))
            ident_text = " ".join(idents.get(site, ()))
            # The domain is indexed without ".onion" so the first characters match.
            label = domain.removesuffix(".onion")
            out.execute("INSERT INTO docs VALUES (?, ?, ?, ?)", (site, domain, category, int(hidden)))
            out.execute("INSERT INTO fts(rowid, domain, title, excerpt, anchors, identifiers) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (site, label, title, excerpt, anchor_text, ident_text))
            out.execute("INSERT INTO text VALUES (?, ?, ?, ?, ?)",
                        (site, title, excerpt, anchor_text, ident_text))
            rows += 1
        out.execute("INSERT INTO fts(fts) VALUES ('optimize')")
        seconds = round(time.time() - started, 1)
        out.executemany("INSERT INTO meta VALUES (?, ?)",
                        [("built_at", time.time()), ("hosts", rows), ("build_seconds", seconds)])
        out.commit()
        ok = True
    finally:
        out.close()
        if src is not None:
            src.close()
        if not ok:
            # A failed rebuild must not leave a multi-GB temp file behind.
            tmp.unlink(missing_ok=True)
    os.replace(tmp, out_path)
    return {"hosts": rows, "seconds": seconds}


def _snippet(text: str, terms: list[str], width: int = 180) -> str:
    """A short window of ``text`` around the first matching term."""
    if not text:
        return ""
    low = text.lower()
    hits = [low.find(t) for t in terms if t and low.find(t) >= 0]
    start = max(0, min(hits) - width // 3) if hits else 0
    piece = text[start:start + width]
    return ("…" if start else "") + piece + ("…" if start + width < len(text) else "")


def search(index_path, text: str, category: str = "", limit: int = 50, offset: int = 0) -> dict:
    query = fts_query(text)
    if not query:
        return {"query": text, "total": 0, "rows": []}
    conn = sqlite3.connect(Path(index_path).resolve().as_uri() + "?mode=ro", uri=True,
                           isolation_level=None)
    try:
        where, params = "fts MATCH ?", [query]
        if category:
            if category == "unknown":
                # Triage stores the literal 'unknown' for uncategorised hosts.
                where += " AND (d.category IS NULL OR d.category = 'unknown')"
            else:
                where += " AND d.category IS ?"
                params.append(category)
        total = conn.execute(f"SELECT COUNT(*) FROM fts JOIN docs d ON d.rowid = fts.rowid "
                             f"WHERE {where}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT d.domain, d.category, d.hidden, t.title, t.excerpt, t.anchors, t.identifiers, "
            f"bm25(fts, {', '.join(map(str, WEIGHTS))}) AS rank "
            f"FROM fts JOIN docs d ON d.rowid = fts.rowid JOIN text t ON t.rowid = fts.rowid "
            f"WHERE {where} ORDER BY rank LIMIT ? OFFSET ?", (*params, limit, offset)).fetchall()
    finally:
        conn.close()
    terms = [w.lower() for w in TOKEN.findall(text)]
    out = []
    for domain, category, hidden, title, excerpt, anchor_text, ident_text, _rank in rows:
        matched = [name for name, value in (("title", title), ("excerpt", excerpt),
                                            ("anchors", anchor_text), ("identifiers", ident_text),
                                            ("domain", domain))
                   if value and any(t in value.lower() for t in terms)]
        if hidden:
            snippet = ""  # never show text from a csam_suspected host
        elif "excerpt" in matched:
            snippet = _snippet(excerpt, terms)
        elif "anchors" in matched:
            snippet = "linked as: " + _snippet(anchor_text, terms)
        else:
            snippet = _snippet(excerpt, terms) if excerpt else ""
        out.append({"domain": domain, "category": category or "unknown", "title": title or "",
                    "matched": matched, "snippet": snippet, "hidden": bool(hidden)})
    return {"query": text, "total": total, "rows": out}


class SearchIndex:
    """Rebuilds the index in the background; searches use the last complete one."""

    def __init__(self, db_path, index_path, refresh_seconds: float = 900.0):
        self.db_path, self.index_path = Path(db_path), Path(index_path)
        self.refresh_seconds = refresh_seconds
        self.building = False
        self.error: str | None = None
        self._last_version = None
        self._thread = threading.Thread(target=self._loop, name="search-index", daemon=True)

    def start(self):
        self._thread.start()

    def _db_version(self):
        """Cheap crawl-DB version, or None when it cannot be read (then always build)."""
        try:
            from .data import ReadOnlyDatabase
            from .graph import db_version
            db = ReadOnlyDatabase(self.db_path)
            try:
                return db_version(db)
            finally:
                db.close()
        except Exception:  # the version check is only an optimisation
            return None

    def _loop(self):
        while True:
            # GraphCache does the same: skip the expensive rebuild when nothing changed.
            version = self._db_version()
            if version is None or version != self._last_version or not self.ready:
                self.building = True
                try:
                    result = build(self.db_path, self.index_path)
                    self.error = None
                    # Keep the version that *triggered* the build: a write during
                    # it may not be included, and must cause the next pass.
                    self._last_version = version
                    logging.info("Search index built: %d hosts in %.1fs",
                                 result["hosts"], result["seconds"])
                except Exception as e:  # keep serving the previous index
                    self.error = f"{type(e).__name__}: {e}"
                    logging.exception("Search index build failed")
                finally:
                    self.building = False
            time.sleep(self.refresh_seconds)

    @property
    def ready(self) -> bool:
        return self.index_path.exists()

    def status(self) -> dict:
        built_at = None
        if self.ready:
            conn = None
            try:
                conn = sqlite3.connect(self.index_path.resolve().as_uri() + "?mode=ro", uri=True,
                                       isolation_level=None)
                row = conn.execute("SELECT value FROM meta WHERE key='built_at'").fetchone()
                built_at = row[0] if row else None
            except sqlite3.Error:
                pass
            finally:
                if conn is not None:
                    conn.close()
        return {"ready": self.ready, "building": self.building, "error": self.error,
                "built_at": built_at}

    def search(self, text: str, category: str = "", limit: int = 50, offset: int = 0) -> dict:
        if not self.ready:
            return {"query": text, "total": 0, "rows": [], "status": self.status()}
        result = search(self.index_path, text, category, limit, offset)
        result["status"] = self.status()
        return result
