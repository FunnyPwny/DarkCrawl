# DarkCrawl web — local read-only explorer

A **local, read-only** website for browsing the crawl database: dashboard, host
explorer (search / filter / sort / paginate), host detail, a community graph
drill-down, activity / latency / health / CAPTCHA views, clone clusters and the
language distribution. **Data updates live** while a crawl runs.

It is part of the `darkcrawl` package and reads the same `urls.sqlite`; it never
writes to it.

## Run
From the `crawler/` directory:
```bash
.venv/bin/python -m darkcrawl.web          # or: darkcrawl-web (after pip install -e .)
# then open http://127.0.0.1:8420/
```
Options:
- `--path DB` — database to read (default: the project's `urls.sqlite`).
- `--port N` — port (default `8420`).
- `--host ADDR` — bind address (default `127.0.0.1`; a non-loopback value prints a warning).
- `--graph-refresh SECONDS` — how often the graph snapshot is rebuilt (default `600`).
- `--analyst-db PATH` — analyst data (default: `analyst.sqlite` next to `--path`).
- `--color MODE` — console colour (`auto` / `always` / `never`; also `NO_COLOR` / `FORCE_COLOR`).

Stop with `Ctrl+C`.

## Safety model (this is sensitive data)
- **Loopback only** by default, and requests whose `Host` header is not the
  loopback address are refused (`403`), which blocks DNS-rebinding attacks from
  web pages open in your browser.
- **Crawl DB strictly read-only**: opened `mode=ro` + `PRAGMA query_only=ON`. The only
  writes go to `analyst.sqlite` (labels and manual tags, watchlists, alert acknowledgements), through
  POST requests that must carry an `X-DarkCrawl` header, which a hostile page cannot add to a
  cross-site request (no CORS preflight is ever answered).
- **Self-contained frontend**: no CDNs, fonts, analytics or external requests,
  enforced by a strict `Content-Security-Policy` (`default-src 'self'`, no inline
  styles or scripts; only the vendored force-graph `<style>` blocks are allowed by hash).
- Crawled titles, anchor text, languages… are **HTML-escaped** (untrusted input).

## Performance model
- Each request opens its **own read-only connection**: WAL readers never block
  each other or the crawler, so one slow query cannot freeze the site. The server
  is a `ThreadingHTTPServer`.
- Whole-database answers (stats, hosts, charts) are **cached for a few seconds**
  (one computation per key, even with several tabs polling). The big host summary
  is **stale-while-revalidate**: after its TTL it is rebuilt in a background
  thread, so no request ever blocks on the rebuild (the first build after start
  is synchronous). It also reads `wiki.done_count` (trigger-maintained) instead of
  re-counting done pages, so the rebuild is a few single-table scans.
- Static assets (JS/CSS) are served with a short `Cache-Control` (5 min); only
  crawl data is `no-store`. The ~1.5 MB of graph libraries (force-graph, three.js,
  3d-force-graph) are **lazy-loaded** only when the Graph view is opened, so the
  initial page load stays light.
- **Global search** uses a full-text index (SQLite FTS5) in a separate, disposable file
  (`<db>.search.sqlite`, override with `--search-index`), rebuilt by a background thread
  every `--search-refresh` seconds (default 900; tens of seconds to a few minutes on
  the current ~60k-host / 12M-page database, because it also aggregates anchor text
  from the link table) and swapped in atomically. The crawl database is never written. Queries take a few milliseconds.
  The query box supports Google-dork-style field prefixes (one document per host):
  `intitle:` (title), `inurl:`/`site:` (domain), `intext:` (page excerpt),
  `inanchor:` (link anchor text), `id:` (published identifiers/wallets);
  plain words match any column, all terms are ANDed, the last as a prefix.
- The **host graph** is built by a background thread into an in-memory snapshot
  (compact int arrays; minutes and ~1 GB at 58k hosts / 3.2M host links, the size
  measured before the current database grew) and
  checked every `--graph-refresh` seconds — but a rebuild only happens when the
  database actually changed since the last build (cheap per-table aggregates,
  see `graph.db_version`; `PRAGMA data_version` is unreliable for WAL readers),
  so idle periods cost nothing. Graph requests only slice the snapshot
  (milliseconds). Until the first snapshot exists, graph endpoints answer
  `503` and the page shows "building…" and retries.
- `/api/hosts` filters/sorts/paginates the memoized host summary, but the
  **filtered+sorted list is cached per parameter set** (`data.hosts_page`), so
  flipping pages or changing the sort is a slice, not a re-sort of 58k rows;
  the cache is dropped automatically when the summary rebuilds.
- The graph views handle **up to 20k hosts / 100k edges** per view
  (`top`/`links` controls; server caps `GRAPH_MAX_TOP`/`GRAPH_MAX_LINKS`).
  Nodes are **not draggable** (dragging reheats the simulation — the lag source);
  sliced payloads are cached 10 s per (snapshot, query). To keep big views fast:
  edge selection uses a heap select instead of a full sort (`graph._edges_among`),
  per-link styles are precomputed once per hover state instead of being evaluated
  per edge per frame, layout ticks/alpha-decay scale down for large node counts,
  and the render loop pauses when idle and resumes on pointer input.

## Views

A sidebar groups the pages by task; the search box in the header searches everything.

| Group | Page | What it shows |
|---|---|---|
| | **Overview** | What needs attention (open alerts, new suspected phishing, sites that went offline / came back, new sites — click a number to see them), the collection in numbers, what the sites are (top categories), a crawler summary, and the full list of changes since the previous triage. |
| | **Search** (header) | One query across every site's address, title, homepage excerpt, the anchor text other sites use to link to it, and its identifiers. Every word must match (the last one as a prefix); case and accents are ignored. Results show the category, which fields matched and a snippet, plus matching accounts / keys / wallets. No text is shown for `csam_suspected` sites (their excerpt is not even indexed). |
| Investigate | **Sites** | Every site; filter by address or title, category, language, status (reachable / unreachable / behind a CAPTCHA); sort; click a row for the site page. |
| | Site page | Header (category, manual tag dropdown, reachable or not, operator cluster, watch buttons, case reports) and warnings (suspected CSAM, suspected phishing), then tabs: **Summary** (category and its evidence, excerpt, accounts & wallets, same operator, copies & mirrors), **Links** (redirects, links in / out, open in the graph), **Crawl** (pages, fetch attempts, CAPTCHAs), **History** (triage runs). |
| | **Graph** | Community drill-down (see below). |
| | **Accounts & wallets** | Search every account, key and wallet found on crawled pages (e-mail, XMPP, Telegram, Session, PGP, Bitcoin, Monero, Ethereum, Tron) — case, spaces and a leading `@` ignored, partial values accepted — and see the sites publishing each, their category, operator cluster and mirror family, wallet data, and whether it links independent operators. Each identifier has a **timeline** and a **"moved to a new site"** check (stops on one site, appears on another at least a day later; link lists ignored, mirrors counted once); the page lists all such moves. |
| | **Operators** | Clusters of sites publishing the same wallet / PGP key / contact (after `--triage`), with the shared identifiers and an operator report per cluster. |
| | **Copies & phishing** | Suspected phishing copies, unverified copies, mirrors of known sites, and byte-identical clones. |
| | **Watchlist & alerts** | Watched sites, operators, identifiers and keywords; alerts raised by each triage run (badge in the menu). |
| Classification | **Categories & languages** | Sites per category and how each was decided (keywords / redirect / clones / neighbours), and the language distribution. Click a row to list its sites. |
| | **Evaluate** | Label random sites (prediction hidden until you answer) to measure precision / recall per category, with 95% intervals. |
| Crawler | **Activity & runs** | Fetches over time (light vs browser, run bands), discovery velocity, growth, every run (click for its detail), top errors. |
| | **Fetch health** | Success rate and fetch duration over time, failing sites, active backoffs, duration distribution, slowest sites. |
| | **CAPTCHAs** | Detections over time by kind, totals, most-affected sites. |

Old addresses (`#/dashboard`, `#/hosts`, `#/latency`, `#/clones`, `#/langs`) still open the page that replaced them.

### Graph drill-down
1. **Communities** — one circle per Louvain community, named after its
   characteristic categories ("markets & fraud"; size = member count, edges =
   links between communities). Click one. Communities of 1,000+ hosts open as
   their **sub-communities** first (second Louvain pass), with a shortcut to their
   largest hosts.
2. **Community** — its largest hosts (100–5,000) and the heaviest links between
   them; colour by health, community, category or **first seen** (oldest indigo →
   newest yellow, ranked within the view); **show only one category**; filter weak links.
3. **Host** — a host (ringed) and its most strongly linked neighbours. Click a
   neighbour to move there; click the ringed host or right-click any host to open
   its detail page.

Markings: **red ring** = suspected phishing copy; **dashed ring** = member of an
operator cluster (same ring colour = hosts sharing a wallet, PGP key or contact);
**orange dashed arrow** = redirect (always shown, whatever the link filter).

**3D view:** the `3D view` button in the graph controls (or the `#/graph/3d`
link) re-renders the same data in 3D space — each host is a planet
(canvas-painted sprite: glow, shading, markings, the same rings), orbit with
drag, zoom with the wheel. It uses the vendored `three.min.js` (r149) +
`force-graph-3d.min.js` (1.73.2) — no CDN, allowed by `script-src 'self'`; the
bundle's two injected `<style>` blocks are allowed by hash in the CSP.
Drill-down, hover, search and colouring work as in 2D. Fully offline.

**Hover** a bubble to highlight it, its direct neighbours and their links (as in
Gephi); everything else fades. Bubbles never overlap and linked bubbles keep a
gap proportional to their size. The breadcrumb goes back up. Community ids are the same as in the GEXF / GraphML
exports and in `--export-analysis`.

## JSON API (read-only)
`/api/stats`, `/api/hosts?q=&lang=&clone=&state=&category=&sort=&dir=&page=&size=`,
`/api/host?domain=…`, `/api/clones`, `/api/langs`, `/api/runs`, `/api/activity`,
`/api/growth`, `/api/errors`, `/api/run?id=…`, `/api/latency`, `/api/health`,
`/api/captchas`, `/api/tor`, `/api/categories`, `/api/operators`, `/api/communities`, `/api/graph/status`,
`/api/graph/overview`, `/api/graph/community?id=&sub=&flat=&top=&minw=&links=`,
`/api/graph/host?domain=&top=&links=`, `/api/changes`, `/api/eval/next`, `/api/eval/metrics`,
`/api/watchlist`, `/api/alerts/count`, `/api/identifiers?q=&kind=&sort=&page=`, `/api/identifier?kind=&value=`, `/api/successors`, `/api/search?q=&category=&page=`,
`/api/icon?domain=…` (PNG: the stored icon, else a generated identicon), `/api/tags`,
`/report?host=&scope=` (download).
POST (header `X-DarkCrawl: 1`, JSON): `/api/eval/label`, `/api/watch/add`, `/api/watch/remove`,
`/api/alerts/ack`, `/api/tag` (`{"domain": "…", "category": "…"}`).

## Limitations
- Clone detection is exact content-hash matching; near-duplicates won't match.
- The snapshot lags the crawl by up to `--graph-refresh` seconds; the other views are live.
