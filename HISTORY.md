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

## Where it is now (as of 4 December 2026)

- **Data:** about 60,000 sites, 12 million pages and 60 million links, held in one
  SQLite database of about 10 GB. About 4.5 million pages are still pending.
- **Code:** a package of about 45 modules, with 240+ offline tests and a security
  analysis (`SECURITY_ANALYSIS.md`).
- **Safety rules:** Tor only, no content stored beyond metadata and a short text
  excerpt, no icons or images from hosts flagged `csam_suspected`, read-only explorer
  with a write path only for analyst labels (including manual tags).
- **Documentation:** `README.md` (usage), `DATABASE.md` (schema), `TRIAGE.md` (how
  categories are decided), `SECURITY_ANALYSIS.md` (threats and mitigations),
  `darkcrawl/web/README.md` (explorer), `TESTS.md` (test map), and this file (provenance).

## 2026-12-01 — icons inline in the crawl

Site icons are no longer fetched only by a separate `--icons` process: a low-priority
drainer thread inside the crawl downloads a small batch every `ICON_INLINE_SECONDS`
(`--no-inline-icons` disables it; `--icons` stays as a backfill). Safety rule unchanged
and tightened: an icon is fetched only for a host the triage has already cleared, with
a per-host re-check right before the download, so `csam_suspected` hosts are never
fetched and stored images of newly flagged hosts are dropped.

## 2026-12-04 — documentation pass

- Re-synced `README.md`, `DATABASE.md`, `TRIAGE.md`, `SECURITY_ANALYSIS.md` and
  `darkcrawl/web/README.md` with the code: the 125 s connect timeout, the inline icon
  drainer, the `gambling` category, manual tags, the current API routes, the
  `redirect`/`manual` category methods, and defaults versus the `config.toml` overrides.
- Restored the CAPTCHA refusal wording in `SECURITY_ANALYSIS.md` §A7 (detection only:
  never solves, never fills or submits a form, never creates or reuses an account).
- Added `LICENSE` (MIT) and `tests/test_docs.py`, which fails the suite when a
  documented flag, category, method, API route, test name or relative link drifts.

## 2026-12-09 — managed Tor, bridge diagnostics and a review pass (v3.3.0)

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
