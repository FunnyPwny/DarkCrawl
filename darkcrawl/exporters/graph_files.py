"""Graph file formats: GEXF (static and dynamic), GraphML, node-link JSON and the page graph."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import xml.etree.ElementTree as ET
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import quoteattr

import networkx as nx

from .common import GEXF_NS, GREY, VIZ_NS, _hex_rgb, atomic_output
from .graph import build_host_graph, filter_host_graph

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..db import Database


def _declare_ints(path: str, old: str, new: str, end_marker: str) -> None:
    """Rewrite integer attribute declarations (header only) in a written file.

    NetworkX declares Python ints as ``long``, which yEd does not support (it
    warns and truncates). Declarations precede ``end_marker``, so only the header
    is rewritten; the (possibly huge) body is copied as-is.
    """
    fixed = path + ".types"
    with open(path, encoding="utf-8") as src, open(fixed, "w", encoding="utf-8") as dst:
        for line in src:
            dst.write(line.replace(old, new))
            if end_marker in line:
                break
        shutil.copyfileobj(src, dst, 1 << 20)
    os.replace(fixed, path)

def export_gexf(db: Database, path: str, top: int = 0, min_weight: int = 1):
    G = filter_host_graph(build_host_graph(db), top, min_weight)
    # Emit true Gephi viz:* elements in addition to the flat size/color attributes.
    # The graph is local to this export, so there is no need to copy it.
    for _node, data in G.nodes(data=True):
        data["viz"] = {
            "size": data.get("size", 8.0),
            "color": _hex_rgb(data.get("color", GREY)),
        }
    _clean_graph(G)
    with atomic_output(path) as tmp:
        nx.write_gexf(G, tmp)
        _declare_ints(tmp, 'type="long"', 'type="integer"', "<nodes")
    logging.info("Wrote GEXF to %s (%d nodes, %d edges)", path,
                 G.number_of_nodes(), G.number_of_edges())

def export_graphml(db: Database, path: str, top: int = 0, min_weight: int = 1):
    G = filter_host_graph(build_host_graph(db), top, min_weight)
    _clean_graph(G)
    with atomic_output(path) as tmp:
        nx.write_graphml(G, tmp)
        _declare_ints(tmp, 'attr.type="long"', 'attr.type="int"', "<graph ")
    logging.info("Wrote GraphML to %s (%d nodes, %d edges)", path,
                 G.number_of_nodes(), G.number_of_edges())

def export_json(db: Database, path: str, top: int = 0, min_weight: int = 1):
    G = filter_host_graph(build_host_graph(db), top, min_weight)
    with atomic_output(path) as tmp:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(nx.node_link_data(G, edges="links"), f, indent=2)
    logging.info("Wrote JSON to %s", path)

_XML_INVALID_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")

def _xml_attr(value: Any) -> str:
    return quoteattr(_XML_INVALID_RE.sub("", str(value)))


def _clean_graph(G):
    """Strip XML-invalid characters from string attributes (legacy/imported titles)."""
    for data in G.nodes.values():
        for key, value in list(data.items()):
            if isinstance(value, str):
                data[key] = _XML_INVALID_RE.sub("", value)
            elif isinstance(value, dict):
                for k, v in list(value.items()):
                    if isinstance(v, str):
                        value[k] = _XML_INVALID_RE.sub("", v)
    for _u, _v, data in G.edges(data=True):
        for key, value in list(data.items()):
            if isinstance(value, str):
                data[key] = _XML_INVALID_RE.sub("", value)
    return G

def export_pages(db: Database, path: str):
    """Page-level GEXF (one node per page), streamed straight from the DB.

    The page graph has as many nodes as pages and as many edges as links
    (millions); building it in NetworkX first would need several GB of RAM.
    """
    nodes = edges = 0
    with atomic_output(path) as tmp:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write('<?xml version="1.0" encoding="utf-8"?>\n'
                    f'<gexf xmlns="{GEXF_NS}" version="1.2">\n'
                    '<graph defaultedgetype="directed" mode="static">\n'
                    '<attributes class="node">'
                    '<attribute id="0" title="site" type="string"/>'
                    '<attribute id="1" title="depth" type="integer"/>'
                    '<attribute id="2" title="state" type="integer"/>'
                    '<attribute id="3" title="url" type="string"/>'
                    '</attributes>\n'
                    '<attributes class="edge">'
                    '<attribute id="0" title="kind" type="string"/>'
                    '<attribute id="1" title="seen_at" type="double"/>'
                    '</attributes>\n<nodes>\n')
            for pid, url, domain, title, depth, state in db.iter_page_nodes():
                f.write(f'<node id="p{pid}" label={_xml_attr(title or url)}><attvalues>'
                        f'<attvalue for="0" value={_xml_attr(domain)}/>'
                        f'<attvalue for="1" value="{int(depth or 0)}"/>'
                        f'<attvalue for="2" value="{-1 if state is None else int(state)}"/>'
                        f'<attvalue for="3" value={_xml_attr(url)}/>'
                        '</attvalues></node>\n')
                nodes += 1
            f.write('</nodes>\n<edges>\n')
            for src, dst, seen, kind in db.iter_page_edges():
                seen_attr = (f'<attvalue for="1" value="{float(seen)}"/>'
                             if seen is not None else "")
                f.write(f'<edge id="e{edges}" source="p{src}" target="p{dst}"><attvalues>'
                        f'<attvalue for="0" value={_xml_attr(kind or "href")}/>{seen_attr}'
                        '</attvalues></edge>\n')
                edges += 1
            f.write('</edges>\n</graph>\n</gexf>\n')
    logging.info("Wrote page-level GEXF to %s (%d nodes, %d edges)", path, nodes, edges)

def export_dynamic(db: Database, path: str, top: int = 0, min_weight: int = 1):
    """Time-enabled GEXF: watch the host graph grow over the crawl (Gephi timeline).

    Existence spells are ``start``/``end`` attributes on the node/edge elements
    themselves (GEXF 1.2) — that is what Gephi's timeline animates. Styling matches
    ``export_gexf`` (health colours, hub sizes, weighted edge thickness).

    A link's ``seen_at`` records only its *last* sighting, so most host pairs have a
    single timestamp. Elements therefore persist once discovered (``end`` = the
    latest sighting overall): playback shows the network growing, instead of 98% of
    edges blinking for a zero-width instant.
    """
    G = _clean_graph(filter_host_graph(build_host_graph(db), top, min_weight))
    times = [d[k] for _, d in G.nodes(data=True)
             for k in ("first_seen", "last_seen") if d.get(k) is not None]
    times += [d[k] for _, _, d in G.edges(data=True)
              for k in ("first_seen", "last_seen") if d.get(k) is not None]
    if not times:
        export_gexf(db, path, top, min_weight)  # nothing timed: static graph
        return
    t0, t1 = min(times), max(times)
    if t1 <= t0:
        t1 = t0 + 1.0

    ET.register_namespace("", GEXF_NS)
    ET.register_namespace("viz", VIZ_NS)
    root = ET.Element(f"{{{GEXF_NS}}}gexf", {"version": "1.2"})
    graph = ET.SubElement(root, f"{{{GEXF_NS}}}graph", {
        "defaultedgetype": "directed", "mode": "dynamic", "timeformat": "double",
        "start": str(t0), "end": str(t1),
    })
    attrs = ET.SubElement(graph, f"{{{GEXF_NS}}}attributes", {"class": "node"})
    ET.SubElement(attrs, f"{{{GEXF_NS}}}attribute",
                  {"id": "0", "title": "pages", "type": "integer"})
    ET.SubElement(attrs, f"{{{GEXF_NS}}}attribute",
                  {"id": "1", "title": "community", "type": "integer"})
    nodes_el = ET.SubElement(graph, f"{{{GEXF_NS}}}nodes")
    edges_el = ET.SubElement(graph, f"{{{GEXF_NS}}}edges")

    node_start = {}
    for node, data in G.nodes(data=True):
        first = data.get("first_seen")
        start = t0 if first is None else min(max(first, t0), t1)
        node_start[node] = start
        el = ET.SubElement(nodes_el, f"{{{GEXF_NS}}}node", {
            "id": str(node), "label": str(data.get("label") or node),
            "start": str(start), "end": str(t1),
        })
        av = ET.SubElement(el, f"{{{GEXF_NS}}}attvalues")
        ET.SubElement(av, f"{{{GEXF_NS}}}attvalue",
                      {"for": "0", "value": str(data.get("pages", 0))})
        ET.SubElement(av, f"{{{GEXF_NS}}}attvalue",
                      {"for": "1", "value": str(data.get("community", -1))})
        rgb = _hex_rgb(data.get("color", GREY))
        ET.SubElement(el, f"{{{VIZ_NS}}}color",
                      {"r": str(rgb["r"]), "g": str(rgb["g"]), "b": str(rgb["b"])})
        ET.SubElement(el, f"{{{VIZ_NS}}}size", {"value": str(data.get("size", 8.0))})

    for i, (src, dst, data) in enumerate(G.edges(data=True)):
        first = data.get("first_seen")
        start = t0 if first is None else first
        # An edge may only appear once both of its endpoints exist.
        start = min(max(start, node_start.get(src, t0), node_start.get(dst, t0)), t1)
        el = ET.SubElement(edges_el, f"{{{GEXF_NS}}}edge", {
            "id": f"e{i}", "source": str(src), "target": str(dst),
            "weight": str(data.get("weight", 0)),
            "start": str(start), "end": str(t1),
        })
        weight = data.get("weight", 0) or 0
        ET.SubElement(el, f"{{{VIZ_NS}}}thickness",
                      {"value": str(min(6.0, 0.5 + math.log1p(weight)))})

    xml = (b'<?xml version="1.0" encoding="utf-8"?>\n'
           + ET.tostring(root, encoding="utf-8"))
    with atomic_output(path) as tmp:
        with open(tmp, "wb") as f:
            f.write(xml)
    logging.info("Wrote dynamic GEXF to %s (%d nodes, %d edges, %.1f h span)",
                 path, G.number_of_nodes(), G.number_of_edges(), (t1 - t0) / 3600)
