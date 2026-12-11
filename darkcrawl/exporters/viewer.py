"""The self-contained offline HTML graph viewer."""
from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

import networkx as nx

from .common import atomic_output
from .graph import build_host_graph

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..db import Database

_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DarkCrawl host graph</title>
<style>
  html, body { margin: 0; height: 100%; font-family: system-ui, sans-serif;
               background: #10141c; color: #e8eef7; }
  #wrap { display: flex; flex-direction: column; height: 100%; }
  header { padding: 10px 16px; border-bottom: 1px solid #263043; }
  header h1 { margin: 0 0 8px; font-size: 18px; }
  .bar { display: flex; gap: 7px; align-items: center; flex-wrap: wrap; }
  button { background: #22304a; color: #e8eef7; border: 1px solid #3a4c6b;
           border-radius: 5px; padding: 4px 10px; cursor: pointer; font-size: 13px; }
  button:hover { background: #304261; }
  input { background: #0d131e; color: #e8eef7; border: 1px solid #3a4c6b;
          border-radius: 5px; padding: 5px 8px; font-size: 13px; }
  .hint, #scale { color: #9fb0c8; font-size: 12px; }
  #stage { position: relative; flex: 1; min-height: 0; }
  svg { width: 100%; height: 100%; display: block; cursor: grab; touch-action: none; }
  svg.dragging { cursor: grabbing; }
  line { stroke: #6f8dbb; stroke-opacity: .38; }
  circle { stroke: #0b0e14; stroke-width: 1.5; cursor: pointer; }
  text.lbl { fill: #d9e4f5; font-size: 13px; pointer-events: none; }
  #tip { position: absolute; display: none; max-width: 430px; padding: 7px 10px;
         background: #1b2536ee; border: 1px solid #3a4c6b; border-radius: 6px;
         font-size: 12px; line-height: 1.5; pointer-events: none; z-index: 2;
         box-shadow: 0 4px 16px #0008; word-break: break-all; white-space: pre-line; }
  #tip b { color: #8fd0ff; }
</style>
</head>
<body>
<div id="wrap">
  <header>
    <h1>Host graph</h1>
    <div class="bar">
      <button id="zin" title="Zoom in (+)">+</button>
      <button id="zout" title="Zoom out (-)">&minus;</button>
      <button id="fit" title="Fit the whole graph (0)">Fit</button>
      <input id="find" type="search" placeholder="Find a host..." size="26">
      <span id="scale">100%</span>
      <span class="hint">scroll = zoom &middot; drag = pan &middot; hover = details &middot; click a node = focus</span>
    </div>
    <p class="hint">green = done &middot; amber = challenged &middot; red = failed &middot; grey = unknown</p>
  </header>
  <div id="stage">
    <svg id="graph" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 800"
         preserveAspectRatio="xMidYMid meet"><g id="viewport"></g></svg>
    <div id="tip"></div>
  </div>
</div>
<script>
(function () {
  const DATA = __DATA__;
  const NS = "http://www.w3.org/2000/svg";
  const svg = document.getElementById("graph");
  const tip = document.getElementById("tip");
  const stage = document.getElementById("stage");
  const scaleLabel = document.getElementById("scale");
  const viewport = document.getElementById("viewport");
  const W = 1200, H = 800;
  const clamp = function (v, a, b) { return Math.max(a, Math.min(b, v)); };

  const nodes = DATA.nodes.map(function (n, i) {
    return { id: String(n.id), label: n.label || String(n.id),
             title: n.title || "", color: n.color || "#9e9e9e",
             size: Number(n.size) || 8, pages: n.pages || 0,
             community: n.community === undefined ? -1 : n.community,
             lang: n.lang || "",
             clone: n.clone_group === undefined ? -1 : n.clone_group,
             cloneSize: n.clone_size || 1,
             x: 0, y: 0, vx: 0, vy: 0, i: i, el: null };
  });
  const index = new Map(nodes.map(function (n) { return [n.id, n]; }));
  const edges = (DATA.links || []).filter(function (e) {
    return index.has(String(e.source)) && index.has(String(e.target));
  }).map(function (e) {
    return { a: index.get(String(e.source)), b: index.get(String(e.target)),
             w: Math.max(1, Number(e.weight) || 1) };
  });
  if (!nodes.length) { return; }

  function placeTip(e) {
    const r = stage.getBoundingClientRect();
    tip.style.left = clamp(e.clientX - r.left + 16, 0,
                           r.width - tip.offsetWidth - 8) + "px";
    tip.style.top = clamp(e.clientY - r.top + 16, 0,
                          r.height - tip.offsetHeight - 8) + "px";
  }

  nodes.forEach(function (n, i) {
    const a = 2 * Math.PI * i / nodes.length;
    n.x = W / 2 + 320 * Math.cos(a);
    n.y = H / 2 + 250 * Math.sin(a);
  });

  // Deterministic force layout; fewer steps on large graphs to keep opening fast.
  const steps = nodes.length > 400 ? 90 : 150;
  for (let step = 0; step < steps; step++) {
    const fx = nodes.map(function () { return 0; });
    const fy = nodes.map(function () { return 0; });
    for (let i = 0; i < nodes.length; i++) {
      for (let j = i + 1; j < nodes.length; j++) {
        let dx = nodes[i].x - nodes[j].x, dy = nodes[i].y - nodes[j].y;
        const d2 = dx * dx + dy * dy + 100;
        const d = Math.sqrt(d2), f = 32000 / d2;
        dx /= d; dy /= d;
        fx[i] += dx * f; fy[i] += dy * f;
        fx[j] -= dx * f; fy[j] -= dy * f;
      }
    }
    edges.forEach(function (e) {
      let dx = e.b.x - e.a.x, dy = e.b.y - e.a.y;
      const d = Math.max(1, Math.sqrt(dx * dx + dy * dy));
      const f = 0.012 * Math.min(e.w, 8) * (d - 130);
      dx /= d; dy /= d;
      fx[e.a.i] += dx * f; fy[e.a.i] += dy * f;
      fx[e.b.i] -= dx * f; fy[e.b.i] -= dy * f;
    });
    nodes.forEach(function (n, i) {
      fx[i] += (W / 2 - n.x) * 0.018;
      fy[i] += (H / 2 - n.y) * 0.018;
      n.vx = (n.vx + fx[i]) * 0.82;
      n.vy = (n.vy + fy[i]) * 0.82;
      n.x += clamp(n.vx, -25, 25);
      n.y += clamp(n.vy, -25, 25);
    });
  }

  edges.forEach(function (e) {
    const line = document.createElementNS(NS, "line");
    line.setAttribute("x1", e.a.x); line.setAttribute("y1", e.a.y);
    line.setAttribute("x2", e.b.x); line.setAttribute("y2", e.b.y);
    line.setAttribute("stroke-width", Math.min(3, 0.5 + e.w * 0.2));
    viewport.appendChild(line);
  });

  // Labels for the biggest hubs only; every other label appears on hover/search.
  const labelled = new Set(nodes.slice()
    .sort(function (a, b) { return b.size - a.size; })
    .slice(0, 30).map(function (n) { return n.id; }));

  let drag = null, moved = false;
  nodes.forEach(function (n) {
    const g = document.createElementNS(NS, "g");
    const c = document.createElementNS(NS, "circle");
    c.setAttribute("cx", n.x); c.setAttribute("cy", n.y);
    c.setAttribute("r", Math.max(3, n.size));
    c.setAttribute("fill", n.color);
    if (n.clone >= 0) {  // purple ring marks a potential clone/mirror
      const ring = document.createElementNS(NS, "circle");
      ring.setAttribute("cx", n.x); ring.setAttribute("cy", n.y);
      ring.setAttribute("r", Math.max(3, n.size) + 3);
      ring.setAttribute("fill", "none");
      ring.setAttribute("stroke", "#9b59b6");
      ring.setAttribute("stroke-width", "2");
      g.appendChild(ring);
    }
    const text = document.createElementNS(NS, "text");
    text.setAttribute("class", "lbl");
    text.setAttribute("x", n.x + n.size + 4);
    text.setAttribute("y", n.y + 4);
    text.textContent = n.label;
    text.setAttribute("opacity", labelled.has(n.id) ? "1" : "0");
    g.appendChild(c); g.appendChild(text);
    viewport.appendChild(g);
    n.el = g; n.text = text;

    g.addEventListener("pointerenter", function (e) {
      text.setAttribute("opacity", "1");
      tip.innerHTML = "";
      const head = document.createElement("b");
      head.textContent = n.label;
      tip.appendChild(head);
      tip.appendChild(document.createTextNode(
        "\n" + (n.title ? n.title + "\n" : "") +
        "pages=" + n.pages + "  community=" + n.community +
        "  links=" + edges.filter(function (e) { return e.a === n || e.b === n; }).length +
        (n.lang ? "\nlang=" + n.lang : "") +
        (n.clone >= 0 ? "\nclone group " + n.clone + " (" + n.cloneSize + " copies)" : "")));
      tip.style.display = "block";
      placeTip(e);
    });
    g.addEventListener("pointermove", placeTip);
    g.addEventListener("pointerleave", function () {
      if (!text.hasAttribute("data-locked"))
        text.setAttribute("opacity", labelled.has(n.id) ? "1" : "0");
      tip.style.display = "none";
    });
    g.addEventListener("click", function (e) {
      e.stopPropagation();
      if (!moved) focusNode(n);
    });
  });

  // ---- zoom / pan -------------------------------------------------------
  let k = 1, tx = 0, ty = 0;
  function apply() {
    viewport.setAttribute("transform", "translate(" + tx + " " + ty + ") scale(" + k + ")");
    scaleLabel.textContent = Math.round(k * 100) + "%";
  }
  function point(clientX, clientY) {
    const p = svg.createSVGPoint();
    p.x = clientX; p.y = clientY;
    return p.matrixTransform(svg.getScreenCTM().inverse());
  }
  function zoomAt(factor, px, py) {
    const nk = clamp(k * factor, 0.04, 16);
    tx = px - (px - tx) * (nk / k);
    ty = py - (py - ty) * (nk / k);
    k = nk;
    apply();
  }
  function fit() {
    const xs = nodes.map(function (n) { return n.x; });
    const ys = nodes.map(function (n) { return n.y; });
    const minx = Math.min.apply(null, xs) - 60, maxx = Math.max.apply(null, xs) + 60;
    const miny = Math.min.apply(null, ys) - 60, maxy = Math.max.apply(null, ys) + 60;
    k = clamp(Math.min(W / (maxx - minx), H / (maxy - miny)), 0.04, 16);
    tx = W / 2 - k * (minx + maxx) / 2;
    ty = H / 2 - k * (miny + maxy) / 2;
    apply();
  }
  function focusNode(n) { zoomAt(2.2, tx + k * n.x, ty + k * n.y); }
  fit();

  svg.addEventListener("wheel", function (e) {
    e.preventDefault();
    const p = point(e.clientX, e.clientY);
    zoomAt(Math.exp(-e.deltaY * 0.0015), p.x, p.y);
  }, { passive: false });

  svg.addEventListener("pointerdown", function (e) {
    if (e.button !== 0) return;
    drag = { x: e.clientX, y: e.clientY, tx: tx, ty: ty };
    moved = false;
    svg.classList.add("dragging");
    svg.setPointerCapture(e.pointerId);
  });
  svg.addEventListener("pointermove", function (e) {
    if (!drag) return;
    const ctm = svg.getScreenCTM();
    tx = drag.tx + (e.clientX - drag.x) / ctm.a;
    ty = drag.ty + (e.clientY - drag.y) / ctm.d;
    if (Math.abs(e.clientX - drag.x) + Math.abs(e.clientY - drag.y) > 3) moved = true;
    tip.style.display = "none";
    apply();
  });
  svg.addEventListener("pointerup", function (e) {
    drag = null;
    svg.classList.remove("dragging");
    if (svg.hasPointerCapture(e.pointerId)) svg.releasePointerCapture(e.pointerId);
  });

  document.getElementById("zin").addEventListener("click", function () { zoomAt(1.3, W / 2, H / 2); });
  document.getElementById("zout").addEventListener("click", function () { zoomAt(1 / 1.3, W / 2, H / 2); });
  document.getElementById("fit").addEventListener("click", fit);
  document.addEventListener("keydown", function (e) {
    if (e.target.tagName === "INPUT") return;
    if (e.key === "+" || e.key === "=") zoomAt(1.3, W / 2, H / 2);
    else if (e.key === "-" || e.key === "_") zoomAt(1 / 1.3, W / 2, H / 2);
    else if (e.key === "0") fit();
  });

  document.getElementById("find").addEventListener("input", function () {
    const q = this.value.trim().toLowerCase();
    let first = null;
    nodes.forEach(function (n) {
      const hit = !!q && (n.label.toLowerCase().indexOf(q) >= 0 ||
                          n.title.toLowerCase().indexOf(q) >= 0 ||
                          n.lang.toLowerCase().indexOf(q) >= 0 ||
                          (q === "clone" && n.clone >= 0));
      if (hit && !first) first = n;
      n.el.setAttribute("opacity", q ? (hit ? "1" : "0.12") : "1");
      n.text.setAttribute("opacity", hit || (!q && labelled.has(n.id)) ? "1" : "0");
      if (hit) n.text.setAttribute("data-locked", "1");
      else n.text.removeAttribute("data-locked");
    });
    if (first) focusNode(first);
  });
})();
</script>
</body>
</html>
"""

HTML_MAX_NODES = 1000

HTML_MAX_EDGES = 5000

def export_html(db: Database, path: str):
    """Single-file offline HTML visualisation of the host graph.

    The embedded layout is a simple O(n^2) force simulation run in the browser,
    so the export keeps the largest hosts (and heaviest links between them);
    use the web explorer or GEXF for the full graph.
    """
    G = build_host_graph(db)
    total = G.number_of_nodes()
    if total > HTML_MAX_NODES:
        keep = sorted(G, key=lambda v: G.nodes[v].get("size", 0), reverse=True)
        G = G.subgraph(keep[:HTML_MAX_NODES]).copy()
    if G.number_of_edges() > HTML_MAX_EDGES:
        heaviest = sorted(G.edges(data="weight"), key=lambda e: e[2] or 0, reverse=True)
        G.remove_edges_from([(u, v) for u, v, _ in heaviest[HTML_MAX_EDGES:]])
    if total > G.number_of_nodes():
        logging.info("HTML graph limited to the %d largest of %d hosts",
                     G.number_of_nodes(), total)
    payload = json.dumps(nx.node_link_data(G, edges="links"), ensure_ascii=False)
    payload = (payload.replace("&", "\\u0026")
                      .replace("<", "\\u003c")
                      .replace(">", "\\u003e")
                      .replace("\u2028", "\\u2028")
                      .replace("\u2029", "\\u2029"))
    html = _HTML_TEMPLATE.replace("__DATA__", payload)
    with atomic_output(path) as tmp:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(html)
    logging.info("Wrote HTML graph to %s (%d nodes, %d edges)", path,
                 G.number_of_nodes(), G.number_of_edges())
