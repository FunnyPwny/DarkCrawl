"""Connection, schema setup, sites, host health and page bookkeeping."""
import logging
import sqlite3
import threading

from .db_schema import (
    SCHEMA,
    SCHEME_CODES,
    StoreBase,
    locked,
    migrate,
    schema_complete,
)


class CoreStore(StoreBase):
    """Mixin for Database; methods use self.conn and self.lock."""

    def __init__(self, path: str):
        self.lock = threading.RLock()
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute("PRAGMA busy_timeout=5000")
        # Opening must stay write-free when the schema is already complete: --stats
        # and exports can run while a crawl holds the write lock. Only a missing
        # object (new database, or an older one) triggers writes.
        try:
            if self.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError as e:
            # Read-only file or directory: reads still work (WAL needs a writable
            # -shm, so a read-only WAL copy may need to be copied to a writable
            # place, or opened with immutable=1, for evidence work).
            logging.debug("Could not switch to WAL: %s", e)
        self.conn.execute("PRAGMA synchronous=NORMAL")
        # Without a limit the WAL keeps its high-water mark (it reached 1.2 GB before).
        self.conn.execute("PRAGMA journal_size_limit=67108864")
        self.conn.execute("PRAGMA cache_size=-65536")
        if not schema_complete(self.conn):
            try:
                self.conn.executescript(SCHEMA)
                self.conn.commit()
            except sqlite3.OperationalError as e:
                # Read-only file or a crawl holding the lock: reads still work,
                # and a later writable open creates the missing objects.
                logging.debug("Schema creation deferred: %s", e)
        try:
            migrate(self.conn)
        except sqlite3.OperationalError as e:
            # A running crawl holds the write lock, or the file is read-only:
            # read-only requests (--stats, exports) must still open.
            logging.debug("Schema migration deferred: %s", e)
        self.conn.execute("PRAGMA foreign_keys=ON")
        # Interrupted pages are requeued by crawl(), not here.
        self.site_cache: dict = {}  # domain -> wiki.id, avoids repeat upserts
        self._closed = False

    @locked
    def commit(self):
        self.conn.commit()

    @locked
    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass  # an open cursor may still hold a read lock; closing is enough
        try:
            # PRAGMA optimize only ANALYZEs when the planner would benefit; a
            # full ANALYZE on a multi-GB database made every shutdown slow.
            self.conn.execute("PRAGMA optimize")
        except sqlite3.OperationalError:
            pass
        self.conn.commit()
        self.conn.close()

    @locked
    def checkpoint(self, mode: str = "PASSIVE") -> tuple:
        """Run a WAL checkpoint; return (busy, log_frames, checkpointed_frames).

        ``TRUNCATE`` reclaims disk space but is blocked by an active reader
        (busy=1); in that case we fall back to ``PASSIVE`` so we never stall
        the crawl or a web request. Safe to call while crawling.
        """
        try:
            row = self.conn.execute(
                f"PRAGMA wal_checkpoint({mode})").fetchone()
            busy, log_frames, ckpt = (row + (0, 0, 0))[:3] if row else (0, 0, 0)
            if str(mode).upper() == "TRUNCATE" and busy:
                row2 = self.conn.execute(
                    "PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                if row2:
                    busy, log_frames, ckpt = row2
            return (busy or 0, log_frames or 0, ckpt or 0)
        except sqlite3.OperationalError:
            return (1, 0, 0)

    @locked
    def upsert_site(self, domain: str, title, now: float) -> int:
        self.conn.execute(
            """
            INSERT INTO wiki (domain, title, first_discovered, last_seen)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(domain) DO UPDATE SET
                last_seen = excluded.last_seen,
                title = COALESCE(excluded.title, wiki.title)
            """,
            (domain, title, now, now),
        )
        # A separate select instead of RETURNING keeps SQLite 3.35 optional.
        return self.conn.execute("SELECT id FROM wiki WHERE domain = ?",
                                 (domain,)).fetchone()[0]

    @locked
    def record_title(self, site_id: int, title: str, now: float):
        """Append the homepage title to the site's history when it differs from the last one."""
        last = self.conn.execute(
            "SELECT title FROM title_history WHERE site_id = ? ORDER BY seen_at DESC LIMIT 1",
            (site_id,)).fetchone()
        if last is None or last[0] != title:
            self.conn.execute(
                "INSERT OR IGNORE INTO title_history (site_id, title, seen_at) VALUES (?, ?, ?)",
                (site_id, title, now))

    @locked
    def record_path(self, site_id: int, scheme: str, path: str, status, now: float):
        self.conn.execute(
            """
            INSERT INTO directories (site_id, scheme, path, status_code, discovered_at, last_crawled)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(site_id, scheme, path) DO UPDATE SET
                status_code = excluded.status_code,
                last_crawled = excluded.last_crawled
            """,
            (site_id, SCHEME_CODES[scheme], path, status, now, now),
        )

    @locked
    def last_crawled(self, domain: str, scheme: str, path: str) -> float | None:
        row = self.conn.execute(
            """
            SELECT d.last_crawled
            FROM directories d
            JOIN wiki w ON w.id = d.site_id
            WHERE w.domain = ? AND d.scheme = ? AND d.path = ?
            """,
            (domain, SCHEME_CODES[scheme], path),
        ).fetchone()
        return row[0] if row else None

    @locked
    def touch_site(self, domain: str, now: float):
        """Record that we just requested a page from this host (fairness + cooldown)."""
        self.conn.execute("UPDATE wiki SET last_fetched_at = ? WHERE domain = ?", (now, domain))

    @locked
    def mark_host_failure(self, domain: str, now: float, base: int, maximum: int):
        """Back off a host exponentially after consecutive failures."""
        row = self.conn.execute(
            "SELECT failures FROM wiki WHERE domain = ?", (domain,)
        ).fetchone()
        failures = (row[0] if row else 0) + 1
        delay = min(maximum, base * (2 ** min(failures - 1, 16)))
        self.conn.execute(
            "UPDATE wiki SET failures = ?, next_retry_at = ? WHERE domain = ?",
            (failures, now + delay, domain),
        )

    @locked
    def delay_host(self, domain: str, until: float):
        """Hold a host back until ``until`` without counting a failure (retry later)."""
        self.conn.execute(
            "UPDATE wiki SET next_retry_at = MAX(COALESCE(next_retry_at, 0), ?) WHERE domain = ?",
            (until, domain))

    @locked
    def mark_host_success(self, domain: str):
        self.conn.execute(
            "UPDATE wiki SET failures = 0, next_retry_at = NULL WHERE domain = ?", (domain,)
        )

    @locked
    def pattern_count(self, site_id: int, pattern: str) -> int:
        row = self.conn.execute(
            "SELECT count FROM path_patterns WHERE site_id = ? AND pattern = ?",
            (site_id, pattern),
        ).fetchone()
        return row[0] if row else 0

    @locked
    def bump_pattern(self, site_id: int, pattern: str) -> int:
        self.conn.execute(
            """
            INSERT INTO path_patterns (site_id, pattern, count) VALUES (?, ?, 1)
            ON CONFLICT(site_id, pattern) DO UPDATE SET count = count + 1
            """,
            (site_id, pattern),
        )
        return self.pattern_count(site_id, pattern)

    @locked
    def page_id(self, site_id: int, scheme: str, path: str) -> int:
        # Read first: an upsert on an existing page rewrites its row, and every link
        # on every crawled page looks its target up here.
        scheme_code = SCHEME_CODES[scheme]
        row = self.conn.execute(
            "SELECT id FROM pages WHERE site_id = ? AND scheme = ? AND path = ?",
            (site_id, scheme_code, path)).fetchone()
        if row:
            return row[0]
        # Another writer process may insert the same page between the two
        # statements: IGNORE + re-select instead of a UNIQUE IntegrityError.
        self.conn.execute(
            "INSERT OR IGNORE INTO pages (site_id, scheme, path) VALUES (?, ?, ?)",
            (site_id, scheme_code, path))
        return self.conn.execute(
            "SELECT id FROM pages WHERE site_id = ? AND scheme = ? AND path = ?",
            (site_id, scheme_code, path)).fetchone()[0]

    @locked
    def page_id_existing(self, host: str, scheme: str, path: str) -> int | None:
        """Id of an existing page, without creating it (read-only, locked)."""
        row = self.conn.execute(
            "SELECT p.id FROM pages p JOIN wiki w ON w.id = p.site_id "
            "WHERE w.domain = ? AND p.scheme = ? AND p.path = ?",
            (host, SCHEME_CODES[scheme], path)).fetchone()
        return row[0] if row else None

    @locked
    def page_site(self, page_id: int) -> int | None:
        row = self.conn.execute("SELECT site_id FROM pages WHERE id = ?", (page_id,)).fetchone()
        return row[0] if row else None

    @locked
    def redirect_targets(self) -> list:
        """(src_site_id, dst_site_id, from_root) for every cross-host redirect link."""
        return self.conn.execute(
            "SELECT l.src_site_id, l.dst_site_id, MAX(p.path = '/') "
            "FROM links l JOIN pages p ON p.id = l.src_page_id "
            "WHERE l.kind = 'redirect' AND l.src_site_id != l.dst_site_id "
            "GROUP BY l.src_site_id, l.dst_site_id").fetchall()

    @locked
    def contentless_redirect_roots(self) -> list:
        """Hosts whose "/" answered 3xx and that never served a 2xx document.

        From the status history alone (before redirect links were recorded): the
        target is unknown, but nothing on the host itself was ever readable.
        """
        return [sid for (sid,) in self.conn.execute(
            "SELECT site_id FROM directories GROUP BY site_id "
            "HAVING SUM(path = '/' AND status_code BETWEEN 300 AND 399) > 0 "
            "AND SUM(status_code BETWEEN 200 AND 299) = 0")]

    @locked
    def set_content(self, page_id: int, content_hash: str | None,
                    content_bytes: int | None, lang: str | None):
        """Store the latest content fingerprint/metadata for a page (not the body)."""
        self.conn.execute(
            "UPDATE pages SET content_hash = ?, content_bytes = ?, lang = ? WHERE id = ?",
            (content_hash, content_bytes, lang, page_id),
        )

    @locked
    def site_id(self, domain: str, now: float) -> int:
        cached = self.site_cache.get(domain)
        if cached is not None:
            return cached
        sid = self.upsert_site(domain, None, now)
        if len(self.site_cache) >= 200_000:
            # Bounded: one entry per host ever seen would grow with the crawl.
            self.site_cache.clear()
        self.site_cache[domain] = sid
        return sid
