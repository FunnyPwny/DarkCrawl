"""Schema, state codes and the write-lock decorator shared by the database mixins."""
import functools
import re
import sqlite3
from typing import Any

from .codes import State

STATE_CODES = {State.PENDING: 0, State.DONE: 1, State.FAILED: 2, State.SKIPPED: 3,
               State.RUNNING: 4, State.CAPTCHA: 5}
STATE_NAMES = {code: name for name, code in STATE_CODES.items()}
SCHEME_CODES = {"http": 0, "https": 1}
SCHEME_NAMES = {v: k for k, v in SCHEME_CODES.items()}

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS wiki (
    id INTEGER PRIMARY KEY,
    domain TEXT UNIQUE NOT NULL,
    title TEXT,
    first_discovered REAL,
    last_seen REAL,
    last_fetched_at REAL,
    failures INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL,
    done_count INTEGER NOT NULL DEFAULT 0,
    -- Latest fetch attempt of any of its pages, maintained by log_attempt():
    -- lets the icon queue and host liveness skip regrouping fetch_attempts.
    last_attempt_id INTEGER,
    last_attempt_ok INTEGER
);
CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY,
    site_id INTEGER NOT NULL REFERENCES wiki(id),
    scheme INTEGER NOT NULL DEFAULT 0,
    path TEXT NOT NULL,
    content_hash TEXT,
    content_bytes INTEGER,
    lang TEXT,
    UNIQUE (site_id, scheme, path)
);
CREATE TABLE IF NOT EXISTS directories (
    id INTEGER PRIMARY KEY,
    site_id INTEGER NOT NULL REFERENCES wiki(id),
    scheme INTEGER NOT NULL DEFAULT 0,
    path TEXT NOT NULL,
    status_code INTEGER,
    discovered_at REAL,
    last_crawled REAL,
    UNIQUE (site_id, scheme, path)
);
CREATE TABLE IF NOT EXISTS frontier (
    page_id INTEGER PRIMARY KEY REFERENCES pages(id),
    depth INTEGER NOT NULL,
    state INTEGER NOT NULL DEFAULT 0,
    parent_page_id INTEGER REFERENCES pages(id),
    retries INTEGER NOT NULL DEFAULT 0,
    browser_tried INTEGER NOT NULL DEFAULT 0,
    last_status INTEGER,
    last_source TEXT,
    last_error TEXT,
    last_headers TEXT,
    fetched_at REAL,
    priority INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS links (
    src_page_id INTEGER NOT NULL REFERENCES pages(id),
    dst_page_id INTEGER NOT NULL REFERENCES pages(id),
    src_site_id INTEGER NOT NULL REFERENCES wiki(id),
    dst_site_id INTEGER NOT NULL REFERENCES wiki(id),
    seen_at REAL,
    kind TEXT NOT NULL DEFAULT 'href',
    anchor TEXT,
    first_seen REAL,
    PRIMARY KEY (src_page_id, dst_page_id)
);
CREATE TABLE IF NOT EXISTS crawl_runs (
    id INTEGER PRIMARY KEY,
    started_at REAL NOT NULL,
    finished_at REAL,
    targets TEXT,
    summary TEXT
);
CREATE TABLE IF NOT EXISTS fetch_attempts (
    id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES crawl_runs(id),
    page_id INTEGER REFERENCES pages(id),
    at REAL NOT NULL,
    source TEXT NOT NULL,
    status INTEGER,
    error TEXT,
    duration REAL,
    tor_instance TEXT,
    tor_transport TEXT
);
CREATE TABLE IF NOT EXISTS path_patterns (
    site_id INTEGER NOT NULL REFERENCES wiki(id),
    pattern TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (site_id, pattern)
);
CREATE TABLE IF NOT EXISTS captchas (
    id INTEGER PRIMARY KEY,
    page_id INTEGER NOT NULL REFERENCES pages(id),
    run_id INTEGER REFERENCES crawl_runs(id),
    kind TEXT NOT NULL,
    signals INTEGER NOT NULL DEFAULT 1,
    tier TEXT NOT NULL,
    detected_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS host_text (
    site_id INTEGER PRIMARY KEY REFERENCES wiki(id),
    excerpt TEXT NOT NULL,
    from_root INTEGER NOT NULL DEFAULT 0,
    fetched_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS host_categories (
    site_id INTEGER PRIMARY KEY REFERENCES wiki(id),
    category TEXT NOT NULL,
    score REAL NOT NULL,
    method TEXT NOT NULL,
    secondary TEXT,
    terms TEXT,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_host_categories_category ON host_categories(category);
CREATE TABLE IF NOT EXISTS identifiers (
    site_id INTEGER NOT NULL REFERENCES wiki(id),
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    pages INTEGER NOT NULL DEFAULT 1,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    PRIMARY KEY (site_id, kind, value)
);
CREATE INDEX IF NOT EXISTS idx_identifiers_value ON identifiers(kind, value);
CREATE TABLE IF NOT EXISTS host_clusters (
    site_id INTEGER NOT NULL REFERENCES wiki(id),
    kind TEXT NOT NULL,
    cluster_id INTEGER NOT NULL,
    PRIMARY KEY (site_id, kind)
);
CREATE TABLE IF NOT EXISTS wallet_info (
    value TEXT PRIMARY KEY,
    confirmed_sat INTEGER,
    unconfirmed_sat INTEGER,
    tx_count INTEGER,
    first_height INTEGER,
    last_height INTEGER,
    checked_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS triage_runs (
    id INTEGER PRIMARY KEY,
    at REAL NOT NULL,
    summary TEXT
);
CREATE TABLE IF NOT EXISTS host_history (
    run_id INTEGER NOT NULL REFERENCES triage_runs(id) ON DELETE CASCADE,
    site_id INTEGER NOT NULL,
    category TEXT,
    operator INTEGER,
    mirror INTEGER,
    phishing_of INTEGER,
    alive INTEGER,
    PRIMARY KEY (run_id, site_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_host_history_site ON host_history(site_id);
CREATE TABLE IF NOT EXISTS host_flags (
    site_id INTEGER NOT NULL REFERENCES wiki(id),
    flag TEXT NOT NULL,
    related_site_id INTEGER REFERENCES wiki(id),
    detail TEXT,
    score REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (site_id, flag)
);
CREATE TABLE IF NOT EXISTS host_icons (
    site_id INTEGER PRIMARY KEY REFERENCES wiki(id),
    candidates TEXT,
    png BLOB,
    source TEXT,
    sha256 TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    fetched_at REAL
);
CREATE TABLE IF NOT EXISTS host_yield (
    site_id INTEGER PRIMARY KEY REFERENCES wiki(id),
    targets INTEGER NOT NULL,
    score REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS title_history (
    site_id INTEGER NOT NULL REFERENCES wiki(id),
    title TEXT NOT NULL,
    seen_at REAL NOT NULL,
    PRIMARY KEY (site_id, seen_at)
);
CREATE TABLE IF NOT EXISTS captcha_contexts (
    captcha_id INTEGER PRIMARY KEY REFERENCES captchas(id),
    context TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_captchas_page ON captchas(page_id);
CREATE INDEX IF NOT EXISTS idx_wiki_fetched ON wiki(last_fetched_at);
CREATE INDEX IF NOT EXISTS idx_frontier_pick ON frontier(state, depth);
CREATE INDEX IF NOT EXISTS idx_frontier_priority ON frontier(state, priority);
CREATE INDEX IF NOT EXISTS idx_links_sites ON links(src_site_id, dst_site_id);
CREATE INDEX IF NOT EXISTS idx_links_dst ON links(dst_page_id);
CREATE INDEX IF NOT EXISTS idx_links_dst_site ON links(dst_site_id, src_site_id);
-- idx_pages_site was dropped: the UNIQUE(site_id, scheme, path) index serves it.
DROP INDEX IF EXISTS idx_pages_site;
CREATE INDEX IF NOT EXISTS idx_directories_crawled ON directories(last_crawled);
CREATE INDEX IF NOT EXISTS idx_attempts_run ON fetch_attempts(run_id);
CREATE INDEX IF NOT EXISTS idx_attempts_at ON fetch_attempts(at);
-- The icon queue asks for the latest attempt per site: this makes it cheap.
CREATE INDEX IF NOT EXISTS idx_attempts_page ON fetch_attempts(page_id, id);
CREATE INDEX IF NOT EXISTS idx_frontier_fetched ON frontier(fetched_at);
-- Clone/mirror detection groups pages by content hash: without this it scans
-- every page (16M on the investigation database) and sorts them. The extra
-- columns make the hash/bytes/site grouping index-only.
CREATE INDEX IF NOT EXISTS idx_pages_content_hash
    ON pages(content_hash, site_id, content_bytes)
    WHERE content_hash IS NOT NULL;
-- A cheap "something changed" counter for the explorer graph. pages and wiki
-- are updated in place (content hash, language, title), which MAX(id) cannot see.
CREATE TABLE IF NOT EXISTS change_counter (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO change_counter (id, version) VALUES (1, 0);
CREATE TRIGGER IF NOT EXISTS trg_frontier_done_count
AFTER UPDATE OF state ON frontier
WHEN NEW.state <> OLD.state
BEGIN
    UPDATE wiki SET done_count = MAX(0, done_count
        + (CASE WHEN NEW.state = {STATE_CODES['done']} THEN 1 ELSE 0 END)
        - (CASE WHEN OLD.state = {STATE_CODES['done']} THEN 1 ELSE 0 END))
    WHERE id = (SELECT site_id FROM pages WHERE id = NEW.page_id);
    UPDATE change_counter SET version = version + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_change_pages
AFTER UPDATE OF content_hash, content_bytes, lang ON pages
BEGIN
    UPDATE change_counter SET version = version + 1 WHERE id = 1;
END;
CREATE TRIGGER IF NOT EXISTS trg_change_wiki_title
AFTER UPDATE OF title ON wiki
BEGIN
    UPDATE change_counter SET version = version + 1 WHERE id = 1;
END;
"""

FRONTIER_UPSERT = f"""
INSERT INTO frontier (page_id, depth, parent_page_id, state, priority)
VALUES (?, ?, ?, {STATE_CODES['pending']},
        (SELECT COUNT(*) FROM links WHERE dst_page_id = ?))
ON CONFLICT(page_id) DO UPDATE SET
    depth = excluded.depth,
    parent_page_id = excluded.parent_page_id,
    priority = excluded.priority,
    state = CASE WHEN frontier.state = {STATE_CODES['done']}
                 THEN {STATE_CODES['pending']} ELSE frontier.state END,
    retries = CASE WHEN frontier.state = {STATE_CODES['done']} THEN 0 ELSE frontier.retries END,
    browser_tried = CASE WHEN frontier.state = {STATE_CODES['done']} THEN 0 ELSE frontier.browser_tried END
WHERE excluded.depth < frontier.depth
"""


_SCHEMA_OBJECT_RE = re.compile(
    r"CREATE (?:TABLE|INDEX|TRIGGER) IF NOT EXISTS (\w+)")


def schema_complete(conn: sqlite3.Connection) -> bool:
    """True when every table, index and trigger of SCHEMA already exists."""
    wanted = set(_SCHEMA_OBJECT_RE.findall(SCHEMA))
    present = {name for (name,) in conn.execute("SELECT name FROM sqlite_master")}
    return wanted <= present


def ensure_attempt_columns(conn: sqlite3.Connection) -> None:
    """Add the Tor telemetry columns to a database created before they existed.

    ``schema_complete`` only checks objects, not columns, so an older database
    would otherwise keep the old ``fetch_attempts`` shape. The ALTER is cheap
    and idempotent; a read-only connection never reaches this function.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(fetch_attempts)")}
    for name in ("tor_instance", "tor_transport"):
        if name not in columns:
            conn.execute(f"ALTER TABLE fetch_attempts ADD COLUMN {name} TEXT")


def ensure_wiki_attempt_columns(conn: sqlite3.Connection) -> None:
    """Add the latest-attempt columns to ``wiki`` and backfill them.

    ``icon_queue`` and ``host_liveness`` used to regroup the whole
    ``fetch_attempts`` table (1.2M rows on the investigation database) on every
    call; keeping the last attempt per host makes both O(hosts).
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(wiki)")}
    added = False
    for name in ("last_attempt_id", "last_attempt_ok"):
        if name not in columns:
            conn.execute(f"ALTER TABLE wiki ADD COLUMN {name} INTEGER")
            added = True
    if not added:
        return
    conn.execute(
        "UPDATE wiki SET last_attempt_id = ("
        "  SELECT MAX(a.id) FROM pages p JOIN fetch_attempts a ON a.page_id = p.id"
        "  WHERE p.site_id = wiki.id)")
    conn.execute(
        "UPDATE wiki SET last_attempt_ok = ("
        "  SELECT a.error IS NULL FROM fetch_attempts a WHERE a.id = wiki.last_attempt_id)"
        " WHERE last_attempt_id IS NOT NULL")


# Ordered migrations for databases created by an older SCHEMA. ``SCHEMA`` uses
# CREATE ... IF NOT EXISTS, so new columns never appear by re-running it:
# ``PRAGMA user_version`` records how far a database has been migrated.
# Append (next version, callable(conn)) here whenever a column changes.
MIGRATIONS = (
    (1, ensure_attempt_columns),
    (2, ensure_wiki_attempt_columns),
)
SCHEMA_VERSION = MIGRATIONS[-1][0]


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations; return the resulting user_version.

    Each migration runs once and the version is stamped in the same
    transaction. A fresh database runs them all (they are idempotent).
    The write lock is probed with a zero busy timeout: opening a database for
    a read-only request must not wait behind a running crawl.
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    previous_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.execute("PRAGMA busy_timeout = 0")
    try:
        for target, migration in MIGRATIONS:
            if version >= target:
                continue
            # sqlite3's implicit transaction does not cover DDL: without an explicit
            # BEGIN, a failed migration would leave its ALTERs committed.
            own_transaction = not conn.in_transaction
            if own_transaction:
                conn.execute("BEGIN IMMEDIATE")
            try:
                migration(conn)
                conn.execute(f"PRAGMA user_version = {int(target)}")  # PRAGMA takes no binding
                if own_transaction:
                    conn.commit()
            except BaseException:
                if own_transaction:
                    conn.rollback()
                raise
            version = target
    finally:
        conn.execute(f"PRAGMA busy_timeout = {int(previous_timeout)}")
    return version


def locked(fn):
    """Serialize access: SQLite connections are shared by the crawl threads."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self.lock:
            return fn(self, *args, **kwargs)
    return wrapper


class StoreBase:
    """Shared attributes and helpers of the store mixins (see db.Database)."""

    conn: sqlite3.Connection
    lock: Any  # a threading.RLock created by Database
    # Provided by a sibling mixin of Database; mypy only sees this class.
    host_edge_count: Any

    def _optional(self, sql: str, params=()) -> list:
        """Query a triage table that a read-only DB may predate (then: no rows).

        Only "missing object" errors are swallowed: a malformed database or a
        disk error must surface instead of quietly becoming an empty view.
        """
        try:
            return self.conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as e:
            message = str(e).lower()
            if "no such table" in message or "no such column" in message:
                return []
            raise
