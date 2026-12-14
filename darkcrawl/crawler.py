# crawler.py
"""The crawl loop: fetch pages, index links and manage the frontier."""
import hashlib
import logging
import queue
import random
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Any
from urllib.parse import urlparse

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from . import config
from .browser import (
    drain_network_log,
    driver_alive,
    make_driver,
    quit_driver,
    restart_after_crash,
    take_reload_request,
    tor_ok,
    wait_for_tor,
)
from .captcha import context_of, detect_captcha, detect_captcha_dom, is_readable
from .codes import Onion, State, Tag
from .console import progress
from .db import SCHEME_CODES, Database
from .fetch import (
    LightResult,
    control_port_for,
    fetch_light,
    make_session,
    needs_browser,
    tor_ok_light,
    wait_for_tor_light,
)
from .operators import extract_identifiers
from .parsing import (
    LightFetch,
    PageData,
    extract_dom_links,
    extract_lang,
    icon_urls,
    light_error_message,
    parse_page_links,
    response_status,
    short_error,
    stored_title,
    visible_text,
)
from .runtime import stop_event
from .seed_search import (
    default_engines_file,
    load_engines,
    no_excerpt_hosts,
    run_seeder,
    state_path_for,
)
from .urls import canonical_path, is_crawlable_url, is_v3_onion, parse_seed, path_pattern


def record_responses(db: Database, responses: list, now: float,
                     final_url: str | None = None):
    """Record the status of every Document response seen during a fetch.

    With ``final_url``, only that page is recorded: redirect hops and
    sub-frame documents must not make an uncrawled page look already crawled
    (``directories.last_crawled`` drives the recrawl window).
    """
    final_key = None
    if final_url is not None:
        final = urlparse(final_url)
        final_key = (final.scheme, (final.hostname or "").lower(), canonical_path(final))
    for url, status, resource_type in responses:
        if resource_type != "Document":
            continue  # skip images, scripts, and stylesheets
        try:
            parsed = urlparse(url)
        except ValueError:
            continue
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in SCHEME_CODES or not is_v3_onion(host):
            continue
        if final_key is not None and (
                parsed.scheme, host, canonical_path(parsed)) != final_key:
            continue
        site_id = db.upsert_site(host, None, now)
        db.record_path(site_id, parsed.scheme, canonical_path(parsed), status, now)


# JavaScript challenges a real browser clears by itself if given time: Anubis
# (proof-of-work; its Secure cookies are re-planted by drain_network_log, as
# Chromium drops them on http .onion) and Cloudflare's "checking your browser".
SELF_SOLVING_CHALLENGES = {"anubis", "cloudflare"}


def wait_for_js_challenge(driver, page: str, timeout: float | None = None,
                          responses: list | None = None) -> bool:
    """If the loaded page is a self-solving challenge, wait until it is gone.

    Returns True when a challenge was present and cleared. Reading the page the
    moment <body> appeared used to capture the challenge itself, so every Anubis
    site ended up flagged as a CAPTCHA. The network log is drained while
    waiting (cookie rescue must happen before the challenge submits); the
    responses read are appended to ``responses``.
    """
    def drain():
        try:
            got = drain_network_log(driver)
        except Exception:
            return
        if responses is not None:
            responses.extend(got)

    timeout = config.CHALLENGE_WAIT if timeout is None else timeout
    try:
        challenge = detect_captcha(driver.page_source)
    except WebDriverException:
        return False
    if not challenge or challenge.kind not in SELF_SOLVING_CHALLENGES:
        return False
    logging.debug("Waiting for the %s challenge on %s", challenge.kind, page)
    end = time.monotonic() + timeout
    drain()
    while time.monotonic() < end and not stop_event.is_set():
        # Short interval: the challenge's cookie must be re-planted before the
        # (delayed) proof-of-work submits.
        stop_event.wait(0.25)
        drain()
        if take_reload_request(driver):
            try:
                driver.get(page)  # now with the re-planted auth cookie
            except Exception:
                pass
            drain()
        try:
            html = driver.page_source  # raises while the page navigates
        except WebDriverException:
            continue
        current = detect_captcha(html)
        if not current or current.kind not in SELF_SOLVING_CHALLENGES:
            # Solved: the challenge reloads the real page; let it settle.
            try:
                WebDriverWait(driver, 15).until(
                    EC.presence_of_element_located((By.TAG_NAME, "body")))
            except Exception:
                pass
            progress(Tag.CAPTCHA, page, f"{challenge.kind}:solved")
            return True
    drain()
    return False


def reference_hosts(db: Database, count: int | None = None) -> list[str]:
    """Hosts that answered recently, sampled: the probes Tor health checks may use."""
    count = config.TOR_REFERENCE_PROBES if count is None else count
    now = time.time()
    hosts = list(db.reachable_hosts(now - config.TOR_PROBE_REFERENCE_HOURS * 3600))
    return random.sample(hosts, min(count, len(hosts)))


def ensure_tor(session, allow_browser: bool = True, tor_port: int | None = None,
               references=None) -> bool:
    """Fast Tor check; fall back to the browser only if the light probe fails."""
    control = control_port_for(tor_port)
    if tor_ok_light(session, references, control_port=control):
        return True
    if not allow_browser:
        logging.error("Lightweight Tor check failed (light-only mode: no browser fallback).")
        return False
    logging.warning("Lightweight Tor check failed; verifying with a browser...")
    try:
        driver = make_driver(tor_port)
    except Exception as e:
        logging.error("Could not start browser for the Tor check: %s", e)
        return False
    try:
        return tor_ok(driver, references, control_port=control)
    finally:
        quit_driver(driver)


def store_page(db: Database, page: PageData, fid: int, depth: int,
               max_depth: int, quiet: bool, now: float,
               max_per_pattern: int = config.MAX_PER_PATTERN, deep_skip: set | None = None) -> int:
    """Validate, index and queue the links of a successfully fetched page.

    ``deep_skip``: site ids whose deep pages are not queued (mirror-family budget:
    another member of their family is crawled in depth); their homepage still is,
    and links to them are recorded. Returns the number of pages (re)queued.
    """
    if not is_crawlable_url(page.final_url):
        # v3 onion, http(s), and the scheme's own default port: content from
        # another port or scheme must not be stored under this page's identity.
        logging.info("Redirected off the crawlable onion network to %s, skipping",
                     page.final_url)
        db.set_state(fid, State.FAILED)
        return 0
    parsed = urlparse(page.final_url)
    final_host = (parsed.hostname or "").lower()
    final_path = canonical_path(parsed)
    if len(final_path) > config.MAX_PATH_LENGTH:
        logging.info("Final path too long for %s, marking failed", page.final_url)
        db.set_state(fid, State.FAILED)
        return 0

    record_responses(db, page.responses, now, page.final_url)

    title = stored_title(page.title, response_status(page.responses)) if final_path == "/" else None
    db.upsert_site(final_host, title, now)
    if title:
        db.record_title(db.site_id(final_host, now), title, now)
    db.mark_host_success(final_host)
    if not quiet:
        # No <title> on the page: say so explicitly instead of printing the
        # fetch tier ("light"), which reads like a title.
        progress(Tag.SUCCESS, page.final_url,
                 page.title or f"no title ({page.source} tier)")

    links = page.links
    anchors = page.anchors or {}
    if links is None:
        try:
            links, _, anchors = parse_page_links(page.html, page.final_url)
        except Exception as e:
            logging.error("Could not extract links from %s: %s", page.final_url, e)
            links = {}
    src_site_id = db.site_id(final_host, now)
    src_page_id = db.page_id(src_site_id, parsed.scheme, final_path)

    # Content fingerprint (hash + size + lang), not the body: enables change and
    # mirror detection on recrawl without storing page content.
    if page.html:
        body = page.html.encode("utf-8", "replace")
        db.set_content(src_page_id, hashlib.sha256(body).hexdigest(),
                       len(body), extract_lang(page.html))
        # A short visible-text excerpt per host (homepage preferred) feeds
        # --categorize; full bodies are still never stored. Search engines get
        # none: a search box is never useful evidence.
        excerpt = visible_text(page.html, config.EXCERPT_CHARS)
        if excerpt and final_host not in no_excerpt_hosts():
            db.set_host_text(src_site_id, excerpt, now, from_root=final_path == "/")
        if final_path == "/":
            # Where the icon is (text only); the image is fetched later by --icons.
            db.record_icon_candidates(src_site_id, icon_urls(page.html, page.final_url), now)
        # Wallets, PGP keys and contacts published by the site: operator attribution.
        identifiers = extract_identifiers(page.html)
        if identifiers:
            db.add_identifiers(src_site_id, identifiers, now)

    link_rows = []
    frontier_rows = []
    for link, kind in links.items():
        try:
            p = urlparse(link)
        except ValueError:
            continue
        if p.scheme not in ("http", "https"):
            continue
        dst_host = (p.hostname or "").lower()
        if not is_v3_onion(dst_host):
            continue
        dst_path = canonical_path(p)
        if len(dst_path) > config.MAX_PATH_LENGTH:
            continue
        dst_site_id = db.site_id(dst_host, now)
        dst_page_id = db.page_id(dst_site_id, p.scheme, dst_path)
        link_rows.append((src_page_id, dst_page_id, src_site_id, dst_site_id, now,
                          kind or "href", anchors.get(link)))

        if max_depth != 0 and depth >= max_depth:
            continue
        if deep_skip and dst_site_id in deep_skip and dst_path != "/":
            continue  # mirror-family budget: one member is crawled in depth
        is_new = not db.frontier_exists(dst_page_id)
        pattern = path_pattern(dst_path)
        # A plain path is its own pattern: each such pattern is used by one page only,
        # so the cap cannot apply and the row would just copy the path. Only templated
        # or query-carrying paths are counted.
        counted = pattern != dst_path
        if is_new and counted and max_per_pattern and db.pattern_count(dst_site_id, pattern) >= max_per_pattern:
            logging.debug("Pattern cap reached for %s%s, not queueing", dst_host, pattern)
            continue
        if is_new and counted:
            db.bump_pattern(dst_site_id, pattern)
        frontier_rows.append((dst_page_id, depth + 1, fid))

    # The page we asked for redirected (HTTP or in the browser) to another host:
    # keep that A -> B relation, otherwise the redirector would vanish from the
    # graph and B's links would look like they had nothing to do with A.
    requested_site = db.page_site(fid)
    if requested_site is not None and requested_site != src_site_id:
        link_rows.append((fid, src_page_id, requested_site, src_site_id, now, "redirect", None))

    db.add_links_many(link_rows)
    db.add_frontier_many(frontier_rows)
    db.set_state(fid, State.DONE)
    return len(frontier_rows)


def crawl(session, db: Database, start_urls: list, max_hours: float,
          max_per_host: int, max_depth: int, recrawl_after_days: int,
          driver=None, quiet: bool = False, use_light: bool = True,
          workers: int = 1, host_cooldown: float = 1.0,
          strategy: str = "shallow", max_per_pattern: int = config.MAX_PER_PATTERN,
          run_id: int | None = None, detect_captchas: bool = True,
          light_only: bool = False, tor_port: int | None = None,
          analyst_path=None, watch_recheck_hours: float = 3.0,
          triage_every_hours: float = 0.0, search_seeds_every: float = 0.0,
          engines_file=None, tor_pool=None):
    return Crawl(
        session, db, max_hours=max_hours, max_per_host=max_per_host, max_depth=max_depth,
        recrawl_after_days=recrawl_after_days, driver=driver, quiet=quiet,
        use_light=use_light, workers=workers, host_cooldown=host_cooldown,
        strategy=strategy, max_per_pattern=max_per_pattern, run_id=run_id,
        detect_captchas=detect_captchas, light_only=light_only, tor_port=tor_port,
        analyst_path=analyst_path, watch_recheck_hours=watch_recheck_hours,
        triage_every_hours=triage_every_hours, search_seeds_every=search_seeds_every,
        engines_file=engines_file, tor_pool=tor_pool,
    ).run(start_urls)


class Crawl:
    """One crawl run.

    The main thread owns the page writes. Light fetches run on a thread pool (a
    requests.Session is per thread), Selenium runs on one browser thread, results
    come back to the main thread through queues, and one low-priority drainer
    thread downloads site icons (host_icons writes only, serialised by the store
    lock).
    """

    def __init__(self, session, db: Database, *, max_hours: float, max_per_host: int,
                 max_depth: int, recrawl_after_days: int, driver, quiet: bool,
                 use_light: bool, workers: int, host_cooldown: float, strategy: str,
                 max_per_pattern: int, run_id: int | None, detect_captchas: bool,
                 light_only: bool, tor_port: int | None, analyst_path,
                 watch_recheck_hours: float, triage_every_hours: float,
                 search_seeds_every: float = 0.0, engines_file=None, tor_pool=None):
        self.session = session
        self.db = db
        self.max_per_host = max_per_host
        self.max_depth = max_depth
        self.recrawl_after = recrawl_after_days * 86400
        self.deadline = time.time() + max_hours * 3600 if max_hours else None
        self.quiet = quiet
        self.use_light = use_light
        self.workers = workers
        self.host_cooldown = host_cooldown
        self.strategy = strategy
        self.max_per_pattern = max_per_pattern
        self.run_id = run_id
        self.detect_captchas = detect_captchas
        self.light_only = light_only
        self.tor_port = tor_port
        self.analyst_path = analyst_path
        self.watch_recheck_hours = watch_recheck_hours
        self.triage_every_hours = triage_every_hours
        self.search_seeds_every = search_seeds_every
        self.engines_file = engines_file
        self.tor_pool = tor_pool

        self.fetched_per_host: Counter[str] = Counter()
        self.crashes: Counter[int] = Counter()  # frontier id -> browser crashes during this run
        self.local = threading.local()
        self.executor: ThreadPoolExecutor | None = None
        self.prefetch = 0
        # Sliding window of light fetches: more pages in flight than workers, so a
        # slow browser page never drains the queue.
        self.pending_futures: dict = {}
        self.active_hosts: set[str] = set()
        self.in_browser: set[str] = set()  # hosts whose page is queued in / held by the browser
        self.held_until: dict = {}  # host -> time before which it is not retried
        # Candidate cache: one host-diverse query (homepages first) feeds many selections.
        self.cache: dict[str, Any] = {"rows": [], "at": 0.0, "empty_at": 0.0}
        self.picked_at: dict = {}  # host -> time its last page was handed out
        self.budget: dict[str, Any] = {"sites": set(), "at": 0.0}
        self.timers: dict[str, float] = {"watch": 0.0, "triage": 0.0, "seeds": 0.0}
        self.tor_ok_at = 0.0  # last time Tor was verified (successful fetch or probe)
        self.outage_grace_until = 0.0  # requeue network failures fetched during an outage
        # Browser tier state; the driver is handed over to the next run.
        self.bstate = {"driver": driver, "thread": None, "fatal": False,
                       "pages": 0, "started": time.time(), "crash_streak": 0}
        self.browser_jobs: queue.Queue = queue.Queue()
        self.browser_results: queue.Queue = queue.Queue()
        self.stats: dict[str, Any] = {"ok": 0, "done": 0, "last_log": time.time(), "last_tick": time.time(),
                      "longest_stall": 0.0, "busy": 0, "icons_ok": 0, "icons_none": 0}
        self.icon_thread: threading.Thread | None = None
        self.icon_stop = threading.Event()  # set by _shutdown to end the drainer
        self.busy_lock = threading.Lock()
        self._pending_commits = 0
        self._commits = 0
        self._last_commit = time.monotonic()

    # ------------------------------------------------------------ lifecycle

    def run(self, start_urls: list):
        try:
            # A previous run may have died with pages marked as in progress. Done here,
            # not in Database.__init__, so exports can read a locked DB.
            requeued = self.db.reset_running()
            reopened = self.db.reopen_cap_skipped()  # --max-per-host is per run
            self.db.commit()
            if reopened:
                logging.info("Reopened %d page(s) skipped by --max-per-host in a previous run.",
                             reopened)
            self.db.checkpoint("TRUNCATE")  # reclaim WAL left by a previous/interrupted run
            if requeued:
                logging.info("Requeued %d interrupted page(s).", requeued)
            if self.workers > 1 and self.use_light:
                self.executor = ThreadPoolExecutor(max_workers=self.workers)
            if config.ICON_INLINE_SECONDS > 0:
                self.icon_thread = threading.Thread(target=self._icon_drainer,
                                                    name="icon-drainer", daemon=True)
                self.icon_thread.start()
            # A deep queue keeps every worker busy through main-thread pauses.
            # Bridged links build circuits slowly: keep the window narrower for
            # bridged pools only (direct managed instances behave like the daemon).
            bridged = self.tor_pool is not None and self.tor_pool.cfg is not None
            per_worker = config.TOR_BRIDGE_PREFETCH if bridged else config.PREFETCH_PER_WORKER
            self.prefetch = max(4, self.workers * per_worker) if self.executor else 0
            if self.tor_pool is not None:
                logging.info("%s fetch window: %d in flight (%d worker(s) × %d).",
                             "Bridged" if bridged else "Managed Tor", self.prefetch,
                             self.workers, per_worker)
            self.fetch_cap = self.prefetch  # fetches in flight (never throttled)
            now = time.time()
            self.budget = {"sites": self.db.mirror_budget_sites(), "at": now}
            self.timers = {"watch": 0.0, "triage": now}

            self._seed(start_urls)
            stale = self.db.requeue_stale(time.time() - self.recrawl_after)
            self.db.commit()
            if stale:
                logging.info("Requeued %d stale page(s) for recrawling.", stale)

            self._main_loop()
        except BaseException:
            # An abnormal exit must not orphan Chrome/chromedriver or the
            # executor/icon thread, even when the failure is in setup.
            try:
                self._shutdown()
            except Exception:  # noqa: BLE001 - keep the original exception
                logging.exception("Shutdown after an error failed")
            finally:
                quit_driver(self.bstate["driver"])
                self.bstate["driver"] = None
            raise
        else:
            self._shutdown()
        return self.bstate["driver"]

    def _seed(self, start_urls: list):
        now = time.time()
        seed_rows = []
        for url in start_urls:
            host, scheme, path = parse_seed(url)
            if len(path) > config.MAX_PATH_LENGTH:
                logging.warning("Ignoring seed with an over-long path: %s", url[:80])
                continue
            pid = self.db.page_id(self.db.site_id(host, now), scheme, path)
            seed_rows.append((pid, 0, None))
        self.db.add_frontier_many(seed_rows)
        self.db.commit()

    def _main_loop(self):
        while True:
            # Flush the writes of the previous results (in batches, see _commit_soon).
            self._commit_soon()
            self._report_status()

            if stop_event.is_set():
                logging.info("Stopped by user. Pending URLs are kept for the next run.")
                break
            if self.deadline and time.time() > self.deadline:
                logging.info("Time limit reached, stopping.")
                break
            if self.bstate["fatal"]:
                break
            self._periodic()
            self._handle_browser_results()

            if self.executor:
                self._submit_more()
                if not self.pending_futures:
                    if self._browser_busy():
                        self._handle_browser_results(block=0.5)  # only browser work is left
                        continue
                    if self.db.has_pending():
                        self._idle_pause()  # everything pending is in a cooldown/backoff
                        continue
                    logging.info("Frontier exhausted.")
                    break
                results = self._iter_completed()
            else:
                batch = self._select_batch(max(1, self.workers), self.active_hosts)
                if not batch:
                    if self._browser_busy():
                        self._handle_browser_results(block=0.5)
                        continue
                    if self.db.has_pending():
                        self._idle_pause()
                        continue
                    logging.info("Frontier exhausted.")
                    break
                results = (
                    self._sync_result(item) for item in batch
                )

            abort = False
            for item, fetched in self._tracked_results(results):
                if stop_event.is_set() or self.bstate["fatal"]:
                    abort = True
                    break
                if self.deadline and time.time() > self.deadline:
                    # The window is refilled as results arrive, so this loop may
                    # never return to the outer check on its own.
                    logging.info("Time limit reached, stopping.")
                    abort = True
                    break
                self._report_status()
                self._periodic()  # watch re-checks / periodic triage (cheap when not due)
                if self._handle_light(item, fetched) == "abort":
                    abort = True
                    break
            if abort:
                break

    def _shutdown(self):
        if self.executor:
            self.executor.shutdown(wait=False, cancel_futures=True)
        if self.icon_thread is not None:
            # A download in flight finishes within its read timeout; anything left
            # stays 'pending' for the next crawl or a --icons backfill.
            self.icon_stop.set()
            self.icon_thread.join(timeout=config.ICON_READ_TIMEOUT + 5)
        # Drop queued browser pages (reset_running requeues them); only the page
        # being loaded is waited for.
        while True:
            try:
                item, _captcha = self.browser_jobs.get_nowait()
            except queue.Empty:
                break
            # The page never got its browser verdict: let a later run escalate again.
            self.db.reset_browser_tried(item[0])
        self.browser_jobs.put(None)
        if self.bstate["thread"] is not None:
            self.bstate["thread"].join(timeout=config.BROWSER_JOIN_TIMEOUT)
        self._handle_browser_results()  # apply what finished before the stop
        self.db.reset_running()
        self.db.commit()

    # ------------------------------------------------------ page selection

    def _refill_candidates(self):
        cutoff = time.time() - self.host_cooldown if self.host_cooldown else None
        self.cache["rows"] = self.db.pending_candidates(
            config.CANDIDATE_WINDOW, per_host=config.CANDIDATES_PER_HOST, cooldown_cutoff=cutoff,
            strategy=self.strategy, now=time.time())
        self.cache["at"] = time.time()
        if not self.cache["rows"]:
            self.cache["empty_at"] = self.cache["at"]

    def _select_batch(self, limit: int, exclude_hosts=()) -> list:
        """Mark up to *limit* pending pages as running and return their items."""
        if limit <= 0:
            return []
        now = time.time()
        stale = now - self.cache["at"] > config.CANDIDATE_TTL
        if (stale or not self.cache["rows"]) and now - self.cache["empty_at"] > config.CANDIDATE_EMPTY_RETRY:
            self._refill_candidates()
        chosen: list = []
        keep: list = []
        chosen_hosts = set(exclude_hosts)
        for row in self.cache["rows"]:
            fid, scheme, host, path, depth = row
            if self.held_until.get(host, 0.0) > now:
                continue  # retried later: dropped from the cache, still pending in the DB
            if (len(chosen) >= limit or host in chosen_hosts
                    or (self.host_cooldown and now - self.picked_at.get(host, 0) < self.host_cooldown)):
                keep.append(row)
                continue
            if self.max_per_host and self.fetched_per_host[host] >= self.max_per_host:
                self.db.skip_for_cap(fid)  # reopened at the start of the next run
                continue
            last = self.db.last_crawled(host, scheme, path)
            if last is not None and now - last < self.recrawl_after:
                self.db.set_state(fid, State.DONE)
                continue
            # Only a page we actually hand out claims the host for this batch.
            chosen_hosts.add(host)
            self.db.set_state(fid, State.RUNNING)
            self.db.touch_site(host, now)
            self.picked_at[host] = now
            chosen.append((fid, scheme, host, path, depth, f"{scheme}://{host}{path}"))
        self.cache["rows"] = keep
        return chosen

    # ------------------------------------------------------- light workers

    def _light_worker(self, url: str) -> LightFetch:
        instance = None
        if self.tor_pool is not None:
            instance = self.tor_pool.pick(threading.get_ident())
            if instance is None:
                # Every managed instance is down. Report a network failure so
                # the normal outage handling requeues the page and waits.
                light = LightResult(final_url=url, html="", responses=[],
                                    error="ConnectTimeout")
                return LightFetch(light, {}, None, {})
        # requests.Session is not thread-safe: one per worker thread and Tor
        # instance. A restarted instance gets a new port/key and a new session.
        sessions = getattr(self.local, "sessions", None)
        if sessions is None:
            sessions = self.local.sessions = {}
        if self.tor_pool is not None:
            # A restarted instance gets a new port/key: drop and close sessions
            # that point at ports which no longer belong to the pool.
            live = {i.key for i in self.tor_pool.instances}
            for stale_key in [k for k in sessions if k not in live]:
                stale = sessions.pop(stale_key)
                try:
                    stale.close()
                except Exception:  # noqa: BLE001 - closing is best effort
                    pass
        key = instance.key if instance is not None else "external"
        worker_session = sessions.get(key)
        if worker_session is None:
            port = instance.socks_port if instance is not None else self.tor_port
            worker_session = sessions[key] = make_session(port)
        light = fetch_light(worker_session, url)
        if instance is not None:
            light.tor_instance = instance.label
            light.tor_transport = instance.transport
        links, title, anchors = {}, None, {}
        if not light.blocked and light.html:
            links, title, anchors = parse_page_links(light.html, light.final_url)
        return LightFetch(light, links, title, anchors)

    def _light_worker_counted(self, url: str) -> LightFetch:
        with self.busy_lock:
            self.stats["busy"] += 1
        try:
            return self._light_worker(url)
        finally:
            with self.busy_lock:
                self.stats["busy"] -= 1

    def _sync_result(self, item):
        """One light result for the non-executor path, guarded like the executor.

        With ``--workers 1`` the fetch runs on the main thread: without this
        guard a single unexpected exception (a parser bug on hostile HTML, a
        session error) would abort the whole crawl instead of one page.
        """
        try:
            return item, (self._light_worker(item[-1]) if self.use_light else None)
        except Exception as e:  # noqa: BLE001 - isolate one page
            logging.warning("Light worker failed for %s: %s", item[-1], type(e).__name__)
            failed = LightResult(item[-1], "", [], error=f"worker:{type(e).__name__}")
            return item, LightFetch(failed, {}, None)

    def _submit_more(self):
        """Top the executor up, excluding hosts already in flight or in the browser."""
        if not self.executor or stop_event.is_set():
            return
        slots = self.fetch_cap - len(self.pending_futures)
        if slots <= 0:
            return
        for item in self._select_batch(slots, self.active_hosts):
            self.active_hosts.add(item[2])
            future = self.executor.submit(self._light_worker_counted, item[-1])
            self.pending_futures[future] = item

    def _iter_completed(self):
        """Yield light results as they finish, including futures added later."""
        while self.pending_futures and not stop_event.is_set():
            done, _ = wait(self.pending_futures, timeout=0.5, return_when=FIRST_COMPLETED)
            # Waiting on Tor can take minutes: a pending batch must not hold the write
            # lock meanwhile, or every other writer (icons, triage, compaction) starves.
            self._commit_if_due()
            for future in done:
                if future not in self.pending_futures:
                    continue
                item = self.pending_futures.pop(future)
                try:
                    yield item, future.result()
                except Exception as e:
                    # One failing worker must not abort the whole crawl.
                    logging.warning("Light worker failed for %s: %s",
                                    item[-1], type(e).__name__)
                    failed = LightResult(item[-1], "", [],
                                         error=f"worker:{type(e).__name__}")
                    yield item, LightFetch(failed, {}, None)

    def _commit_now(self):
        self.db.commit()
        self._pending_commits = 0
        self._last_commit = time.monotonic()
        self._commits += 1
        if self._commits % 20 == 0:
            # Keep the WAL from growing unbounded under a concurrent reader.
            self.db.checkpoint()

    def _commit_if_due(self):
        """Commit a pending batch once it is COMMIT_SECONDS old, even if no result came in."""
        if self._pending_commits and time.monotonic() - self._last_commit >= config.COMMIT_SECONDS:
            self._commit_now()

    def _commit_soon(self):
        """Commit a batch of results together: a page touched by several results is then
        written once per batch instead of once per result."""
        self._pending_commits += 1
        if (self._pending_commits >= config.COMMIT_BATCH
                or time.monotonic() - self._last_commit >= config.COMMIT_SECONDS):
            self._commit_now()

    # ---------------------------------------------------- inline icon drainer

    def _icon_drainer(self):
        """Low-priority icon downloads inside the crawl process, one thread.

        Only hosts the triage has already cleared are fetched, and each host is
        re-checked right before its download, so a host flagged in the meantime is
        never fetched. A separate ``--icons`` run remains for backfills.
        """
        from .fetch import make_session
        from .icons import fetch_icon
        session = None
        session_port = None
        while not stop_event.is_set() and not self.icon_stop.is_set():
            if self.icon_stop.wait(config.ICON_INLINE_SECONDS):
                break
            port = self._tor_port()
            if session is None or port != session_port:
                # A restarted Tor instance has a new SOCKS port: never keep
                # using the dead one (icons would silently be stored as "none").
                if session is not None:
                    try:
                        session.close()
                    except Exception:  # noqa: BLE001 - closing is best effort
                        pass
                try:
                    session = make_session(port)
                except Exception as e:
                    logging.warning("Inline icon drainer disabled: %s", e)
                    return
                session_port = port
            try:
                self._drain_icons_once(session, fetch_icon)
            except Exception as e:  # an icon problem must never stop the crawl
                logging.warning("Inline icon batch skipped: %s", e)
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass

    def _drain_icons_once(self, session, fetch_icon) -> dict:
        """Fetch one small batch of pending icons. Returns counts by outcome."""
        counts: Counter = Counter()
        if self.db.categorised_hosts() == 0:
            return dict(counts)  # no triage yet: the flagged-host exclusion cannot apply
        for sid, _domain, candidates in self.db.icon_queue(limit=config.ICON_INLINE_BATCH):
            if stop_event.is_set():
                break
            if not self.db.icon_host_cleared(sid):  # flagged between queue and fetch
                self.db.store_icon(sid, None, None, None, "excluded")
                counts["excluded"] += 1
                continue
            found = fetch_icon(session, candidates)
            if found is None:
                self.db.store_icon(sid, None, None, None, "none")
                counts["none"] += 1
                self.stats["icons_none"] += 1
            else:
                data, source = found
                self.db.store_icon(sid, data, source, hashlib.sha256(data).hexdigest(), "ok")
                counts["ok"] += 1
                self.stats["icons_ok"] += 1
        if counts:
            self.db.commit()
        return dict(counts)

    def _tracked_results(self, results):
        """Release each host and top the pool back up after the caller handles it.

        The generator resumes after the loop body's ``continue`` as well, so the
        cleanup runs on every successful path without duplicating it there.
        """
        for item, fetched in results:
            yield item, fetched
            host = item[2]
            if host not in self.in_browser:  # still busy in the browser tier otherwise
                self.active_hosts.discard(host)
            self._handle_browser_results()
            self._commit_soon()
            self._submit_more()

    def _idle_pause(self):
        """Sleep through cooldown/backoff windows instead of spinning.

        Bounded below by 0.5 s and above by 30 s so the deadline and stop flag are
        still checked regularly.
        """
        self._commit_now()
        self.db.checkpoint("TRUNCATE")  # nothing is in flight: give the WAL space back
        wait_for = self.db.seconds_until_pending(self.host_cooldown or 0.0, time.time())
        wait_for = min(max(wait_for, 0.5), 30.0)
        if self.deadline:
            wait_for = min(wait_for, max(0.0, self.deadline - time.time()))
        stop_event.wait(wait_for)

    def _periodic(self):
        """Re-check watched homepages; run the triage every N hours if asked."""
        now = time.time()
        if (self.analyst_path is not None and self.watch_recheck_hours
                and now - self.timers["watch"] > config.WATCH_CHECK_EVERY):
            self.timers["watch"] = now
            try:
                from .analyst import AnalystDB
                an = AnalystDB(self.analyst_path)
                hosts = an.watched_hosts()
                an.close()
                cutoff = now - self.watch_recheck_hours * 3600
                n = self.db.requeue_watched_roots(hosts, cutoff) if hosts else 0
                if n:
                    self.db.commit()
                    self.cache["empty_at"] = 0.0
                    self.cache["at"] = 0.0  # pick the watched homepages up right away
                    logging.info("Re-checking %d watched homepage(s).", n)
            except Exception as e:  # the analyst DB is optional; never stop the crawl
                logging.warning("Watchlist re-check skipped: %s", e)
        if self.triage_every_hours and now - self.timers["triage"] > self.triage_every_hours * 3600:
            self.timers["triage"] = now
            from .categorize import categorize
            logging.info("Running the periodic triage (crawl paused meanwhile)...")
            summary = categorize(self.db, self.analyst_path)
            logging.info("Triage done: %d new alert(s).", summary.get("new_alerts", 0))
            self.budget.update(sites=self.db.mirror_budget_sites(), at=time.time())
        if self.search_seeds_every and now - self.timers["seeds"] > self.search_seeds_every * 3600:
            self.timers["seeds"] = now
            try:
                engines = load_engines(self.engines_file or default_engines_file(self.db.path))
                logging.info("Seed search (quick pass, crawl paused meanwhile)...")
                seed_session = self.session
                close_seed_session = False
                if self.tor_pool is not None:
                    # The primary instance may have been restarted since start.
                    seed_session = make_session(self._tor_port())
                    close_seed_session = True
                try:
                    summary = run_seeder(self.db, seed_session, engines, full=False,
                                         max_pages=1, delay=config.SEED_DELAY,
                                         state_path=state_path_for(self.db.path),
                                         stop=stop_event.wait)
                finally:
                    if close_seed_session:
                        seed_session.close()
                total = sum(s["new"] for s in summary.values())
                logging.info("Seed search done: %d new host(s) queued.", total)
                self.cache["empty_at"] = 0.0
                self.cache["at"] = 0.0  # pick the new seeds up right away
            except Exception as e:  # never stop the crawl over the seeder
                logging.warning("Seed search skipped: %s", e)

    def _report_status(self):
        """One line per minute: where the crawl spends its time."""
        now = time.time()
        stall = now - self.stats["last_tick"]
        self.stats["longest_stall"] = max(self.stats["longest_stall"], stall)
        self.stats["last_tick"] = now
        elapsed = now - self.stats["last_log"]
        if elapsed < config.STATUS_EVERY:
            return
        logging.info(
            "status: %d/%d workers busy, %d light fetches queued, browser %d waiting%s, "
            "%.1f pages/min indexed, %d candidates cached, longest main-loop pause %.0fs, "
            "%d icons inline",
            self.stats["busy"], self.workers if self.executor else 1,
            max(0, len(self.pending_futures) - self.stats["busy"]),
            self.browser_jobs.qsize(), " (busy)" if self.in_browser else "",
            60 * self.stats["ok"] / elapsed, len(self.cache["rows"]), self.stats["longest_stall"],
            self.stats["icons_ok"])
        if self.tor_pool is not None:
            logging.info("tor: %d/%d managed instances healthy", self.tor_pool.healthy_count(),
                         len(self.tor_pool.instances))
        self.stats.update(ok=0, last_log=now, longest_stall=0.0)

    # ---------------------------------------------------- host bookkeeping

    def _probe_hosts(self) -> list[str]:
        return reference_hosts(self.db)

    def _browser_instance(self):
        """The Tor instance the (single) browser should use: primary if healthy."""
        pool = self.tor_pool
        if pool is None:
            return None
        if pool.primary is not None and pool.primary.healthy:
            return pool.primary
        return pool.pick("browser") or pool.primary

    def _browser_target(self, record: bool = False) -> tuple[int | None, dict]:
        """(SOCKS port, Tor control kwargs) of one consistent instance."""
        instance = self._browser_instance()
        if record and instance is not None:  # the page's own instance, for telemetry
            self.bstate["page_instance"] = instance
        if instance is None:
            control = control_port_for(self.tor_port)
            # The default control port is already tor_ok's default: only pass it
            # when the SOCKS port is not the system daemon's (then 0 = skip).
            return self.tor_port, ({} if control == config.TOR_CONTROL_PORT
                                   else {"control_port": control})
        return instance.socks_port, {"control_port": instance.control_port,
                                     "cookie_path": str(instance.cookie_path)}

    def _tor_port(self) -> int | None:
        """SOCKS port of the instance the browser and icon drainer should use."""
        return self._browser_target()[0]

    def _tor_ok(self) -> bool:
        if self.tor_pool is not None:
            return self.tor_pool.any_healthy()
        return tor_ok_light(self.session, self._probe_hosts,
                            control_port=control_port_for(self.tor_port))

    def _wait_for_tor(self) -> bool:
        if self.tor_pool is None:
            return wait_for_tor_light(self.session, deadline=self.deadline,
                                      references=self._probe_hosts,
                                      control_port=control_port_for(self.tor_port))
        wait = 30.0
        while not stop_event.is_set():
            if self.deadline is not None and time.time() >= self.deadline:
                return False
            if self.tor_pool.any_healthy():
                logging.info("A managed Tor instance is healthy again, resuming.")
                return True
            stop_event.wait(wait)
            wait = min(wait * 2, 300)
            logging.warning("No managed Tor instance is healthy, next check in %.0fs", wait)
        return False

    def _fail_host(self, host: str):
        self.db.mark_host_failure(host, time.time(), config.HOST_BACKOFF_BASE, config.HOST_BACKOFF_MAX)

    def _fail_captcha(self, host: str):
        self.db.mark_host_failure(host, time.time(), config.CAPTCHA_BACKOFF_BASE, config.CAPTCHA_BACKOFF_MAX)

    def _hold_host(self, host: str, seconds: float):
        until = time.time() + seconds
        self.held_until[host] = max(self.held_until.get(host, 0.0), until)
        self.db.delay_host(host, until)

    def _mark_failed(self, item, tag: str, detail) -> str:
        fid, _, _, _, _, page = item
        progress(tag, page, detail)
        self.db.set_state(fid, State.FAILED)
        return "done"

    def _readable_widget(self, fid, page, challenge, html, link_count, tier, recorded) -> bool:
        """A widget on a readable page: keep the detection, index the page anyway."""
        if not is_readable(html, link_count):
            return False
        if not recorded:
            self.db.record_captcha(fid, challenge.kind, challenge.signals, tier, self.run_id,
                                   context=context_of(html, challenge))
        progress(Tag.CAPTCHA, page, f"{challenge.kind}:readable")
        return True

    # ------------------------------------------------------- browser tier
    # Selenium runs in its own thread so a slow page (or a crash, a Tor check, a
    # challenge wait) never stalls the light workers. It only drives the
    # browser; every database write stays on the main thread.

    def _browser_restart_due(self) -> bool:
        """True when the current browser is old enough to restart proactively.

        A long-lived Chrome accumulates memory until the kernel's data rlimit
        (commonly 8 GiB) makes every renderer die: mmap fails, then the
        process traps, and Selenium reports "tab crashed" on every page. A
        periodic restart keeps the browser far below that limit."""
        return (self.bstate["pages"] >= config.BROWSER_RESTART_PAGES
                or time.time() - self.bstate["started"] >= config.BROWSER_RESTART_SECONDS)

    @staticmethod
    def _renderer_crash(e: Exception) -> bool:
        """The tab's renderer died while the browser process lives on."""
        return "tab crashed" in str(e).lower()

    def _browser_fetch(self, page: str) -> dict:
        instance = self._browser_instance()
        if instance is not None:
            self.bstate["page_instance"] = instance
        d = self.bstate["driver"]
        self.bstate["pages"] += 1
        if d is None or not driver_alive(d) or self._browser_restart_due():
            port, control = self._browser_target(record=True)
            d = self.bstate["driver"] = restart_after_crash(d, page, port, **control)
            self.bstate.update(pages=0, started=time.time(), crash_streak=0)
            if d is None:
                return {"kind": "fatal"}
        started = time.monotonic()
        try:
            drain_network_log(d)  # discard anything left from before
            d.get(page)
            WebDriverWait(d, 30).until(EC.presence_of_element_located((By.TAG_NAME, "body")))
        except Exception as e:
            if stop_event.is_set():
                return {"kind": "stopped"}
            if not driver_alive(d):
                port, control = self._browser_target(record=True)
                self.bstate["driver"] = restart_after_crash(d, page, port, **control)
                self.bstate.update(pages=0, started=time.time(), crash_streak=0)
                return {"kind": "crash" if self.bstate["driver"] else "fatal"}
            if self._renderer_crash(e):
                # Renderer died, browser lives: the page is requeued (up to
                # MAX_RETRIES per run) and the host is NOT blamed — a hostile
                # page can crash the renderer without the host being down.
                # Repeated crashes mean the browser itself is wedged (e.g. it
                # hit the data rlimit): restart it instead of failing pages.
                self.bstate["crash_streak"] += 1
                if self.bstate["crash_streak"] >= config.BROWSER_WEDGE_RESTART:
                    logging.warning("Renderer crashed %d times in a row on %s; "
                                    "restarting the browser", self.bstate["crash_streak"], page)
                    port, control = self._browser_target(record=True)
                    self.bstate["driver"] = restart_after_crash(d, page, port, **control)
                    self.bstate.update(pages=0, started=time.time(), crash_streak=0)
                    return {"kind": "crash" if self.bstate["driver"] else "fatal"}
                return {"kind": "crash"}
            reason = short_error(e)
            logging.debug("Full error for %s:\n%s", page, e)
            duration = time.monotonic() - started
            port, control = self._browser_target(record=True)
            if reason in config.TRANSIENT_REASONS and not tor_ok(d, **control):
                progress(Tag.NETFAIL, page, "tor-down", level=logging.WARNING)
                if not wait_for_tor(d, **control):
                    return {"kind": "fatal", "reason": reason, "duration": duration}
                return {"kind": "tor_down", "reason": reason, "duration": duration}
            return {"kind": "error", "reason": reason, "duration": duration}
        try:
            responses: list = []
            if self.detect_captchas:
                wait_for_js_challenge(d, page, responses=responses)
            current_url, title = d.current_url, d.title
            if (not current_url.startswith("chrome-error://")
                    and not is_crawlable_url(current_url)):
                # A hostile onion redirected the browser off the crawlable onion
                # network (clearnet, another port or scheme). The requests already
                # happened through Tor, but nothing of that page is parsed or stored.
                return {"kind": "off_onion", "url": current_url,
                        "duration": time.monotonic() - started}
            html = d.page_source
            responses += drain_network_log(d)
        except WebDriverException:
            if stop_event.is_set():
                return {"kind": "stopped"}
            port, control = self._browser_target(record=True)
            self.bstate["driver"] = restart_after_crash(d, page, port, **control)
            return {"kind": "crash" if self.bstate["driver"] else "fatal"}
        duration = time.monotonic() - started
        if current_url.startswith("chrome-error://"):
            return {"kind": "chrome_error", "duration": duration}
        # Static HTML plus the live DOM catches JS-injected, shadow-root and
        # same-origin iframe anchors. Tagged with provenance.
        links, _, anchors = parse_page_links(html, current_url)
        try:
            dom_links, dom_anchors = extract_dom_links(d, current_url)
            links.update(dom_links)
            for u, t in dom_anchors.items():
                anchors.setdefault(u, t)
        except Exception as e:
            logging.debug("DOM link extraction failed for %s: %s", page, e)
        challenge = None
        if self.detect_captchas:
            challenge = detect_captcha(html) or detect_captcha_dom(d, current_url)
        return {"kind": "ok", "url": current_url, "title": title, "html": html,
                "responses": responses, "links": links, "anchors": anchors,
                "challenge": challenge, "duration": duration}

    def _browser_loop(self):
        while True:
            job = self.browser_jobs.get()
            if job is None:
                return
            item, captcha_recorded = job
            self.bstate.pop("page_instance", None)  # never inherit the previous page's telemetry
            driver = self.bstate.get("driver")
            if driver is not None:
                take_reload_request(driver)  # drop a stale reload flag from an earlier page
            try:
                if stop_event.is_set():
                    out: dict = {"kind": "stopped"}
                elif self.bstate["fatal"]:
                    out = {"kind": "fatal"}  # no restart attempts once the browser is gone
                else:
                    out = self._browser_fetch(item[-1])
            except Exception as e:  # never let the browser thread die silently
                logging.warning("Browser tier failed on %s: %s", item[-1], e)
                out = {"kind": "error", "reason": type(e).__name__, "duration": 0.0}
            if out["kind"] != "crash":
                self.bstate["crash_streak"] = 0  # a healthy page breaks the streak
            instance = self.bstate.get("page_instance")
            if instance is not None:
                out["tor_instance"] = instance.label
                out["tor_transport"] = instance.transport
            self.browser_results.put((item, captcha_recorded, out))

    def _send_to_browser(self, item, captcha_recorded: bool):
        if self.bstate["thread"] is None:
            thread = self.bstate["thread"] = threading.Thread(
                target=self._browser_loop, name="browser", daemon=True)
            thread.start()
        self.in_browser.add(item[2])
        self.active_hosts.add(item[2])
        self.browser_jobs.put((item, captcha_recorded))

    def _browser_busy(self) -> bool:
        return bool(self.in_browser)

    def _release(self, host: str):
        self.in_browser.discard(host)
        self.active_hosts.discard(host)

    def _handle_browser_results(self, block: float = 0.0):
        """Apply finished browser fetches (DB writes happen on the main thread)."""
        while True:
            try:
                item, captcha_recorded, out = (
                    self.browser_results.get(timeout=block) if block
                    else self.browser_results.get_nowait())
            except queue.Empty:
                return
            block = 0.0
            self._handle_browser(item, captcha_recorded, out)
            self._release(item[2])
            self._commit_soon()

    def _handle_browser(self, item, captcha_recorded: bool, out: dict):
        fid, scheme, host, path, depth, page = item
        kind = out["kind"]
        tor_instance = out.get("tor_instance")
        tor_transport = out.get("tor_transport")
        if kind in ("stopped", "fatal"):
            # Not a verdict on the page: kept pending for the next run, with no
            # line per page (a stop or a dead browser would print one per queued page).
            self.db.set_state(fid, State.PENDING)
            self.db.reset_browser_tried(fid)  # no browser verdict was reached
            if kind == "fatal" and not self.bstate["fatal"]:
                logging.error("The browser tier cannot reach Tor any more, stopping. "
                              "Pending URLs are kept.")
                self.bstate["fatal"] = True
            return
        if kind == "crash":
            self.crashes[fid] += 1
            if self.crashes[fid] >= config.MAX_RETRIES:
                self._mark_failed(item, "skipped", "browser-crash")
            else:
                self.db.set_state(fid, State.PENDING)
                self.db.reset_browser_tried(fid)  # allow the retry to use the browser again
            return
        if kind == "chrome_error":
            self._fail_host(host)
            self.db.record_fetch(fid, "browser", None, "chrome-error", time.time())
            self.db.log_attempt(self.run_id, fid, "browser", None, "chrome-error",
                                out.get("duration", 0.0),
                                tor_instance=tor_instance, tor_transport=tor_transport)
            self._mark_failed(item, "skipped", "chrome-error")
            return
        if kind == "off_onion":
            self.db.record_fetch(fid, "browser", None, "off-onion", time.time())
            self.db.log_attempt(self.run_id, fid, "browser", None, "off-onion",
                                out.get("duration", 0.0),
                                tor_instance=tor_instance, tor_transport=tor_transport)
            return self._mark_failed(item, "skipped", "off-onion")
        if kind in ("error", "tor_down"):
            reason = out.get("reason", "")
            self.db.record_fetch(fid, "browser", None, reason, time.time())
            self.db.log_attempt(self.run_id, fid, "browser", None, reason,
                                out.get("duration", 0.0),
                                tor_instance=tor_instance, tor_transport=tor_transport)
            if kind == "tor_down":
                progress(Tag.NETFAIL, page, "tor-down")
                self.db.set_state(fid, State.PENDING)  # Tor recovered: not counted as a retry
                self.db.reset_browser_tried(fid)
                return
            if reason in config.TRANSIENT_REASONS:
                failures = self.db.bump_retry(fid)
                if failures < config.MAX_RETRIES:
                    # Retry later without blocking anything: hold the host back.
                    progress(Tag.RETRY, page, f"{reason} {failures}/{config.MAX_RETRIES}")
                    self.db.set_state(fid, State.PENDING)
                    self.db.reset_browser_tried(fid)  # the retry may use the browser again
                    self.db.delay_host(host, time.time() + 30 * failures)
                    return
            self._fail_host(host)
            self._mark_failed(item, "NetFail" if reason in config.TRANSIENT_REASONS else "skipped",
                              reason)
            return
        html, links = out["html"], out["links"]
        status = response_status(out["responses"])
        challenge = out["challenge"]
        if challenge and self._readable_widget(fid, page, challenge, html, len(links),
                                               "browser", captcha_recorded):
            challenge = None
        if challenge:
            reason = f"captcha:{challenge.kind}"
            self.db.record_fetch(fid, "browser", status, reason, time.time())
            self.db.log_attempt(self.run_id, fid, "browser", status, reason, out["duration"],
                                tor_instance=tor_instance, tor_transport=tor_transport)
            self.db.mark_captcha(fid, challenge.kind, challenge.signals, "browser", self.run_id,
                                 context=context_of(html, challenge))
            self._fail_captcha(host)
            progress(Tag.CAPTCHA, page, f"{challenge.kind}:blocked")
            return
        if status is not None and status >= 400:
            # Same verdict as the light tier: an error page is not content, and
            # its links must not be queued as if the fetch had succeeded. The
            # host answered, so it is not backed off (the light tier does not
            # either); only a real connection failure blames the host.
            reason = f"HTTP {status}"
            self.db.record_fetch(fid, "browser", status, reason, time.time())
            self.db.log_attempt(self.run_id, fid, "browser", status, reason, out["duration"],
                                tor_instance=tor_instance, tor_transport=tor_transport)
            self._mark_failed(item, "skipped", reason)
            return
        self.db.record_fetch(fid, "browser", status, None, time.time())
        self.db.log_attempt(self.run_id, fid, "browser", status, None, out["duration"],
                            tor_instance=tor_instance, tor_transport=tor_transport)
        self._finish(item, PageData(out["url"], html, out["responses"],
                                    (out["title"] or "").strip() or None, "browser", links,
                                    out["anchors"]))

    # ------------------------------------------------------------ light pass

    def _finish(self, item, page_data: PageData):
        fid, scheme, host, path, depth, page = item
        self.crashes.pop(fid, None)  # a success ends the crash streak for this page
        if time.time() - self.budget["at"] > config.MIRROR_BUDGET_REFRESH:
            self.budget.update(sites=self.db.mirror_budget_sites(), at=time.time())
        queued = store_page(self.db, page_data, fid, depth, self.max_depth, self.quiet,
                            time.time(), max_per_pattern=self.max_per_pattern,
                            deep_skip=self.budget["sites"])
        # store_page can still reject the page (off-onion redirect, over-long path)
        # and mark it failed: only a stored page counts as fetched.
        if self.db.page_state(fid) != State.FAILED:
            self.fetched_per_host[host] += 1
            self.stats["ok"] += 1
        if queued:
            self.cache["empty_at"] = 0.0  # new work: the next selection may query again

    def _handle_light(self, item, fetched) -> str:
        """Process one light result: 'done', 'browser' (sent there) or 'abort'."""
        fid, scheme, host, path, depth, page = item
        page_data = None
        captcha_recorded = False  # one detection row per page fetch
        if self.use_light:
            light = fetched.result
            error = light_error_message(light)
            challenge = (detect_captcha(light.html)
                         if self.detect_captchas and light.html else None)
            if challenge and self._readable_widget(fid, page, challenge, light.html,
                                                   len(fetched.links), "light", False):
                captcha_recorded = True
                challenge = None
            if challenge:
                error = f"captcha:{challenge.kind}"
            self.db.record_fetch(fid, "light", light.status_code, error, time.time(),
                                 headers=light.headers)
            self.db.log_attempt(self.run_id, fid, "light", light.status_code, error,
                                light.duration, tor_instance=light.tor_instance,
                                tor_transport=light.tor_transport)
            if challenge and (not challenge.browser_can_clear or self.light_only):
                self.db.mark_captcha(fid, challenge.kind, challenge.signals, "light", self.run_id,
                                     context=context_of(light.html, challenge))
                self._fail_captcha(host)
                progress(Tag.CAPTCHA, page, f"{challenge.kind}:blocked")
                return "done"
            if light.blocked:
                return self._mark_failed(item, "skipped", "off-onion")
            tried = self.db.browser_tried(fid)
            if challenge is not None:
                if not self.light_only and challenge.browser_can_clear and not tried:
                    # Always escalate a challenge the browser could clear: storing
                    # the interstitial as a real page would lose the content.
                    progress(Tag.BROWSER, page, f"{challenge.kind} challenge",
                             level=logging.DEBUG)
                else:
                    # Already tried in the browser (or cannot clear it): never index it,
                    # and record the verdict so it does not loop across runs.
                    self.db.mark_captcha(fid, challenge.kind, challenge.signals, "light",
                                         self.run_id, context=context_of(light.html, challenge))
                    self._fail_captcha(host)
                    progress(Tag.CAPTCHA, page, f"{challenge.kind}:blocked")
                    return "done"
            elif not self.light_only and needs_browser(light, len(fetched.links),
                                                       browser_tried=tried):
                reason = light.error or ("truncated HTML" if light.truncated else "no static links")
                progress(Tag.BROWSER, page, reason, level=logging.DEBUG)
            elif light.error:
                # 404/410 or a second failure after the browser gave up.
                return self._light_failure(item, light)
            else:
                self.tor_ok_at = time.time()  # a live onion fetch proves Tor works
                page_data = PageData(light.final_url, light.html, light.responses,
                                     fetched.title, "light", fetched.links, fetched.anchors)
        if page_data is None:
            if self.light_only:
                # Defensive: the light pass always resolves pages in light-only
                # mode, so Selenium is never started.
                self.db.set_state(fid, State.FAILED)
                return "done"
            if self.browser_jobs.qsize() >= config.BROWSER_QUEUE_MAX:
                # The browser cannot keep up: retry this page later rather than
                # letting the queue (and its 'running' pages) grow without bound.
                self.db.set_state(fid, State.PENDING)
                self.db.delay_host(host, time.time() + config.BROWSER_QUEUE_RETRY)
                return "done"
            self.db.mark_browser_tried(fid)
            self._send_to_browser(item, captcha_recorded)
            return "browser"
        self._finish(item, page_data)
        return "done"

    def _light_failure(self, item, light) -> str:
        """Handle a light result that failed and is not being escalated."""
        # An internal worker error ("worker:...") is our bug, not the host's, so it
        # must not trigger host backoff.
        network = light.status_code is None and not light.error.startswith("worker:")
        if network:
            outcome = self._network_failure(item, light)
            if outcome is not None:
                return outcome
        return self._mark_failed(item, "NetFail" if network else "skipped", light.error)

    def _network_failure(self, item, light) -> str | None:
        """Network-level failure: verify Tor, then retry on a spaced schedule.

        Returns 'done' or 'abort' when the result is settled here, or None when the
        host must be backed off and the page failed by the caller.
        """
        fid, scheme, host, path, depth, page = item
        # Usually a dead host, but a local outage (captive portal, Tor restart)
        # looks identical: verify Tor before blaming the host.
        if light.error.startswith(Onion.PREFIX):
            self.tor_ok_at = time.time()  # a precise onion reply proves Tor works
        if light.error in config.ONION_PRIVATE_ERRORS:
            return self._mark_failed(item, "skipped", light.error)  # the service is up
        # A 0xF0 after a long wait may be Tor giving up on the descriptor lookup,
        # not proof that the service is gone. Fast 0xF0 keeps the definitive path.
        slow_offline = (light.error == Onion.OFFLINE
                        and light.duration >= config.SLOW_ONION_OFFLINE)
        if time.time() < self.outage_grace_until and not light.error.startswith(Onion.PREFIX):
            self.db.set_state(fid, State.PENDING)  # fetched while Tor was down
            return "done"
        if time.time() - self.tor_ok_at > config.TOR_RECHECK_INTERVAL:
            if not self._tor_ok():
                progress(Tag.NETFAIL, page, "tor-down", level=logging.WARNING)
                self.db.set_state(fid, State.PENDING)  # not counted as a failure
                self.db.commit()
                if not self._wait_for_tor():
                    logging.error("Tor did not recover, stopping. Pending URLs are kept.")
                    return "abort"
                self.tor_ok_at = time.time()
                # In-flight fetches may have failed during the outage but finish
                # after recovery: requeue them.
                self.outage_grace_until = self.tor_ok_at + config.LIGHT_CONNECT_TIMEOUT + config.LIGHT_TIMEOUT
                return "done"
            self.tor_ok_at = time.time()
        if light.error in config.NETWORK_ERRORS or slow_offline:
            # One timeout proves little on Tor: the circuit, the rendezvous or our
            # own Tor may be at fault, and most such hosts answer on a later try.
            failures = self.db.bump_retry(fid)
            if failures <= len(config.NETWORK_RETRY_DELAYS):
                delay = config.NETWORK_RETRY_DELAYS[failures - 1]
                detail = f"{light.error} slow" if slow_offline else light.error
                progress(Tag.RETRY, page, f"{detail} {failures}/{len(config.NETWORK_RETRY_DELAYS)}")
                self.db.set_state(fid, State.PENDING)
                self._hold_host(host, delay)
                return "done"
        self._fail_host(host)
        return None
