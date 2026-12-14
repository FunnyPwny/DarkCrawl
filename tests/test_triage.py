"""Triage, operators, mirrors, watchlist and report tests."""
import io
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from darkcrawl import categorize, cli, config, crawler, exporters, parsing
from darkcrawl.db import Database

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.helpers import (  # noqa: E402
    HOST_A,
    HOST_B,
    HOST_C,
    HOST_D,
    NOW,
    _armor_pgp_key,
    seed,
)


class TestCategorize(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "db.sqlite"))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def host(self, domain, title=None, path="/"):
        sid = self.db.site_id(domain, NOW)
        if title:
            self.db.upsert_site(domain, title, NOW)
        return sid, self.db.page_id(sid, "http", path)

    def link(self, src, dst, anchor):
        self.db.add_links_many([(src[1], dst[1], src[0], dst[0], NOW, "href", anchor)])

    def result(self):
        categorize.categorize(self.db)
        return {d: (c, m) for d, (c, _s, m) in self.db.host_category_map().items()}

    def test_keywords_titles_anchors_and_excerpts(self):
        market = self.host(HOST_A, "Thrive Market - verified vendors and escrow")
        drugs = self.host(HOST_B, "Welcome")
        forum = self.host(HOST_C, "Home")
        self.db.set_host_text(forum[0], "Join our forum: board rules, discussion threads", NOW, True)
        self.link(market, drugs, "cocaine and mdma shop")
        self.link(forum, drugs, "best cannabis")
        self.db.commit()
        cats = self.result()
        self.assertEqual(cats[HOST_A], ("market", "rules"))
        self.assertEqual(cats[HOST_B], ("drugs", "rules"))
        self.assertEqual(cats[HOST_C], ("forum", "rules"))

    def test_csam_flag_needs_own_text_or_two_linkers(self):
        self.host(HOST_A, "pthc archive")       # own title: flagged
        weak = self.host(HOST_B, "Welcome")                # one linker only: not flagged
        strong = self.host(HOST_C, "Welcome")              # two linkers: flagged
        l1, l2 = self.host(HOST_D, "Links"), self.host(HOST_A)
        self.link(l1, weak, "pthc preteen")
        self.link(l1, strong, "pthc preteen")
        self.link(l2, strong, "pthc preteen")
        self.db.commit()
        cats = self.result()
        self.assertEqual(cats[HOST_A][0], "csam_suspected")
        self.assertNotEqual(cats[HOST_B][0], "csam_suspected")
        self.assertEqual(cats[HOST_C][0], "csam_suspected")

    def test_two_csam_anchors_from_one_host_are_one_linker(self):
        linker = self.host(HOST_A, "Links")
        second_page = self.host(HOST_A, None, "/other")  # same site, another page
        target = self.host(HOST_B, "Welcome")
        self.link(linker, target, "pthc preteen")
        self.link(second_page, target, "csam underage")
        self.db.commit()
        cats = self.result()
        self.assertNotEqual(cats[HOST_B][0], "csam_suspected")  # one host, not two

    def test_neighbour_inference_and_unknown(self):
        hub = self.host(HOST_A, "Hub without keywords")
        for domain in (HOST_B, HOST_C):
            shop = self.host(domain, "Cannabis and cocaine shop")
            self.link(shop, hub, "visit")   # generic anchor: no keyword evidence
        self.host(HOST_D, "zzz")
        self.db.commit()
        cats = self.result()
        self.assertEqual(cats[HOST_A], ("drugs", "neighbours"))
        self.assertEqual(cats[HOST_D], ("unknown", "none"))

    def test_redirector_points_to_its_destination(self):
        redirector = self.host(HOST_A, "Thrive Market mirror")   # keywords say market...
        dest = self.host(HOST_B, "Cocaine and heroin shop")
        self.db.add_links_many([(redirector[1], dest[1], redirector[0], dest[0], NOW, "redirect")])
        # ...a content page that merely contains a JS redirect is not a redirector
        page = self.host(HOST_C, "Forum")
        self.db.set_host_text(page[0], "forum " * 200, NOW, True)
        self.db.add_links_many([(page[1], dest[1], page[0], dest[0], NOW, "redirect")])
        # legacy: root answered 3xx and nothing on the host ever answered 2xx
        legacy = self.host(HOST_D)
        self.db.record_path(legacy[0], "http", "/", 302, NOW)
        self.db.commit()
        categorize.categorize(self.db)
        rows = {d: r for d, *r in self.db.conn.execute(
            "SELECT w.domain, c.category, c.method, c.secondary FROM host_categories c "
            "JOIN wiki w ON w.id = c.site_id")}
        self.assertEqual(rows[HOST_A], ["redirect", "redirect", "drugs"])  # points to drugs
        self.assertEqual(rows[HOST_C][0], "forum")
        self.assertEqual(rows[HOST_D][:2], ["redirect", "redirect"])

    def test_csam_title_and_hostname_patterns(self):
        # titles where only the abbreviation appears ("World CP", "Teen …",
        # "CPHUB …") and a hostname that starts with the keyword
        self.host(HOST_A, "World CP")
        self.host(HOST_B, "Teen Deepthroat")
        self.host(HOST_C, "CPHUB - Your Secret Place! Check our demo and enjoy!")
        self.host("cphub" + "q" * 51 + ".onion", None)
        self.db.commit()
        cats = self.result()
        for dom in (HOST_A, HOST_B, HOST_C, "cphub" + "q" * 51 + ".onion"):
            self.assertEqual(cats[dom][0], "csam_suspected", dom)
        # "cpanel" must NOT match the bare-cp rule
        self.host(HOST_D, "CPanel login")
        self.db.commit()
        cats = self.result()
        self.assertNotEqual(cats[HOST_D][0], "csam_suspected")

    def test_new_category_terms(self):
        self.host(HOST_A, "Casino Royale - poker, slots and blackjack")
        self.host(HOST_B, "Arimidex and Tritren store")
        self.host(HOST_C, "big tits hardcore")
        self.db.commit()
        cats = self.result()
        self.assertEqual(cats[HOST_A][0], "gambling")
        self.assertEqual(cats[HOST_B][0], "drugs")
        self.assertEqual(cats[HOST_C][0], "adult")

    def test_manual_labels_override_and_survive_retriage(self):
        from darkcrawl.analyst import AnalystDB
        apath = os.path.join(self.tmp.name, "analyst.sqlite")
        self.host(HOST_A, "Welcome")
        self.host(HOST_B, "Totally benign looking blog")
        self.db.commit()
        categorize.categorize(self.db)
        an = AnalystDB(apath)
        an.set_label(HOST_B, "market", self.db.host_category_map()[HOST_B][0])
        an.close()
        categorize.categorize(self.db, apath)  # triage wipes and rewrites categories
        row = self.db.host_category_map()[HOST_B]
        self.assertEqual(row[0], "market")
        self.assertEqual(row[2], "manual")
        self.assertEqual(self.db.host_category_map()[HOST_A][2] != "manual", True)

    def test_clones_share_a_category(self):
        a, b = self.host(HOST_A, "Cocaine and heroin shop"), self.host(HOST_B, "zzz")
        for sid, pid in (a, b):
            self.db.set_content(pid, "same-hash", 4096, None)
        self.db.commit()
        self.assertEqual(self.result()[HOST_B], ("drugs", "clone"))

    def test_cli_categorize_does_not_crawl(self):
        self.host(HOST_A, "Thrive Market escrow vendors")
        seed(self.db, HOST_B)  # a pending URL must not start a crawl
        self.db.commit()
        buf = io.StringIO()
        with mock.patch.object(cli, "setup_logging"), mock.patch.object(cli.signal, "signal"), \
             mock.patch.object(cli, "ensure_tor", side_effect=AssertionError("crawled")), \
             redirect_stdout(buf):
            code = cli.main(["-p", os.path.join(self.tmp.name, "db.sqlite"), "--categorize"])
        self.assertEqual(code, 0)
        self.assertIn("Marketplaces & shops", buf.getvalue())


class TestTriage(unittest.TestCase):
    BTC = "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"
    BTC2 = "3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "db.sqlite"))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_language_normalisation(self):
        for raw, lang in (("en-US", "en"), ("EN-en", "en"), ("en_US", "en"), ("us", "en"),
                          ("zh-Hant-TW", "zh"), ("cmn-Hans", "zh"), ("pt-BR", "pt"),
                          ("eq-PZ", None), ("${lang}", None), ("zxx", "zxx"),
                          ("und", "und"), ("mul", "mul"), ("fil", "fil")):
            self.assertEqual(parsing.normalize_lang(raw), lang, raw)
        sid = self.db.site_id(HOST_A, NOW)
        for path, lang in (("/", "en-US"), ("/a", "en"), ("/b", "EN-en"), ("/c", "ru")):
            self.db.set_content(self.db.page_id(sid, "http", path), None, None, lang)
        self.assertEqual(self.db.host_langs(), {HOST_A: "en"})  # merged, root preferred

    def test_oversized_pgp_packet_is_skipped(self):
        import base64

        from darkcrawl import operators
        packet = bytes([4]) + b"\x00" * 70000  # v4 key packet too long for a 2-byte length
        raw = bytes([0xC6, 255]) + len(packet).to_bytes(4, "big") + packet
        data = base64.b64encode(raw).decode()
        armored = ("-----BEGIN PGP PUBLIC KEY BLOCK-----\n\n"
                   + "\n".join(data[i:i + 64] for i in range(0, len(data), 64))
                   + "\n-----END PGP PUBLIC KEY BLOCK-----")
        self.assertEqual(operators.pgp_fingerprints(armored), [])  # no OverflowError

    def test_identifier_extraction(self):
        import hashlib

        from darkcrawl import operators
        key = bytes([4]) + bytes(4) + bytes([22]) + bytes(range(40))  # v4 packet body
        expected = hashlib.sha1(b"\x99" + len(key).to_bytes(2, "big") + key).hexdigest().upper()
        html = (f"<p>Pay {self.BTC} or bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq</p>"
                "<p>bad 1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNb</p>"
                f"<pre>{_armor_pgp_key(key).replace(chr(10), '<br>' + chr(10))}</pre>"
                '<a href="mailto:Shop@ProtonMail.com">mail</a> jabber: vendor@exploit.im '
                '<img src="logo@2x.png"> <a href="https://t.me/darkshop_bot">tg</a>')
        found = operators.extract_identifiers(html)
        self.assertIn(("btc", self.BTC), found)
        self.assertIn(("btc", "bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq"), found)
        self.assertNotIn(("btc", "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNb"), found)  # bad checksum
        self.assertIn(("pgp", expected), found)
        self.assertIn(("email", "shop@protonmail.com"), found)
        self.assertIn(("xmpp", "vendor@exploit.im"), found)
        self.assertIn(("telegram", "darkshop_bot"), found)
        self.assertFalse(any("2x" in v for _k, v in found))

    def test_written_64_hex_fingerprint_is_kept_whole(self):
        from darkcrawl import operators
        groups = ["0123", "4567", "89AB", "CDEF"] * 4  # v5/v6: 16 groups
        found = operators.extract_identifiers(
            "<p>Fingerprint: " + " ".join(groups) + "</p>")
        self.assertIn(("pgp", "".join(groups)), found)
        self.assertNotIn(("pgp", "".join(groups[:10])), found)

    def test_operator_clusters_skip_quoting_sites(self):
        from darkcrawl.operators import operator_clusters
        idents = [(1, "btc", "w1"), (2, "btc", "w1"), (3, "pgp", "K"), (4, "pgp", "K"),
                  (5, "pgp", "K")]
        clusters = operator_clusters(idents, {}, {5: "links"})
        self.assertEqual(clusters[1], clusters[2])
        self.assertEqual(clusters[3], clusters[4])
        self.assertNotIn(5, clusters)  # a link list quoting the key does not join
        widely = [(i, "btc", "famous") for i in range(40)]
        self.assertEqual(operator_clusters(widely, {}, {}), {})  # too widely shared

    def test_near_duplicates_and_phishing(self):
        from darkcrawl import mirrors
        text = " ".join(f"word{i}" for i in range(80))
        families, near = mirrors.mirror_families([], {1: text, 2: text + " extra", 3: "other " * 40})
        self.assertEqual(families[1], families[2])
        self.assertNotIn(3, families)
        titles = {10: "Thrive Market official", 11: "Thrive Market official",
                  12: "Thrive Market official", 13: "Thrive Market official",
                  14: "Thrive Market official"}
        inlinks = {10: 50, 11: 1, 12: 0, 13: 40}
        idents = [(10, "pgp", "K"), (12, "pgp", "OTHER"), (14, "pgp", "K")]
        rows = {r[0]: r for r in mirrors.phishing_flags(titles, inlinks, {}, set(), idents)}
        self.assertEqual(rows[11][1:3], ("copy_of", 10))              # title only: unverified
        self.assertEqual(rows[12][1], "phishing_suspected")            # different PGP key
        self.assertEqual(rows[12][4], 0.9)
        self.assertEqual(rows[13][1], "mirror_of")                     # well linked: unclear
        self.assertEqual(rows[14][1:3], ("mirror_of", 10))             # same key: official
        self.assertNotIn(10, rows)
        self.assertEqual(mirrors.phishing_flags({1: "Index of /", 2: "Index of /"},
                                                {1: 99}, {}, set(), []), [])  # generic title
        self.assertEqual(mirrors.phishing_flags({1: "502 Bad Gateway", 2: "502 Bad Gateway"},
                                                {1: 99}, {}, set(), []), [])  # error page
        near = mirrors.phishing_flags({1: "Weeds anonymous market", 2: "Weeds anonymous market"},
                                      {1: 50}, {1: 0, 2: 0}, set(), [])
        self.assertEqual(near[0][1], "phishing_suspected")  # copied content + few links

    def test_subcommunities_and_names(self):
        a = [(i, j) for i in range(6) for j in range(i + 1, 6)]
        b = [(i, j) for i in range(6, 12) for j in range(i + 1, 12)]
        edges = a + b + [(0, 6)]
        sub = exporters.compute_subcommunities(12, edges, [1] * len(edges), [0] * 12, min_size=10)
        self.assertEqual(len(set(sub[:6])), 1)
        self.assertNotEqual(sub[0], sub[6])
        self.assertEqual(categorize.group_name(["market"] * 5 + ["fraud"] * 3 + ["unknown"] * 9),
                         "markets & fraud")
        self.assertEqual(categorize.group_name(["unknown"]), "uncategorised")

    def test_triage_run_end_to_end(self):
        shop = self.db.site_id(HOST_A, NOW)
        mirror = self.db.site_id(HOST_B, NOW)
        for sid, title in ((shop, "Cocaine shop"), (mirror, "Heroin store")):
            self.db.upsert_site(HOST_A if sid == shop else HOST_B, title, NOW)
            self.db.add_identifiers(sid, {("btc", self.BTC)}, NOW)
        self.db.commit()
        summary = categorize.categorize(self.db)
        self.assertEqual(summary["operator_clusters"], 1)
        ops = self.db.cluster_map("operator")
        self.assertEqual(ops[HOST_A], ops[HOST_B])
        G = exporters.build_host_graph(self.db)
        self.assertEqual(G.nodes[HOST_A]["operator"], ops[HOST_A])
        self.assertIn("community_name", G.nodes[HOST_A])

    def test_store_page_records_identifiers(self):
        pid = seed(self.db, HOST_A)
        crawler.store_page(self.db, parsing.PageData(
            f"http://{HOST_A}/", f"<p>BTC {self.BTC2}</p>", [], None, "light", {}, {}),
            pid, 0, 2, True, NOW)
        self.assertEqual(self.db.all_identifiers(),
                         [(self.db.site_id(HOST_A, NOW), "btc", self.BTC2)])


class TestAnalystWatchReports(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "db.sqlite")
        self.db = Database(self.path)
        self.analyst_path = os.path.join(self.tmp.name, "analyst.sqlite")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def analyst(self):
        from darkcrawl.analyst import AnalystDB
        return AnalystDB(self.analyst_path)

    def test_analyst_db_is_private(self):
        self.analyst().close()
        self.assertEqual(os.stat(self.analyst_path).st_mode & 0o777, 0o600)

    def test_multilingual_terms_and_fuzzy_titles(self):
        from darkcrawl.mirrors import normalize_title
        def cats(t):
            return {c for c, _ in categorize._matches(categorize._clean(t))}
        self.assertEqual(cats("Tienda de cocaína"), {"drugs", "market"})
        self.assertEqual(cats("Kokain kaufen"), {"drugs", "market"})
        self.assertEqual(cats("出售毒品"), {"drugs", "market"})   # no word boundary in Chinese
        self.assertEqual(normalize_title("Torrez Market — Official Mirror 2026"),
                         normalize_title("torrez market"))
        self.assertIsNone(normalize_title("Official mirror"))
        # One generic word is shared by unrelated sites: never a copy identity.
        self.assertIsNone(normalize_title("Market 2026"))
        self.assertIsNone(normalize_title("Forum 2025"))

    def test_labels_and_metrics(self):
        from darkcrawl.analyst import evaluation_metrics, wilson
        an = self.analyst()
        an.set_label("a.onion", "market", "market")
        an.set_label("b.onion", "drugs", "market")
        an.set_label("c.onion", "skip", "unknown")
        m = evaluation_metrics(an.labels(), {"a.onion": "market", "b.onion": "market"})
        an.close()
        self.assertEqual((m["usable"], m["skipped"]), (2, 1))
        self.assertEqual(m["accuracy"], 0.5)
        market = next(r for r in m["per_category"] if r["category"] == "market")
        self.assertEqual((market["precision"], market["recall"]), (0.5, 1.0))
        low, high = wilson(5, 10)
        self.assertTrue(0.2 < low < 0.5 < high < 0.8)

    def test_unknown_label_is_not_a_metric_category(self):
        from darkcrawl.analyst import evaluation_metrics
        m = evaluation_metrics({"a.onion": "unknown", "b.onion": "market"},
                               {"a.onion": "market", "b.onion": "market"})
        self.assertNotIn("unknown", [r["category"] for r in m["per_category"]])

    def test_add_watch_returns_the_current_id(self):
        from darkcrawl.watch import identifier_matches
        an = self.analyst()
        try:
            first = an.add_watch("host", HOST_A, "one")
            second = an.add_watch("host", HOST_A, "two")  # upsert, same row
            self.assertEqual(first, second)
            self.assertEqual(next(w for w in an.watches() if w["id"] == first)["note"], "two")
        finally:
            an.close()
        # Base58 case carries meaning; e-mail case does not.
        self.assertFalse(identifier_matches("btc", "1Abc", "1abc"))
        self.assertTrue(identifier_matches("email", "Shop@X", "shop@x"))
        # Bech32 is case-insensitive (and stored lowercased).
        bech = "bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq"
        self.assertTrue(identifier_matches("btc", bech, bech.upper()))

    def test_wallet_amount_tolerates_null_and_junk(self):
        from darkcrawl.wallets import _amount
        self.assertEqual(_amount(None), 0)
        self.assertEqual(_amount("x"), 0)
        self.assertEqual(_amount(1500), 1500)

    def test_watch_alerts(self):
        from darkcrawl.watch import generate_alerts
        an = self.analyst()
        an.add_watch("host", HOST_A)
        an.add_watch("identifier", "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa")
        an.add_watch("keyword", "weeds")
        domain_of = {1: HOST_A, 2: HOST_B, 3: HOST_C}
        ctx = {"domain_of": domain_of, "site_of": {d: s for s, d in domain_of.items()},
               "titles": {3: "Weeds market"}, "texts": {},
               "identifiers": [(2, "btc", "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa")],
               "flags": [(2, "phishing_suspected", 1, "x", 0.9)], "family_of": {1: 0, 3: 0},
               "operator_of": {}, "category_of": {1: "drugs"}, "alive": {1: 0},
               "previous": {1: ("market", None, None, None, 1)}}
        self.assertEqual(generate_alerts(an, ctx), 6)
        kinds = sorted(a["kind"] for a in an.alerts())
        self.assertEqual(kinds, ["category", "copy", "identifier", "keyword", "mirror", "offline"])
        self.assertEqual(generate_alerts(an, ctx), 0)  # already reported
        an.acknowledge()
        self.assertEqual(an.open_alert_count(), 0)
        an.close()

    def test_triage_history_and_alerts_end_to_end(self):
        sid = self.db.site_id(HOST_A, NOW)
        self.db.upsert_site(HOST_A, "Cocaine shop", NOW)
        self.db.add_identifiers(sid, {("btc", "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa")}, NOW)
        self.db.commit()
        an = self.analyst()
        an.add_watch("identifier", "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa")
        an.close()
        first = categorize.categorize(self.db, self.analyst_path)
        second = categorize.categorize(self.db, self.analyst_path)
        self.assertEqual((first["new_alerts"], second["new_alerts"]), (1, 0))
        self.assertEqual(len(self.db.triage_runs(5)), 2)
        self.assertEqual(self.db.history_of_run(second["run_id"])[sid][0], "drugs")

    def test_requeue_watched_roots(self):
        pid = seed(self.db, HOST_A)
        self.db.record_fetch(pid, "light", 200, None, NOW)
        self.db.set_state(pid, "done")
        self.db.mark_host_failure(HOST_A, NOW, 60, 86400)
        self.assertEqual(self.db.requeue_watched_roots({HOST_A}, NOW + 10), 1)
        self.assertEqual(self.db.next_pending(now=NOW + 1)[0], pid)  # backoff lifted
        self.assertEqual(self.db.requeue_watched_roots({HOST_A}, NOW + 10), 0)  # already pending

    def test_wallet_scripthash_and_local_electrum(self):
        import json as _json
        import socketserver

        from darkcrawl import wallets
        self.assertEqual(wallets.scripthash("1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"),
                         "8b01df4e368ea28f8dc0423bcf7a4923e3a12d307c875e47a0cfbf90b5c39161")
        self.assertEqual(wallets.script_pubkey("bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq")[:2],
                         b"\x00\x14")

        class Electrum(socketserver.StreamRequestHandler):
            def handle(self):
                for line in self.rfile:
                    req = _json.loads(line)
                    result = {"server.version": ["fake", "1.4"],
                              "blockchain.scripthash.get_balance": {"confirmed": 150000000, "unconfirmed": 0},
                              "blockchain.scripthash.get_history": [{"height": 800000}, {"height": 812345}],
                              }[req["method"]]
                    self.wfile.write(_json.dumps({"id": req["id"], "result": result}).encode() + b"\n")

        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Electrum)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            sid = self.db.site_id(HOST_A, NOW)
            self.db.add_identifiers(sid, {("btc", "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa")}, NOW)
            result = wallets.enrich_wallets(self.db, "127.0.0.1", server.server_address[1])
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(result["updated"], 1)
        row = self.db.conn.execute("SELECT confirmed_sat, tx_count, first_height, last_height "
                                   "FROM wallet_info").fetchone()
        self.assertEqual(row, (150000000, 2, 800000, 812345))
        with self.assertRaises(ValueError):
            wallets.check_server("8.8.8.8", allow_remote=False)

    def test_case_report(self):
        import hashlib
        import re as _re

        from darkcrawl.report import build_report
        sid = self.db.site_id(HOST_A, NOW)
        self.db.upsert_site(HOST_A, "Cocaine shop", NOW)
        self.db.set_host_text(sid, "secret excerpt text", NOW, True)
        self.db.add_identifiers(sid, {("pgp", "ABCDEF0123456789ABCDEF0123456789ABCDEF01")}, NOW)
        self.db.commit()
        categorize.categorize(self.db)
        page = build_report(self.db, HOST_A, db_path=self.path)
        self.assertIn("Published identifiers", page)
        self.assertIn("ABCDEF0123456789ABCDEF0123456789ABCDEF01", page)
        self.assertIn("secret excerpt text", page)
        body = page.split("<body>", 1)[1].split("<hr>", 1)[0]
        digest = _re.search(r"report body above: <span class=\"mono\">([0-9a-f]{64})", page).group(1)
        self.assertEqual(hashlib.sha256(body.encode()).hexdigest(), digest)
        self.db.conn.execute("UPDATE host_categories SET category = 'csam_suspected'")
        self.db.commit()
        page = build_report(self.db, HOST_A, db_path=self.path)
        self.assertNotIn("secret excerpt text", page)  # never in a CSAM-flagged report
        self.assertIn("Do not visit", page)


if __name__ == "__main__":
    unittest.main()


class TestWikiYield(unittest.TestCase):
    """--strategy wiki: link lists and wiki-like hosts are crawled for what they link to."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "db.sqlite"))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def host(self, domain, title=None, path="/"):
        sid = self.db.site_id(domain, NOW)
        if title:
            self.db.upsert_site(domain, title, NOW)
        return sid, self.db.page_id(sid, "http", path)

    def targets(self, src, count, prefix="t"):
        """Unfetched hosts (only pending pages) linked from ``src``."""
        out = []
        for i in range(count):
            dst = self.host(f"{prefix}{i:055d}.onion")
            self.db.add_links_many([(src[1], dst[1], src[0], dst[0], NOW, "href", None)])
            out.append(dst)
        return out

    def scores(self):
        return {d: (n, round(s, 3)) for d, n, s in self.db.conn.execute(
            "SELECT w.domain, y.targets, y.score FROM host_yield y JOIN wiki w ON w.id = y.site_id")}

    def test_wiki_titles_boost_the_yield(self):
        from darkcrawl import categorize
        hub = self.host(HOST_A, "Hidden Wiki - onion link directory")
        shop = self.host(HOST_B, "Cheap widgets")
        self.targets(hub, 3, "h")
        self.targets(shop, 3, "s")
        self.db.commit()
        categorize.categorize(self.db)
        scores = self.scores()
        self.assertEqual(scores[HOST_A], (3, 3 * config.WIKI_BOOST))
        self.assertEqual(scores[HOST_B], (3, 3.0))

    def test_a_clone_family_votes_once(self):
        from darkcrawl import categorize
        a = self.host(HOST_A, "Link list")
        b = self.host(HOST_B, "Link list")
        for sid_pid in (a, b):
            self.db.set_content(sid_pid[1], "same-directory", 4096, "en")
        for dst in self.targets(a, 5, "c"):  # the same five unfetched hosts ...
            self.db.add_links_many([(b[1], dst[1], b[0], dst[0], NOW, "href", None)])  # ... from b
        self.db.commit()
        categorize.categorize(self.db)
        scored = [d for d, (_n, s) in self.scores().items() if s > 0]
        self.assertEqual(len(scored), 1)  # two copies of the same list: one vote

    def test_flagged_hosts_get_no_score(self):
        from darkcrawl import categorize
        pthc = self.host(HOST_A, "pthc archive - wiki directory")
        self.targets(pthc, 4, "p")
        self.db.commit()
        categorize.categorize(self.db)
        self.assertNotIn(HOST_A, self.scores())

    def test_wiki_strategy_orders_by_yield(self):
        from darkcrawl import categorize
        hub = self.host(HOST_A, "Hidden Wiki")
        plain = self.host(HOST_B, "Plain shop")
        self.targets(hub, 4, "h")
        self.targets(plain, 4, "s")
        self.db.add_frontier_many([(hub[1], 0, None), (plain[1], 0, None)])  # both homepages queued
        self.db.commit()
        categorize.categorize(self.db)
        rows = self.db.pending_candidates(10, per_host=1, strategy="wiki")
        domains = [r[2] for r in rows if r[2] in (HOST_A, HOST_B)]
        self.assertEqual(domains[0], HOST_A)
