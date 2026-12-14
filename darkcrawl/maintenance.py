"""One-time compaction of an existing crawl database.

What it does, in order:

1. Deletes the ``path_patterns`` rows that the current crawler no longer writes: a
   pattern that is simply a page's own path, used by one page only. Those rows can
   never reach the per-pattern cap (see crawler.store_page), so removing them changes
   no decision.
2. Drops ``idx_pages_site``, which the UNIQUE(site_id, scheme, path) index replaces.
3. Checkpoints the WAL, rebuilds the file (VACUUM) and refreshes the statistics.

It is a dry run unless ``apply`` is set. It refuses to run while another process holds
the write lock (a crawl in progress), and before applying it keeps a copy of the file.
"""
import logging
import shutil
import sqlite3
import time
from pathlib import Path


def _size(path: Path) -> int:
    return path.stat().st_size if path.exists() else 0


def _title_fixes(conn: sqlite3.Connection) -> list:
    """(site_id, new title or None) for stored titles the current rules would change."""
    from .parsing import stored_title
    fixes = []
    for sid, title in conn.execute("SELECT id, title FROM wiki WHERE title IS NOT NULL"):
        new = stored_title(title)
        if new != title:
            fixes.append((sid, new))
    return fixes


def plan(conn: sqlite3.Connection) -> dict:
    """What compaction would change, read without writing."""
    redundant = conn.execute(
        "SELECT COUNT(*) FROM path_patterns pp WHERE pp.count <= 1 AND EXISTS ("
        "SELECT 1 FROM pages p WHERE p.site_id = pp.site_id AND p.path = pp.pattern)"
    ).fetchone()[0]
    index = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_pages_site'"
    ).fetchone() is not None
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return {"redundant_pattern_rows": redundant, "drop_idx_pages_site": index,
            "titles_to_clean": len(_title_fixes(conn)),
            "free_pages": freelist, "free_bytes": freelist * page_size}


def _write_lock_free(path: Path) -> bool:
    """True when no other connection holds a write lock (no crawl is running)."""
    probe = sqlite3.connect(path, timeout=0)
    try:
        probe.execute("BEGIN IMMEDIATE")
        probe.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        probe.close()


def compact(path: str, apply: bool = False) -> dict:
    db_path = Path(path)
    if not db_path.exists():
        raise FileNotFoundError(path)
    report: dict = {"file_before": _size(db_path)}
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        report["plan"] = plan(conn)
    finally:
        conn.close()
    if not apply:
        report["applied"] = False
        return report
    if not _write_lock_free(db_path):
        raise RuntimeError("the database is in use (is a crawl running?): stop it first")
    free = shutil.disk_usage(db_path.parent).free
    # The backup is one full copy and VACUUM builds its own temporary database:
    # ~2x the file, plus margin, before anything is touched.
    if free < 2.1 * report["file_before"]:
        raise RuntimeError("not enough free disk space for the backup and the rebuild")
    backup = db_path.with_name(f"{db_path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    # Copy through SQLite's backup API, not shutil: the main file alone can be
    # behind the last committed transactions while the WAL is not truncated
    # (a concurrent read-only explorer is enough to prevent that).
    src = sqlite3.connect(db_path, timeout=30)
    dst = sqlite3.connect(backup)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    shutil.copymode(db_path, backup)
    try:
        backup.chmod(0o600)  # a full copy of the investigation database
    except OSError:
        pass
    logging.info("Backup written to %s", backup)
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        with conn:
            conn.execute(
                "DELETE FROM path_patterns WHERE count <= 1 AND EXISTS ("
                "SELECT 1 FROM pages p WHERE p.site_id = path_patterns.site_id "
                "AND p.path = path_patterns.pattern)")
            conn.execute("DROP INDEX IF EXISTS idx_pages_site")
            conn.executemany("UPDATE wiki SET title = ? WHERE id = ?",
                             [(new, sid) for sid, new in _title_fixes(conn)])
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        conn.execute("ANALYZE")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    report["applied"] = True
    report["backup"] = str(backup)  # type: ignore[dict-item]  # str into dict[str, Any]
    report["file_after"] = _size(db_path)
    report["wal_after"] = _size(db_path.with_name(db_path.name + "-wal"))
    return report

