# seed_search.py
"""Search-engine seeding: discover new .onion sites via onion search engines.

The seeder queries onion search engines — onion services only, so the crawler
never contacts the clearnet — with single-letter queries (a-z, the classic way to
enumerate an index) or custom terms, walks each query's result pages, and queues
every newly seen onion as a depth-0 seed whose *parent is the engine's homepage*
(which is stored as an ordinary page, so the discovery tree shows the source).

Result pages themselves are NOT stored: no pages / links / excerpt rows. They are
fetched with the light tier only (never escalated to the browser) and discarded
after link extraction. Search-engine homepages get no stored excerpt either: a
search box is never useful categorisation evidence.

Progress (engine, letter, page) and a short query audit log live in a JSON state
file next to the database, so a stopped run resumes mid-alphabet.
"""
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus, urlparse

from . import config
from .captcha import detect_captcha
from .fetch import fetch_light
from .parsing import parse_page_links
from .urls import canonical_path, is_crawlable_url, is_v3_onion

ALPHABET = "abcdefghijklmnopqrstuvwxyz"

# Packaged default engine list; search_engines.toml next to the database overrides it.
DEFAULT_ENGINES_FILE = Path(__file__).resolve().parent / "search_engines.example.toml"

# Hosts whose homepage excerpt is never stored (populated by load_engines()).
_NO_EXCERPT: set[str] = set()


def no_excerpt_hosts() -> set[str]:
    """Domains (search engines) for which store_page skips the text excerpt."""
    return _NO_EXCERPT


@dataclass
class Engine:
    """One onion search engine. URLs must stay on the engine's own .onion host."""
    name: str
    home: str
    query: str
    page_url: str | None = None
    page_stride: int = 1        # {page} -> page when 1, else (page-1)*stride (offset paging)
    min_query_len: int = 1      # shorter queries are skipped for this engine

    @property
    def domain(self) -> str:
        return (urlparse(self.home).hostname or "").lower()

    def query_url(self, q: str) -> str:
        return self.query.replace("{q}", quote_plus(q))

    def result_page_url(self, q: str, page: int) -> str:
        tpl = self.page_url or (self.query + ("&" if "?" in self.query else "?")
                                + "page={page}")
        p = (page - 1) * self.page_stride if self.page_stride != 1 else page
        return tpl.replace("{q}", quote_plus(q)).replace("{page}", str(p))


def default_engines_file(db_path) -> str:
    """search_engines.toml next to the database if present, else the packaged example."""
    local = Path(str(db_path)).parent / "search_engines.toml"
    return str(local) if local.is_file() else str(DEFAULT_ENGINES_FILE)


def _check_engine_url(url: str, domain: str, what: str, needs_q: bool = True) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not is_v3_onion(parsed.hostname or ""):
        raise ValueError(f"engine {what} must be an http(s) .onion URL, got {url!r}")
    if (parsed.hostname or "").lower() != domain:
        raise ValueError(f"engine {what} must stay on its own onion host {domain}, got {url!r}")
    if needs_q and "{q}" not in url:
        raise ValueError(f"engine {what} template must contain {{q}}: {url!r}")
    if not is_crawlable_url(url):
        raise ValueError(f"engine {what} must use http(s) on the onion's default port: {url!r}")


def load_engines(path) -> list[Engine]:
    """Load and validate the engine list (see search_engines.example.toml)."""
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        raise ValueError("search-engine files need Python 3.11 or newer (tomllib)") from None
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
    engines = []
    for i, raw in enumerate(data.get("engine", [])):
        for key in ("name", "home", "query"):
            if key not in raw:
                raise ValueError(f"{path}: engine #{i} is missing {key!r}")
        try:
            stride = int(raw.get("page_stride", 1))
            min_query_len = int(raw.get("min_query_len", 1))
        except (TypeError, ValueError):
            raise ValueError(f"{path}: engine {raw['name']!r} has a non-numeric "
                             "page_stride/min_query_len") from None
        eng = Engine(
            name=str(raw["name"]), home=str(raw["home"]), query=str(raw["query"]),
            page_url=str(raw["page_url"]) if raw.get("page_url") else None,
            page_stride=stride,
            min_query_len=min_query_len,
        )
        if eng.page_stride < 1 or eng.min_query_len < 1:
            raise ValueError(f"{path}: engine {eng.name!r} has a negative stride/min_query_len")
        _check_engine_url(eng.home, eng.domain, "home", needs_q=False)
        _check_engine_url(eng.query, eng.domain, "query")
        if eng.page_url:
            _check_engine_url(eng.page_url, eng.domain, "page_url")
            if "{page}" not in eng.page_url:
                raise ValueError(f"{path}: engine {eng.name!r} page_url must contain {{page}}")
        engines.append(eng)
    if not engines:
        raise ValueError(f"{path}: no [[engine]] entries")
    _NO_EXCERPT.clear()
    _NO_EXCERPT.update(e.domain for e in engines)
    return engines


def state_path_for(db_path) -> Path:
    return Path(str(db_path) + ".seeds.json")


def load_state(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    del state["log"][:-1000]  # truncate in place: run_seeder appends to the same list
    tmp = Path(str(path) + f".{os.getpid()}.tmp")
    # The audit log records the queries sent: investigative interest, like a
    # bridge line. Keep it private even on a shared workstation.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(state, ensure_ascii=False))
    tmp.replace(path)


def _ensure_engine_home(db, eng: Engine, now: float) -> int:
    """The engine's homepage as an ordinary page (queued pending, crawled normally).

    Returns its page id; seeded onions get it as parent_page_id."""
    sid = db.site_id(eng.domain, now)
    parsed = urlparse(eng.home)
    pid = db.page_id(sid, parsed.scheme, canonical_path(parsed))
    if not db.frontier_exists(pid):
        db.add_frontier_many([(pid, 0, None)])
        db.commit()
    return pid


def _known_page_id(db, host: str, scheme: str, path: str) -> int | None:
    """Read-only existence check (page_id() would create the row)."""
    return db.page_id_existing(host, scheme, path)


def run_seeder(db, session, engines: list[Engine], *, terms: list | None = None,
               full: bool = False, max_pages: int = 0, max_new: int = 0,
               delay: float = 0.0, state_path: Path | None = None,
               stop=None) -> dict:
    """Query the engines and queue new onions as depth-0 seeds.

    ``terms``: custom queries (no state resume). Otherwise the alphabet is used and
    the position is persisted in ``state_path`` (letter index, page) so a stopped run
    resumes where it left off. ``full`` paginates each query up to ``max_pages``;
    the quick pass (``max_pages=1``) reads only the first result page. A query stops
    early when a page yields zero new onions or ``max_new`` new hosts are reached.
    Result pages are fetched light-only and never stored. Returns a per-engine summary.
    """
    if not engines:
        return {}
    max_pages = max_pages or config.SEED_MAX_PAGES
    if not full:
        max_pages = 1  # a plain pass reads page 1 only (--search-seeds-full paginates)
    max_new = max_new or config.SEED_MAX_NEW
    stop = stop or time.sleep
    state = load_state(state_path) if state_path else {}
    # The in-crawl quick pass and a full alphabet run must not share a cursor:
    # the quick pass stops after one page and would otherwise advance the full
    # run past the rest of the letter it was on.
    mode = "quick" if (not full and max_pages <= 1) else "full"
    pos_by_mode = state.setdefault("pos", {})
    if any(isinstance(v, list) for v in pos_by_mode.values()):
        legacy = {k: v for k, v in pos_by_mode.items() if isinstance(v, list)}
        pos_by_mode.clear()  # a pre-mode cursor belonged to the full pass
        pos_by_mode["full"] = legacy
    pos = pos_by_mode.setdefault(mode, {})
    log = state.setdefault("log", [])
    cooldowns = state.setdefault("cooldown", {})  # engine domain -> unix time until which it rests
    now = time.time()
    summary = {}
    n_queries = max((len([c for c in ALPHABET if len(c) >= e.min_query_len]) if terms is None else len(terms))
                    for e in engines)
    logging.info("seed: %d engine(s) x %d quer%s, up to %d page(s) each at %.0fs/query "
                 "— about %.0f min before/while crawling (Ctrl+C is safe, it resumes)",
                 len(engines), n_queries, "y" if n_queries == 1 else "ies", max_pages, delay,
                 len(engines) * n_queries * max_pages * delay / 60)

    for eng in engines:
        if stop(0):
            break  # do not even touch the DB for engines after a stop
        until = cooldowns.get(eng.domain, 0.0)
        if now < until:
            logging.info("seed: %s is cooling down (%.0f s left) — skipped this pass",
                         eng.name, until - now)
            continue
        home_pid = _ensure_engine_home(db, eng, now)
        if terms is not None:
            queries = terms
            start_qi, start_page = 0, 1
        else:
            queries = [c for c in ALPHABET if len(c) >= eng.min_query_len]
            start_qi, start_page = pos.get(eng.domain, [0, 1])
        stats = {"queries": 0, "pages": 0, "new": 0, "errors": 0}
        summary[eng.domain] = stats
        for qi in range(start_qi, len(queries)):
            q = queries[qi]
            page = start_page if qi == start_qi else 1
            start_page = 1
            stopped = False
            advance = True  # only a completed (or exhausted/capped) query moves the cursor
            if stop(delay):
                # Keep the exact query/page so the next run resumes here.
                if terms is None:
                    pos[eng.domain] = [qi, page]
                if state_path:
                    save_state(state_path, state)
                break
            while page <= max_pages:
                # page 1 is the plain query URL; deeper pages use the page template
                url = eng.query_url(q) if page == 1 else eng.result_page_url(q, page)
                stats["queries"] += 1
                log.append({"engine": eng.domain, "q": q, "page": page, "at": time.time()})
                try:
                    res = fetch_light(session, url)
                except Exception as e:
                    res = None
                    logging.debug("seed fetch %s failed: %s", url, e)
                stats["pages"] += 1
                status = getattr(res, "status_code", None)
                headers = getattr(res, "headers", None) or {}
                html = getattr(res, "html", "") or ""
                error = getattr(res, "error", None)
                blocked = getattr(res, "blocked", False)
                if status in (429, 503) or (html and not error and not blocked and detect_captcha(html)):
                    # "try again later": honour Retry-After when present and let the
                    # engine rest for the rest of this pass (persisted in the state).
                    retry_after = 600
                    ra = headers.get("Retry-After") if isinstance(headers, dict) else None
                    try:
                        if ra is not None:
                            retry_after = min(max(int(ra), 60), 3600)
                    except (TypeError, ValueError):
                        pass
                    cooldowns[eng.domain] = time.time() + retry_after
                    stats["errors"] += 1
                    logging.info("seed: %s says try later (HTTP %s%s) — cooling down %d s",
                                 eng.name, status, " Retry-After=" + str(ra) if ra else "",
                                 retry_after)
                    advance = False  # resume this query at this page
                    break
                if error or blocked or not html:
                    stats["errors"] += 1
                    logging.info("seed: %s page %d of %r unavailable (%s) — skipping query",
                                 eng.name, page, q, error or "empty")
                    # A missing page means the query is exhausted; anything else
                    # (timeout, block, 5xx) is retried at this page later.
                    advance = error in ("HTTP 404", "HTTP 410")
                    break  # engine down: do not hammer it
                try:
                    links, _, _ = parse_page_links(html, url)
                except Exception as e:
                    logging.warning("seed: could not parse %s: %s", url, e)
                    advance = False
                    break
                remaining = max(0, max_new - stats["new"])
                batch: list = []
                new_count = 0
                for link in links:
                    parsed = urlparse(link)
                    host = (parsed.hostname or "").lower()
                    if not is_v3_onion(host) or host == eng.domain:
                        continue
                    path = canonical_path(parsed)
                    if len(path) > config.MAX_PATH_LENGTH:
                        continue
                    if _known_page_id(db, host, parsed.scheme, path):
                        continue
                    new_count += 1
                    if len(batch) >= remaining:
                        # Cap before creating rows: a sliced-off page would exist
                        # in wiki/pages with no frontier entry and be skipped forever.
                        continue
                    sid = db.site_id(host, time.time())
                    batch.append((db.page_id(sid, parsed.scheme, path), 0, home_pid))
                if batch:
                    db.add_frontier_many(batch)
                    db.commit()
                    stats["new"] += len(batch)
                if not new_count and full:
                    break  # a page with zero new onions: this query is exhausted
                if stats["new"] >= max_new:
                    break
                page += 1
                logging.debug("seed: %s %r page %d ok", eng.name, q, page)
                if stop(delay):
                    if terms is None:
                        pos[eng.domain] = [qi, page]  # next run starts at this page
                    if state_path:
                        save_state(state_path, state)
                    stopped = True
                    break
            logging.info("seed: %s query %r done: %d new host(s) so far, %d error(s)",
                         eng.name, q, stats["new"], stats["errors"])
            if stopped:
                break  # state already saved at the exact page
            if terms is None:
                pos[eng.domain] = [qi + 1, 1] if advance else [qi, page]
            if state_path:
                save_state(state_path, state)
            if not advance:
                break  # retry this query/page next pass instead of moving on
            if time.time() < cooldowns.get(eng.domain, 0):
                break  # still cooling down: stop this engine's pass
            if stats["errors"] >= 3:
                cooldowns[eng.domain] = time.time() + 600  # flaky engine: rest 10 min
                logging.info("seed: %s failed %d times — cooling down 600 s", eng.name, stats["errors"])
                break
            if stats["new"] >= max_new:
                break
        if stats["new"] or stats["errors"]:
            logging.info("seed: %s — %d new host(s) from %d page(s), %d error(s)",
                         eng.name, stats["new"], stats["pages"], stats["errors"])
    if state_path:
        save_state(state_path, state)
    return summary
