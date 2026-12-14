"""Link graph and export queries: host edges, clones, languages, page-level streams and statistics."""


from .db_schema import SCHEME_NAMES, StoreBase, locked
from .parsing import normalize_lang


class GraphStore(StoreBase):
    """Mixin for Database; methods use self.conn and self.lock."""

    @locked
    def add_links_many(self, rows: list):
        """rows: (src_page_id, dst_page_id, src_site_id, dst_site_id, now, kind[, anchor]).

        ``first_seen`` is set on first insert and never overwritten; re-seeing a link
        only refreshes ``seen_at``/``kind``/``anchor``.
        """
        params = []
        new_links: dict = {}  # dst_page_id -> links not seen before (priority increments)
        pairs = {(row[0], row[1]) for row in rows}
        known: set = set()
        ordered = list(pairs)
        for i in range(0, len(ordered), 400):  # one query per chunk, not per link
            chunk = ordered[i:i + 400]
            marks = ",".join("(?, ?)" for _ in chunk)
            flat = [value for pair in chunk for value in pair]
            known.update(self.conn.execute(
                f"SELECT src_page_id, dst_page_id FROM links "
                f"WHERE (src_page_id, dst_page_id) IN ({marks})", flat))
        for row in rows:
            if len(row) == 6:
                row = (*row, None)  # no anchor text supplied
            src, dst, src_site, dst_site, seen, kind, anchor = row
            params.append((src, dst, src_site, dst_site, seen, kind, anchor, seen))
        for _, dst in pairs - known:
            new_links[dst] = new_links.get(dst, 0) + 1
        self.conn.executemany(
            "INSERT INTO links "
            "(src_page_id, dst_page_id, src_site_id, dst_site_id, seen_at, kind, anchor, first_seen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(src_page_id, dst_page_id) DO UPDATE SET "
            "seen_at = excluded.seen_at, "
            # Redirect provenance is not overwritten by a later plain link.
            "kind = CASE WHEN links.kind = 'redirect' AND excluded.kind != 'redirect' "
            "            THEN links.kind ELSE excluded.kind END, "
            "anchor = COALESCE(excluded.anchor, links.anchor)",
            params,
        )
        # priority = inbound links. Only pages that gained links are touched, and only
        # by the number of new links (a re-seen link changes nothing).
        self.conn.executemany(
            "UPDATE frontier SET priority = priority + ? WHERE page_id = ?",
            [(n, dst_page_id) for dst_page_id, n in new_links.items()])

    @locked
    def host_edges(self):
        """(source, target, weight, first_seen, last_seen) for the host graph."""
        return self.conn.execute(
            "SELECT ws.domain, wd.domain, COUNT(*), "
            "MIN(COALESCE(l.first_seen, l.seen_at)), MAX(l.seen_at) "
            "FROM links l "
            "JOIN wiki ws ON ws.id = l.src_site_id "
            "JOIN wiki wd ON wd.id = l.dst_site_id "
            "WHERE l.src_site_id != l.dst_site_id "
            "GROUP BY l.src_site_id, l.dst_site_id"
        ).fetchall()

    @locked
    def top_linked_hosts(self, limit: int = 5) -> list:
        """(domain, number of distinct hosts linking to it), most linked first."""
        return self.conn.execute(
            "SELECT w.domain, COUNT(DISTINCT l.src_site_id) AS n "
            "FROM links l JOIN wiki w ON w.id = l.dst_site_id "
            "WHERE l.src_site_id != l.dst_site_id "
            "GROUP BY l.dst_site_id ORDER BY n DESC LIMIT ?",
            (limit,),
        ).fetchall()

    @locked
    def host_edge_count(self) -> int:
        """Number of distinct host->host edges, without materialising the rows."""
        return self.conn.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM links "
            "WHERE src_site_id != dst_site_id "
            "GROUP BY src_site_id, dst_site_id)"
        ).fetchone()[0]

    @locked
    def clone_clusters(self, min_bytes: int = 512) -> list:
        """Groups of hosts serving byte-identical content (potential clones/mirrors).

        Returns ``[(content_hash, bytes, [(domain, title), ...]), ...]``, largest
        first. Only non-trivial content (``>= min_bytes``) is considered so that
        tiny error/stub/default pages do not masquerade as clones.
        """
        rows = self.conn.execute(
            """
            SELECT p.content_hash, w.domain, w.title, MAX(p.content_bytes) AS bytes
            FROM pages p JOIN wiki w ON w.id = p.site_id
            WHERE p.content_hash IS NOT NULL AND p.content_bytes >= ?
              AND p.content_hash IN (
                  SELECT content_hash FROM pages
                  WHERE content_hash IS NOT NULL AND content_bytes >= ?
                  GROUP BY content_hash HAVING COUNT(DISTINCT site_id) >= 2)
            GROUP BY p.content_hash, w.domain
            ORDER BY p.content_hash, w.domain
            """,
            (min_bytes, min_bytes),
        ).fetchall()
        clusters: dict = {}
        for content_hash, domain, title, nbytes in rows:
            c = clusters.setdefault(content_hash, {"bytes": 0, "members": []})
            c["members"].append((domain, title))
            c["bytes"] = max(c["bytes"], nbytes or 0)
        result = [(h, c["bytes"], c["members"]) for h, c in clusters.items()]
        result.sort(key=lambda x: len(x[2]), reverse=True)
        return result

    @locked
    def host_langs(self) -> dict:
        """domain -> primary language: homepage lang preferred, else most frequent."""
        rows = self.conn.execute(
            """
            SELECT w.domain, pl.lang, pl.n, pl.is_root
            FROM (
                SELECT site_id, lang, COUNT(*) AS n,
                       SUM(CASE WHEN path = '/' THEN 1 ELSE 0 END) AS is_root
                FROM pages
                WHERE lang IS NOT NULL AND lang != ''
                GROUP BY site_id, lang
            ) pl
            JOIN wiki w ON w.id = pl.site_id
            """
        ).fetchall()
        # Older rows hold raw lang="" values ("en-US", "en_us", "us"...): merge them
        # under their normalised primary language before choosing.
        merged: dict = {}
        for domain, raw, n, is_root in rows:
            lang = normalize_lang(raw)
            if lang:
                count, root = merged.get((domain, lang), (0, 0))
                merged[(domain, lang)] = (count + n, root + (is_root or 0))
        best: dict = {}
        for (domain, lang), (n, is_root) in merged.items():
            key = (1 if is_root else 0, n)
            if domain not in best or key > best[domain][0]:
                best[domain] = (key, lang)
        return {d: v[1] for d, v in best.items()}

    @locked
    def site_stats(self):
        """(domain, title, first_discovered, last_seen, page_count, max_depth)"""
        return self.conn.execute(
            """
            SELECT w.domain, w.title, w.first_discovered, w.last_seen,
                   COALESCE(pc.n, 0), COALESCE(md.depth, 0)
            FROM wiki w
            LEFT JOIN (SELECT site_id, COUNT(*) AS n FROM pages GROUP BY site_id) pc
                   ON pc.site_id = w.id
            LEFT JOIN (SELECT p.site_id, MAX(f.depth) AS depth
                       FROM frontier f JOIN pages p ON p.id = f.page_id
                       GROUP BY p.site_id) md
                   ON md.site_id = w.id
            """
        ).fetchall()

    @staticmethod
    def _url(scheme, domain, path) -> str:
        return f"{SCHEME_NAMES[scheme]}://{domain}{path}"

    @locked
    def page_nodes(self):
        """(url, domain, title, depth, state) for every known page."""
        rows = self.conn.execute(
            """
            SELECT p.id, p.scheme, w.domain, w.title, p.path, f.depth, f.state
            FROM pages p
            JOIN wiki w ON w.id = p.site_id
            LEFT JOIN frontier f ON f.page_id = p.id
            """
        ).fetchall()
        return [
            (self._url(scheme, domain, path), domain, title, depth or 0, state)
            for _, scheme, domain, title, path, depth, state in rows
        ]

    def iter_page_nodes(self):
        """Stream (page_id, url, domain, title, depth, state) without loading all rows.

        For single-threaded exports only: a generator cannot hold ``self.lock``
        across its lifetime.
        """
        cur = self.conn.execute(
            """
            SELECT p.id, p.scheme, w.domain, w.title, p.path, f.depth, f.state
            FROM pages p
            JOIN wiki w ON w.id = p.site_id
            LEFT JOIN frontier f ON f.page_id = p.id
            """
        )
        for pid, scheme, domain, title, path, depth, state in cur:
            yield pid, self._url(scheme, domain, path), domain, title, depth, state

    def iter_page_edges(self):
        """Stream (src_page_id, dst_page_id, seen_at, kind) for every link."""
        yield from self.conn.execute(
            "SELECT src_page_id, dst_page_id, seen_at, kind FROM links")

    @locked
    def page_edges(self):
        """(source_url, target_url, seen_at, kind) for the page-level graph."""
        rows = self.conn.execute(
            """
            SELECT ps.scheme, ws.domain, ps.path,
                   pd.scheme, wd.domain, pd.path, l.seen_at, l.kind
            FROM links l
            JOIN pages ps ON ps.id = l.src_page_id
            JOIN pages pd ON pd.id = l.dst_page_id
            JOIN wiki ws ON ws.id = ps.site_id
            JOIN wiki wd ON wd.id = pd.site_id
            """
        ).fetchall()
        return [
            (self._url(ss, sd, sp), self._url(ds, dd, dp), seen, kind)
            for ss, sd, sp, ds, dd, dp, seen, kind in rows
        ]

    @locked
    def tree_edges(self):
        return self.conn.execute(
            "SELECT CASE ps.scheme WHEN 1 THEN 'https' ELSE 'http' END || '://' || pw.domain || ps.path, "
            "       CASE cs.scheme WHEN 1 THEN 'https' ELSE 'http' END || '://' || cw.domain || cs.path, "
            "       f.depth "
            "FROM frontier f "
            "JOIN pages cs ON cs.id = f.page_id "
            "JOIN wiki cw ON cw.id = cs.site_id "
            "JOIN pages ps ON ps.id = f.parent_page_id "
            "JOIN wiki pw ON pw.id = ps.site_id "
            "WHERE f.parent_page_id IS NOT NULL"
        ).fetchall()

    @locked
    def count_linked_pages(self) -> int:
        return self.conn.execute(
            "SELECT COUNT(DISTINCT dst_page_id) FROM links"
        ).fetchone()[0]
