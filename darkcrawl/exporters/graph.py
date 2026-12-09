"""Host and page graphs, communities and graph filters."""
from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

import networkx as nx

from .common import node_color, node_size

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..db import Database


def compute_communities(n: int, edges: list, weights: list | None = None,
                        seed: int = 42) -> list:
    """Louvain communities on ``n`` vertices; ``edges`` are (i, j) index pairs.

    Direction is ignored and parallel edges are merged (weights summed). Uses
    igraph's C implementation when available (seconds on millions of edges,
    versus minutes in NetworkX). The result is deterministic for the same input
    and ids are relabelled largest-first, so community 0 is always the biggest.
    Singletons (isolated hosts) get ``-1`` instead of a community of their own.
    """
    if n <= 0:
        return []
    if not edges:
        return [-1] * n
    if weights is None:
        weights = [1] * len(edges)
    membership = None
    try:
        import random

        import igraph as ig
        g = ig.Graph(n=n, edges=edges, directed=False)
        g.es["weight"] = weights
        g.simplify(multiple=True, loops=True, combine_edges={"weight": "sum"})
        ig.set_random_number_generator(random.Random(seed))
        try:
            membership = g.community_multilevel(weights="weight").membership
        finally:
            ig.set_random_number_generator(random)
    except ImportError:
        from networkx.algorithms.community import louvain_communities
        U = nx.Graph()
        U.add_nodes_from(range(n))
        for (i, j), w in zip(edges, weights):
            if i == j:
                continue
            if U.has_edge(i, j):
                U[i][j]["weight"] += w
            else:
                U.add_edge(i, j, weight=w)
        membership = [0] * n
        for cid, group in enumerate(louvain_communities(U, weight="weight", seed=seed)):
            for v in group:
                membership[v] = cid
    sizes = Counter(membership)
    order = {cid: rank for rank, (cid, _) in enumerate(
        sorted(sizes.items(), key=lambda kv: (-kv[1], kv[0])))}
    return [order[c] if sizes[c] > 1 else -1 for c in membership]

SUBCOMMUNITY_MIN_SIZE = 1000

def compute_subcommunities(n: int, edges: list, weights: list, membership: list,
                           min_size: int = SUBCOMMUNITY_MIN_SIZE) -> list:
    """Second Louvain pass inside every community of at least ``min_size`` hosts.

    Louvain's resolution limit merges loosely related groups into one giant
    community when link directories tie everything together; re-running it on
    the community's own internal links splits it into meaningful
    sub-communities. Returns a sub-community id per vertex (-1 = not split).
    """
    sub = [-1] * n
    members: dict = {}
    for v, c in enumerate(membership):
        if c >= 0:
            members.setdefault(c, []).append(v)
    big = {c for c, vs in members.items() if len(vs) >= min_size}
    if not big:
        return sub
    local = {v: k for c in big for k, v in enumerate(members[c])}
    inner_edges: dict = {c: [] for c in big}
    inner_weights: dict = {c: [] for c in big}
    for (i, j), w in zip(edges, weights):
        c = membership[i]
        if c in big and membership[j] == c:
            inner_edges[c].append((local[i], local[j]))
            inner_weights[c].append(w)
    for c in big:
        result = compute_communities(len(members[c]), inner_edges[c], inner_weights[c])
        for k, v in enumerate(members[c]):
            sub[v] = result[k]
    return sub

def _assign_communities(G: nx.DiGraph) -> None:
    """Set an int ``community`` attribute on every node (-1 = unclustered)."""
    nodes = list(G)
    index = {node: i for i, node in enumerate(nodes)}
    edges, weights = [], []
    for u, v, d in G.edges(data=True):
        edges.append((index[u], index[v]))
        weights.append(d.get("weight") or 1)
    membership = compute_communities(len(nodes), edges, weights)
    nx.set_node_attributes(G, dict(zip(nodes, membership)), "community")
    sub = compute_subcommunities(len(nodes), edges, weights, membership)
    nx.set_node_attributes(G, dict(zip(nodes, sub)), "subcommunity")

def build_host_graph(db: Database) -> nx.DiGraph:
    """Directed site graph with viz-friendly node/edge attributes."""
    G = nx.DiGraph()
    langs = db.host_langs()
    categories = db.host_category_map()  # empty until --categorize has run
    # Map each host to its largest clone cluster (clusters arrive largest-first).
    clone_of: dict = {}
    for gid, (_hash, _bytes, members) in enumerate(db.clone_clusters()):
        for domain, _title in members:
            clone_of.setdefault(domain, (gid, len(members)))
    for row in db.site_stats():
        domain, title, first, last, page_count, max_depth = row[:6]
        clone_group, clone_size = clone_of.get(domain, (-1, 1))
        attrs = {
            "label": title or domain,
            "title": title or "",
            "pages": page_count or 0,
            "max_depth": max_depth or 0,
            "lang": langs.get(domain, ""),
            "clone_group": clone_group,
            "clone_size": clone_size,
            "category": categories.get(domain, ("unknown",))[0],
        }
        if first is not None:
            attrs["first_seen"] = first
        if last is not None:
            attrs["last_seen"] = last
        G.add_node(domain, **attrs)

    for row in db.host_edges():
        src, dst, weight, first, last = row[:5]
        for node in (src, dst):
            if node not in G:
                G.add_node(node, label=node, title="", pages=0, max_depth=0,
                           lang="", clone_group=-1, clone_size=1,
                           category=categories.get(node, ("unknown",))[0])
        attrs = {"weight": weight if weight is not None else 0}
        if first is not None:
            attrs["first_seen"] = first
        if last is not None:
            attrs["last_seen"] = last
        G.add_edge(src, dst, **attrs)

    health = db.site_health()
    challenged = db.captcha_site_counts()
    degrees = dict(G.degree(weight="weight"))
    for node in G:
        data = G.nodes[node]
        data["size"] = node_size(data.get("pages"), degrees.get(node, 0))
        data["color"] = node_color(node, health, challenged)
    _assign_communities(G)
    _assign_triage(db, G)
    return G

def _assign_triage(db: Database, G: nx.DiGraph) -> None:
    """Community names and the --categorize triage results as node attributes."""
    from ..categorize import group_name  # local import: categorize imports this module's helpers

    groups: dict = {}
    for node, data in G.nodes(data=True):
        groups.setdefault(data.get("community", -1), []).append(data.get("category"))
        key = (data.get("community", -1), data.get("subcommunity", -1))
        groups.setdefault(key, []).append(data.get("category"))
    baseline = Counter(d.get("category") for _n, d in G.nodes(data=True))
    operators, mirrors = db.cluster_map("operator"), db.cluster_map("mirror")
    phishing = db.flag_map("phishing_suspected")
    for node, data in G.nodes(data=True):
        cid, sub = data.get("community", -1), data.get("subcommunity", -1)
        data["community_name"] = (group_name(groups.get(cid, []), baseline)
                                  if cid >= 0 else "unclustered")
        data["subcommunity_name"] = (group_name(groups.get((cid, sub), []), baseline)
                                     if sub >= 0 else "")
        data["operator"] = operators.get(node, -1)
        data["mirror_family"] = mirrors.get(node, -1)
        data["phishing_of"] = phishing.get(node, ("",))[0] or ""

def filter_host_graph(G: nx.DiGraph, top: int = 0, min_weight: int = 1) -> nx.DiGraph:
    """Reduce a host graph for desktop tools (yEd, Gephi) that cannot hold it all.

    ``top`` keeps the N largest hosts (by visual size: pages + weighted degree);
    ``min_weight`` drops host links backed by fewer page links, then the hosts
    left without any link. Node attributes, including ``community``, come from
    the full graph, so ids stay consistent with the other exports.
    """
    if top and G.number_of_nodes() > top:
        keep = sorted(G, key=lambda v: G.nodes[v].get("size", 0), reverse=True)[:top]
        G = G.subgraph(keep).copy()
    if min_weight and min_weight > 1:
        G = G.copy()  # never mutate the caller's graph
        G.remove_edges_from([(u, v) for u, v, w in G.edges(data="weight")
                             if (w or 0) < min_weight])
        G.remove_nodes_from([v for v in list(G) if G.degree(v) == 0])
    return G

def build_page_graph(db: Database) -> nx.DiGraph:
    """Directed page graph built from page nodes and provenance-tagged edges."""
    G = nx.DiGraph()
    for row in db.page_nodes():
        url, domain, title, depth, state = row[:5]
        G.add_node(url, label=title or url, site=domain, depth=depth or 0,
                   state=state if state is not None else -1, title=title or "")
    for src, dst, seen, kind in db.page_edges():
        for node in (src, dst):
            if node not in G:
                G.add_node(node, label=node, site="", depth=0,
                           state=-1, title="")
        attrs = {"kind": kind or "href"}
        if seen is not None:
            attrs["seen_at"] = seen
        G.add_edge(src, dst, **attrs)
    return G

def _graph_metrics(G: nx.DiGraph) -> dict:
    """Weighted structural metrics per node, plus graph-level counts.

    igraph (C core) when installed, NetworkX otherwise; both paths use the link
    count as edge weight so results do not depend on the backend.
    """
    nodes = list(G)
    n = len(nodes)
    index = {node: i for i, node in enumerate(nodes)}
    edges, weights = [], []
    for u, v, d in G.edges(data=True):
        edges.append((index[u], index[v]))
        weights.append(d.get("weight") or 1)
    try:
        import igraph as ig
    except ImportError:
        ig = None

    if ig is not None:
        g = ig.Graph(n=n, edges=edges, directed=True)
        g.es["weight"] = weights
        weak = g.connected_components(mode="weak")
        u = g.as_undirected(mode="collapse")
        return {
            "backend": "igraph", "nodes": nodes,
            "in_degree": g.indegree(), "out_degree": g.outdegree(),
            "in_strength": [int(x) for x in g.strength(mode="in", weights="weight")],
            "pagerank": g.pagerank(weights="weight") if edges else [0.0] * n,
            "coreness": u.coreness(),
            "bridges": {nodes[i] for i in u.articulation_points()},
            "wcc": len(weak), "largest_wcc": max(weak.sizes(), default=0),
            "scc": len(g.connected_components(mode="strong")),
            "density": g.density() if n > 1 else 0.0,
        }

    U = G.to_undirected()
    pr = nx.pagerank(G, weight="weight") if edges else {}
    core = nx.core_number(U) if n else {}
    weak = list(nx.weakly_connected_components(G))
    return {
        "backend": "networkx", "nodes": nodes,
        "in_degree": [G.in_degree(v) for v in nodes],
        "out_degree": [G.out_degree(v) for v in nodes],
        "in_strength": [int(G.in_degree(v, weight="weight")) for v in nodes],
        "pagerank": [pr.get(v, 0.0) for v in nodes],
        "coreness": [core.get(v, 0) for v in nodes],
        "bridges": set(nx.articulation_points(U)),
        "wcc": len(weak), "largest_wcc": max((len(c) for c in weak), default=0),
        "scc": nx.number_strongly_connected_components(G),
        "density": nx.density(G) if n > 1 else 0.0,
    }
