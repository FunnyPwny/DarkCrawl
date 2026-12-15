# DarkCrawl — crawler

Crawls v3 `.onion` sites over Tor, stores the graph in SQLite, and exports it for
Gephi / Maltego / Cytoscape or as a standalone HTML page. Each URL is first
fetched with plain `requests` through the SOCKS proxy; Selenium is started only
when the static fetch looks incomplete (request error, truncated body, or a
script-driven page with no static links).

A local read-only web explorer for browsing the data live ships in the same
package: `python -m darkcrawl.web`, then open <http://127.0.0.1:8420/> (dashboard,
host explorer, community graph drill-down, clones, languages). See
[darkcrawl/web/README.md](darkcrawl/web/README.md).

## Contents

- [Setup](#setup) · [Crawl](#crawl) · [Search-engine seeds](#search-engine-seeds)
- [Site icons](#site-icons) · [Triage](#triage-categories-operators-mirrors-phishing) · [Manual tags](#manual-tags) · [Export](#export)
- [Project layout](#project-layout) · [Tests](#tests)
- Deep dives: [Tor](docs/TOR.md) · [Crawling internals](docs/CRAWLING.md) · [Configuration](docs/CONFIG.md) · [Database](docs/DATABASE.md) · [Triage](docs/TRIAGE.md) · [Security](docs/SECURITY_ANALYSIS.md) · [Benchmark](docs/BENCHMARK.md) · [Tests](docs/TESTS.md)

## Setup

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
```

A Tor SOCKS proxy must be listening on `127.0.0.1:9050` (the system `tor`
daemon, enabled at boot). Tor Browser's port 9150 also works — select it with
`--tor-port 9150` or `DARKCRAWL_TOR_PORT=9150` — but then the crawl depends on
Tor Browser being connected.
Optional: `pip install -e .` to get a `darkcrawl` command;
this path is not exercised by the offline test suite. The package metadata allows
Python 3.11+ (3.10 is end-of-life and no longer supported).
The SQLite schema, frontier state machine and maintenance queries are documented
in [docs/DATABASE.md](docs/DATABASE.md); how communities, categories, clones and redirectors
are decided is in [docs/TRIAGE.md](docs/TRIAGE.md).

## Crawl

The code is the `darkcrawl` package. Run it as a module from this directory:

```bash
.venv/bin/python -m darkcrawl -t http://<56-char-onion>.onion/ --max-depth 2
```

At startup it prints a compact banner: version, database and settings file,
worker/tier/strategy limits, and the Tor mode and port. Managed Tor adds the
bridge source, the transports in use and the bridged fetch window; read-only
requests say so instead of pretending a crawl is starting.

Useful options:

| Flag | Meaning |
| --- | --- |
| `--no-light` | Skip the fast pass; use Selenium for every page. |
| `--light-only` | Never launch Selenium; use only the fast `requests` pass. Pages that would need a browser are stored as-is (or marked failed). Mutually exclusive with `--no-light`. |
| `--workers N` | Parallel light fetches. The browser runs in its own thread (one page at a time) and never blocks them. |
| `--browser-sandbox MODE` | `auto` (default): run the browser tier inside a bubblewrap sandbox when `bwrap` is installed; `on`: required; `off`: never. See *Browser sandbox* below. |
| `--host-cooldown S` | Minimum seconds between two requests to the same host (default 1). |
| `--tor-port N` | Local Tor SOCKS port (default 9050, system tor; Tor Browser uses 9150). Also via `DARKCRAWL_TOR_PORT`. |
| `--tor-mode MODE` | `auto` (default): use the daemon on `--tor-port` when healthy, else start managed instances; `external`: only the daemon; `managed`: only user-space Tor processes. |
| `--tor-config FILE` | Bridge TOML for managed Tor (default: `tor_bridges.toml` next to the database). See `tor_bridges.example.toml`. |
| `--tor-instances N` | Managed Tor processes to start; each needs a distinct bridge line (or `--tor-direct`). |
| `--tor-direct` | With managed Tor (or auto, where it forces managed), start direct Tor instances (no bridges) instead of reading `--tor-config`; useful to benchmark several Tor processes. |
| `--tor-check` | Probe the transports and bootstrap every configured bridge, print a report and exit. |
| `--max-per-host N` | Cap pages **stored** from one host per run (failures and challenges do not count). |
| `--max-per-pattern N` | Cap pages per templated path family like `/page/123` (default 50). |
| `--strategy NAME` | `shallow` (default), `site-first` (discover hosts), `popular`, or `wiki` (link lists and wiki/directory hosts first, by how many unfetched hosts they link to; needs `--categorize`). |
| `--retry-failed` | Requeue pages previously marked failed. |
| `--retry-failed-since WHEN` | Requeue only pages failed at/after this local time (`'YYYY-MM-DD HH:MM'`). Scoped outage recovery; pair with `--retry-failed-until` (default: now). |
| `--retry-captcha` | Requeue pages previously flagged as CAPTCHA challenges. |
| `--retry-network-failures` | Requeue pages marked failed after a network-level error (timeout, unreachable) and lift their hosts' backoff; HTTP errors stay failed. Run once after upgrading. |
| `--no-captcha-detection` | Disable challenge detection (if a site triggers false positives). |
| `--recrawl-days N` | Recrawl pages last seen more than N days ago (default 30). |
| `--stats` | Print database / graph summary to stdout. Read-only: pending URLs are not crawled. |
| `--compact` | One-time maintenance of an existing database: removes redundant path-pattern rows, drops the redundant `idx_pages_site` index, cleans stored titles that the current rules reject, then rebuilds the file. Dry run by default; `--compact --apply` keeps a backup first and refuses while a crawl holds the database. |
| `--icons` | Backfill: download the pending site icons into the database, after triage. Hosts flagged `csam_suspected` are never fetched. Needs Tor and a previous `--categorize`. `--icons-workers N` (default 4), `--icons-limit N`. Only hosts whose last fetch succeeded and that triage has cleared are fetched. Ctrl+C stops it within a few seconds; the rest stays pending. The crawl also fetches icons inline (see below); `--no-inline-icons` disables that. |
| `--config FILE` | Override the numeric tunables (timeouts, backoff, caps) from a TOML file. Unknown names, wrong types and negative values are refused. See [docs/CONFIG.md](docs/CONFIG.md) and `config.example.toml`. The local `config.toml` sets `HOST_BACKOFF_MAX=604800` (7 days), `MAX_PER_HOST=2000` and `MAX_DEPTH=10`. |
| `-t, --targets URL [URL …]` | Starting URLs. Optional when resuming pending pages from the database or when only exporting. |
| `--path DB` | Database file (default: `urls.sqlite` in this directory). |
| `--max-hours H` | Stop after H hours (0 = no time limit). |
| `-o, --output PATH` | Output file for `--report`. |
| `--color MODE` | Console colour: `auto` (default, only on a TTY), `always` or `never`; `NO_COLOR` / `FORCE_COLOR` also apply. |
| `-d, --debug` / `-q, --quiet` | Debug output / errors only. |

The schema is created/verified on open; pages left `running` by an interrupted
crawl are requeued automatically.

### Search-engine seeds

`--search-seeds` discovers new onions through **onion search engines** (onion
services only — the crawler never contacts the clearnet):

```bash
.venv/bin/python -m darkcrawl --search-seeds letters                # one-off: query a-z, then exit
.venv/bin/python -m darkcrawl --search-seeds letters --search-seeds-full   # paginate each letter
.venv/bin/python -m darkcrawl --search-seeds "markets, forums"     # custom queries
.venv/bin/python -m darkcrawl --search-seeds "intitle:market, wallet" # terms are sent verbatim,
                                                                             # so dork syntax works on engines that support it
.venv/bin/python -m darkcrawl --workers 40 --strategy shallow --max-depth 12 \
    --triage-every 6 --search-seeds letters --search-seeds-full             # seed once, then crawl
.venv/bin/python -m darkcrawl --workers 40 --search-seeds-every 6  # quick pass every 6 h while crawling
```

Each letter's result pages are walked up to `--search-seeds-max-pages` (default 10,
stopping early when a page yields no new onion), with `--search-seeds-max-new` new
hosts per query. Queries are spaced by `SEED_DELAY` in `config.py` (default 5 s;
there is no CLI flag for it), so an engine sees at most one request per 5 s
(≤ 12/min); engines are queried one after another, and each engine gets at most
26 × `--search-seeds-max-pages` requests per pass. An engine without
`page_url` falls back to `query + "&page={page}"`; if it ignores that, page 2
returns the same results, yields zero new onions, and the early-stop ends the
letter after one extra request. If an engine answers 429/503 (honouring
`Retry-After`), serves a challenge page, or fails 3 times, it is put in a cooldown
(persisted in the state file) and skipped for the rest of the pass — "try again
later" is respected, not hammered. Result pages are fetched **light-only and never
stored** (no pages, links or excerpt rows — the host graph is not polluted with
index edges). Every new onion is queued as a depth-0 seed whose **parent is the
engine's homepage**, so `--export-tree` shows where it came from; each engine's
homepage is stored as an ordinary page (and search engines never get a text
excerpt). Progress, cooldowns and a query audit log live in `<db>.seeds.json` next
to the database, so a stopped run resumes mid-alphabet. The engine list is
`search_engines.toml` next to the database, or `--search-engines FILE`; see
`search_engines.example.toml` for the format (`min_query_len`, `page_stride` for
offset-based pagination, …). Hosts flagged `csam_suspected` are never used as
engines.

### Crawl internals

The selection order, the retry and backoff rules, what is recorded and the
browser sandbox are in [docs/CRAWLING.md](docs/CRAWLING.md).

### Tor

External daemon settings, managed bridge instances, `--tor-check` and
troubleshooting are in [docs/TOR.md](docs/TOR.md).

## Site icons

During the crawl the homepage's `<link rel="icon">` addresses are recorded (text only). A low-priority drainer thread **in the same crawl process** then downloads a small batch of pending icons every `ICON_INLINE_SECONDS` (default 30 s, `--no-inline-icons` or `ICON_INLINE_SECONDS = 0` disables it) — one process does everything. `--icons` remains as a backfill command after `--categorize`. Downloads keep only accepted image types (PNG, GIF, ICO, JPEG; SVG is refused), check the size and pixel count before decoding, and store the original file unchanged. An icon is fetched only for a host the triage has **already cleared**: the queue includes only categorised, non-flagged hosts, and each host is re-checked right before its download, so a host flagged in the meantime is never fetched; any image stored before a flag is dropped. The explorer serves `/api/icon?domain=…`, which returns the stored icon or a generated identicon; reports embed the icon. Pillow is the one dependency added for this.

## Triage (categories, operators, mirrors, phishing)

```bash
# alias --categorize; a few minutes on a large database. Data-safe while crawling,
# but a write-lock conflict aborts the run: simply rerun it.
.venv/bin/python -m darkcrawl --triage
```

Besides the categories below, a triage run builds **mirror families** (identical
or near-identical sites, SimHash on homepage text), **operator clusters** (hosts
publishing the same Bitcoin/Monero/Ethereum/Tron address, PGP key, e-mail, XMPP,
Telegram or Session ID — extracted and checksum-verified while crawling) and
**phishing flags** (copies of well-linked sites, judged on wallet/PGP evidence).
Full rules: [docs/TRIAGE.md](docs/TRIAGE.md).

Useful companions (all local; see docs/TRIAGE.md §10–13):

| Flag | What it does |
| --- | --- |
| `--refresh-roots [N]` | Requeue the homepage of hosts crawled before excerpts / identifiers / redirects were recorded, most linked first. |
| `--refresh-langs [N]` | Requeue the homepage of hosts with a stored language so the raw `<html lang>` is collected again (old rows hold normalised values); N limits how many. |
| `--search-seeds WHAT` | Seed from onion search engines: `letters` (a-z) or comma-separated queries. Queues new onions as depth-0 seeds; result pages are light-only and not stored. |
| `--search-seeds-full` | Paginate each letter up to `--search-seeds-max-pages` (default: page 1 only). |
| `--search-seeds-max-pages N` / `--search-seeds-max-new N` | Result pages per query / new hosts per query (defaults 10 / 200). |
| `--search-seeds-every HOURS` | While crawling, run a quick seed pass (page 1 of each letter) every N hours. |
| `--search-engines FILE` | Engine list TOML (default: `search_engines.toml` next to the DB, else the packaged example). |
| `--triage-every HOURS` | While crawling, run the triage periodically (crawl pauses ~1–2 min). |
| `--watch KIND:VALUE` | Watch a `host`, `identifier`, `keyword` or `operator`; `--alerts` prints open alerts. |
| `--watch-recheck HOURS` | Re-fetch watched homepages this often while crawling (default 3). |
| `--report ONION [--report-scope operator] -o FILE` | Self-contained HTML case report with evidence, timestamps and a SHA-256 digest. |
| `--enrich-wallets 127.0.0.1:50001` | Bitcoin balance / history from a **local** Electrum server (electrs, Fulcrum). A remote server is refused unless `--allow-remote-electrum` is given (it learns which wallets you investigate). |
| `--analyst-db PATH` | Labels, watchlists and alerts (default: `analyst.sqlite` next to the database). |

Page selection is homepage-first and host-diverse, and mirror families are crawled
in depth through a single member (the rest get their homepage only).

Local, explainable keyword rules (English, Russian, French…, no external service)
score every host from its **title** (strongest; repeated words beyond three in a row are
ignored for matching, so keyword stuffing does not add up), its **homepage excerpt** (2 KB of
visible text kept per host in `host_text`, the only page text ever stored), the
**anchor text other hosts use for it**, and its **URL paths**. Linking to very many
onion hosts marks a link list; a homepage that only redirects to another host
(HTTP 3xx, meta refresh, JavaScript) marks a **redirector**, shown with the
category of its destination. Hosts with no usable text inherit their **clone
family's** label (byte-identical sites), then the majority of their **link
neighbours** (link lists and search engines do not vote).

Categories: marketplaces, drugs, carding/fraud, hacking/leaks, weapons,
counterfeit/documents, crypto/mixers, likely scams, gambling/betting, adult,
forums, link lists, search engines, hosting/services, files/open directories,
news/whistleblowing, and **suspected CSAM**. The latter is a flag for avoidance and reporting: it needs
the host's own text or CSAM wording from at least two different linking hosts,
is never inferred from neighbours, and the explorer never shows such a host's
excerpt. Results (category, confidence, method, matched terms) are in
`host_categories`, as a `category` attribute in every host-graph export, and in the
web explorer (Categories view, hosts filter, graph colouring). Excerpts fill in as
hosts are fetched or recrawled, so re-run `--categorize` from time to time.

### Manual tags

The host page in the explorer has a **tag** dropdown. Saving one writes a label
to `analyst.sqlite` (never the crawl database) and re-applies it on every later
`--triage` run, so it overrides the rule verdict; the stored row records
`method = "manual"`. A `skip` label is not a tag: it records "cannot tell" for
evaluation and keeps the rule verdict. The write is `POST /api/tag` with
`{"domain": "…", "category": "…"}` and the `X-DarkCrawl: 1` header;
`GET /api/tags` lists the current tags.

## Export

```bash
.venv/bin/python -m darkcrawl --stats \
    --export-gexf graph.gexf \
    --export-pages pages.gexf \
    --export-graphml graph.graphml \
    --export-json graph.json \
    --export-timeline timeline.csv \
    --export-pages-csv pages.csv \
    --export-dynamic dynamic.gexf \
    --export-html graph.html \
    --export-captchas captchas.csv \
    --export-maltego edges.csv \
    --export-tree tree.csv
```

| Output | Contents |
| --- | --- |
| `--export-gexf` | Host graph with Gephi-native size/colour, Louvain communities, and per-host `lang` / `clone_group` / `clone_size` attributes. |
| `--export-pages` | URL-level GEXF with link provenance on edges, streamed from the DB (no full in-memory graph). |
| `--export-graphml`, `--export-json` | Host graph in GraphML / node-link JSON. Integer attributes are declared as plain ints, so yEd imports them without warnings. |
| `--export-timeline` | Host edges with first/last seen timestamps. |
| `--export-dynamic` | Time-enabled GEXF 1.2: nodes/edges carry existence spells and the same colours/sizes as `--export-gexf`, so Gephi's timeline animates the network growing. |
| `--export-html` | Fully offline, self-contained SVG graph of the 1,000 largest hosts (heaviest 5,000 links) with zoom/pan, search, click-to-focus and hover details. Potential clones get a purple ring; hover shows language and clone group. Search a language code (e.g. `fr`) or the word `clone` to highlight matches. |
| `--export-captchas` | Detected challenges by site and type (also shown amber in the graph). |
| `--export-clones` | CSV of potential clone/mirror clusters: hosts serving byte-identical content (exact `content_hash`, non-trivial pages only). |
| `--export-langs` | CSV of the primary-language distribution across hosts. |
| `--export-analysis PATH` | Graph analysis. JSON: summary stats, top hubs by weighted PageRank, communities, bridges (articulation points), k-core, in-degree distribution. `*.csv`: one row per host with every metric, ready to import as a Gephi/yEd node table. |
| `--export-maltego`, `--export-tree` | CSV for Maltego / the discovery tree. |

**Smaller graphs for desktop tools.** The full host graph (tens of thousands of
hosts, millions of links) makes yEd run out of memory and Gephi crawl.
`--graph-top N` keeps the N largest hosts and `--graph-min-weight W` drops host
links backed by fewer than W page links (then hosts left unlinked); both apply to
`--export-gexf`, `--export-graphml`, `--export-json` and `--export-dynamic`, and
keep the full graph's community ids. The weight filter matters most, because the
largest hosts form a dense core:

```bash
.venv/bin/python -m darkcrawl --export-graphml outputs/yed.graphml \
    --graph-top 2000 --graph-min-weight 5     # ~2k hosts / ~30k links: fine in yEd
```

yEd's own memory cap is set in `~/yEd/yEd.vmoptions` (`-Xmx8g`).

To play `--export-dynamic` in Gephi: open the file, run a layout (e.g.
Fruchterman–Reingold), then enable the **Timeline** panel and press play. Nodes and
edges appear at the moment they were first discovered and persist, so playback shows
the network growing across crawl sessions. (A link's `seen_at` stores only its last
sighting, so elements persist rather than blink out after a zero-width instant.)

**Communities.** Every host-graph export, the analysis report and the web
explorer share one community assignment: Louvain on the undirected, link-weighted
host graph (igraph's C implementation; seconds on millions of links). Ids are
deterministic and sorted by size, so community 0 is always the largest; isolated
hosts get `-1` (unclustered).

**Clones & language.** A potential clone/mirror is a set of hosts serving
byte-identical content (same `pages.content_hash`); trivially small stub/error
pages are excluded. This is exact matching, so near-duplicates that differ by a
token or timestamp won't match. Language is each host's homepage `lang`, falling
back to its most frequent page language. Both rely on `content_hash`/`lang`, which
populate as pages are (re)crawled — historical pages gain them on their next crawl.
In Gephi, partition/colour by `clone_group` or `lang`; in the HTML viewer, clones
show a purple ring and both appear on hover and in search.

All exports are written atomically (temp file + rename), so an interrupted run
never leaves a half-written file. Add `--snapshot-dir DIR` to keep timestamped
copies of every export plus a `DIR/latest/` link directory.

## Project layout

```
crawler/
├── darkcrawl/            the package (python -m darkcrawl)
│   ├── urls.py           onion validation, canonical paths, templated patterns
│   ├── parsing.py        HTML/DOM/iframe link extraction with provenance
│   ├── fetch.py          lightweight requests pass
│   ├── browser.py        Selenium/Tor helpers and resource blocking
│   ├── db.py             Database = the store mixins below (docs/DATABASE.md)
│   ├── db_schema.py      schema, state codes, write-lock decorator
│   ├── db_core.py        connection, sites, host health, page bookkeeping
│   ├── db_frontier.py    crawl queue, page states, retries, CAPTCHA state, runs
│   ├── db_triage.py      categories, identifiers, clusters, flags, watch re-checks
│   ├── db_graph.py       link graph and export queries
│   ├── db_icons.py       site-icon storage, queue and flag filtering
│   ├── crawler.py        crawl loop (class Crawl), fairness, escalation, backoff
│   ├── captcha.py        challenge detection (light + live DOM)
│   ├── categorize.py     triage run: keyword/redirect/mirror/neighbour categories
│   ├── operators.py      wallet / PGP / contact extraction and operator clusters
│   ├── mirrors.py        SimHash mirror families and phishing detection
│   ├── watch.py          watchlist alerts (run by --triage)
│   ├── maintenance.py    --compact clean-up of an existing database
│   ├── analyst.py        analyst.sqlite: labels, tags, watchlists, alerts, metrics
│   ├── report.py         HTML case reports
│   ├── wallets.py        local Electrum wallet enrichment
│   ├── exporters/         graph files, tables, analysis, HTML viewer, stats
│   │   ├── common.py, graph.py   colours, atomic output, host/page graphs, communities
│   │   ├── graph_files.py        GEXF (static, dynamic), GraphML, JSON, page GEXF
│   │   ├── tables.py, analysis.py  CSV exports, graph analysis report
│   │   └── viewer.py, stats.py   offline HTML graph, --stats summary
│   ├── config.py         numeric tunables (timeouts, backoff, caps), --config loader
│   ├── codes.py          named constants: page states, progress tags, Tor errors
│   ├── runtime.py        stop event / signal handling
│   ├── seed_search.py    onion search-engine seeding (--search-seeds)
│   ├── search_engines.example.toml   engine list template
│   ├── tor_manager.py    managed Tor instances, bridge config, --tor-check doctor
│   ├── cli.py            argument parsing and main()
│   └── web/              read-only web explorer (python -m darkcrawl.web)
│       ├── server.py     stdlib HTTP server, routing, caching, security headers
│       ├── data.py       read-only Database subclass + explorer queries
│       ├── graph.py      background host-graph snapshot for the drill-down
│       ├── search.py     FTS5 index, dork parser and CSAM excerpt suppression
│       ├── static/       self-contained index.html / app.js / style.css / force-graph
│       └── README.md     explorer safety model, views and JSON API
├── tests/                offline unit tests, by area: test_crawl, test_database,
│                         test_captcha_parsing, test_exports, test_triage, test_cli,
│                         test_tor, test_web, test_docs, test_icons, test_seed_search,
│                         test_bench; shared fakes in helpers.py
├── tools/bench.py       automated benchmark matrix
├── outputs/              exported graphs / CSVs
├── urls.sqlite           the database
├── pyproject.toml, requirements.txt
├── config.example.toml, config.toml   tunable template / active overrides
├── tor_bridges.example.toml   bridge list template for managed Tor
├── LICENSE               MIT
└── README.md, docs/DATABASE.md, docs/TRIAGE.md, docs/SECURITY_ANALYSIS.md, HISTORY.md, docs/TESTS.md
```

## Benchmark

`tools/bench.py` runs the performance matrix automatically; see
[docs/BENCHMARK.md](docs/BENCHMARK.md).

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Tests are fully offline: Tor, HTTP responses and Selenium are mocked; the web
tests start a real server on an ephemeral loopback port against a temporary DB.
See [docs/TESTS.md](docs/TESTS.md) for the per-module test map and conventions.
`tests/test_docs.py` keeps the flag table, category list, API list and test names
in this documentation in sync with the code. Lint/type-check configs live in
`pyproject.toml`: run `ruff check darkcrawl tools tests` and `mypy darkcrawl tools` (the
project baseline is 0 known errors; `mypy .` also checks the tests and is not the
baseline). `E501` (line length) is deliberately not enforced — no formatter runs
here and most long lines are unsplittable literals.
