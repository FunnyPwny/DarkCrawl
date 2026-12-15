# DarkCrawl — history

This file records how the project started and where it stands. The origin story is the
author's account; the dates come from the files kept in the project.

## Origin

The project started as a personal curiosity. The first goal was to crawl the Tor
network (`.onion` sites), mainly because writing a recursive crawler was interesting.
At first the crawl was the point. Then the author kept pushing it further, and then
further again: from a script that followed links, to a database of what was found,
to triage, exports and a local explorer.

## Generations

| Generation | Where it lives | File dates | What it was |
| --- | --- | --- | --- |
| **v1** — `darkCrawl.py` | `archive/darkCrawl.py` (243 lines; not present in this working tree) | 19 Nov 2026 | Minimal version written without AI help. Selenium Wire browser, a small SQLite database (`wiki`, `directories`), recursive link following. |
| **v2** — `darkCrawl2.py` | `archive/darkCrawl2.py` (755 lines; not present in this working tree) | 23 Nov 2026 | Written with a little AI chat. Adds an HTML link parser, Tor Browser proxy (port 9150), signal handling for clean stops, graph export (NetworkX, GEXF/CSV), transient-error handling. Its test database and graph sit next to it in `archive/`. |
| **v3** — `darkcrawl/` package | this folder | from 25 Nov 2026 | Built with Claude. The v2 script became a package with a crawl loop, light and browser tiers, a schema, triage, operator clustering, an offline HTML report, and a read-only web explorer. `darkCrawl3.py` used to be a compatibility shim, but was removed in favour of `python -m darkcrawl`. |

## What each step added

- **v1 → v2:** a parser instead of brittle string matching, Tor Browser on port 9150, a
  clean way to stop mid-crawl, and graphs for Gephi.
- **v2 → v3:** a real frontier (pending, running, done, failed states), host fairness,
  retry and backoff rules for dead hosts, Tor congestion handling, CAPTCHA detection,
  the browser sandbox, exports in many formats, and a triage layer.
- **Later in v3:** the operator and mirror analysis, the explorer, watchlists and case
  reports, site icons, the compaction tool, and the refactors that split the code into
  modules.

## Where it is now (as of 10 December 2026)

- **Data:** about 60,000 sites, 12 million pages and 60 million links, held in one
  SQLite database of about 10 GB. About 4.5 million pages are still pending (last
  measured on 4 December).
- **Code:** a package of about 46 modules and 360 offline tests, with a security
  analysis (`docs/SECURITY_ANALYSIS.md`). `ruff` and `mypy` are clean.
- **Tor:** the system daemon, or managed bridge instances started by the crawler
  (`tor_manager.py`) from `tor_bridges.toml`; `--tor-check` reports which
  transports actually bootstrap.
- **Safety rules:** Tor only, no content stored beyond metadata and a short text
  excerpt, no icons or images from hosts flagged `csam_suspected`, read-only explorer
  with a write path only for analyst labels (including manual tags). Bridge lines
  stay in a 0600, git-ignored file and are never logged, stored or served; the
  browser sandbox masks `/etc/tor`.
- **Documentation:** `README.md` (usage), `docs/CONFIG.md` (every tunable),
  `docs/TOR.md` (daemon, bridges, diagnostics), `docs/CRAWLING.md` (selection,
  retries, what is recorded, browser sandbox), `docs/DATABASE.md` (schema),
  `docs/TRIAGE.md` (how categories are decided), `docs/SECURITY_ANALYSIS.md`
  (threats and mitigations), `darkcrawl/web/README.md` (explorer),
  `docs/BENCHMARK.md` (performance matrix), `docs/TESTS.md` (test map), and this
  file (provenance).

## 2026-12-01 — icons inline in the crawl

Site icons are no longer fetched only by a separate `--icons` process: a low-priority
drainer thread inside the crawl downloads a small batch every `ICON_INLINE_SECONDS`
(`--no-inline-icons` disables it; `--icons` stays as a backfill). Safety rule unchanged
and tightened: an icon is fetched only for a host the triage has already cleared, with
a per-host re-check right before the download, so `csam_suspected` hosts are never
fetched and stored images of newly flagged hosts are dropped.

## 2026-12-04 — documentation pass

- Re-synced `README.md`, `docs/DATABASE.md`, `docs/TRIAGE.md`, `docs/SECURITY_ANALYSIS.md` and
  `darkcrawl/web/README.md` with the code: the 125 s connect timeout, the inline icon
  drainer, the `gambling` category, manual tags, the current API routes, the
  `redirect`/`manual` category methods, and defaults versus the `config.toml` overrides.
- Restored the CAPTCHA refusal wording in `docs/SECURITY_ANALYSIS.md` §A7 (detection only:
  never solves, never fills or submits a form, never creates or reuses an account).
- Added `LICENSE` (MIT) and `tests/test_docs.py`, which fails the suite when a
  documented flag, category, method, API route, test name or relative link drifts.

## 2026-12-09 — managed Tor and bridge diagnostics (v3.3.0)

- **Managed Tor** (`tor_manager.py`): the crawler can now start its own Tor
  processes, each with its own `DataDirectory`, SOCKS port, control port and
  bridge, instead of depending on the system daemon. No root, no `/etc/tor`
  edits, no AppArmor friction. New flags: `--tor-mode {auto,external,managed}`,
  `--tor-config`, `--tor-instances`, `--tor-check`.
- **Bridge list**: `tor_bridges.toml` (template `tor_bridges.example.toml`,
  mode 0600, git-ignored) holds the bridge lines; duplicate lines are ignored
  unless `allow_duplicate_bridges = true`. Bridge lines are never logged, stored
  or served.
- **Transport diagnostics**: `--tor-check` asks the pluggable transport which of
  `obfs4`, `snowflake`, `meek_lite` and `webtunnel` it supports, bootstraps each
  bridge and reports `OK`/`FAIL`/`SKIP` with the stalled bootstrap phase and a
  one-line hint. Candidates run in parallel, so the check costs about one
  bootstrap timeout instead of one per bridge. Pool startup is parallel too.
- **Pool integration**: workers keep one session per thread and Tor instance,
  the browser follows a healthy instance, a background health loop restarts
  dead instances with backoff, and `tor_status.json` (no secrets) feeds a new
  `/api/tor` explorer endpoint and Fetch-health panel. `fetch_attempts` gained
  nullable `tor_instance`/`tor_transport` columns (in-place migration).
- **Defaults**: `MAX_DEPTH` is now 10 (the frontier stays finishable), a bridged
  pool uses `TOR_BRIDGE_PREFETCH = 3` per worker, and a slow `onion:offline`
  (>= 30 s) is retried as an HSDir timeout instead of parking a live host.
- **Shutdown**: Ctrl+C during a 1–2 minute Tor bootstrap now cancels within
  about half a second (exit 130) and stops every instance it started;
  `Database.close()` runs `PRAGMA optimize` instead of a full `ANALYZE`.
- **Review fixes**: linear `visible_text` (a hostile page could stall the crawl
  for minutes), spreadsheet-formula neutralisation in CSV exports, `/etc/tor`
  masked inside the browser sandbox, `SE_CHROMEDRIVER` can no longer bypass the
  sandbox, WAL-safe compaction backup, graph snapshot invalidated by triage
  changes, streamed search-index anchors, browser tier refuses off-onion main
  documents, control-port shortcut tied to the SOCKS port, cross-process
  `page_id` race, bounded caches, and a batch of smaller robustness fixes.
- **Tests**: 284 offline tests across 11 modules; `test_tor` covers bridge
  config validation, the PT probe, torrc generation, parallel startup and
  cancellation. `mypy` baseline is 25 known errors.

## 2026-12-10 — review hardening (v3.3.1)

- **URL identity**: canonicalisation is idempotent (path `;params` folded back
  in, control characters stay percent-encoded), and one crawlable-URL rule
  (v3 onion + the scheme's own default port) now governs links *and* redirects.
- **Crawl loop**: a browser-clearable challenge always escalates instead of
  being stored as a page, single-worker fetches are guarded like executor ones,
  `browser_tried` is cleared when a page is requeued, and the `--retry-*` flags
  lift the recrawl window so retried pages are not re-marked done.
- **Tor lifecycle**: schema migrations no longer block read-only opens (and a
  failed migration rolls back), managed instances get unique directories and
  sanitised labels, Ctrl+C cancels a bootstrap immediately, pool shutdown no
  longer races the health thread, and the control-port shortcut is tied to the
  SOCKS port.
- **Explorer**: `change_counter` triggers invalidate the graph on in-place page,
  title and frontier updates; memos are single-flight; caches and the evaluation
  scan are bounded; the "unknown" category filter matches triage's literal;
  IPv6, wildcard and port-0 binds work; identifiers survive a missing
  `wallet_info`; chunked/non-object POSTs are refused; the search index skips
  unchanged databases.
- **Parsing and exports**: SVG titles no longer claim the document title, CSV
  formula prefixes are neutralised, graph filters do not mutate their input,
  icons follow onion-only redirects and requeue changed candidates, and an
  oversized PGP packet is skipped instead of aborting the crawl.
- **Seeding and wallets**: quick and full seed passes keep separate cursors, an
  expired cooldown no longer aborts an engine, and Electrum replies are
  validated and committed incrementally.
- **Packaging**: `packages.find` ships every subpackage (including `exporters`)
  and the search-engine template is package data, so a non-editable
  `pip install .` works.
- **Language data**: the crawler stores the raw `<html lang=…>` declaration
  (cleaned, capped) and normalises only when reading, so collection never
  discards what a site declares. Older rows hold normalised values that cannot
  be un-normalised (raw HTML is never kept), so `--refresh-langs` requeues those
  homepages to recover the original declaration on the next fetch.
- **Docs and tests**: `docs/DATABASE.md`, `docs/SECURITY_ANALYSIS.md`, `README.md`,
  `docs/TESTS.md` and this file updated. 326 offline tests; `ruff` and `mypy` clean.

## 2026-12-11 — packaging, language fidelity, more hardening (v3.3.2)

- **Packaging**: `packages.find` now ships every subpackage (including
  `exporters`) and the search-engine template is package data, so a
  non-editable `pip install .` works (verified from a built wheel).
- **Language data**: the crawler stores the raw `<html lang=…>` declaration
  (cleaned, capped) and normalises only when reading; every 3-letter code is
  kept, `zxx`/`und`/`mul`/`mis` included. `--refresh-langs [N]` requeues
  homepages whose stored language predates this.
- **Identity rules**: canonical paths stay idempotent for `;params`, control
  escapes and a trailing empty `;`; one crawlable-URL rule (v3 onion, default
  port) governs links, browser redirects and icon fetches.
- **Crawl loop**: browser-rendered 4xx pages are not stored, a clearable
  challenge always escalates, a retry after a browser error can use the browser
  again, and refused pages no longer consume the `--max-per-host` budget.
- **Audit fixes**: seed links are capped before rows are created and per-mode
  cursors are separate; expired cooldowns do not abort a pass; the response
  cache is bounded by body bytes with clear-generation protection; redirect-hop
  cookies are attributed to the right hop; pages CSV streams; link existence
  checks are batched; schema migrations roll back on failure; managed Tor
  instance directories, ports and shutdown are race-free.
- **Final review**: read-only or write-locked databases open again (schema DDL
  is deferred like migrations); `--compact` handles `#`, `?` and `%` in paths;
  analyst writes are disabled when the explorer is bound off-loopback; only the
  final page URL counts as crawled; Bitcoin addresses are validated before an
  Electrum query; all XML exports strip invalid characters; every CSV export
  neutralises spreadsheet formulas; unclosed or corrupt memo entries rebuild
  correctly; and `--strategy wiki` works in the shared selector.
- **Docs and tests**: 348 offline tests; `ruff` and `mypy` clean.

## 2026-12-14 — benchmarking, direct Tor instances, query performance and hardening (v3.3.3)

- **Benchmarking**: `tools/bench.py` runs the full matrix (workers, prefetch,
  Tor instances/circuit caps, browser tier, inline icons, endurance) on fresh
  databases, samples CPU/PSS and Tor traffic, and writes `results.csv` plus a
  Markdown summary. Points that are unhealthy, forced or from another seed are
  never selected; `--resume`, `--quick` and `--dry-run` help long sessions.
- **Direct Tor instances**: `--tor-direct` starts several direct Tor processes
  (no bridges) with their own DataDirectory/SOCKS/control ports, so instance
  counts can be benchmarked on an unrestricted network;
  `TOR_MAX_CIRCUITS_PENDING` tunes each instance's circuit cap. The prefetch
  window stays `PREFETCH_PER_WORKER` for direct instances (it is only narrowed
  for bridged ones).
- **Identity and robustness**: canonical paths reach a fixed point (params,
  control characters, malformed escapes, trailing `;`, dot segments); one
  crawlable-URL rule governs links, browser redirects and icons; successions
  run in O(n log n) with a capped host list; browser responses only count for
  the final page URL; setup errors always shut down the executor and icon
  thread; an oversized PGP packet or a missing wallet table no longer aborts a
  crawl.
- **Database performance**: a partial covering index on
  `pages(content_hash, site_id, content_bytes)` removes the full 16M-page scan
  from clone/mirror detection; `site_stats()` and `host_langs()` are
  pre-aggregated (measured on the investigation database: both used to exceed
  60 s, now 23 s and 33 s); `wiki.last_attempt_id/last_attempt_ok` are kept by
  `log_attempt()` (in-place migration) so the icon queue and triage liveness
  read one row per host instead of regrouping 1.2M attempts (the icon queue
  took 1.7 s every 30 s during a crawl); frontier priority updates are batched.
- **Crawl correctness**: a browser-rendered HTTP 4xx no longer backs off the
  host (same verdict as the light tier); `requeue_stale()` falls back to
  `frontier.fetched_at` for finished pages without a `directories` row (redirect
  sources are recorded under their destination, so they were never recrawled);
  `page_state()` returns the state name it documents.
- **Analysis**: 64-hex (v5/v6) PGP fingerprints written in text are no longer
  truncated to a fabricated 40-hex id; a single generic title word ("market")
  is no longer a copy identity, which produced 0.9-confidence phishing flags
  between unrelated hosts.
- **Privacy and explorer**: `analyst.sqlite`, the seed-search state and
  compaction backups are mode 0600; CSAM-matched terms are withheld like the
  excerpt; the explorer sends `frame-ancestors 'none'` and `X-Frame-Options`;
  a failed search-index build removes its temp file; empty analysis CSVs keep
  their header; the GEXF export no longer copies the whole graph.
- **Smaller fixes**: an explicit `--color` mode wins over `FORCE_COLOR`; watch
  alert timestamps are UTC; `--search-seeds` gives a clear message instead of a
  traceback on Python 3.10; the networkx floor is 3.4 (the code uses the `edges`
  keyword).
- **Requirements and CI**: Python 3.11+ is required (3.10 is end-of-life;
  the tomllib fallbacks are gone) and the CI workflow runs on pushes to `main`
  and pull requests (tests on 3.11/3.13, pinned ruff and mypy).
- **Docs and tests**: README/DATABASE/
  TRIAGE/TESTS drift fixed (`PRAGMA optimize`, triage duration, index and
  column tables, test module list); `test_docs.py` now guards version
  consistency, `config.example.toml` against `config.TUNABLES` and the test
  module map. 373 offline tests across 12 modules; `ruff` and `mypy`
  (package + tools) clean.
