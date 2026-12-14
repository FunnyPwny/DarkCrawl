"""Frontier queue: pending selection, page states, retries, backoff, CAPTCHA state, crawl runs and fetch attempts."""
import json
import sqlite3
import time

from .codes import State
from .db_schema import FRONTIER_UPSERT, SCHEME_NAMES, STATE_CODES, STATE_NAMES, StoreBase, locked

CAP_SKIP_REASON = "max-per-host"  # frontier.last_error marker (see reopen_cap_skipped)


class FrontierStore(StoreBase):
    """Mixin for Database; methods use self.conn and self.lock."""

    @locked
    def bump_retry(self, page_id: int) -> int:
        """Increment the failure count for a frontier row and return the new count."""
        self.conn.execute(
            "UPDATE frontier SET retries = retries + 1 WHERE page_id = ?",
            (page_id,),
        )
        row = self.conn.execute(
            "SELECT retries FROM frontier WHERE page_id = ?",
            (page_id,),
        ).fetchone()
        return row[0] if row else 0

    @locked
    def reset_browser_tried(self, page_id: int):
        """Let a requeued page escalate to the browser again.

        ``browser_tried`` is set before a page is dispatched; if the browser
        crashed or Tor went down, the page never got its browser verdict and
        must not be locked out of the browser on its next attempt.
        """
        self.conn.execute("UPDATE frontier SET browser_tried = 0 WHERE page_id = ?",
                          (page_id,))

    @locked
    def frontier_exists(self, page_id: int) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM frontier WHERE page_id = ?", (page_id,)
        ).fetchone() is not None

    @locked
    def add_frontier_many(self, rows: list):
        """rows: list of (page_id, depth, parent_page_id)"""
        # The 4th value is used by the upsert's priority subquery (inlink count).
        self.conn.executemany(
            FRONTIER_UPSERT,
            [(page_id, depth, parent, page_id) for page_id, depth, parent in rows],
        )

    @locked
    def seconds_until_pending(self, host_cooldown: float, now: float) -> float:
        """Seconds until the soonest pending page is eligible again (0 if any is now).

        Lets an idle crawl sleep through host cooldown/backoff windows instead of
        re-querying every half second.
        """
        row = self.conn.execute(
            """
            SELECT MIN(MAX(0,
                COALESCE(w.last_fetched_at + ? - ?, 0),
                COALESCE(w.next_retry_at - ?, 0)))
            FROM frontier f
            JOIN pages p ON p.id = f.page_id
            JOIN wiki w ON w.id = p.site_id
            WHERE f.state = ?
            """,
            (host_cooldown, now, now, STATE_CODES[State.PENDING]),
        ).fetchone()
        return float(row[0]) if row and row[0] is not None else 0.0

    def _pending_query(self, limit: int = 1, exclude_ids: tuple = (),
                       exclude_domains: tuple = (), cooldown_cutoff=None,
                       strategy: str = "shallow", now=None):
        """Build the selection SQL shared by the single- and batch selectors.

        Ordering uses maintained columns (``wiki.done_count`` and
        ``frontier.priority``) instead of correlated subqueries per candidate.
        """
        conditions = ["f.state = ?"]
        params = [STATE_CODES[State.PENDING]]
        if exclude_ids:
            conditions.append(f"f.page_id NOT IN ({','.join('?' for _ in exclude_ids)})")
            params.extend(exclude_ids)
        if exclude_domains:
            conditions.append(f"w.domain NOT IN ({','.join('?' for _ in exclude_domains)})")
            params.extend(exclude_domains)
        if cooldown_cutoff is not None:
            conditions.append("(w.last_fetched_at IS NULL OR w.last_fetched_at <= ?)")
            params.append(cooldown_cutoff)
        if now is not None:
            conditions.append("(w.next_retry_at IS NULL OR w.next_retry_at <= ?)")
            params.append(now)

        orders = {
            "shallow": "(w.last_fetched_at IS NULL) DESC, w.last_fetched_at, "
                       "f.depth, f.page_id",
            "site-first": "w.done_count ASC, (w.last_fetched_at IS NULL) DESC, "
                          "w.last_fetched_at, f.depth, f.page_id",
            "popular": "f.priority DESC, f.depth, f.page_id",
            "wiki": "COALESCE(y.score, 0) DESC, (w.last_fetched_at IS NULL) DESC, "
                    "w.last_fetched_at, f.depth, f.page_id",
        }
        yield_join = (" LEFT JOIN host_yield y ON y.site_id = p.site_id"
                      if strategy == "wiki" else "")
        sql = (
            "SELECT f.page_id, p.scheme, w.domain, p.path, f.depth "
            "FROM frontier f "
            "JOIN pages p ON p.id = f.page_id "
            "JOIN wiki w ON w.id = p.site_id" + yield_join + " "
            f"WHERE {' AND '.join(conditions)} "
            f"ORDER BY {orders.get(strategy, orders['shallow'])} LIMIT ?"
        )
        return sql, params + [limit]

    @locked
    def pending_candidates(self, limit: int, per_host: int = 3, cooldown_cutoff=None,
                           strategy: str = "shallow", now: float | None = None) -> list:
        """A large, host-diverse batch of pending pages, homepages first.

        One query yields up to ``per_host`` pages for each of many hosts (window
        functions), ordered: every host's homepage before any deeper page, each
        host's 1st page before its 2nd, then by the strategy's host order. The
        crawler consumes it from memory: selecting pages one small batch at a
        time re-sorted the whole frontier after every single fetch.
        """
        conditions = ["f.state = ?"]
        params: list = [STATE_CODES[State.PENDING]]
        if cooldown_cutoff is not None:
            conditions.append("(w.last_fetched_at IS NULL OR w.last_fetched_at <= ?)")
            params.append(cooldown_cutoff)
        if now is not None:
            conditions.append("(w.next_retry_at IS NULL OR w.next_retry_at <= ?)")
            params.append(now)
        page_order = ("(p.path != '/'), f.priority DESC, f.depth, f.page_id" if strategy == "popular"
                      else "(p.path != '/'), f.depth, f.page_id")
        host_order = {
            "shallow": "(lf IS NULL) DESC, lf, depth, page_id",
            "site-first": "dc ASC, (lf IS NULL) DESC, lf, depth, page_id",
            "popular": "hp DESC, depth, page_id",
            "wiki": "sc DESC, (lf IS NULL) DESC, lf, depth, page_id",
        }.get(strategy, "(lf IS NULL) DESC, lf, depth, page_id")
        sql = f"""
            SELECT page_id, scheme, domain, path, depth FROM (
                SELECT f.page_id, p.scheme, w.domain, p.path, f.depth,
                       (p.path != '/') AS notroot,
                       ROW_NUMBER() OVER (PARTITION BY p.site_id ORDER BY {page_order}) AS rn,
                       w.last_fetched_at AS lf, w.done_count AS dc,
                       MAX(f.priority) OVER (PARTITION BY p.site_id) AS hp,
                       COALESCE(y.score, 0) AS sc
                FROM frontier f
                JOIN pages p ON p.id = f.page_id
                JOIN wiki w ON w.id = p.site_id
                LEFT JOIN host_yield y ON y.site_id = p.site_id
                WHERE {' AND '.join(conditions)}
            )
            WHERE rn <= ?
            ORDER BY notroot, rn, {host_order}
            LIMIT ?"""
        return self._pending_rows(sql, params + [per_host, limit])

    def _pending_rows(self, sql: str, params: list):
        return [
            (page_id, SCHEME_NAMES[scheme], domain, path, depth)
            for page_id, scheme, domain, path, depth in self.conn.execute(sql, params)
        ]

    @locked
    def next_pending(self, cooldown_cutoff: float | None = None,
                     exclude_ids: tuple = (), exclude_domains: tuple = (),
                     strategy: str = "shallow", now: float | None = None):
        """Pick the next URL according to the crawl strategy and host fairness."""
        rows = self._pending_rows(*self._pending_query(
            1, exclude_ids, exclude_domains, cooldown_cutoff, strategy, now))
        return rows[0] if rows else None

    @locked
    def next_pending_batch(self, limit: int, cooldown_cutoff: float | None = None,
                           exclude_ids: tuple = (), exclude_domains: tuple = (),
                           strategy: str = "shallow", now: float | None = None):
        """Pick up to *limit* candidates in one ordered query."""
        return self._pending_rows(*self._pending_query(
            max(1, limit), exclude_ids, exclude_domains, cooldown_cutoff,
            strategy, now))

    @locked
    def skip_for_cap(self, page_id: int):
        """Park a page because its host reached --max-per-host this run."""
        self.conn.execute(
            "UPDATE frontier SET state = ?, last_error = ? WHERE page_id = ?",
            (STATE_CODES[State.SKIPPED], CAP_SKIP_REASON, page_id))

    @locked
    def reopen_cap_skipped(self) -> int:
        """Reopen pages parked by --max-per-host in a previous run.

        The cap is per run (the fetched-per-host counter starts at zero), so a
        skipped page must not stay terminal forever.
        """
        cur = self.conn.execute(
            "UPDATE frontier SET state = ?, last_error = NULL WHERE state = ? AND last_error = ?",
            (STATE_CODES[State.PENDING], STATE_CODES[State.SKIPPED], CAP_SKIP_REASON))
        return cur.rowcount

    @locked
    def page_state(self, page_id: int) -> str | None:
        """State name of a page ('pending', 'done', …), or None when it has no row."""
        row = self.conn.execute("SELECT state FROM frontier WHERE page_id = ?",
                                (page_id,)).fetchone()
        return STATE_NAMES.get(row[0]) if row else None

    @locked
    def set_state(self, page_id: int, state: str):
        if state == "done":
            # A successful crawl clears earlier transient failures.
            self.conn.execute(
                "UPDATE frontier SET state = ?, retries = 0, browser_tried = 0, "
                "last_error = NULL WHERE page_id = ?",
                (STATE_CODES[state], page_id),
            )
        else:
            self.conn.execute(
                "UPDATE frontier SET state = ? WHERE page_id = ?",
                (STATE_CODES[state], page_id),
            )

    @locked
    def mark_browser_tried(self, page_id: int):
        self.conn.execute(
            "UPDATE frontier SET browser_tried = 1 WHERE page_id = ?", (page_id,)
        )

    @locked
    def browser_tried(self, page_id: int) -> bool:
        row = self.conn.execute(
            "SELECT browser_tried FROM frontier WHERE page_id = ?", (page_id,)
        ).fetchone()
        return bool(row and row[0])

    @locked
    def record_fetch(self, page_id: int, source: str, status, error, now: float,
                     headers: dict | None = None):
        encoded = json.dumps(headers, sort_keys=True) if headers else None
        self.conn.execute(
            "UPDATE frontier SET last_source = ?, last_status = ?, last_error = ?, "
            "last_headers = ?, fetched_at = ? WHERE page_id = ?",
            (source, status, error, encoded, now, page_id),
        )

    @locked
    def has_pending(self, include_running: bool = False) -> bool:
        states = [STATE_CODES[State.PENDING]]
        if include_running:
            states.append(STATE_CODES[State.RUNNING])
        placeholders = ",".join("?" for _ in states)
        return self.conn.execute(
            f"SELECT 1 FROM frontier WHERE state IN ({placeholders}) LIMIT 1", states
        ).fetchone() is not None

    @locked
    def reset_running(self) -> int:
        cur = self.conn.execute(
            "UPDATE frontier SET state = ?, browser_tried = 0 WHERE state = ?",
            (STATE_CODES[State.PENDING], STATE_CODES[State.RUNNING]),
        )
        return cur.rowcount

    @locked
    def requeue_stale(self, cutoff: float) -> int:
        """Reset finished pages last crawled before cutoff so they are fetched again."""
        cur = self.conn.execute(
            """
            UPDATE frontier SET state = ?, retries = 0, browser_tried = 0, last_error = NULL
            WHERE state = ? AND page_id IN (
                SELECT p.id
                FROM pages p
                JOIN directories d ON d.site_id = p.site_id
                                  AND d.scheme = p.scheme AND d.path = p.path
                WHERE d.last_crawled < ?
            )
            """,
            (STATE_CODES[State.PENDING], STATE_CODES[State.DONE], cutoff),
        )
        total = cur.rowcount
        # A finished page can have no directories row: a redirecting page is
        # recorded under its destination, so it would never be recrawled and a
        # changed redirect would be missed. Fall back to the frontier's own time.
        cur = self.conn.execute(
            """
            UPDATE frontier SET state = ?, retries = 0, browser_tried = 0, last_error = NULL
            WHERE state = ? AND fetched_at IS NOT NULL AND fetched_at < ?
              AND NOT EXISTS (
                SELECT 1 FROM pages p
                JOIN directories d ON d.site_id = p.site_id
                                  AND d.scheme = p.scheme AND d.path = p.path
                WHERE p.id = frontier.page_id)
            """,
            (STATE_CODES[State.PENDING], STATE_CODES[State.DONE], cutoff),
        )
        return total + cur.rowcount

    def _clear_last_crawled(self, where: str, params: tuple):
        """A requeued page must not be re-marked done by the recrawl window.

        ``_select_batch`` treats a page whose ``directories.last_crawled`` is
        recent as already crawled; an explicit --retry-* has to lift that, like
        requeue_watched_roots/refresh_roots do.
        """
        rows = self.conn.execute(
            f"SELECT p.site_id, p.scheme, p.path FROM frontier f "
            f"JOIN pages p ON p.id = f.page_id WHERE {where}", params).fetchall()
        self.conn.executemany(
            "UPDATE directories SET last_crawled = NULL "
            "WHERE site_id = ? AND scheme = ? AND path = ?", rows)

    def _clear_backoff_for(self, state: str):
        """An explicit retry must also lift host backoff, or pages stay hidden."""
        sites = self.conn.execute(
            "SELECT DISTINCT p.site_id FROM frontier f "
            "JOIN pages p ON p.id = f.page_id WHERE f.state = ?",
            (STATE_CODES[state],),
        ).fetchall()
        for (site_id,) in sites:
            self.conn.execute(
                "UPDATE wiki SET failures = 0, next_retry_at = NULL WHERE id = ?",
                (site_id,),
            )

    @locked
    def retry_failed(self) -> int:
        self._clear_backoff_for("failed")
        self._clear_last_crawled("f.state = ?", (STATE_CODES[State.FAILED],))
        cur = self.conn.execute(
            """
            UPDATE frontier SET state = ?, retries = 0, browser_tried = 0, last_error = NULL
            WHERE state = ?
            """,
            (STATE_CODES[State.PENDING], STATE_CODES[State.FAILED]),
        )
        return cur.rowcount

    @locked
    def retry_network_failures(self, errors) -> int:
        """Requeue pages that failed only at network level (timeouts, unreachable).

        Before network failures were retried, one timeout marked a page failed
        and its host down, although most such hosts answer on a later try. HTTP
        errors (404...) and off-onion redirects stay failed. Host backoff is
        lifted for the affected hosts.
        """
        errors = sorted(errors)
        if not errors:
            return 0  # an empty IN () is a syntax error on older SQLite
        marks = ",".join("?" * len(errors))
        where = f"f.state = ? AND f.last_error IN ({marks})"
        params = (STATE_CODES[State.FAILED], *errors)
        self._clear_last_crawled(where, params)
        self.conn.execute(
            f"UPDATE wiki SET failures = 0, next_retry_at = NULL WHERE id IN ("
            f"SELECT DISTINCT p.site_id FROM frontier f JOIN pages p ON p.id = f.page_id "
            f"WHERE {where})", params)
        cur = self.conn.execute(
            f"UPDATE frontier SET state = ?, retries = 0, browser_tried = 0, last_error = NULL "
            f"WHERE page_id IN (SELECT f.page_id FROM frontier f WHERE {where})",
            (STATE_CODES[State.PENDING], *params))
        return cur.rowcount

    @locked
    def retry_failed_between(self, since: float, until: float) -> int:
        """Requeue only pages whose last fetch failed within [since, until].

        Scoped recovery from a local outage (captive portal, Tor down): pages
        failed outside the window are genuinely dead and stay failed. Host
        backoff is lifted only for the affected hosts.
        """
        sites = self.conn.execute(
            "SELECT DISTINCT p.site_id FROM frontier f "
            "JOIN pages p ON p.id = f.page_id "
            "WHERE f.state = ? AND f.fetched_at BETWEEN ? AND ?",
            (STATE_CODES[State.FAILED], since, until),
        ).fetchall()
        for (site_id,) in sites:
            self.conn.execute(
                "UPDATE wiki SET failures = 0, next_retry_at = NULL WHERE id = ?",
                (site_id,),
            )
        self._clear_last_crawled("f.state = ? AND f.fetched_at BETWEEN ? AND ?",
                                 (STATE_CODES[State.FAILED], since, until))
        cur = self.conn.execute(
            """
            UPDATE frontier SET state = ?, retries = 0, browser_tried = 0, last_error = NULL
            WHERE state = ? AND fetched_at BETWEEN ? AND ?
            """,
            (STATE_CODES[State.PENDING], STATE_CODES[State.FAILED], since, until),
        )
        return cur.rowcount

    @locked
    def mark_captcha(self, page_id: int, kind: str, signals: int, tier: str,
                     run_id: int | None = None, now: float | None = None,
                     context: str | None = None):
        """Flag a page as challenged, keeping an append-only detection history."""
        self.record_captcha(page_id, kind, signals, tier, run_id, now, context)
        self.set_state(page_id, State.CAPTCHA)

    @locked
    def record_captcha(self, page_id: int, kind: str, signals: int, tier: str,
                       run_id: int | None = None, now: float | None = None,
                       context: str | None = None):
        """Append a detection without changing the page state (readable pages).

        ``context`` says where the challenge sits: 'login', 'registration' or 'challenge'.
        """
        detected = time.time() if now is None else now
        cur = self.conn.execute(
            "INSERT INTO captchas (page_id, run_id, kind, signals, tier, detected_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (page_id, run_id, kind, signals, tier, detected),
        )
        if context:
            self.conn.execute(
                "INSERT INTO captcha_contexts (captcha_id, context) VALUES (?, ?)",
                (cur.lastrowid, context))

    @locked
    def captcha_context_summary(self) -> list:
        """(domain, kind, context, detections) for every detection that has a context."""
        return self.conn.execute(
            """SELECT w.domain, c.kind, x.context, COUNT(*)
               FROM captcha_contexts x
               JOIN captchas c ON c.id = x.captcha_id
               JOIN pages p ON p.id = c.page_id
               JOIN wiki w ON w.id = p.site_id
               GROUP BY w.domain, c.kind, x.context
               ORDER BY COUNT(*) DESC"""
        ).fetchall()

    @locked
    def retry_captcha(self) -> int:
        self._clear_backoff_for("captcha")
        self._clear_last_crawled("f.state = ?", (STATE_CODES[State.CAPTCHA],))
        cur = self.conn.execute(
            """UPDATE frontier SET state = ?, retries = 0, browser_tried = 0,
                      last_error = NULL
               WHERE state = ?""",
            (STATE_CODES[State.PENDING], STATE_CODES[State.CAPTCHA]),
        )
        return cur.rowcount

    @locked
    def captcha_sites(self):
        """(domain, kind, count) grouped across all detections."""
        return self.conn.execute(
            """SELECT w.domain, c.kind, COUNT(*)
               FROM captchas c
               JOIN pages p ON p.id = c.page_id
               JOIN wiki w ON w.id = p.site_id
               GROUP BY w.domain, c.kind
               ORDER BY COUNT(*) DESC"""
        ).fetchall()

    @locked
    def captcha_site_counts(self) -> dict:
        """domain -> number of challenged pages."""
        rows = self.conn.execute(
            """SELECT w.domain, COUNT(DISTINCT c.page_id)
               FROM captchas c
               JOIN pages p ON p.id = c.page_id
               JOIN wiki w ON w.id = p.site_id
               GROUP BY w.domain"""
        ).fetchall()
        return dict(rows)

    @locked
    def site_health(self) -> dict:
        """domain -> (done, failed, pending) frontier counts."""
        rows = self.conn.execute(
            """
            SELECT w.domain,
                   SUM(CASE WHEN f.state = ? THEN 1 ELSE 0 END),
                   SUM(CASE WHEN f.state = ? THEN 1 ELSE 0 END),
                   SUM(CASE WHEN f.state = ? THEN 1 ELSE 0 END)
            FROM wiki w
            LEFT JOIN pages p ON p.site_id = w.id
            LEFT JOIN frontier f ON f.page_id = p.id
            GROUP BY w.domain
            """,
            (STATE_CODES[State.DONE], STATE_CODES[State.FAILED], STATE_CODES[State.PENDING]),
        ).fetchall()
        return {domain: (done or 0, failed or 0, pending or 0)
                for domain, done, failed, pending in rows}

    @locked
    def start_run(self, targets: list) -> int:
        cur = self.conn.execute(
            "INSERT INTO crawl_runs (started_at, targets) VALUES (?, ?)",
            (time.time(), json.dumps(list(targets))),
        )
        assert cur.lastrowid is not None  # an INSERT always sets it
        return cur.lastrowid

    @locked
    def finish_run(self, run_id: int, summary: dict):
        self.conn.execute(
            "UPDATE crawl_runs SET finished_at = ?, summary = ? WHERE id = ?",
            (time.time(), json.dumps(summary, sort_keys=True), run_id),
        )

    @locked
    def reachable_hosts(self, since: float) -> set:
        """Hosts that returned any HTTP response (even an error page) since ``since``."""
        return {d for (d,) in self.conn.execute(
            "SELECT DISTINCT w.domain FROM fetch_attempts a JOIN pages p ON p.id = a.page_id "
            "JOIN wiki w ON w.id = p.site_id WHERE a.at > ? AND a.status IS NOT NULL", (since,))}

    @locked
    def log_attempt(self, run_id: int | None, page_id: int, source: str, status,
                    error: str | None, duration: float,
                    tor_instance: str | None = None,
                    tor_transport: str | None = None):
        params = (run_id, page_id, time.time(), source, status, error, duration,
                  tor_instance, tor_transport)
        try:
            cur = self.conn.execute(
                "INSERT INTO fetch_attempts (run_id, page_id, at, source, status, error, "
                "duration, tor_instance, tor_transport) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                params,
            )
        except sqlite3.OperationalError as e:
            # Only a database that predates the telemetry columns may fall back:
            # a locked or full disk must surface, not be retried narrower.
            if "no column" not in str(e).lower():
                raise
            cur = self.conn.execute(
                "INSERT INTO fetch_attempts (run_id, page_id, at, source, status, error, "
                "duration) VALUES (?, ?, ?, ?, ?, ?, ?)",
                params[:7],
            )
        self._remember_attempt(page_id, cur.lastrowid, error)

    def _remember_attempt(self, page_id: int, attempt_id, error: str | None):
        """Keep the latest attempt per host on wiki (see ensure_wiki_attempt_columns)."""
        try:
            self.conn.execute(
                "UPDATE wiki SET last_attempt_id = ?, last_attempt_ok = ? "
                "WHERE id = (SELECT site_id FROM pages WHERE id = ?)",
                (attempt_id, 1 if error is None else 0, page_id))
        except sqlite3.OperationalError as e:
            # A read-only/locked database may have deferred the migration: the
            # attempt itself is stored, the derived column is just not there yet.
            if "no column" not in str(e).lower():
                raise

    @locked
    def stats(self) -> dict:
        counts = dict(
            self.conn.execute("SELECT state, COUNT(*) FROM frontier GROUP BY state")
        )
        return {
            "sites": self.conn.execute("SELECT COUNT(*) FROM wiki").fetchone()[0],
            "pages": self.conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0],
            "links": self.conn.execute("SELECT COUNT(*) FROM links").fetchone()[0],
            "host_edges": self.host_edge_count(),
            "pending": counts.get(STATE_CODES[State.PENDING], 0),
            "running": counts.get(STATE_CODES[State.RUNNING], 0),
            "done": counts.get(STATE_CODES[State.DONE], 0),
            "failed": counts.get(STATE_CODES[State.FAILED], 0),
            "skipped": counts.get(STATE_CODES[State.SKIPPED], 0),
            "captcha": counts.get(STATE_CODES[State.CAPTCHA], 0),
            "escalated": self.conn.execute(
                "SELECT COUNT(*) FROM frontier WHERE last_source = 'browser'"
            ).fetchone()[0],
            "runs": self.conn.execute("SELECT COUNT(*) FROM crawl_runs").fetchone()[0],
            "attempts": self.conn.execute("SELECT COUNT(*) FROM fetch_attempts").fetchone()[0],
            "patterns": self.conn.execute("SELECT COUNT(*) FROM path_patterns").fetchone()[0],
        }
