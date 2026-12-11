"""CSV exports: Maltego edges, discovery tree, timeline, pages, CAPTCHAs, clones, languages."""
from __future__ import annotations

import csv
import logging
from typing import TYPE_CHECKING

from .common import atomic_output

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..db import Database

# Spreadsheet formula prefixes. A crawled title like "=HYPERLINK(...)" would be
# executed when the CSV is opened in Excel/LibreOffice, so such cells get a
# leading apostrophe (the standard mitigation; the text stays readable).
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _cell(value):
    if value is None:
        return ""
    text = str(value)
    return "'" + text if text.startswith(FORMULA_PREFIXES) else text


def _row(values):
    return [_cell(v) for v in values]


def export_maltego(db: Database, path: str):
    count = 0
    with atomic_output(path) as tmp:
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["source", "target", "weight"])
            for row in db.host_edges():
                src, dst, weight = row[:3]
                writer.writerow(_row([src, dst, weight]))
                count += 1
    logging.info("Wrote Maltego CSV to %s (%d edges)", path, count)

def export_tree(db: Database, path: str):
    count = 0
    with atomic_output(path) as tmp:
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["parent", "child", "depth"])
            for row in db.tree_edges():
                writer.writerow(_row(row))
                count += 1
    logging.info("Wrote discovery tree to %s (%d edges)", path, count)

def export_timeline(db: Database, path: str):
    """CSV with one row per observed host-link and its first/last sighting."""
    count = 0
    with atomic_output(path) as tmp:
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["source", "target", "weight", "first_seen", "last_seen"])
            for row in db.host_edges():
                src, dst, weight, first, last = row[:5]
                writer.writerow(_row([src, dst, weight, first, last]))
                count += 1
    logging.info("Wrote timeline CSV to %s (%d edges)", path, count)

def export_pages_csv(db: Database, path: str):
    count = 0
    with atomic_output(path) as tmp:
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["url", "site", "title", "depth", "state"])
            for row in db.iter_page_nodes():  # stream: millions of pages
                writer.writerow(_row(row[1:6]))  # drop the page id
                count += 1
    logging.info("Wrote pages CSV to %s (%d pages)", path, count)

def export_captchas(db: Database, path: str):
    """CSV summary of every detected challenge, grouped by site and kind."""
    count = 0
    with atomic_output(path) as tmp:
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["site", "kind", "count", "contexts"])
            contexts: dict = {}
            for domain, kind, context, n in db.captcha_context_summary():
                contexts.setdefault((domain, kind), []).append(f"{context}:{n}")
            for domain, kind, n in db.captcha_sites():
                writer.writerow(_row([domain, kind, n, ";".join(contexts.get((domain, kind), []))]))
                count += 1
    logging.info("Wrote CAPTCHA report to %s (%d site/kind pairs)", path, count)

def export_clones(db: Database, path: str):
    """CSV of potential clone/mirror clusters: hosts serving byte-identical content.

    One row per host-in-cluster, so it is easy to filter/pivot. Exact content-hash
    matching on non-trivial pages; see ``Database.clone_clusters`` for the threshold.
    """
    clusters = db.clone_clusters()
    rows = 0
    with atomic_output(path) as tmp:
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["group", "copies", "bytes", "content_hash", "site", "title"])
            for gid, (content_hash, nbytes, members) in enumerate(clusters):
                for domain, title in members:
                    writer.writerow(_row([gid, len(members), nbytes, content_hash,
                                          domain, title or ""]))
                    rows += 1
    logging.info("Wrote clone report to %s (%d clusters, %d hosts)",
                 path, len(clusters), rows)

def export_langs(db: Database, path: str):
    """CSV of the primary-language distribution across hosts."""
    langs = db.host_langs()
    counts: dict = {}
    for lang in langs.values():
        counts[lang] = counts.get(lang, 0) + 1
    total_sites = db.conn.execute("SELECT COUNT(*) FROM wiki").fetchone()[0]
    unknown = total_sites - len(langs)
    with atomic_output(path) as tmp:
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["lang", "hosts"])
            for lang, n in sorted(counts.items(), key=lambda x: -x[1]):
                writer.writerow(_row([lang, n]))
            if unknown > 0:
                writer.writerow(_row(["(unknown)", unknown]))
    logging.info("Wrote language report to %s (%d languages, %d hosts with a language)",
                 path, len(counts), len(langs))
