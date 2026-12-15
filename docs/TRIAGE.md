# DarkCrawl data triage

How raw crawl data becomes the triage signals in the explorer and the exports:
the host graph, communities, categories, redirectors, mirror families, operator
clusters and phishing flags. Everything runs locally from `urls.sqlite`; nothing
contacts an external service. Line numbers in code links are approximate (the
function names are stable).

```text
crawl (crawler.py) ──► urls.sqlite ──► host graph ──► communities + sub-communities
   │  pages, links, statuses, titles,        │
   │  homepage excerpts, identifiers         └──► --triage (= --categorize)
   ▼                                                │  categories, mirror families,
 exports (GEXF / GraphML / JSON / analysis) ◄───────┤  operator clusters, phishing
                                                    └──► web explorer
```

Run the triage with `python -m darkcrawl --triage` (a few minutes on a
multi-million-link database). It is
data-safe while a crawl runs — each run replaces its tables in one transaction —
but it does not retry write-lock conflicts, so on a busy database it can abort
with "database is locked"; rerun it.

---

## 1. What the database knows about a host

| Signal | Table / column | Filled by |
|---|---|---|
| Title of the homepage | `wiki.title` | [`store_page`](../darkcrawl/crawler.py) |
| Homepage visible text, first 2,000 chars | `host_text.excerpt` | `store_page` → [`visible_text`](../darkcrawl/parsing.py) → [`set_host_text`](../darkcrawl/db_triage.py) |
| Wallets, PGP keys, contacts published | `identifiers` | `store_page` → [`extract_identifiers`](../darkcrawl/operators.py) |
| Pages, depth, fetch state, HTTP status | `pages`, `frontier`, `directories` | crawl loop |
| Content fingerprint (no body), language | `pages.content_hash`, `content_bytes`, `lang` | `store_page` |
| Links with **provenance** and anchor text | `links.kind`, `links.anchor` | [`parse_page_links`](../darkcrawl/parsing.py), DOM extraction, redirects |
| CAPTCHA detections | `captchas` | [`detect_captcha`](../darkcrawl/captcha.py) |
| Triage results | `host_categories`, `host_clusters`, `host_flags` | [`categorize`](../darkcrawl/categorize.py) |

`links.kind`: `href` (static anchor), `text` (bare onion address in HTML/script),
`dom` (live DOM), `frame` (iframe), `redirect` (§5). Full page bodies are never
stored; the excerpt is the only page text kept.

**Languages** are stored raw: the crawler keeps the `<html lang=…>` declaration
as the site wrote it (cleaned, capped at 64 characters) and never discards it at
collection time. Normalisation happens on read, for analysis
([`normalize_lang`](../darkcrawl/parsing.py)): case and `_`/`-` unified, region and
script dropped (`en-US`, `en_us`, `EN-en`, `en-GB` → `en`; `zh-Hant-TW`, `cmn` →
`zh`), common mistakes mapped (`us` → `en`, `jp` → `ja`), placeholders dropped
(`${lang}`, `eq-PZ`). Two-letter codes must be a known ISO 639-1 code.
**Three-letter codes are kept on purpose**, obscure ISO 639-3 ones included: a
niche language is itself a signal that can identify a peculiar site. `zxx`,
`und`, `mul` and `mis` are kept too — "no linguistic content", "undetermined",
"multiple languages" and "uncoded languages" describe the page rather than being
noise; filter them in a view if you only want natural languages. Older raw
values are normalised when read, so existing data merges without a recrawl.

---

## 2. The host graph

Built by [`build_host_graph`](../darkcrawl/exporters/graph.py) (exports) and
[`web.graph.Snapshot`](../darkcrawl/web/graph.py) (explorer; same rules, compact
arrays):

- **Node** = one `.onion` host. **Edge** A → B = some page of A links to a page of
  B (any kind, redirects included); **weight** = number of distinct page links.
  Links inside a host are ignored.
- **Size** ([`node_size`](../darkcrawl/exporters/common.py)):
  `8 + 4·ln(1 + pages + weighted degree)`.
- **Health colour** ([`node_color`](../darkcrawl/exporters/common.py)): green = pages
  fetched OK, red = failures dominate, amber = reachable but serving CAPTCHAs,
  grey = not fetched yet.
- Export node attributes: `community`, `community_name`, `subcommunity`,
  `subcommunity_name`, `category`, `operator`, `mirror_family`, `phishing_of`,
  `lang`, `clone_group`, … ([`_assign_triage`](../darkcrawl/exporters/graph.py)).
- [`filter_host_graph`](../darkcrawl/exporters/graph.py): `--graph-top N`,
  `--graph-min-weight W` for desktop tools.

---

## 3. Communities and sub-communities

**Question answered:** which hosts form densely interlinked groups (ecosystems,
link-list networks, mirror farms)?

[`compute_communities`](../darkcrawl/exporters/graph.py), Louvain modularity
optimisation (igraph `community_multilevel`, C implementation):

| Step | Detail |
|---|---|
| Graph | Undirected: A→B and B→A merged, weights summed. |
| Weight | Page-link count: heavy linking pulls harder than one mention. |
| Determinism | Fixed seed (42): same data, same communities. |
| Ids | Relabelled by size: **community 0 is always the largest**. |
| Singletons | Isolated hosts get `-1` ("unclustered"). |

**Sub-communities** ([`compute_subcommunities`](../darkcrawl/exporters/graph.py)).
Louvain has a resolution limit: link directories tie much of the dark web
together, so the top communities hold thousands of hosts (on this data the
largest has ~12,000). Every community of ≥ 1,000 hosts gets a second Louvain pass
on its own internal links, giving sub-communities `C.S` (e.g. `0.3`) with the
same rules. In the explorer a big community opens as its sub-communities first
("show its largest hosts directly" skips that level).

**Names** ([`group_name`](../darkcrawl/categorize.py)). Each community and
sub-community is named after the categories that characterise it, ranked by
**lift** = share in the group ÷ share over all hosts, among categories holding ≥
10% of the group's categorised hosts (top two, most frequent first). Without lift
everything would be called "markets", the most common category. A group where
**suspected CSAM** holds ≥ 20% always says so first.

**Reading it:** a community is a *structural* group, not a topic: a market, its
forum, its mirrors and the link lists advertising it usually land together. Ids
are stable for the same data but can change as the graph grows.

---

## 4. Categories

[`darkcrawl/categorize.py`](../darkcrawl/categorize.py): local keyword rules,
explainable, no machine learning.

### 4.1 Evidence and weights

Each host is scored against [`TERMS`](../darkcrawl/categorize.py) (regex stems:
English, Russian, Spanish, German, Portuguese, Italian, Chinese, some French;
Chinese terms are matched without a word boundary since it has no spaces) — [weights](../darkcrawl/categorize.py):

| Source | Weight | Cap | Why |
|---|---|---|---|
| Host's own `<title>` | ×3.0 | each term once | The site describing itself. Repeated words beyond three in a row are ignored, so stuffed titles count once; challenge, error and onion-only titles are not stored at all. |
| Homepage excerpt | ×1.0 | 2 hits per term | The site's own content. |
| Anchor text *other hosts* use for it | ×1.5 × min(linking hosts, 3) | 6 per term | How the rest of the dark web describes it; generic anchors ("here", "mirror", the address…) ignored. |
| Words in its URL paths | ×0.5 | 2 hits per term | `/product/cocaine-1g`, `/forum/…` |
| Words in the hostname itself | ×2.0 | 2 hits per term | A self-chosen name (`darkmarket…`) is stronger evidence than a path (`DOMAIN_WEIGHT`). |
| Links to ≥ 50 onion hosts | +4.0 `links` | — | Structure of a link list. |

### 4.2 Decision, in order of precedence

**Manual tags win.** A tag saved from the host page (`POST /api/tag`) is
re-applied after every run and replaces the result of the steps below
(`method = "manual"`). `skip` is not a category: it records "cannot tell" for
evaluation and keeps the rule verdict.

1. **Suspected CSAM** wins as soon as it scores ≥ 2.0 **and** the evidence is the
   host's own title / excerpt / paths, **or** CSAM wording in anchors from **at
   least two different linking hosts**. A flag for avoidance and reporting: never
   inferred from neighbours; the explorer hides the excerpt.
2. **Keywords** (`rules`): best category if it scores ≥ 2.0. Confidence = its
   share of all keyword evidence; a close runner-up (≥ 50%) becomes `secondary`.
3. **Redirectors** (`redirect`, §5) replace the keyword result (kept as
   `secondary`, replaced by the destination's category when known).
4. **Mirror families** (`clone`, §6): a host still without a category takes its
   family's majority category; confidence `0.8 × share`.
5. **Neighbours** (`neighbours`): majority of link neighbours (weighted by
   `log(1 + links)`), ≥ 2 voters, winner ≥ 60%; confidence `0.5 × share`. Link
   lists, search engines, redirectors and CSAM-flagged hosts do not vote.
6. Otherwise **unknown**.

### 4.3 Worked example

`Thrive Market - verified vendors and escrow`: title terms `market` 3.0,
`vendors` 3.0, `escrow` 3.0 (all *market*) = 9.0; anchors "Thrive market" from 4
hosts +4.5 → market 13.5 of 13.5 → **market, confidence 100%, rules**.

### 4.4 Categories

`csam_suspected`, `market`, `drugs`, `fraud`, `hacking`, `weapons`, `documents`,
`crypto`, `scam`, `gambling`, `adult`, `forum`, `links`, `search`, `services`,
`files`, `news`, `redirect`, `unknown` — labels and colours in
[`CATEGORIES`](../darkcrawl/categorize.py).

---

## 5. Redirectors

A host whose homepage only sends you elsewhere: HTTP 3xx, `<meta http-equiv=
"refresh" content="0; url=…">` or JavaScript `location = …`.

- **Recorded at crawl time** as `links.kind = redirect`: an HTTP / in-browser
  redirect to another host ([`store_page`](../darkcrawl/crawler.py)), or one
  declared in the page ([`meta_refresh_url`](../darkcrawl/parsing.py),
  [`JS_REDIRECT_RE`](../darkcrawl/parsing.py)). A `refresh` without URL is a
  reload, not a redirect.
- **Categorised** ([code](../darkcrawl/categorize.py)) as `redirect` when its
  root redirects to another host **and** its own excerpt is < 300 characters;
  `secondary` = destination's category ("redirector → marketplace").
- **History:** hosts whose root answered 3xx and that never served a 2xx
  ([`contentless_redirect_roots`](../darkcrawl/db_core.py)) are redirectors with an
  unknown target (confidence 0.6).

---

## 6. Mirror families (identical and near-identical sites)

[`mirror_families`](../darkcrawl/mirrors.py) joins hosts that

- serve a **byte-identical** page (same SHA-256, pages ≥ 512 bytes;
  [`clone_clusters`](../darkcrawl/db_graph.py)), or
- have a **near-identical homepage**: 64-bit [`simhash`](../darkcrawl/mirrors.py)
  over 3-word shingles of the excerpt (≥ 20 words), at most 3 differing bits.
  Candidates are found with 4 bands of 16 bits (two hashes within 3 bits always
  share a band); buckets of > 300 hosts are boilerplate and skipped.

Families are stored in `host_clusters` (`kind = 'mirror'`), feed category
inheritance (§4.2) and phishing detection (§8), and count as one entity when
judging how widely an identifier is shared (§7).

---

## 7. Operators (shared wallets, PGP keys, contacts)

**Question answered:** which sites are run by the same people?

**Extraction** ([`extract_identifiers`](../darkcrawl/operators.py)), on every
page indexed, from its visible text *and* markup (`href="mailto:…"`, `t.me/…`):

| Kind | Validation |
|---|---|
| Bitcoin | legacy base58check (version 0/5), bech32 / bech32m checksum |
| Monero | standard / sub-address / integrated length and alphabet |
| Ethereum, Tron | `0x` + 40 hex; Tron base58check (version 0x41) |
| PGP | **real fingerprint** computed from armored public-key blocks (v4 SHA-1, v5/v6 SHA-256; [`pgp_fingerprints`](../darkcrawl/operators.py), checked against `gpg`), plus fingerprints written after "fingerprint" |
| e-mail, XMPP | XMPP when the server is a known Jabber host or the address follows "jabber/xmpp/jid" |
| Telegram, Session | `t.me/…`, `tg://resolve`, 66-hex Session IDs |

Checksums matter: unchecked, random 34-character strings would create fake links.
A page with more than 50 identifiers is a directory and contributes none.

**Clustering** ([`operator_clusters`](../darkcrawl/operators.py)): hosts sharing
any identifier are joined (union-find). Two guards against misattribution:

- hosts that **quote other sites' identifiers** — link lists, forums, search
  engines, news, file archives ([`QUOTING_CATEGORIES`](../darkcrawl/operators.py)) —
  are shown but never join clusters;
- an identifier shared by more than 25 independent entities (mirror families
  count once) is a tutorial example or a famous donation address and is ignored.

Signal strength, strongest first ([`STRENGTH`](../darkcrawl/operators.py)): PGP
key > Monero ≈ Bitcoin > Ethereum ≈ Tron ≈ Session > XMPP ≈ Telegram > e-mail.

Identifiers fill in as pages are crawled (they were introduced after most of the
current data); re-run `--triage` to rebuild clusters.

**Identifiers panel** (explorer): search any account, key or wallet and list the
sites publishing it, with a plain-language verdict on whether it links
independent operators (single host / only mirrors of one site / only quoted by
link lists and the like / too widely shared / links N independent sites).

**Successor sites** ([`successions`](../darkcrawl/web/data.py)): when an identifier
stops being seen on one site and first appears on another at least a day later,
the new site is reported as a possible successor (old → new, with the gap). Link
lists and other quoting categories are ignored and a mirror family counts as one
site (earliest first seen, latest last seen). It relies on recrawls: an
identifier's `last_seen` only moves when its page is fetched again, so a site
that was simply not revisited can look "stopped". Treat it as a lead.

---

## 8. Phishing copies

[`phishing_flags`](../darkcrawl/mirrors.py) compares hosts carrying the same
title as a **well-linked reference**. Titles are compared fuzzily: case,
punctuation, emoji, word order, numbers/years and decoration words ("official",
"mirror", "verified", "v3", "link"…) are ignored, so "Torrez Market — Official
Mirror 2026" matches "torrez market" (≥ 10 distinct hosts linking to it). Generic
and error titles are ignored ([`normalize_title`](../darkcrawl/mirrors.py):
"Index of /", "Home", "502 Bad Gateway", "Privacy error"…), as are titles shared by
more than 60 hosts (templates, farms). Phishing kits copy everything except the
money and the keys, so operator evidence decides first:

| Compared with the reference, the copy… | Flag | Score |
|---|---|---|
| shares its PGP key or a wallet | `mirror_of` (official) | 0.9 |
| publishes a **different** wallet / PGP key | **`phishing_suspected`** | 0.9 |
| has near-identical content (§6) and ≤ 10% of its inbound links | **`phishing_suspected`** | 0.7 |
| only shares the title and has few inbound links | `copy_of` (unverified) | 0.5 |
| is well linked itself | `mirror_of` (unclear) | 0.3 |

`copy_of` is deliberately *not* called phishing: without wallet / key evidence a
copy cannot be told apart from the same operator running several shops (common
for gift-card and clone-card sellers). It upgrades automatically once identifiers
are collected. Results are in `host_flags`; the explorer shows them in the
Operators view, on the host page (both directions) and as red rings in the graph.

---

## 9. Other signals

| Signal | Rule | Code |
|---|---|---|
| **CAPTCHA** | Strong markers or ≥ 2 weak hints; a page readable anyway (≥ 500 visible chars, ≥ 3 onion links) is indexed and the detection only logged. | [`detect_captcha`](../darkcrawl/captcha.py), [`is_readable`](../darkcrawl/captcha.py) |
| **Language** | Homepage language, else the most frequent; normalised (§1). | [`host_langs`](../darkcrawl/db_graph.py) |
| **Health** | Done vs failed pages; failing hosts back off exponentially. | [`site_health`](../darkcrawl/db_frontier.py) |
| **Hubs / bridges** | Weighted PageRank, k-core, articulation points. | [`export_analysis`](../darkcrawl/exporters/analysis.py) |

---

## 10. Crawl scheduling

What the crawler fetches next matters as much as how it classifies.

- **Candidate cache**: the crawl takes pages from a host-diverse list of ~3,000
  pending pages, rebuilt every 2 minutes. The order and the rules are in the README,
  section *Crawl order*. Before the cache existed, the whole frontier was re-sorted
  after every fetch (> 1 s per page), which made page selection, not Tor, the bottleneck.
- **Homepages first**: every host's `/` is fetched before any deeper page: it
  carries the title, excerpt, identifiers and redirects the triage needs.
- **Mirror-family budget** ([code](../darkcrawl/categorize.py),
  [`apply_mirror_budget`](../darkcrawl/db_triage.py)): in each mirror family (§6) one
  member — most pages done, then most linked — is crawled in depth; the others
  only get their homepage. Their queued deep pages become `skipped` with
  `last_error = 'mirror budget'`, and are re-opened if a later triage no longer
  budgets the host. Links to them are still recorded.
- **Homepage refresh** (`--refresh-roots [N]`,
  [`refresh_roots`](../darkcrawl/db_triage.py)): requeue the `/` of hosts crawled
  before excerpts / identifiers / redirect links existed, most linked first.
- **Watched hosts** are re-fetched every `--watch-recheck` hours (default 3),
  backoff lifted ([`requeue_watched_roots`](../darkcrawl/db_triage.py)).
- **False "down" hosts** (measured 2026-11-30): one network error used to mark a
  page failed and its host red. Re-fetching a sample with a patient timeout found
  77% of `ConnectTimeout` hosts up (most connecting in < 25 s), 37% of
  `ConnectionError`, 27% of `ReadTimeout`. Cause: the local Tor's
  `MaxClientCircuitsPending` (32) was saturated by 20 workers. Now network errors
  are retried three times over ~14 h and `--retry-network-failures` repairs old
  verdicts (the automatic congestion throttling was later removed again: it
  misfired on crawls of dead hosts). With Tor's `ExtendedErrors`, an offline
  service (`onion:offline`, descriptor not found) is recognised at once instead of
  after ~14 h of retries, and a private one (`onion:auth-required`) is no longer
  counted as down.
- **Where the time goes**: measured on the live crawl before the browser thread,
  only 7.6 of 20 workers were busy on average: connection timeouts (7% of
  attempts, 45 s each) took a third of worker time, and the browser froze the
  main loop 23% of the time. The browser now has its own thread, the light
  connect timeout is 125 s (just above Tor's 120 s `SocksTimeout`, so Tor's
  verdict — including `onion:offline` — ends a dead host instead of four futile
  45 s attempts over ~14 h), and the queue holds 8 fetches per worker. The per-minute
  `status:` log line shows busy workers and main-loop pauses to verify it.

---

## 11. Measuring the triage

The explorer's **Evaluate** view shows a random host's evidence (title,
excerpt, inbound anchors, paths) with the prediction **hidden**, so it cannot
bias the answer; you pick its real category (or "can't tell"). Hosts predicted
as suspected CSAM are never shown. Labels go to `analyst.sqlite`.
[`evaluation_metrics`](../darkcrawl/analyst.py) then reports overall
accuracy, coverage, precision per predicted category and recall per true
category, each with a 95% Wilson interval, and the most common confusions. About
200 labels give usable intervals; label at random rather than picking hosts.

---

## 12. History, watchlists and alerts

- **History**: each triage run stores a snapshot (`triage_runs`, `host_history`:
  category, operator, mirror family, phishing target, up/down) — last 60 runs
  kept. The Watch view lists what changed since the previous run (new hosts, new
  phishing, offline / back online, category changes); the host page shows its
  timeline.
- **Watchlists** (`analyst.sqlite`, edited from the explorer or `--watch
  KIND:VALUE`): `host`, `identifier`, `keyword`, `operator`.
- **Alerts** ([`generate_alerts`](../darkcrawl/watch.py)), created by each triage
  run, de-duplicated:

| Watch | Alerts when |
|---|---|
| host | a new phishing / unverified copy of it, a new member of its mirror family or operator cluster, its category changes, it goes offline or comes back |
| identifier | a host publishes it |
| keyword | a host's title or excerpt contains it |
| operator | a host joins the same operator cluster |

Run the triage regularly (`--triage-every HOURS` while crawling, or a cron /
systemd timer); `--alerts` prints open alerts; the explorer shows a badge.

---

## 13. Case reports and wallet enrichment

- **Case report** ([`build_report`](../darkcrawl/report.py)): a self-contained
  HTML file (print it to PDF) for a host or its whole operator cluster — triage
  verdicts with their evidence, identifiers, operator, mirrors, phishing
  relations, redirects, links, pages with content hashes, fetch history, CAPTCHA
  history, alerts, all timestamped in UTC — ending with the SHA-256 of its body.
  The excerpt of a CSAM-flagged host is never included.
  `--report ONION [--report-scope operator] -o FILE`, or the buttons on the host
  page / Operators view.
- **Wallet enrichment** ([`enrich_wallets`](../darkcrawl/wallets.py)):
  `--enrich-wallets 127.0.0.1:50001` asks a **local** Electrum server (electrs,
  Fulcrum on your own Bitcoin node) for each Bitcoin address's balance,
  transaction count and first / last block (`wallet_info`), shown next to the
  identifier. Remote servers are refused unless `--allow-remote-electrum`: they
  would learn which wallets you investigate. Monero cannot be enriched (private
  chain); Ethereum / Tron would need their own indexers.

---

## 14. Known limitations and biases

- **Anchor spam**: keyword-stuffed links can skew a host; anchors are capped and
  need several linking hosts. Check the matched terms on the host page.
- **Clone farms**: thousands of identical hosts carry one label (e.g. the "Free
  Browsing For All!" family); judge them as one site in the Clones view.
- **Generic words** (`market`, `links`, `forum`) are broad on purpose.
- **Coverage**: hosts never fetched and never named in an anchor stay `unknown`;
  excerpts and identifiers exist only for pages fetched since they were added.
- **Phishing** needs the same normalised title; copies that rename themselves
  slightly are missed.
- **Language**: English and Russian terms are well covered, others thinly.

---

## 15. Possible next steps

1. **Learn from labels**: once a few hundred hosts are labelled, train a small
   local classifier on titles + anchors + excerpts and compare it with the rules
   on held-out labels.
2. **Clustering operators across time**: keep identifiers that disappear, to link
   a market to its successor after an exit scam.
3. **Edge kinds in the explorer**: draw redirect edges differently, filter by
   provenance.
4. **Ethereum / Tron enrichment** through local indexers, if such data matters.
