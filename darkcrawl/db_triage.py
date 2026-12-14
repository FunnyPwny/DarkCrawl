"""Triage results: categories, identifiers, clusters, flags, wallets, triage history, watchlist re-checks and the mirror budget."""
import json

from .codes import State
from .db_schema import STATE_CODES, StoreBase, locked


class TriageStore(StoreBase):
    """Mixin for Database; methods use self.conn and self.lock."""

    @locked
    def set_host_text(self, site_id: int, excerpt: str, now: float, from_root: bool):
        """Keep a short visible-text excerpt per host (for categorisation).

        The homepage ("/") always wins; any other page only fills a host that has
        no excerpt yet, so a site whose root never loads still gets one.
        """
        if from_root:
            self.conn.execute(
                "INSERT INTO host_text (site_id, excerpt, from_root, fetched_at) "
                "VALUES (?, ?, 1, ?) ON CONFLICT(site_id) DO UPDATE SET "
                "excerpt = excluded.excerpt, from_root = 1, fetched_at = excluded.fetched_at",
                (site_id, excerpt, now))
        else:
            self.conn.execute(
                "INSERT OR IGNORE INTO host_text (site_id, excerpt, from_root, fetched_at) "
                "VALUES (?, ?, 0, ?)", (site_id, excerpt, now))

    @locked
    def host_texts(self) -> dict:
        """site_id -> excerpt."""
        return dict(self.conn.execute("SELECT site_id, excerpt FROM host_text"))

    @locked
    def replace_host_categories(self, rows: list, now: float):
        """rows: (site_id, category, score, method, secondary, terms_json). One transaction."""
        self.conn.execute("DELETE FROM host_categories")
        self.conn.executemany(
            "INSERT INTO host_categories (site_id, category, score, method, secondary, "
            "terms, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(*row, now) for row in rows])

    @locked
    def add_identifiers(self, site_id: int, items: set, now: float):
        """Record identifiers (wallets, PGP keys, contacts) seen on a page of a host."""
        self.conn.executemany(
            "INSERT INTO identifiers (site_id, kind, value, pages, first_seen, last_seen) "
            "VALUES (?, ?, ?, 1, ?, ?) ON CONFLICT(site_id, kind, value) DO UPDATE SET "
            "pages = identifiers.pages + 1, last_seen = excluded.last_seen",
            [(site_id, kind, value, now, now) for kind, value in items])

    @locked
    def all_identifiers(self) -> list:
        """(site_id, kind, value) for every recorded identifier."""
        return self._optional("SELECT site_id, kind, value FROM identifiers")

    @locked
    def unfetched_link_targets(self) -> dict:
        """site_id -> number of distinct other hosts it links to that were never fetched
        successfully (the hosts a crawl through it would still discover)."""
        return dict(self.conn.execute(
            "SELECT l.src_site_id, COUNT(DISTINCT l.dst_site_id) FROM links l "
            "WHERE l.src_site_id != l.dst_site_id AND l.dst_site_id NOT IN ("
            "SELECT DISTINCT p.site_id FROM pages p JOIN frontier f ON f.page_id = p.id "
            "WHERE f.state = ?) GROUP BY l.src_site_id", (STATE_CODES[State.DONE],)))

    @locked
    def replace_host_yield(self, rows: list, now: float):
        """rows: (site_id, targets, score). The ``wiki`` crawl order reads these scores."""
        self.conn.execute("DELETE FROM host_yield")
        self.conn.executemany(
            "INSERT INTO host_yield (site_id, targets, score, updated_at) VALUES (?, ?, ?, ?)",
            [(sid, n, score, now) for sid, n, score in rows])

    @locked
    def replace_clusters(self, kind: str, mapping: dict):
        """Replace all memberships of one cluster kind ('operator', 'mirror')."""
        self.conn.execute("DELETE FROM host_clusters WHERE kind = ?", (kind,))
        self.conn.executemany(
            "INSERT INTO host_clusters (site_id, kind, cluster_id) VALUES (?, ?, ?)",
            [(sid, kind, cid) for sid, cid in mapping.items()])

    @locked
    def cluster_map(self, kind: str) -> dict:
        """domain -> cluster id for one cluster kind."""
        return dict(self._optional(
            "SELECT w.domain, c.cluster_id FROM host_clusters c JOIN wiki w ON w.id = c.site_id "
            "WHERE c.kind = ?", (kind,)))

    @locked
    def replace_flags(self, rows: list, now: float):
        """rows: (site_id, flag, related_site_id, detail, score). Replaces all flags."""
        self.conn.execute("DELETE FROM host_flags")
        self.conn.executemany(
            "INSERT OR REPLACE INTO host_flags (site_id, flag, related_site_id, detail, score, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?)", [(*row, now) for row in rows])

    @locked
    def flag_map(self, flag: str) -> dict:
        """domain -> (related domain, detail, score) for one flag."""
        rows = self._optional(
            "SELECT w.domain, r.domain, f.detail, f.score FROM host_flags f "
            "JOIN wiki w ON w.id = f.site_id LEFT JOIN wiki r ON r.id = f.related_site_id "
            "WHERE f.flag = ?", (flag,))
        return {d: (rel, detail, score) for d, rel, detail, score in rows}

    @locked
    def bitcoin_addresses_to_check(self, checked_before: float) -> list:
        return [v for (v,) in self.conn.execute(
            "SELECT DISTINCT i.value FROM identifiers i LEFT JOIN wallet_info w ON w.value = i.value "
            "WHERE i.kind = 'btc' AND (w.checked_at IS NULL OR w.checked_at < ?)", (checked_before,))]

    @locked
    def set_wallet_info(self, value, confirmed, unconfirmed, tx_count, first_height,
                        last_height, checked_at):
        self.conn.execute(
            "INSERT OR REPLACE INTO wallet_info (value, confirmed_sat, unconfirmed_sat, tx_count, "
            "first_height, last_height, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (value, confirmed, unconfirmed, tx_count, first_height, last_height, checked_at))

    @locked
    def host_liveness(self) -> dict:
        """site_id -> 1 if its latest fetch attempt succeeded, 0 if it failed."""
        if any(row[1] == "last_attempt_ok"
               for row in self.conn.execute("PRAGMA table_info(wiki)")):
            rows = self.conn.execute(
                "SELECT id, last_attempt_ok FROM wiki WHERE last_attempt_id IS NOT NULL"
            ).fetchall()
        else:
            # Deferred migration on a read-only/locked database: old, slow lookup.
            rows = self.conn.execute(
                "SELECT p.site_id, a.error IS NULL FROM fetch_attempts a "
                "JOIN pages p ON p.id = a.page_id "
                "JOIN (SELECT p2.site_id AS sid, MAX(a2.id) AS last FROM fetch_attempts a2 "
                "      JOIN pages p2 ON p2.id = a2.page_id GROUP BY p2.site_id) l "
                "  ON l.sid = p.site_id AND l.last = a.id").fetchall()
        return {sid: int(ok) for sid, ok in rows}

    @locked
    def record_triage_run(self, rows: list, summary: dict, now: float, keep: int = 60) -> int:
        """Snapshot one triage run. rows: (site_id, category, operator, mirror, phishing_of, alive).

        Only the last ``keep`` runs are retained (about 30k rows per run).
        """
        run_id = self.conn.execute("INSERT INTO triage_runs (at, summary) VALUES (?, ?)",
                                   (now, json.dumps(summary, sort_keys=True))).lastrowid
        self.conn.executemany(
            "INSERT INTO host_history (run_id, site_id, category, operator, mirror, phishing_of, "
            "alive) VALUES (?, ?, ?, ?, ?, ?, ?)", [(run_id, *r) for r in rows])
        old = [i for (i,) in self.conn.execute(
            "SELECT id FROM triage_runs ORDER BY id DESC LIMIT -1 OFFSET ?", (keep,))]
        for i in old:
            self.conn.execute("DELETE FROM host_history WHERE run_id = ?", (i,))
            self.conn.execute("DELETE FROM triage_runs WHERE id = ?", (i,))
        assert run_id is not None  # an INSERT always sets it
        return run_id

    @locked
    def triage_runs(self, limit: int = 2) -> list:
        """[(run_id, at)] newest first."""
        return self._optional("SELECT id, at FROM triage_runs ORDER BY id DESC LIMIT ?", (limit,))

    @locked
    def history_of_run(self, run_id: int) -> dict:
        """site_id -> (category, operator, mirror, phishing_of, alive) for one run."""
        return {sid: rest for sid, *rest in self._optional(
            "SELECT site_id, category, operator, mirror, phishing_of, alive FROM host_history "
            "WHERE run_id = ?", (run_id,))}

    @locked
    def requeue_watched_roots(self, domains: set, older_than: float) -> int:
        """Re-fetch the homepage of watched hosts last fetched before ``older_than``.

        Host backoff is lifted too: a watched site going down is exactly what the
        analyst wants to see re-checked.
        """
        n = 0
        for domain in domains:
            row = self.conn.execute(
                "SELECT f.page_id, w.id FROM wiki w JOIN pages p ON p.site_id = w.id AND p.path = '/' "
                "JOIN frontier f ON f.page_id = p.id WHERE w.domain = ? "
                "AND f.state IN (?, ?) AND COALESCE(f.fetched_at, 0) < ? LIMIT 1",
                (domain, STATE_CODES[State.DONE], STATE_CODES[State.FAILED], older_than)).fetchone()
            if not row:
                continue
            pid, sid = row
            self.conn.execute("UPDATE frontier SET state = ?, retries = 0, browser_tried = 0 "
                              "WHERE page_id = ?", (STATE_CODES[State.PENDING], pid))
            self.conn.execute("UPDATE directories SET last_crawled = 0 WHERE site_id = ? AND path = '/'",
                              (sid,))
            self.conn.execute("UPDATE wiki SET next_retry_at = NULL WHERE id = ?", (sid,))
            n += 1
        return n

    @locked
    def refresh_roots(self, limit: int = 0) -> int:
        """Requeue the homepage of hosts crawled before excerpts / identifiers /
        redirect links were recorded, most linked first.

        Candidates: hosts whose "/" is done but that have no excerpt, plus hosts
        whose "/" redirected without content (target never recorded).
        ``directories.last_crawled`` is reset to 0 so the recrawl window does not
        skip them. Returns the number of homepages requeued.
        """
        done = STATE_CODES[State.DONE]
        rows = self.conn.execute(
            "SELECT p.id, p.site_id FROM pages p JOIN frontier f ON f.page_id = p.id "
            "WHERE p.path = '/' AND f.state = ? AND (p.site_id NOT IN (SELECT site_id FROM host_text) "
            "OR p.site_id IN (SELECT site_id FROM directories GROUP BY site_id "
            "HAVING SUM(path = '/' AND status_code BETWEEN 300 AND 399) > 0 "
            "AND SUM(status_code BETWEEN 200 AND 299) = 0))", (done,)).fetchall()
        if not rows:
            return 0
        inbound = self.inbound_host_counts()
        rows.sort(key=lambda r: -inbound.get(r[1], 0))
        if limit:
            rows = rows[:limit]
        for i in range(0, len(rows), 500):
            chunk = rows[i:i + 500]
            self.conn.executemany(
                "UPDATE frontier SET state = ?, retries = 0, browser_tried = 0 WHERE page_id = ?",
                [(STATE_CODES[State.PENDING], pid) for pid, _sid in chunk])
            self.conn.executemany(
                "UPDATE directories SET last_crawled = 0 WHERE site_id = ? AND path = '/'",
                [(sid,) for _pid, sid in chunk])
            self.conn.commit()
        return len(rows)

    @locked
    def refresh_langs(self, limit: int = 0) -> int:
        """Requeue homepages whose stored language may be an old normalised value.

        Collection now keeps the raw ``<html lang>``; older rows cannot be
        un-normalised, so a fresh fetch is the only way to recover the original.
        Only hosts that already have a language are touched. ``directories.
        last_crawled`` is reset so the recrawl window does not skip them.
        Returns the number of homepages requeued.
        """
        rows = self.conn.execute(
            "SELECT p.id, p.site_id FROM pages p JOIN frontier f ON f.page_id = p.id "
            "WHERE p.path = '/' AND f.state = ? AND p.lang IS NOT NULL AND p.lang != ''",
            (STATE_CODES[State.DONE],)).fetchall()
        if not rows:
            return 0
        inbound = self.inbound_host_counts()
        rows.sort(key=lambda r: -inbound.get(r[1], 0))
        if limit:
            rows = rows[:limit]
        for i in range(0, len(rows), 500):
            chunk = rows[i:i + 500]
            self.conn.executemany(
                "UPDATE frontier SET state = ?, retries = 0, browser_tried = 0, "
                "last_error = NULL WHERE page_id = ?",
                [(STATE_CODES[State.PENDING], pid) for pid, _sid in chunk])
            self.conn.executemany(
                "UPDATE directories SET last_crawled = 0 WHERE site_id = ? AND path = '/'",
                [(sid,) for _pid, sid in chunk])
            self.conn.commit()
        return len(rows)

    @locked
    def mirror_budget_sites(self) -> set:
        """Site ids whose deep pages are not crawled (another family member is)."""
        return {sid for (sid,) in self._optional(
            "SELECT site_id FROM host_flags WHERE flag = 'mirror_budget'")}

    @locked
    def apply_mirror_budget(self, budgeted: set, batch: int = 200) -> tuple:
        """Skip pending deep pages of budgeted hosts; re-open those no longer budgeted.

        Done in small transactions: the crawler may be writing at the same time,
        and every state change fires the done-count trigger.
        Returns (pages skipped, pages re-opened).
        """
        reopened = 0
        stale = [sid for (sid,) in self.conn.execute(
            "SELECT DISTINCT p.site_id FROM frontier f JOIN pages p ON p.id = f.page_id "
            "WHERE f.state = ? AND f.last_error = 'mirror budget'", (STATE_CODES[State.SKIPPED],))
            if sid not in budgeted]
        ids = sorted(budgeted)
        skipped = 0
        for chunk_ids, state_from, state_to, error, counter in (
                (stale, "skipped", "pending", None, "reopened"),
                (ids, "pending", "skipped", "mirror budget", "skipped")):
            for i in range(0, len(chunk_ids), batch):
                chunk = chunk_ids[i:i + batch]
                marks = ",".join("?" for _ in chunk)
                extra = "AND f2.last_error = 'mirror budget'" if state_from == "skipped" else ""
                cur = self.conn.execute(
                    f"UPDATE frontier SET state = ?, last_error = ? WHERE page_id IN ("
                    f"SELECT f2.page_id FROM frontier f2 JOIN pages p ON p.id = f2.page_id "
                    f"WHERE f2.state = ? AND p.path != '/' {extra} AND p.site_id IN ({marks}))",
                    (STATE_CODES[state_to], error, STATE_CODES[state_from], *chunk))
                if counter == "skipped":
                    skipped += cur.rowcount
                else:
                    reopened += cur.rowcount
                self.conn.commit()
        return skipped, reopened

    @locked
    def inbound_host_counts(self) -> dict:
        """site_id -> number of distinct other hosts linking to it."""
        return dict(self.conn.execute(
            "SELECT dst_site_id, COUNT(DISTINCT src_site_id) FROM links "
            "WHERE src_site_id != dst_site_id GROUP BY dst_site_id"))

    @locked
    def host_category_map(self) -> dict:
        """domain -> (category, score, method); empty if never categorised."""
        # Read-only DB opened before the table existed: an empty view, not a lock.
        rows = self._optional(
            "SELECT w.domain, c.category, c.score, c.method "
            "FROM host_categories c JOIN wiki w ON w.id = c.site_id")
        return {d: (cat, score, method) for d, cat, score, method in rows}
