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
.venv/bin/ruff check darkcrawl tools tests
.venv/bin/mypy darkcrawl tools                               # baseline: 0 known errors
```

Current suite size: **373 tests** across 12 test modules (`tests/test_*.py`), plus shared fixtures in `tests/helpers.py`.

## Conventions and safety

- **Fully offline.** Tor, HTTP responses, Selenium/Chromium and Electrum are mocked or faked. No test contacts the network or the real Tor daemon.
- **Real HTTP server, fake data.** The web tests start a real `ThreadingHTTPServer` on an ephemeral loopback port (`127.0.0.1`) against a temporary SQLite database.
- **Temporary databases only.** Tests create temp DBs/directories (`tempfile.TemporaryDirectory`) and never write to a live crawl DB.
- **Shared fixtures (`tests/helpers.py`).** Synthetic v3 onion hosts (`HOST_A/B/C/D`), `seed()` for frontier rows, `FakeDriver` / `ErrorDriver` Selenium stand-ins, `FakeResponse` / `fake_fetch_factory()` for HTTP, `install_socket_guard()` to fail accidental network access, and small browser helpers.

## Coverage by module

| Module | Tests | Focus |
| --- | ---: | --- |
| `tests/test_bench.py` | 10 | Benchmark matrix helpers: flags/config builders, winner selection, resume matching, argument validation. |
| `tests/test_captcha_parsing.py` | 44 | CAPTCHA/challenge detection, URL/path canonicalization, HTML/DOM parsing, fetch redirect safety, Tor probe, title cleanup. |
| `tests/test_cli.py` | 22 | `--config` loading/validation, progress/console output safety, CLI flags, retry windows, read-only stats/export paths. |
| `tests/test_crawl.py` | 43 | Crawl loop behavior: escalation, retries/backoff, Tor-down handling, CAPTCHA handling, browser thread isolation, sandbox args, frontier/link recording. |
| `tests/test_database.py` | 45 | SQLite schema/queries, frontier fairness/cooldown/backoff, retry windows, metadata/history, compaction, title history/cleanup, CAPTCHA contexts. |
| `tests/test_docs.py` | 15 | Documentation drift guard: CLI/web flags, categories/methods/timeouts, API routes, named tests, relative links, HISTORY doc list. |
| `tests/test_exports.py` | 16 | GEXF/GraphML/JSON/CSV/timeline/HTML exports, filtered graphs, community attributes, dynamic graph spells, file safety. |
| `tests/test_icons.py` | 46 | Icon candidate parsing, byte/signature/size acceptance, identicons, fetch/storage rules, CSAM/triage gating, lock/stop behavior. |
| `tests/test_seed_search.py` | 22 | Search-engine seeding, pagination/caps, resume state, cooldowns, engine-file validation, excerpt-skip rules. |
| `tests/test_tor.py` | 30 | Managed bridge config, transport probe, torrc generation, parallel pool/doctor startup, stall diagnostics, redaction, doctor report. |
| `tests/test_triage.py` | 34 | Categorization rules (incl. CSAM/manual labels), language/identifier extraction, operator/mirror/phishing clustering, watch/alerts/reports, wiki yield. |
| `tests/test_web.py` | 46 | Read-only explorer data layer, graph snapshot/search, API endpoints, CSRF/header guards, static serving, report/download, CSAM excerpt withholding. |

## Detailed map

### `tests/test_bench.py` (10)
`tools/bench.py` matrix logic, without Tor or a crawl.

- `TestBenchHelpers` (10): flags per tier/Tor mode, circuit cap only for managed, healthy-winner selection keeps the fallback and skips forced runs, resume compares seed/minutes/settings, positive argument validation, CSV round-trip, DB metrics (percentiles/errors/empty), Tor endpoint pid scoping, broken-run detection, winner seed/minutes filtering.

### `tests/test_captcha_parsing.py` (44)
Low-level parsing and safety primitives.

- `TestCaptcha` (8): strong/weak CAPTCHA markers, DOM/widget detection, DOM-probe result handling, readability heuristic, proof-of-work prose false positive guard.
- `TestCaptchaContext` (3): form-context inference (`login`, `register`, mixed, unknown) and JSON context summaries.
- `TestUrls` (8): canonical path normalization, reserved escape preservation, templated path-pattern detection (numeric/hex/random/paging), seed URL validation, only the scheme's own default port is accepted, canonicalisation is idempotent (including a random-token fuzz).
- `TestParsing` (7): anchor/base-href/port extraction, meta-refresh/JS redirect extraction, link/title/lang/provenance extraction, SVG-title ignore, DOM/frame extraction, escalation policy, linear visible-text extraction.
- `TestBrowser` (1): malformed browser network-log entries are drained safely.
- `TestFetch` (6): clearnet redirects never requested, onion redirects followed, redirect loops stop, a later failure reports the last URL, a wrong default port is not requested, a quoted charset label is honoured.
- `TestTorProbe` (7): control-port probe, no-circuits means not ready, cookie-auth fallback, reference-host fallback to onion check, all-probes-fail path, no clearnet probing, reference hosts sampled from recent successes.
- `TestTitles` (4): unclosed title cap, keyword-stuffing collapse for matching, challenge/error/onion titles not stored, title normalization.

### `tests/test_cli.py` (22)
Command-line interface and operator-facing output.

- `TestSettingsFile` (6): config overrides reach consumers, invalid TOML/types/unknown/negative values rejected without partial changes, bad CLI config exits, shipped `config.toml` is valid, `config.example.toml` matches `config.TUNABLES`, a SOCKS-port override refreshes the derived proxy URLs.
- `TestProgress` (6): tag-line format/detail limit, detail colouring, Ctrl-C does not log every queued page, terminal control characters stripped, browser error text kept short and URL-free, explicit colour mode wins over FORCE_COLOR.
- `TestCli` (10): stats/exports without crawl, stats is read-only, invalid target rejected, retry-failed window parsing, Tor port flag and session proxy, search-seed flag parsing, seed-standalone vs crawl intent, retry-failed window requeues only the selected window, Tor is prepared once and reused, a read-only request refuses a missing database.

### `tests/test_crawl.py` (43)
`darkcrawl.crawler.Crawl` behavior and failure isolation.

- `TestCrawl` (42): 404 not escalated; HTTP error escalates once and records history; browser-tried prevents second escalation; network errors not escalated by default; `--retry-network-failures` keeps HTTP errors; network errors retried before failing; onion SOCKS error parsing; onion-offline fails at once; slow onion-offline retried instead of parked; private/unreachable not blamed; Tor-down requeues and stops; Tor recovery resumes; `--light-only` never starts browser; light CAPTCHA skips browser and backs off; readable widget pages indexed/flagged; unreadable challenge blocked; readable page after browser indexed/flagged; solvable PoW escalates/clears; a clearable challenge with a link still escalates; browser CAPTCHA flagged; parallel light workers; worker exception isolated; light fetches continue during browser pass; browser thread does not block light fetches; transient browser failure requeues without sleeping; tab crash requeues without blaming host; repeated tab crashes restart browser; restart due by page budget/age; JS challenge wait; secure cookies replanted on HTTP onion; browser sandbox args; interrupted `running` rows requeued; cross-host redirect recorded; mirror budget respected; homepage excerpt stored; content/anchor recorded; pattern cap limits templated queue; query variants capped while plain paths not counted; commits batched; a wrong-port/scheme final page is rejected; a browser 4xx is not stored.
- `TestCommitTiming` (1): pending batch committed while waiting.

### `tests/test_database.py` (45)
Database schema, invariants and maintenance.

- `TestDatabase` (33): existing page lookup writes nothing, scheme-specific directories, fairness rotates hosts, cooldown hides recent hosts, checkpoint/new indexes, host backoff, pending candidates prioritize homepages/diversity, mirror budget skip/reopen, refresh roots requeues hosts without excerpt, browser-tried/retry-failed, retry-failed window scope/backoff, fetch headers/metadata/stats/history, provenance/patterns, run row column order, indexed priority/done count, next pending batch/popular order, CAPTCHA state/history/retry, opening DB read-only and interrupted pages requeued, host edge count matches rows, link first-seen/anchor persistence, content fingerprint storage, clone clusters/min-bytes, host language selection, `seconds_until_pending` reflects backoff, an empty network-retry list is a no-op, redirect provenance is not overwritten, refresh-langs requeues only hosts with a stored language, cap-skipped pages reopen, reset_running clears browser_tried, page-state names, stale redirect requeue fallback, latest attempt per host.
- `TestDatabaseOpen` (7): reopening a complete DB writes nothing; missing objects created; pending migrations add missing columns and stamp the version; a failed migration is rolled back; opening does not wait for a locked database; a read-only non-WAL database opens, a read-only database missing objects opens.
- `TestCompaction` (2): dry-run changes nothing and apply removes redundancy; apply refuses while DB is locked.
- `TestTitleHistory` (1): only title changes recorded.
- `TestTitleCleanup` (1): stored bad titles cleaned by compaction.
- `TestCaptchaContexts` (1): contexts stored and summarized.

### `tests/test_docs.py` (14)
Guards against documentation drift.

- `TestDocumentedFlags` (3): README flags exist in CLI; every CLI flag documented; explorer README flags exist in server/CLI as applicable.
- `TestDocumentedValues` (6): TRIAGE categories listed; DATABASE category methods listed; connect-timeout values match config, the version has one source, config.example.toml matches the tunables, every test module is mapped.
- `TestDocumentedRoutes` (1): every web server route is documented in `darkcrawl/web/README.md`.
- `TestDocumentedTests` (2): test names referenced by `SECURITY_ANALYSIS.md` exist; referenced test files exist.
- `TestRelativeLinks` (2): relative Markdown links resolve; `HISTORY.md` lists the main docs.

### `tests/test_exports.py` (16)
Export formats and export safety.

- `TestExports` (16): all exports produced, integer attributes are not `long`, filtered host-graph exports, streamed page export valid GEXF, community computation deterministic/sorted, analysis JSON/CSV, exports are not private files, clone/lang attributes and reports, host-graph viz attributes, dynamic export has spells/viz, CAPTCHA export/color, snapshot exports, filtering does not mutate the input graph, the HTML viewer focuses in view coordinates, an empty analysis CSV still has a header.

### `tests/test_icons.py` (46)
Icon extraction, validation, storage and crawl integration.

- `TestIconParsing` (4): link icons come before favicon and clearnet dropped; no icon link falls back to favicon; malformed HTML never raises.
- `TestAcceptance` (7): original bytes kept unchanged, multi-size ICO kept whole, GIF accepted, SVG/text refused, truncated image refused, size/pixel limits refuse before decoding, identicon deterministic/per host.
- `TestFetchIcon` (5): first working candidate wins; oversized download abandoned; candidates capped; an onion redirect is followed; a clearnet redirect or candidate is never requested.
- `TestIconStorage` (9): flagged hosts never queued/shown, refresh drops images stored before flagging, refresh refuses without triage, refresh stores downloaded icons, hosts not cleared by triage not queued, inline drainer fetches one cleared batch only, inline drainer does nothing before triage, changed candidates requeue a host, an unflagged host is queued again.
- `TestIconRunControl` (11): hosts whose last fetch failed not queued; Ctrl-C stops run quickly.
- `TestIconLockWaits` (10): icon writes wait for a busy database.

### `tests/test_seed_search.py` (22)
Search-engine discovery/seeding.

- `TestSeeder` (16): letters seed new hosts parented to engine home, second run adds nothing, max pages caps fetches, max-new hard cap, state resume skips done letters, engine error stops query without hammering, Retry-After cools engine down, CAPTCHA page cools engine down, custom terms mode, the quick pass does not advance the full cursor, path-style queries get a query-string pagination, an expired cooldown does not abort the pass, a network error keeps the page and stops the engine, a plain pass reads page 1 only, the audit log keeps the caller's alias across saves, the state file is private.
- `TestEngineFile` (5): loading engines populates no-excerpt hosts, clearnet/foreign hosts rejected, min query length filters letters, default engines file selection, packaged example file is valid.
- `TestExcerptSkip` (1): search-engine home gets no excerpt while other hosts do.

### `tests/test_triage.py` (34)
Classification, clustering, analyst workflow and wiki priority.

- `TestCategorize` (10): keyword/title/anchor/excerpt scoring; CSAM flag needs own text or two linkers; neighbour inference and unknown; redirector points to destination; CSAM title/hostname patterns; new category terms; manual labels override and survive retriage; clones share category; two CSAM anchors from one host still count as one linker; CLI `--categorize` does not crawl; one generic title word is not a copy identity.
- `TestTriage` (9): language normalization, identifier extraction, operator clusters skip quoting sites, near-duplicates and phishing, subcommunities and names, triage run end-to-end, store_page records identifiers, an oversized PGP packet is skipped, a 64-hex written fingerprint is kept whole.
- `TestAnalystWatchReports` (11): multilingual terms/fuzzy titles, labels and metrics, watch alerts, triage history/alerts end-to-end, requeue watched roots, wallet scripthash/local Electrum lookup, case report, unknown labels are not a metric category, watch upserts return the current id and base58 matching is case-sensitive, wallet amounts tolerate null/junk, the analyst DB is private.
- `TestWikiYield` (4): wiki titles boost yield, clone family votes once, flagged hosts get no score, wiki strategy orders by yield.

### `tests/test_tor.py` (30)
Managed Tor processes, bridge configuration and transport diagnostics.

- `TestBridgeConfig` (10): preference ordering and defaults, missing explicit file, no implicit file, unknown transports, duplicate labels, line/transport mismatch, duplicate bridges opt-in, bridge redaction, strict numeric settings, unknown settings and multi-line bridge lines rejected.
- `TestTransportProbe` (2): `CMETHOD` parsing from the PT protocol, missing binary reported without raising.
- `TestTorInstance` (5): generated torrc enables `ExtendedErrors`, `UseBridges`, the bridge, the circuit cap and no daemon/user directives; direct mode disables bridges; a failure names the stalled bootstrap phase; a restart discards the previous bootstrap log; clearing the process mid-check does not crash the health check.
- `TestTorPool` (7): only healthy instances are picked and `None` when all are down; status snapshots contain no bridge secret; parallel startup keeps preference order and skips failing bridges; duplicate bridges run only when allowed; instance directories are unique and labels sanitised; startup is cancelled by the stop event, a direct pool has one slot per instance.
- `TestDoctorRuns` (3): doctor candidates overlap in time and keep display order; ports stay reserved until released; a stalled candidate gets a concrete hint.
- `TestDoctorReport` (3): status/selection/problem formatting; an empty selection is a failure; a working direct probe does not satisfy a bridge check.

### `tests/test_web.py` (46)
Read-only web explorer and analyst API.

- `TestWebData` (28): host sort handles zero/missing values, hosts page caches order across pages, host summary background rebuild uses its own connection, series rebuild after request DB closed, graph cache skips unchanged rebuild, FTS query safety, FTS dork parsing, successions, graph caps allow large views, edges-among keeps heaviest, snapshot views, corrupt Tor status file handled, graph version follows triage changes, full onion addresses search the domain, cache keys do not collide after decoding, an attempt-less run is not ok, a missing host_text does not hide the category, frontier-only changes invalidate the graph, eval-next wraps around from a random start, concurrent memo misses compute once, in-place page updates invalidate the graph, the unknown category filter matches triage's literal, identifiers survive a missing wallet table, allowed Host names use the bound port, IPv6 and wildcard binds; the eval scan is bounded; host-detail identifiers survive a missing wallet table, an oversized response is not cached and a cached None is reused, clone data comes from one snapshot.
- `TestWebServer` (17): API endpoints, manual tag round-trip, categories in API/graph, analyst writes need CSRF header, report download, identifier search/detail, global search, successors endpoint, rejects foreign Host header, static files and traversal protection, static assets have no inline styles, frontend escaping guards, chunked POST framing refused, non-object JSON bodies rejected, search index names do not collide, response cache bounded by bytes, a clear during a compute wins.
- `TestCsamExcerptWithheld` (1): flagged host excerpt and matched terms withheld while a normal excerpt is served.

## Notes

- The suite is intended to run without Tor Browser, chromedriver, or a live crawler database.
- `tests/test_docs.py` is the guardrail for documentation/code drift (flags, routes, categories, named tests, and links). Update it when intentionally changing documented contracts.
- Some tests emit informational log lines (e.g. DB stats during export/report tests); pass/fail is determined by the unittest result.
