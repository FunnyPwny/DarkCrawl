"""Graph analysis report (JSON or CSV): summary, hubs, communities, bridges, k-core."""
from __future__ import annotations

import csv
import json
import logging
from collections import Counter
from typing import TYPE_CHECKING

from .common import atomic_output
from .graph import _graph_metrics, build_host_graph
from .tables import _cell

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..db import Database

# Column order of the CSV node table (also written when the graph is empty).
CSV_FIELDS = ("domain", "title", "pagerank", "in_degree", "out_degree", "in_links",
              "coreness", "is_bridge", "pages", "community", "category", "lang")


def export_analysis(db: Database, path: str, top_n: int = 50) -> None:
    """Graph analysis of the host graph, written as JSON or (``*.csv``) a node table.

    JSON: summary statistics, top hubs by weighted PageRank, Louvain communities
    (same ids as every other export), articulation points ("bridges": hosts whose
    removal disconnects part of the graph), k-core and in-degree distribution.
    CSV: one row per host with all metrics, ready to import as a Gephi/yEd node
    table.
    """
    G = build_host_graph(db)
    m = _graph_metrics(G)
    nodes = m["nodes"]
    n = len(nodes)
    pr = m["pagerank"]
    order = sorted(range(n), key=lambda i: pr[i], reverse=True)

    def row(i: int) -> dict:
        data = G.nodes[nodes[i]]
        return {
            "domain": nodes[i],
            "title": data.get("title", ""),
            "pagerank": round(float(pr[i]), 8),
            "in_degree": int(m["in_degree"][i]),
            "out_degree": int(m["out_degree"][i]),
            "in_links": int(m["in_strength"][i]),
            "coreness": int(m["coreness"][i]),
            "is_bridge": nodes[i] in m["bridges"],
            "pages": int(data.get("pages") or 0),
            "community": int(data.get("community", -1)),
            "category": data.get("category", "unknown"),
            "lang": data.get("lang", ""),
        }

    if path.lower().endswith(".csv"):
        with atomic_output(path) as tmp:
            with open(tmp, "w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
                writer.writeheader()  # an empty graph still gets a usable header
                for i in order:
                    writer.writerow({k: _cell(v) for k, v in row(i).items()})
        logging.info("Wrote analysis node table to %s (%d hosts, %s)",
                     path, n, m["backend"])
        return

    members: dict = {}
    for i in order:  # PageRank order, so each community lists its hubs first
        members.setdefault(G.nodes[nodes[i]].get("community", -1), []).append(nodes[i])
    communities = sorted(
        ({"id": cid, "size": len(ms), "top_members": ms[:5]}
         for cid, ms in members.items() if cid >= 0),
        key=lambda c: -c["size"])
    coreness = m["coreness"]
    k_max = max(coreness, default=0)
    in_deg = m["in_degree"]
    report = {
        "backend": m["backend"],
        "summary": {
            "nodes": n,
            "edges": G.number_of_edges(),
            "density": round(float(m["density"]), 8),
            "weakly_connected_components": m["wcc"],
            "strongly_connected_components": m["scc"],
            "largest_component_size": m["largest_wcc"],
            "isolated_nodes": sum(1 for i in range(n)
                                  if in_deg[i] == 0 and m["out_degree"][i] == 0),
            "avg_in_degree": round(sum(in_deg) / n, 2) if n else 0,
            "max_in_degree": max(in_deg, default=0),
            "max_out_degree": max(m["out_degree"], default=0),
            "k_core_k": k_max,
            "k_core_size": sum(1 for c in coreness if c >= k_max) if k_max else 0,
            "num_communities": len(communities),
            "unclustered_hosts": len(members.get(-1, [])),
            "num_bridges": len(m["bridges"]),
        },
        "top_hubs": [row(i) for i in order[:top_n]],
        "communities": communities[:50],
        "bridges": [nodes[i] for i in order if nodes[i] in m["bridges"]][:100],
        "degree_distribution": {str(k): v for k, v in sorted(Counter(in_deg).items())},
    }
    with atomic_output(path) as tmp:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, default=str)
    logging.info("Wrote analysis report to %s (%d hosts, %d communities, %s)",
                 path, n, len(communities), m["backend"])
