"""Site icons: candidate URLs from the crawl, downloaded images after triage.

The ``png`` column holds the original image bytes (the name predates keeping originals).
Icons of hosts categorised ``csam_suspected`` are never downloaded, and any already
stored are dropped (``drop_flagged_icons``). Every read path filters on the category
as well, so a flagged host cannot show an icon.
"""
import json
import time

from .codes import State
from .db_schema import STATE_CODES, StoreBase, locked

FLAGGED = "csam_suspected"


class IconStore(StoreBase):
    """Mixin for Database; methods use self.conn and self.lock."""

    @locked
    def record_icon_candidates(self, site_id: int, urls: list, now: float):
        """Remember where a host's icon may be (text only; no image is downloaded here)."""
        self.conn.execute(
            "INSERT INTO host_icons (site_id, candidates, status) VALUES (?, ?, 'pending') "
            "ON CONFLICT(site_id) DO UPDATE SET "
            "candidates = excluded.candidates, "
            # A recrawled homepage may advertise different icons: queue it again.
            # Unchanged candidates keep ok/none so a dead icon is not retried forever.
            "status = CASE WHEN host_icons.candidates IS excluded.candidates "
            "              THEN host_icons.status ELSE 'pending' END",
            (site_id, json.dumps(list(urls))))

    @locked
    def seed_icon_rows(self) -> int:
        """Hosts crawled before icon candidates were recorded: queue /favicon.ico for
        every host whose homepage was fetched. Returns how many rows were added."""
        cur = self.conn.execute(
            "INSERT INTO host_icons (site_id, candidates, status) "
            "SELECT w.id, '[\"http://' || w.domain || '/favicon.ico\"]', 'pending' "
            "FROM wiki w WHERE NOT EXISTS (SELECT 1 FROM host_icons i WHERE i.site_id = w.id) "
            "AND EXISTS (SELECT 1 FROM pages p JOIN frontier f ON f.page_id = p.id "
            "            WHERE p.site_id = w.id AND p.path = '/' AND f.state = ?)",
            (STATE_CODES[State.DONE],))
        return cur.rowcount

    @locked
    def icon_queue(self, limit: int = 0, cleared_only: bool = True) -> list:
        """(site_id, domain, [candidate URLs]) of hosts still waiting for an icon.

        Never includes hosts categorised as flagged, and only hosts whose latest fetch
        attempt succeeded: a host that is down now is not worth a timeout. With
        ``cleared_only`` (the default) only hosts the triage has already categorised
        are included, so an icon is never fetched for a host triage has not cleared.
        """
        sql = ("SELECT i.site_id, w.domain, i.candidates FROM host_icons i "
               "JOIN wiki w ON w.id = i.site_id "
               "LEFT JOIN host_categories c ON c.site_id = i.site_id ")
        if any(row[1] == "last_attempt_ok"
               for row in self.conn.execute("PRAGMA table_info(wiki)")):
            sql += "WHERE w.last_attempt_ok = 1 "
        else:
            # An older database whose migration was deferred (read-only/locked):
            # keep the previous, slower lookup instead of failing.
            sql += ("JOIN (SELECT p.site_id AS sid, MAX(a.id) AS last FROM fetch_attempts a "
                    "      JOIN pages p ON p.id = a.page_id GROUP BY p.site_id) l "
                    "  ON l.sid = i.site_id "
                    "JOIN fetch_attempts la ON la.id = l.last AND la.error IS NULL "
                    "WHERE 1 ")
        sql += "AND i.status IN ('pending', 'excluded') AND COALESCE(c.category, '') != ? "
        sql += ("AND c.category IS NOT NULL " if cleared_only else "")
        sql += "ORDER BY w.id"
        params: list = [FLAGGED]
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        return [(sid, domain, json.loads(cands or "[]"))
                for sid, domain, cands in self.conn.execute(sql, params)]

    @locked
    def store_icon(self, site_id: int, png: bytes | None, source: str | None,
                   sha256: str | None, status: str, now: float | None = None):
        self.conn.execute(
            "UPDATE host_icons SET png = ?, source = ?, sha256 = ?, status = ?, fetched_at = ? "
            "WHERE site_id = ?",
            (png, source, sha256, status, time.time() if now is None else now, site_id))

    @locked
    def drop_flagged_icons(self) -> int:
        """Delete any stored image of a flagged host. Returns how many were dropped."""
        ids = [sid for (sid,) in self.conn.execute(
            "SELECT i.site_id FROM host_icons i JOIN host_categories c ON c.site_id = i.site_id "
            "WHERE c.category = ? AND (i.png IS NOT NULL OR i.status != 'excluded')", (FLAGGED,))]
        for sid in ids:
            self.conn.execute(
                "UPDATE host_icons SET png = NULL, source = NULL, sha256 = NULL, "
                "status = 'excluded' WHERE site_id = ?", (sid,))
        return len(ids)

    @locked
    def icon_png(self, domain: str) -> bytes | None:
        """The stored icon of a host, or None (none fetched, or the host is flagged)."""
        row = self.conn.execute(
            "SELECT i.png FROM host_icons i JOIN wiki w ON w.id = i.site_id "
            "LEFT JOIN host_categories c ON c.site_id = i.site_id "
            "WHERE w.domain = ? AND i.status = 'ok' AND COALESCE(c.category, '') != ?",
            (domain, FLAGGED)).fetchone()
        return bytes(row[0]) if row and row[0] is not None else None

    @locked
    def icon_host_cleared(self, site_id: int) -> bool:
        """True when triage has categorised the host and it is not flagged.

        Checked again right before each download, so a host flagged after the queue
        was built is still never fetched.
        """
        row = self.conn.execute(
            "SELECT c.category FROM host_categories c WHERE c.site_id = ?", (site_id,)
        ).fetchone()
        return bool(row) and row[0] != FLAGGED

    @locked
    def categorised_hosts(self) -> int:
        """How many hosts have been categorised (0 means --categorize never ran)."""
        return self.conn.execute("SELECT COUNT(*) FROM host_categories").fetchone()[0]

    @locked
    def icon_counts(self) -> dict:
        return dict(self.conn.execute("SELECT status, COUNT(*) FROM host_icons GROUP BY status"))
