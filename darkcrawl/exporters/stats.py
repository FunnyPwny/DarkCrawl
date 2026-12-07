"""Console summary of the database (--stats)."""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..console import emit

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..db import Database


def print_stats(db: Database):
    """Print the report to stdout, independent of --quiet/--debug log levels.

    Uses aggregate SQL only: building the full host graph (and its communities)
    just to print three numbers took tens of seconds on a large database.
    """
    stats = db.stats()
    emit("INFO", "DB stats: " + ", ".join(f"{k}={v}" for k, v in stats.items()), "heading")
    n, m = stats["sites"], stats["host_edges"]
    if n:
        density = m / (n * (n - 1)) if n > 1 else 0.0
        emit("INFO", f"Host graph: nodes={n}, edges={m}, density={density:.4f}", "info")
    top = db.top_linked_hosts(5)
    if top:
        emit("INFO", "Top hubs (linking hosts): "
              + ", ".join(f"{host} ({score})" for host, score in top), "dim")
