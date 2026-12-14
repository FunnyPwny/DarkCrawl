# DarkCrawl v3 database reference

Default file: `urls.sqlite` in this directory (`--path` overrides). The schema
lives in `db_schema.py`; the queries are split across `db_core.py`,
`db_frontier.py`, `db_triage.py`, `db_graph.py` and `db_icons.py`, composed into
`db.Database`. State transitions are driven by `crawler.py`.

This is a private, single-user database.

Schema changes are applied on open with `PRAGMA user_version` migrations
(`MIGRATIONS` in `db_schema.py`): an older database is upgraded in place, and
the upgrade is deferred (read-only access continues) when another process holds
the write lock or the file is read-only. Any column added to **any** table needs
a migration entry: `CREATE TABLE IF NOT EXISTS` never alters an existing table.

## Contents

- [Shape at a glance](#shape-at-a-glance) · [Enumerations](#enumerations) · [Tables](#tables)
- [Indexes and trigger](#indexes-and-trigger) · [Page lifecycle](#page-lifecycle)
- [How exports read the DB](#how-exports-read-the-db) · [Useful SQL](#useful-sql) · [Maintenance and backups](#maintenance-and-backups)

## Shape at a glance

```text
wiki (one row per .onion host)
 ├─ pages (host + scheme + canonical path) ──< frontier (one row per page)
 ├─ directories (last status per page identity)
 ├─ path_patterns (templated path families, capped per host)
 └─ host_icons (site icon: candidate URLs, stored image, status)
pages ──< links (directed, provenance-tagged; site ids denormalised)
crawl_runs ──< fetch_attempts (append-only attempt history)
            └─ captchas (append-only challenge history)
```

Identity rules:

- A host is `wiki.domain` (lowercase v3 `.onion` address).
- A page is `UNIQUE (site_id, scheme, path)`. `path` is canonicalised by
  `urls.canonical_path()`: tracking parameters removed, query keys sorted,
  duplicate/trailing slashes collapsed.
- `frontier.page_id` is a 1:1 foreign key to `pages.id`.
- `links` is keyed by the ordered pair `(src_page_id, dst_page_id)`; re-seeing a
  link updates `seen_at` and `kind`, and fills `anchor` when the new sighting has
  one. `first_seen` is set on insert and never overwritten.
- All timestamps (`*_at`, `detected_at`, `at`, `started_at`, `finished_at`) are
  Unix epoch seconds stored as `REAL`. `duration` values are elapsed seconds.

## Enumerations

### `frontier.state`

| Value | Name | Meaning |
|---:|---|---|
| 0 | `pending` | Eligible for selection (subject to cooldown/backoff). |
| 1 | `done` | Fetched and indexed successfully. |
| 2 | `failed` | Gave up after errors, or hit a terminal HTTP error / off-onion redirect. |
| 3 | `skipped` | Not fetched: per-host page cap (`--max-per-host`) reached, or mirror-family crawl budget (`last_error = 'mirror budget'`; re-opened by `--triage` when no longer budgeted). |
| 4 | `running` | Currently being fetched. Reset to `pending` at startup and on crawl exit. |
| 5 | `captcha` | Challenge detected; retriable with `--retry-captcha`. |

### Other coded values

| Field | Values |
|---|---|
| `pages.scheme`, `directories.scheme` | `0` = http, `1` = https |
| `links.kind` | `href` (static anchor), `text` (bare onion in HTML/script), `dom` (live DOM), `frame` (iframe), `redirect` (HTTP/browser redirect to another host, meta refresh, JS `location`) |
| `frontier.last_source`, `fetch_attempts.source`, `captchas.tier` | `light` (requests) or `browser` (Selenium) |
| `captchas.kind` | `recaptcha`, `hcaptcha`, `turnstile`, `cloudflare`, `anubis`, `text`, `generic` |

## Tables

### `wiki` — hosts

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Internal host id. |
| `domain` | TEXT UNIQUE NOT NULL | Lowercase v3 onion hostname. |
| `title` | TEXT | Homepage `<title>`, at most 200 characters. Stored as NULL when the page is a challenge page ("Making sure you're not a bot!", "Just a moment"), an error page ("502 Bad Gateway", "403", "Not Found"), a bare onion address, or when the response status is 4xx/5xx. Updated with `COALESCE`, so a later empty title never erases it. Every change is kept in `title_history`. |
| `first_discovered`, `last_seen` | REAL | First/last time the host appeared. |
| `last_fetched_at` | REAL | Last request *issued* to this host; drives `--host-cooldown` and host rotation. |
| `failures` | INTEGER | Consecutive failures; cleared to 0 on success. |
| `next_retry_at` | REAL | Earliest time the host may be selected again; NULL means no backoff. |
| `done_count` | INTEGER | Number of pages in state `done`; maintained by trigger `trg_frontier_done_count`. |
| `last_attempt_id`, `last_attempt_ok` | INTEGER | Latest fetch attempt across the host's pages (1 = succeeded, 0 = failed), maintained by `log_attempt()`. The icon queue and triage liveness read these instead of regrouping the whole `fetch_attempts` table. Added by an in-place migration on older databases. |

Backoff is `min(maximum, base * 2 ** (failures - 1))`. `config.py` defaults:
normal hosts 60 s → 86400 s, CAPTCHA hosts 300 s → 21600 s. The `config.toml` in
this tree overrides `HOST_BACKOFF_MAX` to 604800 (7 days), `MAX_PER_HOST` to 2000
and `MAX_DEPTH` to 10; `--config` accepts only `config.TUNABLES`.

### `pages` — canonical page identities

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Internal page id. |
| `site_id` | INTEGER FK → `wiki.id` | Host. |
| `scheme` | INTEGER | 0 = http, 1 = https. |
| `path` | TEXT | Canonical path, including sorted non-tracking query. |
| `content_hash` | TEXT | SHA-256 of the last fetched body. A fingerprint, **not** the body: detects page changes on recrawl and identical content (mirrors/clones) across hosts. |
| `content_bytes` | INTEGER | Size in bytes of the last fetched body. |
| `lang` | TEXT | Document language from `<html lang=…>`, raw and capped at 64 characters (normalised when analysed, see TRIAGE.md). |
| — | UNIQUE | `(site_id, scheme, path)`. |

### `directories` — last known status per page identity

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Internal id. |
| `site_id` | INTEGER FK → `wiki.id` | Host. |
| `scheme` | INTEGER | 0 = http, 1 = https. |
| `path` | TEXT | Same canonical path as `pages.path`. |
| `status_code` | INTEGER | Last HTTP status seen for that identity. |
| `discovered_at`, `last_crawled` | REAL | First/last time recorded by `record_path()`. |
| — | UNIQUE | `(site_id, scheme, path)`. |

`requeue_stale()` uses `last_crawled` to implement `--recrawl-days`.

### `frontier` — crawl work queue and last fetch result

| Column | Type | Notes |
|---|---|---|
| `page_id` | INTEGER PK/FK → `pages.id` | One frontier row per page. |
| `depth` | INTEGER | Discovery depth from the nearest seed. |
| `state` | INTEGER | See state table above; default 0 (`pending`). |
| `parent_page_id` | INTEGER FK → `pages.id` | Discovery parent; used by the tree export. |
| `retries` | INTEGER | Transient browser retries this page has consumed (`MAX_RETRIES` = 3). |
| `browser_tried` | INTEGER | 1 once Selenium has attempted the page; prevents paying for both tiers twice. |
| `last_status` | INTEGER | HTTP status of the last fetch, if known. |
| `last_source` | TEXT | `light` or `browser`. |
| `last_error` | TEXT | Short error reason, or `captcha:<kind>`. |
| `last_headers` | TEXT | JSON of a small header subset: Content-Type, Server, Last-Modified, ETag. |
| `fetched_at` | REAL | Timestamp of the last fetch attempt. |
| `priority` | INTEGER | Number of inlinks; recomputed from `links`, powers `--strategy popular`. |

### `links` — directed page graph

| Column | Type | Notes |
|---|---|---|
| `src_page_id`, `dst_page_id` | INTEGER FK → `pages.id` | Ordered link pair; primary key. |
| `src_site_id`, `dst_site_id` | INTEGER FK → `wiki.id` | Denormalised for cheap host-edge aggregation. |
| `seen_at` | REAL | Last time the link was observed. |
| `kind` | TEXT | Provenance: `href`, `text`, `dom`, `frame` or `redirect`; default `href`. |
| `anchor` | TEXT | The link's visible anchor text (whitespace collapsed, ≤200 chars), when known. Useful for categorising a target without fetching it. |
| `first_seen` | REAL | First time the link was observed; set on insert and never overwritten. Historical rows were backfilled from `seen_at`. |

Self-links are kept here but excluded from the exported host graph. `host_edges()`
uses `MIN(first_seen)` / `MAX(seen_at)`, so the timeline/dynamic exports reflect true
first observation for links seen since this field was added.

### `crawl_runs` — one row per invocation that crawled

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Run id, referenced by attempts and captchas. |
| `started_at` | REAL NOT NULL | Start time. |
| `finished_at` | REAL | NULL while running. |
| `targets` | TEXT | JSON array of seed URLs; `[]` when resuming pending URLs without new seeds. |
| `summary` | TEXT | JSON summary written by `finish_run()`. |

Read-only commands (`--stats`, exports) do not create a run row.

### `fetch_attempts` — append-only fetch history

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Attempt id. |
| `run_id` | INTEGER FK → `crawl_runs.id` | May be NULL for attempts outside a run. |
| `page_id` | INTEGER FK → `pages.id` | Page attempted. |
| `at` | REAL | Attempt timestamp. |
| `source` | TEXT | `light` or `browser`. |
| `status` | INTEGER | HTTP status, if known. |
| `error` | TEXT | Error reason, if any. |
| `duration` | REAL | Elapsed seconds for this tier. |
| `tor_instance` | TEXT | Managed Tor instance label (NULL for the external daemon). Added by an in-place migration on older databases. |
| `tor_transport` | TEXT | Bridge transport used (`obfs4`, `snowflake`, `meek_lite`, `webtunnel`, `direct`). |

Indexed by `(run_id)`, `(at)`, and `(page_id, id)` (the last serves per-page
attempt history and the one-time backfill of `wiki.last_attempt_*`).

### `change_counter` — explorer graph change detector

One row (`id = 1`, `version`). Triggers bump it when `pages` content metadata or
language changes, when a `wiki` title changes, and on every `frontier` state
transition (the same trigger keeps `wiki.done_count`). The read-only explorer
compares it with cheap `MAX(id)`/`MAX(rowid)` values to decide whether to rebuild
its graph snapshot; on a database that predates the table it simply falls back.

### `path_patterns` — templated path caps

| Column | Type | Notes |
|---|---|---|
| `site_id` | INTEGER FK → `wiki.id` | Host. |
| `pattern` | TEXT | Output of `urls.path_pattern()`; numeric segments, long hex digests, random base62 tokens (≥8 chars, mixed case + digit) and pagination suffixes (`page-3` → `page-{id}`) become `{id}`. Only templated or query-carrying paths get a row: a plain path is its own pattern and can never reach the cap. |
| `count` | INTEGER | Number of *new* queued pages in this family. |
| — | PK | `(site_id, pattern)`. |

`--max-per-pattern` (default 50) stops queueing new pages once `count` reaches
the cap. Counts are incremented only for pages not already in the frontier.

### `captcha_contexts` — where each detected challenge sits

| Column | Type | Notes |
|---|---|---|
| `captcha_id` | INTEGER PK/FK → `captchas.id` | The detection. |
| `context` | TEXT | `login` or `registration` (a password form is on the page), or `challenge` (a challenge gate on a page with no form). Read from the page HTML; nothing is submitted. |

Detections recorded before this table existed have no context. `--export-captchas` shows
the contexts per site in its `contexts` column.

### `captchas` — append-only challenge detections

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | Detection id. |
| `page_id` | INTEGER FK → `pages.id` | Page that served the challenge. |
| `run_id` | INTEGER FK → `crawl_runs.id` | Run that detected it. |
| `kind` | TEXT | Detector kind, see enumeration above. |
| `signals` | INTEGER | Number of matching signals. |
| `tier` | TEXT | `light` or `browser`. |
| `detected_at` | REAL | Detection timestamp. |

A detection on a page that is readable anyway (a widget on a login/comment form,
see `captcha.is_readable`) is recorded here too, but the page is indexed normally
(`state = 1`) and the host gets no CAPTCHA backoff.

The current challenged state is `frontier.state = 5`; this table is the history
used by the CAPTCHA CSV export and host graph colouring.

### `title_history` — every change of a site's homepage title

| Column | Type | Notes |
|---|---|---|
| `site_id` | INTEGER FK → `wiki.id` | Host. |
| `title` | TEXT | The title as it was stored at that time. |
| `seen_at` | REAL | When it was first seen. PK `(site_id, seen_at)`. |

A row is written only when the title differs from the last one recorded for the host.

### `host_text` — homepage excerpt per host

| Column | Type | Notes |
|---|---|---|
| `site_id` | INTEGER PK/FK → `wiki.id` | Host. |
| `excerpt` | TEXT | First `EXCERPT_CHARS` (2,000) characters of visible text: no scripts, styles, `<head>` or markup. |
| `from_root` | INTEGER | 1 when taken from `/`; the homepage always replaces an excerpt taken from another page. |
| `fetched_at` | REAL | When the excerpt was taken. |

This is the only page text the database keeps (full bodies are never stored). It
fills in as hosts are fetched or recrawled; it feeds `--categorize`.

### `host_icons` — site icons (inline drainer during crawls, `--icons` backfill)

| Column | Type | Notes |
|---|---|---|
| `site_id` | INTEGER PK/FK → `wiki.id` | Host. |
| `candidates` | TEXT | JSON list of icon URLs: the homepage's `<link rel="icon">` addresses, then `/favicon.ico`. Onion addresses only. Recorded during the crawl; for hosts crawled earlier, `/favicon.ico` is queued. |
| `png` | BLOB | The image bytes, exactly as the site serves them (the column name predates keeping originals). Only with `status = 'ok'`. |
| `source` | TEXT | URL the image came from. |
| `sha256` | TEXT | SHA-256 of `png`. |
| `status` | TEXT | `pending` (not fetched yet), `ok` (image stored), `none` (no usable image: wrong type, too large, or unreachable), `excluded` (flagged host: any image was dropped). |
| `fetched_at` | REAL | When the status was set. |

The queue (`icon_queue`) contains only hosts whose latest fetch succeeded **and** that triage has already categorised as not flagged; each host is re-checked (`icon_host_cleared`) right before its download.

Rules:

- Icons are downloaded **inline by the crawl** (a low-priority drainer thread every
  `ICON_INLINE_SECONDS`, default 30 s) or by the `--icons` backfill after
  `--categorize`. Both paths use the same queue, skip hosts flagged
  `csam_suspected` and hosts whose last fetch failed, and re-check the flag per host.
- An image is accepted only if its signature is PNG, GIF, ICO or JPEG, it is at most
  `ICON_MAX_BYTES` (32 KB), and Pillow decodes it completely.
- `icon_png()` returns an image only when `status = 'ok'` and the host is not flagged.
  The explorer serves an identicon, generated on request and not stored, when there is
  no image.

### `host_yield` — crawl priority for `--strategy wiki`

| Column | Type | Notes |
|---|---|---|
| `site_id` | INTEGER PK/FK → `wiki.id` | Host. |
| `targets` | INTEGER | Distinct other hosts it links to that were never fetched successfully. |
| `score` | REAL | `targets`, multiplied by `WIKI_BOOST` for wiki-like hosts. 0 for a clone-family member other than its best member, and for flagged hosts (those have no row). |
| `updated_at` | REAL | When the triage wrote the row. |

Rewritten in full by each `--categorize` run. Used only by the `wiki` strategy; hosts without
a row score 0.

### `host_categories` — result of `--categorize`

| Column | Type | Notes |
|---|---|---|
| `site_id` | INTEGER PK/FK → `wiki.id` | Host. |
| `category` | TEXT | Key from `categorize.CATEGORIES` (`market`, `drugs`, `fraud`, …, `csam_suspected`, `unknown`). |
| `score` | REAL | Confidence 0–1 (share of the keyword evidence; lower for inferred labels). |
| `method` | TEXT | `rules` (keywords), `redirect` (redirector), `clone` (identical clone family), `neighbours` (link majority), `manual` (analyst tag) or `none`. |
| `secondary` | TEXT | Runner-up category when it is close. |
| `terms` | TEXT | JSON list of the strongest matched terms / reasons. |
| `updated_at` | REAL | Run timestamp. Each run replaces the whole table in one transaction; manual tags from `analyst.sqlite.labels` are re-applied afterwards. |

### `identifiers` — wallets, PGP keys and contacts published by a host

| Column | Type | Notes |
|---|---|---|
| `site_id` | INTEGER FK → `wiki.id` | Host. |
| `kind` | TEXT | `btc`, `xmr`, `eth`, `trx`, `pgp`, `email`, `xmpp`, `telegram`, `session`. |
| `value` | TEXT | Normalised value (checksummed addresses, upper-case PGP fingerprint, lower-case contacts). |
| `pages` | INTEGER | Number of indexed pages of the host that showed it. |
| `first_seen`, `last_seen` | REAL | — |
| — | PK | `(site_id, kind, value)`; index `idx_identifiers_value (kind, value)`. |

Filled by the crawler for every indexed page (`operators.extract_identifiers`).

### `host_clusters` — operator clusters and mirror families (from `--triage`)

| Column | Type | Notes |
|---|---|---|
| `site_id` | INTEGER FK → `wiki.id` | Host. |
| `kind` | TEXT | `operator` (shared identifiers) or `mirror` (identical / near-identical sites). |
| `cluster_id` | INTEGER | 0 = largest cluster of that kind. Only clusters of ≥ 2 hosts are stored. |

### `host_flags` — phishing and mirror flags (from `--triage`)

| Column | Type | Notes |
|---|---|---|
| `site_id` | INTEGER FK → `wiki.id` | The copy. |
| `flag` | TEXT | `phishing_suspected`, `copy_of` (unverified) or `mirror_of`. Note: `csam_suspected` is **not** a flag row — it is a `host_categories.category`, and every safety check (icon queue, search index, explorer, reports) reads `host_categories`. |
| `related_site_id` | INTEGER FK → `wiki.id` | The well-linked site it imitates or mirrors. |
| `detail` | TEXT | Human-readable reason. |
| `score` | REAL | 0.3–0.9, see TRIAGE.md §8. |
| `updated_at` | REAL | Run timestamp. |

### `wallet_info` — local Electrum enrichment (`--enrich-wallets`)

| Column | Type | Notes |
|---|---|---|
| `value` | TEXT PK | Bitcoin address (as in `identifiers.value`). |
| `confirmed_sat`, `unconfirmed_sat` | INTEGER | Balance in satoshis. |
| `tx_count` | INTEGER | Transactions in its history. |
| `first_height`, `last_height` | INTEGER | First / last confirmed block. |
| `checked_at` | REAL | Re-checked after 24 h. |

### `triage_runs`, `host_history` — one snapshot per `--triage` run

`triage_runs (id, at, summary JSON)`; `host_history (run_id, site_id, category,
operator, mirror, phishing_of, alive)` with `alive` = 1 if the host's latest fetch
attempt succeeded, 0 if it failed. Only the last 60 runs are kept.

### `analyst.sqlite` — the analyst's own data (separate file)

Next to the crawl database by default (`--analyst-db` overrides). The web
explorer may write here — and only here.

| Table | Contents |
|---|---|
| `labels (domain, category, predicted, labelled_at)` | Evaluation labels and manual category tags (`skip` = cannot tell: it keeps the rule verdict). The host page writes tags through `POST /api/tag`. |
| `watchlist (id, kind, value, note, created_at)` | `kind` ∈ host, identifier, keyword, operator. |
| `alerts (id, watch_id, kind, domain, detail, created_at, acknowledged_at)` | Generated by `--triage`; unique on (watch, kind, domain, detail). |

## Indexes and trigger

| Object | Purpose |
|---|---|
| `idx_frontier_pick (state, depth)` | Cheap shallow-first batch selection. |
| `idx_frontier_priority (state, priority)` | Cheap `--strategy popular` selection. |
| `idx_wiki_fetched (last_fetched_at)` | Host rotation / cooldown ordering. |
| `idx_links_sites (src_site_id, dst_site_id)` | Host graph aggregation. |
| `idx_links_dst (dst_page_id)` | Inlink count used for `frontier.priority`. |
| `idx_links_dst_site (dst_site_id, src_site_id)` | Inbound host links (explorer host page, `--stats` top hubs) without a full scan. |
| *(no separate index)* | Pages per host are served by the `UNIQUE(site_id, scheme, path)` index. |
| `idx_pages_content_hash (content_hash, site_id, content_bytes)` (partial) | Clone/mirror detection groups pages by content hash; the extra columns keep it index-only instead of scanning every page. |
| `idx_directories_crawled (last_crawled)` | Stale-page recrawl. |
| `idx_attempts_run (run_id)` | Attempts per run. |
| `idx_host_categories_category (category)` | Hosts per category (explorer filter). |
| `idx_attempts_at (at)` | Time-window scans of attempt history (web timeline, outage recovery). |
| `idx_attempts_page (page_id, id)` | Latest attempt per site (icon queue, health). |
| `idx_frontier_fetched (fetched_at)` | Time-window scans of the frontier (scoped retry, stale detection). |
| `idx_captchas_page (page_id)` | Challenge history per page. |
| `trg_frontier_done_count` | Keeps `wiki.done_count` in sync with every `frontier.state` change, and bumps `change_counter`. |
| `trg_change_pages`, `trg_change_wiki_title` | Bump `change_counter` on in-place page content/language or title updates. |

`done_count` is a denormalised counter, so bulk state updates are safe: SQLite
fires the trigger once per affected row. If you edit state with triggers
temporarily disabled, recompute `done_count` manually (see queries below).

## Page lifecycle

```text
seed / discovered link
        │  page_id() + add_frontier_many()
        ▼
     pending ──selected──► running ──success──► done
        │                     │
        │                     ├─ transient error, retries < 3 ──► pending
        │                     ├─ Tor down (either tier) ────────► pending (no retry)
        │                     ├─ terminal error / redirect ─────► failed
        │                     ├─ CAPTCHA, page unreadable ──────► captcha
        │                     ├─ CAPTCHA widget, page readable ─► done (detection logged)
        │                     └─ browser crash (< 3 this run) ──► pending
        ├─ per-host cap reached ────────────────────────────────► skipped
        └─ already crawled recently ────────────────────────────► done

crawl startup / exit after interrupt: running ──reset_running()──► pending
```

Details:

1. **Discovery.** Seeds and discovered links call `page_id()` then
   `add_frontier_many()`. New rows start `pending` with `priority` equal to the
   inlink count. Re-discovering a `done` page at a shallower depth resets it to
   `pending` and clears `retries` / `browser_tried`.
2. **Selection.** The crawler does not pick pages one at a time. `pending_candidates()`
   builds a host-diverse candidate list (up to 3,000 pages, at most 3 per host, homepages
   first) every 2 minutes or when it runs out, and workers take pages from it in order,
   skipping hosts still in `--host-cooldown` or in backoff. The order, the strategies
   (`shallow`, `site-first`, `popular`) and the rules that drop pages before fetching are
   described in the README, section *Crawl order*. The `wiki` strategy also orders by
   `host_yield.score`. The crawler marks each chosen page
   `running` and calls `touch_site()`. `next_pending_batch()` and `next_pending()` are
   kept in the database API; only the tests use them, the crawl loop does not.
3. **Light pass.** `record_fetch()` and `log_attempt()` store the result. A
   non-browser-clearable CAPTCHA goes to `captcha`; redirects off onion space,
   400/404/410 and unrecoverable errors go to `failed`; pages needing JavaScript
   or a full body escalate to the browser tier. Before blaming a host for a
   network-level error (no HTTP status), Tor is probed (`tor_ok_light`, at most
   once per `TOR_RECHECK_INTERVAL`): if Tor itself is down — captive portal,
   local outage — the page goes back to `pending` without counting a failure,
   and the crawl waits for recovery (`wait_for_tor_light`) instead of burning
   the frontier.
4. **Browser pass.** `mark_browser_tried()` is set once. Transient failures
   increment `retries` and return the page to `pending` (up to `MAX_RETRIES`);
   challenges go to `captcha`; successful loads go to `store_page()`.
5. **Indexing.** `store_page()` records document responses in `directories`,
   clears host backoff, inserts `links`, queues new child pages, then sets the
   source page `done`. `set_state("done")` also clears `retries`,
   `browser_tried` and `last_error`.
6. **Startup / shutdown.** `crawl()` calls `reset_running()` before selecting
   work, and its `finally` block does the same on exit. Nothing is lost: pending
   URLs stay for the next run. Opening the DB for `--stats` or exports does **not**
   write, so those commands work while a crawl holds the write lock.

`--retry-failed` and `--retry-captcha` move those states back to `pending` and
also clear the corresponding hosts' backoff; otherwise the pages would stay
hidden behind `next_retry_at`.

`--retry-failed-since 'YYYY-MM-DD HH:MM' [--retry-failed-until '…']`
(`retry_failed_between()`) is the scoped variant for outage recovery: only pages
whose `fetched_at` falls inside the window are requeued, and backoff is lifted
only for their hosts. Pages failed outside the window — genuinely dead onions —
stay `failed`. Example, recovering a captive-portal outage:

```bash
python -m darkcrawl --retry-failed-since '2026-11-25 21:15' \
                    --retry-failed-until '2026-11-26 08:00' --workers 20
```

## How exports read the DB

Exporters are read-only and use these helpers in `db.py`:

- `site_stats()` → per-host title, page count and max depth.
- `host_edges()` → host graph: link count plus first/last `seen_at`, self-links excluded.
- `page_nodes()` / `page_edges()` → page-level GEXF.
- `tree_edges()` → discovery tree.
- `captcha_sites()` → CAPTCHA CSV.
- `site_health()` / `captcha_site_counts()` → node colours in the host graph.

JSON and offline HTML use `networkx.node_link_data(G, edges="links")`, so the
payload key is `links` even on NetworkX versions that default to `edges`.

## Useful SQL

Run these with `sqlite3 urls.sqlite` or any SQLite client. Stop the crawl first
if you intend to write.

```sql
-- Frontier overview (what --stats reports)
SELECT state, COUNT(*) FROM frontier GROUP BY state;

-- Host health / active backoffs
SELECT domain, failures, datetime(next_retry_at, 'unixepoch') AS retry_at, done_count
FROM wiki
ORDER BY next_retry_at;

-- Pages needing attention (2 = failed, 5 = captcha)
SELECT w.domain, p.scheme, p.path, f.last_status, f.last_error,
       f.retries, f.last_source
FROM frontier f
JOIN pages p ON p.id = f.page_id
JOIN wiki w ON w.id = p.site_id
WHERE f.state IN (2, 5)
ORDER BY w.domain, p.path;

-- Attempt history for one page
SELECT a.at, a.source, a.status, a.error, a.duration
FROM fetch_attempts a
WHERE a.page_id = ?
ORDER BY a.at;

-- Most recent run
SELECT id, datetime(started_at, 'unixepoch') AS started,
       datetime(finished_at, 'unixepoch') AS finished, targets, summary
FROM crawl_runs
ORDER BY id DESC
LIMIT 1;

-- CAPTCHA detections by host and kind
SELECT w.domain, c.kind, c.tier, COUNT(*) AS detections
FROM captchas c
JOIN pages p ON p.id = c.page_id
JOIN wiki w ON w.id = p.site_id
GROUP BY w.domain, c.kind, c.tier
ORDER BY detections DESC;

-- Highest-priority pending pages
SELECT w.domain, p.path, f.priority, f.depth
FROM frontier f
JOIN pages p ON p.id = f.page_id
JOIN wiki w ON w.id = p.site_id
WHERE f.state = 0
ORDER BY f.priority DESC, f.depth
LIMIT 20;

-- Consistency checks: both should return 0 rows / 0
SELECT f.page_id FROM frontier f LEFT JOIN pages p ON p.id = f.page_id
WHERE p.id IS NULL;

SELECT w.domain, w.done_count,
       COUNT(CASE WHEN f.state = 1 THEN 1 END) AS actual_done
FROM wiki w
LEFT JOIN pages p ON p.site_id = w.id
LEFT JOIN frontier f ON f.page_id = p.id
GROUP BY w.id
HAVING w.done_count <> actual_done;
```

## Maintenance and backups

- `Database` opens with WAL mode, `synchronous=NORMAL`, a 5 s busy timeout and a
  64 MB page cache. The WAL is limited to 64 MB (`journal_size_limit`) and is truncated
  when the crawl goes idle. The crawler commits its results in batches (`COMMIT_BATCH`
  results or `COMMIT_SECONDS`, whichever comes first), and a pending batch is committed
  even while the crawler waits for Tor, so other writers are not locked out for long. The `-wal` and `-shm` sidecar files belong to the DB — keep
  them together until a clean close checkpoints WAL.
- `close()` runs `wal_checkpoint(TRUNCATE)` and `PRAGMA optimize` (which only runs
  `ANALYZE` when the planner would benefit). Always shut the crawler
  down cleanly (Ctrl-C) before copying files.
- Back up `analyst.sqlite` separately: it is small and holds the only irreplaceable
  analyst work (labels, manual tags, watchlists, alert acknowledgements). The crawl
  database can be rebuilt; this file cannot.
- Prefer an online backup over `cp` while a crawl is running:

  ```bash
  sqlite3 urls.sqlite ".backup 'urls.backup.sqlite'"
  # or: python -c "import sqlite3; sqlite3.connect('urls.sqlite').backup(sqlite3.connect('urls.backup.sqlite'))"
  ```

- `--compact` reports (dry run) and `--compact --apply` performs the one-time clean-up
  of an existing database: it removes redundant `path_patterns` rows, drops the
  `idx_pages_site` index, and clears or shortens stored titles that the current rules
  would reject (error, challenge and over-long titles), then rebuilds the file. It keeps a backup and refuses while a
  crawl holds the database.
- Check integrity after a crash or a manual edit:

  ```bash
  sqlite3 urls.sqlite 'PRAGMA integrity_check;'
  ```

- The Python layer enables `PRAGMA foreign_keys=ON`; the `sqlite3` CLI does not.
  Enable it yourself before manual writes:

  ```sql
  PRAGMA foreign_keys=ON;
  ```

- `--stats` and every `--export-*` flag are read-only. `--retry-failed`,
  `--retry-captcha` and an actual crawl do write. Do not edit the live DB while
  the crawler is running.
- `<db>.seeds.json` (next to the database) is the seed-search state: resume
  position per engine plus a bounded audit log of the queries sent. It is
  disposable — delete it to restart the a-z enumeration from `a`.
