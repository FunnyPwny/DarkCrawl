"""Colours, graph-file helpers and atomic output shared by the exporters."""
from __future__ import annotations

import logging
import math
import os
import shutil
import tempfile
from contextlib import contextmanager
from datetime import datetime
from typing import Any

GREEN = "#2ecc71"

RED = "#e74c3c"

AMBER = "#f39c12"

GREY = "#9e9e9e"

GEXF_NS = "http://www.gexf.net/1.2draft"

VIZ_NS = "http://www.gexf.net/1.2draft/viz"

@contextmanager
def atomic_output(path: str):
    """Write to a temp file in the same directory, then replace atomically."""
    target = os.path.abspath(path)
    os.makedirs(os.path.dirname(target), exist_ok=True)  # a new output directory is fine
    fd, tmp = tempfile.mkstemp(prefix=".darkcrawl-", dir=os.path.dirname(target))
    os.close(fd)
    try:
        yield tmp
        # mkstemp creates 0600 files; give exports the usual umask-based mode.
        umask = os.umask(0)
        os.umask(umask)
        os.chmod(tmp, 0o666 & ~umask)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def _color_for(domain: Any, health: dict) -> str:
    """Red when failures dominate, green for sites with done pages, else grey."""
    done, failed = health.get(domain, (0, 0))[:2]
    if failed > done:
        return RED
    if done > 0:
        return GREEN
    return GREY

def _hex_rgb(color: str) -> dict:
    value = str(color or "").lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    try:
        r, g, b = (int(value[i:i + 2], 16) for i in (0, 2, 4))
    except (ValueError, TypeError):
        r, g, b = (158, 158, 158)
    return {"r": r, "g": g, "b": b, "a": 1.0}

def node_size(pages, weighted_degree) -> float:
    """Visual node size: grows with page count plus weighted degree (log scale)."""
    try:
        return float(8.0 + 4.0 * math.log1p(float(pages or 0) + float(weighted_degree or 0)))
    except (TypeError, ValueError):
        return 8.0

def node_color(domain: Any, health: dict, challenged: dict) -> str:
    """Health colour; amber when reachable but serving challenges."""
    color = _color_for(domain, health)
    if challenged.get(domain) and color != RED:
        return AMBER
    return color

def snapshot_exports(paths, directory: str):
    """Keep timestamped copies of exports plus a ``latest/`` link directory.

    Falling back to a copy keeps this working on filesystems without symlink
    support (e.g. some Windows setups).
    """
    if not directory:
        return
    os.makedirs(directory, exist_ok=True)
    latest_dir = os.path.join(directory, "latest")
    os.makedirs(latest_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    count = 0
    for path in paths:
        if not path or not os.path.exists(path):
            continue
        name = os.path.basename(path)
        stem, ext = os.path.splitext(name)
        archived = os.path.join(directory, f"{stem}-{stamp}{ext}")
        suffix = 1
        while os.path.exists(archived):  # two runs in the same second must not overwrite
            archived = os.path.join(directory, f"{stem}-{stamp}-{suffix}{ext}")
            suffix += 1
        shutil.copy2(path, archived)
        link = os.path.join(latest_dir, name)
        try:
            if os.path.lexists(link):
                os.unlink(link)
            os.symlink(os.path.relpath(archived, latest_dir), link)
        except OSError:  # pragma: no cover - platform dependent
            shutil.copy2(archived, link)
        count += 1
    if count:
        logging.info("Snapshotted %d export(s) to %s", count, directory)
