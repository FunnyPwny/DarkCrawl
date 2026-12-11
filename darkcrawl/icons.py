"""Site icons: download the candidate images, keep the original bytes, fall back to an identicon.

An image is accepted only when its signature is one of PNG, GIF, ICO or JPEG, it is
within the size cap, and Pillow can decode it completely. The original bytes are stored
unchanged, so the icon looks exactly as the site serves it. SVG is refused: it is a
document that can carry script.
"""
import hashlib
import io
import logging
from urllib.parse import urljoin

from PIL import Image, ImageDraw

from . import config
from .runtime import stop_event
from .urls import is_crawlable_url

ICON_SIZE = 32  # identicon size; stored icons keep their own size
SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"\x00\x00\x01\x00", "image/x-icon"),
    (b"\xff\xd8\xff", "image/jpeg"),
)
PIXELS_CAP = config.ICON_PIXELS_MAX


def sniff_type(data: bytes) -> str | None:
    """MIME type from the file signature, or None when it is not an accepted image."""
    for magic, mime in SIGNATURES:
        if data.startswith(magic):
            return mime
    return None


def accept_icon(data: bytes) -> bytes | None:
    """The original bytes of *data* when it is a complete, accepted image, else None."""
    if not data or len(data) > config.ICON_MAX_BYTES or sniff_type(data) is None:
        return None
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            if width < 1 or height < 1 or width * height > PIXELS_CAP:
                return None  # refused before any pixel is decoded
            image.load()  # a truncated or corrupt file fails here
    except Exception as e:  # any decoder failure means "not an image we accept"
        logging.debug("Icon refused: %s", e)
        return None
    return data


def identicon(seed: str) -> bytes:
    """A deterministic 32x32 PNG derived from *seed* (no network, no stored image)."""
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    colour = (digest[0] | 0x40, digest[1] | 0x40, digest[2] | 0x40, 255)
    cell = ICON_SIZE // 5  # 5x5 cells, mirrored horizontally
    image = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (30, 30, 30, 255))
    draw = ImageDraw.Draw(image)
    for row in range(5):
        for col in range(3):
            if digest[2 + row * 3 + col] & 1:
                for c in (col, 4 - col):
                    draw.rectangle([c * cell, row * cell, c * cell + cell - 1,
                                    row * cell + cell - 1], fill=colour)
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()


def _onion_http(url: str) -> bool:
    """True for a crawlable onion URL (v3 host, http(s), default port).

    Icons never leave the onion network, and the rest of the code applies the
    same rule, so a redirect cannot reach another service or the clearnet.
    """
    return is_crawlable_url(url)


def fetch_icon(session, candidates: list) -> tuple[bytes, str] | None:
    """Try the candidate URLs in order; return (original bytes, source URL) or None.

    Redirects are followed hop by hop, like the light fetch pass, and only while
    the target stays on the onion network.
    """
    for url in candidates[:config.ICON_CANDIDATES]:
        current = url
        for _hop in range(config.MAX_REDIRECTS + 1):
            if stop_event.is_set() or not _onion_http(current):
                break
            try:
                response = session.get(
                    current, timeout=(config.ICON_CONNECT_TIMEOUT, config.ICON_READ_TIMEOUT),
                    stream=True, allow_redirects=False)
            except Exception:  # network failure: try the next candidate
                break
            with response:
                if response.is_redirect:
                    target = urljoin(current, response.headers.get("Location", ""))
                    if target == current:  # no Location (or a self-redirect): stop
                        break
                    current = target
                    continue
                if response.status_code != 200:
                    break
                body = bytearray()
                try:
                    for chunk in response.iter_content(chunk_size=4096):
                        body.extend(chunk)
                        if len(body) > config.ICON_MAX_BYTES:
                            break
                except Exception:
                    break
            data = accept_icon(bytes(body))
            if data is not None:
                return data, current
            break
    return None


LOCK_RETRY_SECONDS = 120  # how long a write may wait for a busy database (the crawl)


def _retry_locked(fn, *args):
    """Run a database write, retrying while another process holds the write lock.

    A crawl commits in batches, so a writer can see "database is locked" for a while
    even with a busy timeout. Nothing is lost: the write is simply repeated.
    """
    import sqlite3
    import time

    deadline = time.monotonic() + LOCK_RETRY_SECONDS
    delay = 0.2
    while True:
        try:
            return fn(*args)
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) and "busy" not in str(e):
                raise
            if time.monotonic() > deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 2.0)


def refresh_icons(db, tor_port: int | None = None, workers: int = 4, limit: int = 0) -> dict:
    """Backfill: download the icons still pending, for hosts triage has cleared.

    The crawl also fetches icons inline through its low-priority drainer thread;
    this command remains for draining a backlog in one go.

    Downloads run in a small thread pool (one session per thread); database writes stay
    on the calling thread. Returns counts by outcome.
    """
    import threading
    from collections import Counter
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    from .fetch import make_session

    if db.categorised_hosts() == 0:
        # Without categories the flagged-host exclusion cannot apply: refuse.
        raise RuntimeError("run --categorize first: icons are fetched only for hosts "
                           "that triage has not flagged")
    seeded = _retry_locked(db.seed_icon_rows)
    dropped = _retry_locked(db.drop_flagged_icons)
    _retry_locked(db.commit)
    queue = db.icon_queue(limit)
    counts: Counter = Counter({"seeded": seeded, "dropped_flagged": dropped})
    local = threading.local()

    def job(item):
        if getattr(local, "session", None) is None:
            local.session = make_session(tor_port)
        sid, _domain, candidates = item
        if not db.icon_host_cleared(sid):
            # Flagged after the queue was built: never make the request.
            return item, "flagged"
        return item, fetch_icon(local.session, candidates)

    # Only a few downloads are in flight at a time, so a stop request takes effect at
    # the next check instead of after the whole queue has been downloaded.
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    pending = iter(queue)
    in_flight: set = set()
    cap = max(1, workers) * 2
    try:
        while True:
            if stop_event.is_set():
                counts["stopped"] = 1
                break
            while len(in_flight) < cap:
                item = next(pending, None)
                if item is None:
                    break
                in_flight.add(pool.submit(job, item))
            if not in_flight:
                break
            done, in_flight = wait(in_flight, timeout=0.5, return_when=FIRST_COMPLETED)
            for future in done:
                try:
                    (sid, _domain, _cands), found = future.result()
                except Exception:  # one host's failure must not stop the others
                    counts["error"] += 1
                    continue
                if found == "flagged":
                    counts["dropped_flagged"] += 1
                    continue
                if found is None:
                    _retry_locked(db.store_icon, sid, None, None, None, "none")
                    counts["none"] += 1
                else:
                    data, source = found
                    _retry_locked(db.store_icon, sid, data, source,
                                  hashlib.sha256(data).hexdigest(), "ok")
                    counts["ok"] += 1
                _retry_locked(db.commit)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return dict(counts)
