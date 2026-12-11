# graph.py
"""In-memory host-graph snapshot for the explorer's community drill-down.

Building the host graph means aggregating every link (millions of rows) and
running community detection: tens of seconds. Doing that per HTTP request, under
the request lock, froze the whole site. Instead a background thread builds a
compact snapshot (plain lists / int arrays, no NetworkX) with its own read-only
connection, refreshes it periodically, and requests only slice it in memory.
"""
import heapq
import logging
import threading
import time
from array import array
from collections import Counter

from .. import exporters
from ..categorize import CATEGORIES, group_name

COMMUNITY_COLORS = (
    "#4f8cff", "#2ecc71", "#e74c3c", "#f39c12", "#9b59b6", "#1abc9c", "#e67e22",
    "#e91e63", "#00bcd4", "#8bc34a", "#ff5722", "#3f51b5", "#cddc39", "#009688",
    "#ffc107", "#795548", "#673ab7", "#03a9f4", "#ff9800", "#607d8b",
)
UNCLUSTERED_COLOR = "#9e9e9e"


def community_color(cid: int) -> str:
    return COMMUNITY_COLORS[cid % len(COMMUNITY_COLORS)] if cid >= 0 else UNCLUSTERED_COLOR


class Snapshot:
    """Immutable host graph: vertex attributes in lists, edges in CSR int arrays."""

    def __init__(self, db):
        started = time.monotonic()
        conn = db.conn
        # Vertex order = wiki id order, so the (src, dst)-grouped link query
        # below already yields edges sorted by source vertex (CSR for free).
        sites = conn.execute("SELECT id, domain, title, first_discovered FROM wiki ORDER BY id").fetchall()
        index = {sid: i for i, (sid, _d, _t, _f) in enumerate(sites)}
        self.domains = [d for _s, d, _t, _f in sites]
        self.titles = [t or "" for _s, _d, t, _f in sites]
        self.first_seen = [f for _s, _d, _t, f in sites]
        self.vertex = {d: i for i, d in enumerate(self.domains)}
        n = len(sites)

        self.pages = [0] * n
        for sid, count in conn.execute("SELECT site_id, COUNT(*) FROM pages GROUP BY site_id"):
            if sid in index:
                self.pages[index[sid]] = count

        src, dst, weight = array("i"), array("i"), array("i")
        redirect = array("b")  # 1 if any link of the pair is an HTTP/meta/JS redirect
        strength = [0] * n
        for s, d, w, r in conn.execute(
                "SELECT src_site_id, dst_site_id, COUNT(*), MAX(kind = 'redirect') FROM links "
                "WHERE src_site_id != dst_site_id "
                "GROUP BY src_site_id, dst_site_id ORDER BY src_site_id, dst_site_id"):
            i, j = index.get(s), index.get(d)
            if i is None or j is None:
                continue
            src.append(i)
            dst.append(j)
            weight.append(w)
            redirect.append(1 if r else 0)
            strength[i] += w
            strength[j] += w
        self.src, self.dst, self.weight, self.redirect = src, dst, weight, redirect
        m = len(src)

        # Out-edge offsets (edges are sorted by src) and an in-edge index
        # (counting sort by dst), both O(m) and compact.
        self.out_start = array("i", [0]) * (n + 1)
        for i in src:
            self.out_start[i + 1] += 1
        for i in range(n):
            self.out_start[i + 1] += self.out_start[i]
        self.in_start = array("i", [0]) * (n + 1)
        for j in dst:
            self.in_start[j + 1] += 1
        for j in range(n):
            self.in_start[j + 1] += self.in_start[j]
        fill = array("i", self.in_start[:n])
        self.in_edges = array("i", [0]) * m
        for e in range(m):
            j = dst[e]
            self.in_edges[fill[j]] = e
            fill[j] += 1

        categories = db.host_category_map()
        self.categories = [categories.get(d, ("unknown",))[0] for d in self.domains]
        langs = db.host_langs()
        self.langs = [langs.get(d, "") for d in self.domains]
        clone_of: dict = {}
        for gid, (_h, _b, members) in enumerate(db.clone_clusters()):
            for domain, _title in members:
                clone_of.setdefault(domain, (gid, len(members)))
        self.clone_group = [clone_of.get(d, (-1, 1))[0] for d in self.domains]
        health = db.site_health()
        challenged = db.captcha_site_counts()
        self.colors = [exporters.node_color(d, health, challenged) for d in self.domains]
        self.sizes = [exporters.node_size(self.pages[i], strength[i]) for i in range(n)]

        pairs, weights = list(zip(src, dst)), list(weight)
        self.community = exporters.compute_communities(n, pairs, weights)
        self.sub = exporters.compute_subcommunities(n, pairs, weights, self.community)
        del pairs, weights
        split = {self.community[i] for i in range(n) if self.sub[i] >= 0}
        self.members: dict = {}
        self.sub_members: dict = {}  # (community, sub) -> members; sub -1 = unclustered inside
        for i in sorted(range(n), key=lambda v: self.sizes[v], reverse=True):
            self.members.setdefault(self.community[i], []).append(i)
            if self.community[i] in split:
                self.sub_members.setdefault((self.community[i], self.sub[i]), []).append(i)
        baseline = Counter(self.categories)
        self.names = {cid: group_name([self.categories[i] for i in ms], baseline)
                      if cid >= 0 else "unclustered" for cid, ms in self.members.items()}
        self.sub_names = {key: group_name([self.categories[i] for i in ms], baseline)
                          if key[1] >= 0 else "unclustered" for key, ms in self.sub_members.items()}

        operators = db.cluster_map("operator")
        self.operator = [operators.get(d, -1) for d in self.domains]
        phishing = db.flag_map("phishing_suspected")
        self.phishing = [phishing.get(d, (None,))[0] for d in self.domains]

        between: dict = {}
        sub_between: dict = {}
        for e in range(m):
            a, b = self.community[src[e]], self.community[dst[e]]
            if a != b and a >= 0 and b >= 0:
                key: tuple = (a, b) if a < b else (b, a)
                between[key] = between.get(key, 0) + weight[e]
            elif a == b and a >= 0:
                sa, sb = self.sub[src[e]], self.sub[dst[e]]
                if sa != sb and sa >= 0 and sb >= 0:
                    key = (a, sa, sb) if sa < sb else (a, sb, sa)
                    sub_between[key] = sub_between.get(key, 0) + weight[e]
        self.sub_between: dict = {}
        for (c, sa, sb), w in sorted(sub_between.items(), key=lambda kv: -kv[1]):
            self.sub_between.setdefault(c, []).append((sa, sb, w))
        self.between = sorted(((a, b, w) for (a, b), w in between.items()),
                              key=lambda x: -x[2])

        self.n, self.m = n, m
        self.built_at = time.time()
        self.build_seconds = round(time.monotonic() - started, 1)

    # ------------------------------------------------------------ payloads

    def _node(self, i: int) -> dict:
        return {
            "id": self.domains[i],
            "label": self.titles[i] or self.domains[i],
            "pages": self.pages[i],
            "lang": self.langs[i],
            "clone_group": self.clone_group[i],
            "community": self.community[i],
            "subcommunity": self.sub[i],
            "operator": self.operator[i],
            "phishing_of": self.phishing[i],
            "category": self.categories[i],
            "category_color": CATEGORIES.get(self.categories[i], CATEGORIES["unknown"])[1],
            "first_seen": self.first_seen[i],
            "color": self.colors[i],
            "size": round(self.sizes[i], 2),
        }

    def _edges_among(self, chosen: set, min_weight: int, max_links: int) -> list:
        """Heaviest edges with both ends in ``chosen`` (scans chosen out-edges only)."""
        if max_links <= 0:
            return []
        # Bounded min-heap while scanning: a big community can have millions of
        # internal edges and materialising them all spikes memory per request.
        # Weight comes first so a low-weight redirect cannot evict a heavy edge;
        # the redirect flag is only a tiebreak.
        top: list = []
        for i in chosen:
            for e in range(self.out_start[i], self.out_start[i + 1]):
                w = self.weight[e]
                if not (w >= min_weight or self.redirect[e]) or self.dst[e] not in chosen:
                    continue
                entry = (w, self.redirect[e], i, self.dst[e])
                if len(top) < max_links:
                    heapq.heappush(top, entry)
                elif entry > top[0]:
                    heapq.heapreplace(top, entry)
        top.sort(reverse=True)
        return [{"source": self.domains[i], "target": self.domains[j], "weight": w,
                 **({"redirect": True} if r else {})}
                for w, r, i, j in top]

    def meta(self, **extra) -> dict:
        return {"total_hosts": self.n, "total_links": self.m,
                "built_at": self.built_at, "build_seconds": self.build_seconds, **extra}

    def category_mix(self, members: list, k: int = 3) -> list:
        """[(category, share), ...] of the most common known categories."""
        counts: dict = {}
        for i in members:
            cat = self.categories[i]
            if cat != "unknown":
                counts[cat] = counts.get(cat, 0) + 1
        return [(cat, round(n / len(members), 3))
                for cat, n in sorted(counts.items(), key=lambda kv: -kv[1])[:k]]

    def overview(self, min_weight: int = 1) -> dict:
        nodes = []
        for cid, members in sorted(self.members.items(), key=lambda kv: -len(kv[1])):
            top = members[0]
            label = (f"Community {cid}" if cid >= 0 else "Unclustered") + f" · {len(members)} hosts"
            nodes.append({
                "id": f"c:{cid}", "community": cid, "label": label, "name": self.names[cid],
                "subs": sum(1 for (c, _s) in self.sub_members if c == cid),
                "hub": self.titles[top] or self.domains[top],
                "members": len(members),
                "pages": sum(self.pages[i] for i in members),
                "categories": self.category_mix(members),
                "color": community_color(cid),
                "size": round(6.0 + 3.0 * len(members) ** 0.5, 2),
            })
        links = [{"source": f"c:{a}", "target": f"c:{b}", "weight": w}
                 for a, b, w in self.between if w >= min_weight]
        return {"level": "overview", "nodes": nodes, "links": links,
                "meta": self.meta(communities=sum(1 for c in self.members if c >= 0))}

    def community_view(self, cid: int, top: int, min_weight: int, max_links: int,
                       sub: int | None = None, flat: bool = False):
        members = self.members.get(cid)
        if members is None:
            return None
        if sub is None and not flat and any(c == cid for c, _s in self.sub_members):
            return self.subs_overview(cid, min_weight)
        if sub is not None:
            members = self.sub_members.get((cid, sub))
            if members is None:
                return None
        chosen = members[:top]
        return {"level": "community", "community": cid, "subcommunity": sub,
                "name": self.sub_names.get((cid, sub)) if sub is not None else self.names[cid],
                "nodes": [self._node(i) for i in chosen],
                "links": self._edges_among(set(chosen), min_weight, max_links),
                "meta": self.meta(members=len(members), shown=len(chosen))}

    def subs_overview(self, cid: int, min_weight: int = 1) -> dict:
        """A big community as its sub-communities (like the overview, one level down)."""
        nodes = []
        for (c, sub), members in sorted(self.sub_members.items(), key=lambda kv: -len(kv[1])):
            if c != cid:
                continue
            top = members[0]
            nodes.append({
                "id": f"s:{cid}:{sub}", "community": cid, "subcommunity": sub,
                "label": (f"Sub-community {cid}.{sub}" if sub >= 0 else f"{cid}: unclustered")
                         + f" · {len(members)} hosts",
                "name": self.sub_names[(c, sub)],
                "hub": self.titles[top] or self.domains[top], "members": len(members),
                "pages": sum(self.pages[i] for i in members),
                "categories": self.category_mix(members),
                "color": community_color(sub),
                "size": round(6.0 + 3.0 * len(members) ** 0.5, 2),
            })
        links = [{"source": f"s:{cid}:{a}", "target": f"s:{cid}:{b}", "weight": w}
                 for a, b, w in self.sub_between.get(cid, []) if w >= min_weight]
        return {"level": "subs", "community": cid, "name": self.names[cid],
                "nodes": nodes, "links": links,
                "meta": self.meta(members=len(self.members[cid]),
                                  subcommunities=len(nodes))}

    def host_view(self, domain: str, top: int, max_links: int):
        v = self.vertex.get(domain)
        if v is None:
            return None
        neighbours: dict = {}
        for e in range(self.out_start[v], self.out_start[v + 1]):
            neighbours[self.dst[e]] = neighbours.get(self.dst[e], 0) + self.weight[e]
        for k in range(self.in_start[v], self.in_start[v + 1]):
            e = self.in_edges[k]
            neighbours[self.src[e]] = neighbours.get(self.src[e], 0) + self.weight[e]
        ranked = sorted(neighbours, key=lambda u: -neighbours[u])
        chosen = [v] + ranked[:top]
        return {"level": "host", "host": domain,
                "nodes": [self._node(i) for i in chosen],
                "links": self._edges_among(set(chosen), 1, max_links),
                "meta": self.meta(neighbours=len(neighbours), shown=len(chosen) - 1)}

    def communities(self) -> list:
        out = []
        for cid, members in sorted(self.members.items(), key=lambda kv: -len(kv[1])):
            out.append({
                "id": cid, "size": len(members), "color": community_color(cid),
                "pages": sum(self.pages[i] for i in members),
                "categories": self.category_mix(members),
                "name": self.names.get(cid, ""),
                "top_members": [{"domain": self.domains[i], "title": self.titles[i]}
                                for i in members[:5]],
            })
        return out


def db_version(db) -> tuple:
    """Cheap change detector for the graph snapshot.

    MAX(rowid)/MAX(id) is O(1) via the pk index for the huge links and pages
    tables, and catches inserts; in-place updates (page content hash, language,
    title, frontier state) are caught by the change_counter triggers, with a
    few small-table aggregates as a fallback for databases that predate it."""
    c = db.conn
    wiki = c.execute(
        "SELECT COUNT(*), MAX(id), COALESCE(SUM(failures), 0), "
        "COALESCE(MAX(last_seen), 0), COALESCE(SUM(length(COALESCE(title, ''))), 0) "
        "FROM wiki").fetchone()
    pages = c.execute("SELECT MAX(id) FROM pages").fetchone()
    links = c.execute("SELECT MAX(rowid) FROM links").fetchone()
    # The triage tables are replaced wholesale (DELETE + INSERT), so COUNT/MAX(rowid)
    # alone can be identical before and after a run (host_categories' rowid is the
    # site id). Aggregate the content too, or the explorer keeps stale triage data.
    def aggregate(sql: str):
        rows = db._optional(sql)  # older read-only DB: table missing -> no rows
        return rows[0] if rows else None
    categories = aggregate(
        "SELECT COUNT(*), MAX(rowid), COALESCE(MAX(updated_at), 0), "
        "COALESCE(SUM(length(category)), 0) FROM host_categories")
    flags = aggregate(
        "SELECT COUNT(*), MAX(rowid), COALESCE(MAX(updated_at), 0), "
        "COALESCE(SUM(length(flag)), 0) FROM host_flags")
    clusters = aggregate(
        "SELECT COUNT(*), MAX(rowid), COALESCE(SUM(cluster_id), 0), "
        "COALESCE(SUM(length(kind)), 0) FROM host_clusters")
    captchas = c.execute("SELECT COUNT(*), MAX(id) FROM captchas").fetchone()
    frontier = c.execute("SELECT COALESCE(MAX(fetched_at), 0) FROM frontier").fetchone()
    # Read-only DB predating the counter table: no rows, other errors still raise.
    counter = (db._optional("SELECT version FROM change_counter") or [None])[0]
    return (wiki, pages, links, captchas, frontier, counter, categories, flags, clusters)


class GraphCache:
    """Builds snapshots in a background thread; readers never wait on a build.

    A rebuild is only attempted when the database changed since the last build
    (see db_version), so idle periods cost nothing."""

    def __init__(self, open_db, refresh_seconds: float = 600.0):
        self._open_db = open_db
        self.refresh_seconds = refresh_seconds
        self._snapshot: Snapshot | None = None
        self._error: str | None = None
        self._building = False
        self._built_version: tuple | None = None
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="graph-cache", daemon=True)

    def start(self):
        self._thread.start()

    def _loop(self):
        while True:
            if self._build_once() == "skipped":
                logging.debug("Graph snapshot: database unchanged (v%s), keeping current",
                              self._built_version)
            self._wake.wait(self.refresh_seconds)
            self._wake.clear()

    def _build_once(self) -> str:
        """Build once if the database changed since the last build.

        Returns "built", "skipped" (nothing changed) or "error". The previous
        snapshot stays in service during a build and after a failure."""
        self._building = True
        try:
            db = self._open_db()
            try:
                version = db_version(db)
                if self._snapshot is not None and version == self._built_version:
                    return "skipped"
                snap = Snapshot(db)
            finally:
                db.close()
            self._snapshot, self._error = snap, None
            self._built_version = version
            logging.info("Graph snapshot built: %d hosts, %d links in %.1fs (db v%s)",
                         snap.n, snap.m, snap.build_seconds, version)
            return "built"
        except Exception as e:  # keep serving the previous snapshot
            self._error = f"{type(e).__name__}: {e}"
            logging.exception("Graph snapshot build failed")
            return "error"
        finally:
            self._building = False

    def refresh(self):
        """Request an immediate check/rebuild (the current snapshot stays in service)."""
        self._wake.set()

    @property
    def snapshot(self) -> Snapshot | None:
        return self._snapshot

    def status(self) -> dict:
        snap = self._snapshot
        return {"ready": snap is not None, "building": self._building,
                "error": self._error,
                "built_at": snap.built_at if snap else None,
                "build_seconds": snap.build_seconds if snap else None,
                "refresh_seconds": self.refresh_seconds,
                "db_version": self._built_version}
