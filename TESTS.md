# Tests

Offline unit tests for DarkCrawl. The suite exercises the crawler, database, parsing/CAPTCHA logic, exports, triage, CLI, seed seeder, icons, the read-only web explorer, managed Tor diagnostics, and the documentation itself.

## Run

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt

.venv/bin/python -m unittest discover -s tests -v
```

Useful variants:

```bash
.venv/bin/python -m unittest tests.test_crawl -v      # one file
.venv/bin/python -m unittest tests.test_web.TestWebServer.test_api_endpoints -v
.venv/bin/ruff check darkcrawl tests
.venv/bin/mypy darkcrawl                               # baseline: 25 known errors
```

Current suite size: **284 tests** across 11 test modules (`tests/test_*.py`), plus shared fixtures in `tests/helpers.py`.

## Conventions and safety

- **Fully offline.** Tor, HTTP responses, Selenium/Chromium and Electrum are mocked or faked. No test contacts the network or the real Tor daemon.
- **Real HTTP server, fake data.** The web tests start a real `ThreadingHTTPServer` on an ephemeral loopback port (`127.0.0.1`) against a temporary SQLite database.
- **Temporary databases only.** Tests create temp DBs/directories (`tempfile.TemporaryDirectory`) and never write to a live crawl DB.
- **Shared fixtures (`tests/helpers.py`).** Synthetic v3 onion hosts (`HOST_A/B/C/D`), `seed()` for frontier rows, `FakeDriver` / `ErrorDriver` Selenium stand-ins, `FakeResponse` / `fake_fetch_factory()` for HTTP, `install_socket_guard()` to fail accidental network access, and small browser helpers.

## Coverage by module

| Module | Tests | Focus |
| --- | ---: | --- |
| `tests/test_captcha_parsing.py` | 38 | CAPTCHA/challenge detection, URL/path canonicalization, HTML/DOM parsing, fetch redirect safety, Tor probe, title cleanup. |
| `tests/test_cli.py` | 19 | `--config` loading/validation, progress/console output safety, CLI flags, retry windows, read-only stats/export paths. |
| `tests/test_crawl.py` | 40 | Crawl loop behavior: escalation, retries/backoff, Tor-down handling, CAPTCHA handling, browser thread isolation, sandbox args, frontier/link recording. |
| `tests/test_database.py` | 31 | SQLite schema/queries, frontier fairness/cooldown/backoff, retry windows, metadata/history, compaction, title history/cleanup, CAPTCHA contexts. |
| `tests/test_docs.py` | 11 | Documentation drift guard: CLI/web flags, categories/methods/timeouts, API routes, named tests, relative links, HISTORY doc list. |
| `tests/test_exports.py` | 13 | GEXF/GraphML/JSON/CSV/timeline/HTML exports, filtered graphs, community attributes, dynamic graph spells, file safety. |
| `tests/test_icons.py` | 37 | Icon candidate parsing, byte/signature/size acceptance, identicons, fetch/storage rules, CSAM/triage gating, lock/stop behavior. |
| `tests/test_seed_search.py` | 15 | Search-engine seeding, pagination/caps, resume state, cooldowns, engine-file validation, excerpt-skip rules. |
| `tests/test_tor.py` | 27 | Managed bridge config, transport probe, torrc generation, parallel pool/doctor startup, stall diagnostics, redaction, doctor report. |
| `tests/test_triage.py` | 27 | Categorization rules (incl. CSAM/manual labels), language/identifier extraction, operator/mirror/phishing clustering, watch/alerts/reports, wiki yield. |
| `tests/test_web.py` | 26 | Read-only explorer data layer, graph snapshot/search, API endpoints, CSRF/header guards, static serving, report/download, CSAM excerpt withholding. |

## Detailed map

### `tests/test_captcha_parsing.py` (38)
Low-level parsing and safety primitives.

- `TestCaptcha` (7): strong/weak CAPTCHA markers, DOM/widget detection, DOM-probe result handling, readability heuristic, proof-of-work prose false positive guard.
- `TestCaptchaContext` (3): form-context inference (`login`, `register`, mixed, unknown) and JSON context summaries.
- `TestUrls` (5): canonical path normalization, reserved escape preservation, templated path-pattern detection (numeric/hex/random/paging), seed URL validation.
- `TestParsing` (8): anchor/base-href/port extraction, meta-refresh/JS redirect extraction, link/title/lang/provenance extraction, SVG-title ignore, DOM/frame extraction, escalation policy, linear visible-text extraction.
- `TestBrowser` (1): malformed browser network-log entries are drained safely.
- `TestFetch` (3): clearnet redirects never requested, onion redirects followed, redirect loops stop.
- `TestTorProbe` (7): control-port probe, no-circuits means not ready, cookie-auth fallback, reference-host fallback to onion check, all-probes-fail path, no clearnet probing, reference hosts sampled from recent successes.
- `TestTitles` (4): unclosed title cap, keyword-stuffing collapse for matching, challenge/error/onion titles not stored, title normalization.

### `tests/test_cli.py` (19)
Command-line interface and operator-facing output.

- `TestSettingsFile` (5): config overrides reach consumers, invalid TOML/types/unknown/negative values rejected without partial changes, bad CLI config exits, shipped `config.toml` is valid, `config.example.toml` matches `config.TUNABLES`.
- `TestProgress` (5): tag-line format/detail limit, detail colouring, Ctrl-C does not log every queued page, terminal control characters stripped, browser error text kept short and URL-free.
- `TestCli` (9): stats/exports without crawl, stats is read-only, invalid target rejected, retry-failed window parsing, Tor port flag and session proxy, search-seed flag parsing, seed-standalone vs crawl intent, retry-failed window requeues only the selected window, Tor is prepared once and reused.

### `tests/test_crawl.py` (40)
`darkcrawl.crawler.Crawl` behavior and failure isolation.

- `TestCrawl` (39): 404 not escalated; HTTP error escalates once and records history; browser-tried prevents second escalation; network errors not escalated by default; `--retry-network-failures` keeps HTTP errors; network errors retried before failing; onion SOCKS error parsing; onion-offline fails at once; slow onion-offline retried instead of parked; private/unreachable not blamed; Tor-down requeues and stops; Tor recovery resumes; `--light-only` never starts browser; light CAPTCHA skips browser and backs off; readable widget pages indexed/flagged; unreadable challenge blocked; readable page after browser indexed/flagged; solvable PoW escalates/clears; browser CAPTCHA flagged; parallel light workers; worker exception isolated; light fetches continue during browser pass; browser thread does not block light fetches; transient browser failure requeues without sleeping; tab crash requeues without blaming host; repeated tab crashes restart browser; restart due by page budget/age; JS challenge wait; secure cookies replanted on HTTP onion; browser sandbox args; interrupted `running` rows requeued; cross-host redirect recorded; mirror budget respected; homepage excerpt stored; content/anchor recorded; pattern cap limits templated queue; query variants capped while plain paths not counted; commits batched.
- `TestCommitTiming` (1): pending batch committed while waiting.

### `tests/test_database.py` (31)
Database schema, invariants and maintenance.

- `TestDatabase` (24): existing page lookup writes nothing, scheme-specific directories, fairness rotates hosts, cooldown hides recent hosts, checkpoint/new indexes, host backoff, pending candidates prioritize homepages/diversity, mirror budget skip/reopen, refresh roots requeues hosts without excerpt, browser-tried/retry-failed, retry-failed window scope/backoff, fetch headers/metadata/stats/history, provenance/patterns, run row column order, indexed priority/done count, next pending batch/popular order, CAPTCHA state/history/retry, opening DB read-only and interrupted pages requeued, host edge count matches rows, link first-seen/anchor persistence, content fingerprint storage, clone clusters/min-bytes, host language selection, `seconds_until_pending` reflects backoff.
- `TestDatabaseOpen` (2): reopening a complete DB writes nothing; missing objects created.
- `TestCompaction` (2): dry-run changes nothing and apply removes redundancy; apply refuses while DB is locked.
- `TestTitleHistory` (1): only title changes recorded.
- `TestTitleCleanup` (1): stored bad titles cleaned by compaction.
- `TestCaptchaContexts` (1): contexts stored and summarized.

### `tests/test_docs.py` (11)
Guards against documentation drift.

- `TestDocumentedFlags` (3): README flags exist in CLI; every CLI flag documented; explorer README flags exist in server/CLI as applicable.
- `TestDocumentedValues` (3): TRIAGE categories listed; DATABASE category methods listed; connect-timeout values match config.
- `TestDocumentedRoutes` (1): every web server route is documented in `darkcrawl/web/README.md`.
- `TestDocumentedTests` (2): test names referenced by `SECURITY_ANALYSIS.md` exist; referenced test files exist.
- `TestRelativeLinks` (2): relative Markdown links resolve; `HISTORY.md` lists the main docs.

### `tests/test_exports.py` (13)
Export formats and export safety.

- `TestExports` (12): all exports produced, integer attributes are not `long`, filtered host-graph exports, streamed page export valid GEXF, community computation deterministic/sorted, analysis JSON/CSV, exports are not private files, clone/lang attributes and reports, host-graph viz attributes, dynamic export has spells/viz, CAPTCHA export/color, snapshot exports.

### `tests/test_icons.py` (37)
Icon extraction, validation, storage and crawl integration.

- `TestIconParsing` (3): link icons come before favicon and clearnet dropped; no icon link falls back to favicon; malformed HTML never raises.
- `TestAcceptance` (7): original bytes kept unchanged, multi-size ICO kept whole, GIF accepted, SVG/text refused, truncated image refused, size/pixel limits refuse before decoding, identicon deterministic/per host.
- `TestFetchIcon` (3): first working candidate wins; oversized download abandoned; candidates capped.
- `TestIconStorage` (7): flagged hosts never queued/shown, refresh drops images stored before flagging, refresh refuses without triage, refresh stores downloaded icons, hosts not cleared by triage not queued, inline drainer fetches one cleared batch only, inline drainer does nothing before triage.
- `TestIconRunControl` (9): hosts whose last fetch failed not queued; Ctrl-C stops run quickly.
- `TestIconLockWaits` (8): icon writes wait for a busy database.

### `tests/test_seed_search.py` (15)
Search-engine discovery/seeding.

- `TestSeeder` (9): letters seed new hosts parented to engine home, second run adds nothing, max pages caps fetches, max-new hard cap, state resume skips done letters, engine error stops query without hammering, Retry-After cools engine down, CAPTCHA page cools engine down, custom terms mode.
- `TestEngineFile` (5): loading engines populates no-excerpt hosts, clearnet/foreign hosts rejected, min query length filters letters, default engines file selection, packaged example file is valid.
- `TestExcerptSkip` (1): search-engine home gets no excerpt while other hosts do.

### `tests/test_triage.py` (27)
Classification, clustering, analyst workflow and wiki priority.

- `TestCategorize` (9): keyword/title/anchor/excerpt scoring; CSAM flag needs own text or two linkers; neighbour inference and unknown; redirector points to destination; CSAM title/hostname patterns; new category terms; manual labels override and survive retriage; clones share category; CLI `--categorize` does not crawl.
- `TestTriage` (7): language normalization, identifier extraction, operator clusters skip quoting sites, near-duplicates and phishing, subcommunities and names, triage run end-to-end, store_page records identifiers.
- `TestAnalystWatchReports` (7): multilingual terms/fuzzy titles, labels and metrics, watch alerts, triage history/alerts end-to-end, requeue watched roots, wallet scripthash/local Electrum lookup, case report.
- `TestWikiYield` (4): wiki titles boost yield, clone family votes once, flagged hosts get no score, wiki strategy orders by yield.

### `tests/test_tor.py` (27)
Managed Tor processes, bridge configuration and transport diagnostics.

- `TestBridgeConfig` (10): preference ordering and defaults, missing explicit file, no implicit file, unknown transports, duplicate labels, line/transport mismatch, duplicate bridges opt-in, bridge redaction, strict numeric settings, unknown settings and multi-line bridge lines rejected.
- `TestTransportProbe` (2): `CMETHOD` parsing from the PT protocol, missing binary reported without raising.
- `TestTorInstance` (4): generated torrc enables `ExtendedErrors`, `UseBridges`, the bridge, the circuit cap and no daemon/user directives; direct mode disables bridges; a failure names the stalled bootstrap phase; a restart discards the previous bootstrap log.
- `TestTorPool` (6): only healthy instances are picked and `None` when all are down; status snapshots contain no bridge secret; parallel startup keeps preference order and skips failing bridges; duplicate bridges run only when allowed; instance directories are unique and labels sanitised; startup is cancelled by the stop event.
- `TestDoctorRuns` (3): doctor candidates overlap in time and keep display order; ports stay reserved until released; a stalled candidate gets a concrete hint.
- `TestDoctorReport` (2): status/selection/problem formatting; an empty selection is a failure.

### `tests/test_web.py` (26)
Read-only web explorer and analyst API.

- `TestWebData` (13): host sort handles zero/missing values, hosts page caches order across pages, host summary background rebuild uses its own connection, series rebuild after request DB closed, graph cache skips unchanged rebuild, FTS query safety, FTS dork parsing, successions, graph caps allow large views, edges-among keeps heaviest, snapshot views, corrupt Tor status file handled, graph version follows triage changes.
- `TestWebServer` (12): API endpoints, manual tag round-trip, categories in API/graph, analyst writes need CSRF header, report download, identifier search/detail, global search, successors endpoint, rejects foreign Host header, static files and traversal protection, static assets have no inline styles, frontend escaping guards.
- `TestCsamExcerptWithheld` (1): flagged host excerpt withheld while normal excerpt served.

## Notes

- The suite is intended to run without Tor Browser, chromedriver, or a live crawler database.
- `tests/test_docs.py` is the guardrail for documentation/code drift (flags, routes, categories, named tests, and links). Update it when intentionally changing documented contracts.
- Some tests emit informational log lines (e.g. DB stats during export/report tests); pass/fail is determined by the unittest result.
