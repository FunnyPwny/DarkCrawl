"""Graph, CSV and HTML export tests."""
import csv
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree as ET

from darkcrawl import cli, exporters
from darkcrawl.db import Database

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.helpers import (  # noqa: E402
    HOST_A,
    HOST_B,
    HOST_C,
    NOW,
    seed,
)


class TestExports(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "db.sqlite"))
        src = seed(self.db, HOST_A)
        now = NOW
        self.db.upsert_site(HOST_A, "A title", now)
        self.db.set_state(src, "done")
        dst_site = self.db.site_id(HOST_B, now)
        dst = self.db.page_id(dst_site, "http", "/b")
        self.db.add_links_many([(src, dst, self.db.site_id(HOST_A, now), dst_site,
                                 now, "text")])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_all_exports(self):
        outputs = {}
        for name, fn in (
            ("gexf", exporters.export_gexf), ("graphml", exporters.export_graphml),
            ("json", exporters.export_json), ("pages", exporters.export_pages),
            ("maltego", exporters.export_maltego), ("tree", exporters.export_tree),
            ("timeline", exporters.export_timeline),
            ("pages_csv", exporters.export_pages_csv),
            ("dynamic", exporters.export_dynamic), ("html", exporters.export_html),
            ("captchas", exporters.export_captchas),
            ("clones", exporters.export_clones), ("langs", exporters.export_langs),
        ):
            path = os.path.join(self.tmp.name, f"out.{name}")
            fn(self.db, path)
            outputs[name] = Path(path).read_text(encoding="utf-8")
        self.assertIn("A title", outputs["gexf"])
        self.assertIn("viz:size", outputs["gexf"])
        self.assertIn("first_seen", outputs["graphml"])
        data = json.loads(outputs["json"])
        self.assertTrue(data["nodes"])
        self.assertTrue(data["links"])
        self.assertIn("community", data["nodes"][0])
        self.assertIn(HOST_A, outputs["maltego"])
        self.assertIn(HOST_B, outputs["pages"])
        self.assertIn("kind", outputs["pages"])
        self.assertIn("first_seen", outputs["timeline"])
        self.assertIn("state", outputs["pages_csv"])
        ET.fromstring(outputs["dynamic"])
        self.assertIn("<svg", outputs["html"])
        self.assertNotIn("__DATA__", outputs["html"])
        # lang / clone data is embedded in the HTML payload and graph attributes.
        self.assertIn("clone_group", outputs["html"])
        self.assertIn('"lang"', outputs["html"])
        self.assertIn("group,copies,bytes,content_hash,site,title", outputs["clones"])
        self.assertIn("lang,hosts", outputs["langs"])
        self.assertEqual(len(list(Path(self.tmp.name).glob(".darkcrawl-*"))), 0)

    def test_int_attributes_are_not_long(self):
        for fn, ext in ((exporters.export_gexf, "gexf"), (exporters.export_graphml, "graphml")):
            path = os.path.join(self.tmp.name, f"types.{ext}")
            fn(self.db, path)
            text = Path(path).read_text(encoding="utf-8")
            self.assertNotIn('"long"', text)  # yEd cannot read long attributes
            ET.fromstring(text.encode("utf-8"))

    def test_filtered_host_graph_exports(self):
        # extra hosts: B gets a second, heavier link from A; C a single weak one
        a_site, b_site = self.db.site_id(HOST_A, NOW), self.db.site_id(HOST_B, NOW)
        c_site = self.db.site_id(HOST_C, NOW)
        src = self.db.page_id(a_site, "http", "/")
        rows = [(src, self.db.page_id(b_site, "http", f"/b{k}"), a_site, b_site, NOW, "href")
                for k in range(3)]
        rows.append((src, self.db.page_id(c_site, "http", "/"), a_site, c_site, NOW, "href"))
        self.db.add_links_many(rows)
        self.db.commit()
        G = exporters.build_host_graph(self.db)
        self.assertEqual(G.number_of_nodes(), 3)
        weak = exporters.filter_host_graph(G, min_weight=2)
        self.assertEqual(set(weak), {HOST_A, HOST_B})  # C only had a weight-1 link
        self.assertEqual(exporters.filter_host_graph(G, top=2).number_of_nodes(), 2)
        self.assertEqual(G.nodes[HOST_A]["community"],
                         weak.nodes[HOST_A]["community"])  # ids from the full graph
        path = os.path.join(self.tmp.name, "small.graphml")
        with mock.patch.object(cli, "setup_logging"), mock.patch.object(cli.signal, "signal"):
            code = cli.main(["-p", os.path.join(self.tmp.name, "db.sqlite"), "-q",
                             "--export-graphml", path, "--graph-min-weight", "2"])
        self.assertEqual(code, 0)
        text = Path(path).read_text(encoding="utf-8")
        self.assertIn(HOST_B, text)
        self.assertNotIn(HOST_C, text)

    def test_streamed_page_export_is_valid_gexf(self):
        path = os.path.join(self.tmp.name, "pages.gexf")
        self.db.upsert_site(HOST_A, "bad\x01title", NOW)  # control char must be dropped
        exporters.export_pages(self.db, path)
        root = ET.parse(path).getroot()
        ns = {"g": exporters.GEXF_NS}
        self.assertEqual(len(root.findall(".//g:node", ns)), 2)
        self.assertEqual(len(root.findall(".//g:edge", ns)), 1)

    def test_compute_communities_is_deterministic_and_sorted(self):
        # two triangles joined by one edge, plus an isolated vertex 6
        edges = [(0, 1), (1, 2), (2, 0), (3, 4), (4, 5), (5, 3), (2, 3)]
        first = exporters.compute_communities(7, edges)
        self.assertEqual(first, exporters.compute_communities(7, edges))
        self.assertEqual(first[6], -1)
        self.assertEqual(len({first[0], first[1], first[2]}), 1)
        self.assertNotEqual(first[0], first[3])
        self.assertEqual(sorted(set(first) - {-1}), [0, 1])

    def test_export_analysis_json_and_csv(self):
        path = os.path.join(self.tmp.name, "analysis.json")
        exporters.export_analysis(self.db, path)
        report = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(report["summary"]["nodes"], 2)
        self.assertEqual(report["summary"]["edges"], 1)
        self.assertEqual({h["domain"] for h in report["top_hubs"]}, {HOST_A, HOST_B})
        csv_path = os.path.join(self.tmp.name, "analysis.csv")
        exporters.export_analysis(self.db, csv_path)
        rows = Path(csv_path).read_text(encoding="utf-8").splitlines()
        self.assertTrue(rows[0].startswith("domain,title,pagerank"))
        self.assertEqual(len(rows), 3)

    def test_export_analysis_csv_has_a_header_when_empty(self):
        empty = Database(os.path.join(self.tmp.name, "empty.sqlite"))
        try:
            path = os.path.join(self.tmp.name, "empty.csv")
            exporters.export_analysis(empty, path)
            rows = Path(path).read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0].startswith("domain,title,pagerank"))
        finally:
            empty.close()

    def test_exports_are_not_private_files(self):
        path = os.path.join(self.tmp.name, "out.csv")
        old = os.umask(0o022)
        try:
            exporters.export_langs(self.db, path)
        finally:
            os.umask(old)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o644)  # not mkstemp's 0600

    def test_clone_and_lang_attributes_and_reports(self):
        src = self.db.page_id(self.db.site_id(HOST_A, NOW), "http", "/")
        dst = self.db.page_id(self.db.site_id(HOST_B, NOW), "http", "/b")
        self.db.set_content(src, "same", 5000, "en")
        self.db.set_content(dst, "same", 5000, "fr")
        G = exporters.build_host_graph(self.db)
        self.assertEqual(G.nodes[HOST_A]["lang"], "en")
        self.assertEqual(G.nodes[HOST_B]["lang"], "fr")
        self.assertGreaterEqual(G.nodes[HOST_A]["clone_group"], 0)
        self.assertEqual(G.nodes[HOST_A]["clone_group"], G.nodes[HOST_B]["clone_group"])
        self.assertEqual(G.nodes[HOST_A]["clone_size"], 2)
        cp = os.path.join(self.tmp.name, "clones.csv")
        exporters.export_clones(self.db, cp)
        self.assertIn(HOST_A, Path(cp).read_text(encoding="utf-8"))
        lp = os.path.join(self.tmp.name, "langs.csv")
        exporters.export_langs(self.db, lp)
        self.assertIn("en", Path(lp).read_text(encoding="utf-8"))

    def test_csv_cells_cannot_start_a_formula(self):
        self.db.upsert_site(HOST_A, '=HYPERLINK("http://example","x")', NOW)
        self.db.commit()
        path = os.path.join(self.tmp.name, "pages.csv")
        exporters.export_pages_csv(self.db, path)
        with open(path, encoding="utf-8", newline="") as fh:
            rows = list(csv.reader(fh))
        row = next(r for r in rows if len(r) > 2 and r[1] == HOST_A)
        self.assertTrue(row[2].startswith("'="))  # neutralised for spreadsheets

    def test_filter_host_graph_does_not_mutate_its_input(self):
        G = exporters.build_host_graph(self.db)
        before = (G.number_of_nodes(), G.number_of_edges())
        exporters.filter_host_graph(G, min_weight=10 ** 6)  # drops every edge
        self.assertEqual((G.number_of_nodes(), G.number_of_edges()), before)

    def test_html_viewer_focus_uses_view_coordinates(self):
        path = os.path.join(self.tmp.name, "view.html")
        exporters.export_html(self.db, path)
        text = Path(path).read_text(encoding="utf-8")
        self.assertIn("zoomAt(2.2, tx + k * n.x, ty + k * n.y)", text)

    def test_host_graph_viz_attributes(self):
        G = exporters.build_host_graph(self.db)
        self.assertIn("size", G.nodes[HOST_A])
        self.assertIn("color", G.nodes[HOST_A])
        self.assertIn("community", G.nodes[HOST_A])

    def test_dynamic_export_has_spells_and_viz(self):
        path = os.path.join(self.tmp.name, "dyn.gexf")
        exporters.export_dynamic(self.db, path)
        root = ET.fromstring(Path(path).read_text(encoding="utf-8"))
        ns = {"g": exporters.GEXF_NS, "viz": exporters.VIZ_NS}
        graph = root.find("g:graph", ns)
        self.assertEqual(graph.get("mode"), "dynamic")
        nodes = graph.findall("g:nodes/g:node", ns)
        edges = graph.findall("g:edges/g:edge", ns)
        self.assertTrue(nodes and edges)
        # Existence spells must be on the elements themselves for Gephi to animate.
        for n in nodes:
            self.assertIsNotNone(n.get("start"))
            self.assertIsNotNone(n.get("end"))
        for e in edges:
            self.assertIsNotNone(e.get("start"))
            self.assertIsNotNone(e.get("end"))
        self.assertTrue(graph.findall(".//viz:color", ns))
        self.assertTrue(graph.findall(".//viz:size", ns))
        # An edge never appears before its endpoints.
        starts = {n.get("id"): float(n.get("start")) for n in nodes}
        for e in edges:
            self.assertGreaterEqual(float(e.get("start")), starts[e.get("source")])
            self.assertGreaterEqual(float(e.get("start")), starts[e.get("target")])

    def test_captcha_export_and_color(self):
        src = self.db.conn.execute("SELECT page_id FROM frontier LIMIT 1").fetchone()[0]
        self.db.mark_captcha(src, "anubis", 3, "light", now=NOW)
        self.db.commit()
        out = os.path.join(self.tmp.name, "captchas.csv")
        exporters.export_captchas(self.db, out)
        text = Path(out).read_text(encoding="utf-8")
        self.assertIn("site,kind,count", text)
        self.assertIn(HOST_A, text)
        G = exporters.build_host_graph(self.db)
        self.assertEqual(G.nodes[HOST_A]["color"], exporters.AMBER)

    def test_snapshot_exports(self):
        path = os.path.join(self.tmp.name, "graph.gexf")
        exporters.export_gexf(self.db, path)
        history = os.path.join(self.tmp.name, "history")
        exporters.snapshot_exports([path], history)
        archived = list(Path(history).glob("graph-*.gexf"))
        self.assertEqual(len(archived), 1)
        latest = Path(history) / "latest" / "graph.gexf"
        self.assertTrue(latest.exists())
        self.assertEqual(latest.read_text(encoding="utf-8"), archived[0].read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
