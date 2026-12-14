# DarkCrawl — attack surface and safety measures

This paper describes how a hostile onion operator could attack the crawler or
the analyst's workstation, what DarkCrawl does against each attack, and what
remains open. It is a working document: when a measure changes, update the
matching section and the tests listed in §6.

## 1. Scope and threat model

DarkCrawl runs on the analyst's machine. It fetches `.onion` sites through the
local Tor daemon, stores metadata in SQLite, and serves an explorer on loopback that
reads the crawl database read-only. Its only writes are analyst labels (including
manual category tags), watchlists and acknowledgements, kept in a separate file.
Four parties are considered:

| Party | Capabilities assumed | What they want |
| --- | --- | --- |
| **Hostile site operator** | Full control of the content served by one onion; can run JavaScript, set cookies, redirect, send huge or endless responses | Exploit the browser, learn the crawler's real identity, trap or exhaust the crawler, or poison the analysis |
| **Network observer** | Sees traffic leaving the analyst's machine, but not inside Tor | Learn that the analyst is crawling Tor, or see which wallets are being checked |
| **Local attacker on the same network** | Can reach a non-loopback bind address if the explorer is exposed | Read the crawl data, or post analyst labels |
| **Malicious web page visited in the analyst's own browser** | Can make the browser send requests to `127.0.0.1` | Drive the explorer's write endpoints (CSRF), or read it (DNS rebinding) |

Out of scope: a compromised kernel, a compromised Tor daemon, and physical
access to the analyst's disk.

## 2. Data handled

The crawler deliberately keeps little:

- **Kept:** canonical URLs, page titles, link graph,
  HTTP status and a few response headers, SHA-256 and byte count of each page,
  detected language, a visible-text excerpt of about 2 KB per host, extracted
  identifiers (wallet addresses, PGP key fingerprints, contact handles) and
  fetch timing.
- **Never kept:** page bodies, images, fonts, media (blocked in the browser tier
  and never requested by the light tier), cookies, form data, screenshots.

**Local Tor state (managed mode).** `tor_bridges.toml` holds private bridge
lines: keep it mode 0600 (it is git-ignored). Managed Tor writes
`tor_status.json` next to the database (instance labels, transports, ports and
health only - never bridge lines), and per-instance `DataDirectory`/torrc/log
under `~/.cache/darkcrawl/tor` (0700, removed when the instance stops).
`--tor-direct` instances use the same directories without any bridge line.
Bridge lines are redacted from every log and report.

This keeps the damage from a bad fetch small and makes the database a metadata
store, not a copy of the content.

**Suspected CSAM.** A host can be flagged `csam_suspected` by the triage. The
flag needs the host's own text, or CSAM wording from at least two different
linking hosts, and is never inferred from neighbours (TRIAGE.md). The team has
chosen to keep the excerpts of such hosts for review, because false positives
(for example a site that campaigns against abuse platforms) must remain
checkable. The explorer report, search and `/api/host` all withhold those excerpts
(see §5, resolved item O-1); the text stays in the database only for that CLI-side
review. Storing text from
hosts suspected of CSAM may have legal implications in your jurisdiction; have
the retention policy reviewed by the appropriate legal or compliance contact
before using the database on live investigations.

## 3. Attack methods and mitigations

Each attack lists the goal, what DarkCrawl does, and the residual risk.

### A1. Browser exploitation by crawled JavaScript

**Goal:** a Chromium or chromedriver bug turns a page visit into code execution
on the analyst's machine.

**Mitigations**
- Chromium's own sandbox stays enabled (`chrome://sandbox` reports it).
- Optional bubblewrap sandbox (`browser.sandbox_args`, `--browser-sandbox`):
  system directories read-only, `/home`, `/root`, `/tmp`, `/run`, `/var` replaced
  by empty filesystems, private PID / IPC / UTS / user namespaces, a new session
  (`--new-session` blocks terminal injection), killed with the crawler
  (`--die-with-parent`). `/etc/tor` and `/etc/tor-browser` are shadowed by empty
  tmpfs inside the sandbox, so bridge lines are not readable from it.
- Headless mode, no extensions, no GPU, no X or Wayland display.
- Images, fonts and media blocked by the browser at the network layer
  (`BLOCKED_RESOURCE_PATTERNS`).
- Browser tier runs in its own thread and its own process; a crash restarts it.

**Residual risk**
- The bubblewrap sandbox is `auto` by default: without `bwrap` installed the
  browser runs unsandboxed (a warning is logged). `--browser-sandbox on` makes
  it mandatory.
- The network namespace is shared, so a browser exploit can reach Tor's SOCKS
  port and the chromedriver port. Egress is limited to the Tor proxy (A2), but
  this is not a full network jail.

### A2. Learning the crawler's real identity or leaving the Tor network

**Goal:** the page or its JavaScript discovers the analyst's IP address, DNS
resolver or clearnet traffic.

**Mitigations**
- WebRTC: `webrtc.ip_handling_policy = disable_non_proxied_udp`.
- DNS: `--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1`, so no name
  is resolved locally; SOCKS URLs use `socks5h` (hostname resolved by Tor).
- Light tier: `session.trust_env = False`, so `HTTP(S)_PROXY` or `NO_PROXY`
  variables cannot route traffic outside Tor.
- Light tier follows redirects by hand and checks each target before requesting
  it. A redirect to a clearnet host is never contacted (test
  `test_clearnet_redirect_is_never_requested`).
- Browser tier: `--proxy-server` pinned to the Tor SOCKS port.
- Browser tier: after navigation, an off-onion main document (a redirect to the
  clearnet) is refused and never parsed or stored (`crawler._browser_fetch`).
- Consistent User-Agent in both tiers (`config.USER_AGENT`), so the two tiers do
  not reveal themselves by differing headers.
- Selenium Manager is set offline (`SE_OFFLINE`, `SE_AVOID_STATS`), so the
  browser start does not contact Google or a statistics service.

**Residual risk**
- The Tor health check no longer contacts any clearnet service. It asks the local
  Tor daemon over its control port (no traffic), then probes hosts the crawl
  already reached, then the Tor Project's onion service. Only the control-port
  check needs `ControlPort` and the cookie file (see the README, *Tor settings*);
  without them the probes go through Tor to onion addresses only.
- Browser fingerprinting (canvas, fonts, timezone) is not hidden. Tor Browser
  would be needed for that; the crawler is not designed to look like a user.

### A3. Pivoting from the page to local services (SSRF)

**Goal:** the page's JavaScript reaches `127.0.0.1` services: the explorer, the
Tor control port, a local database or an admin panel.

**Mitigations**
- `--proxy-bypass-list=<-loopback>` removes Chrome's default loopback bypass,
  so loopback requests go through the proxy and fail.
- `EXCLUDE 127.0.0.1` in the host resolver rules.
- The light tier never sends requests to non-onion hosts (`is_v3_onion`).

### A4. Crawler traps (infinite or templated URLs)

**Goal:** endless links (`/page/1`, `/page/2`, calendar pages, session IDs in
the query) keep the crawler busy forever.

**Mitigations**
- Canonical URLs: tracking parameters dropped, query keys sorted, duplicate or
  trailing slashes collapsed (`urls.canonical_path`).
- Templated paths are counted per pattern (`path_patterns`, `--max-per-pattern`,
  default 50 per host and pattern).
- Path length capped at 2048 characters (`MAX_PATH_LENGTH`).
- Per-host caps (`--max-per-host`) and depth caps (`--max-depth`).
- Mirror budget: a site that is a copy of another is crawled in depth through
  only one member (TRIAGE.md, `mirror_budget`).

**Residual risk:** the pattern detector recognises numeric segments, long hex
digests, random base62 tokens (≥8 chars with both letter cases and a digit) and
pagination suffixes (`page-N`). A trap that varies only by other words, or only
in the query string, is capped by the per-host limit but not by the pattern
limit.

### A5. Resource exhaustion (huge, slow or compressed responses)

**Goal:** a gigabyte page, a gzip bomb, a response that trickles one byte per
second, or a page that never finishes loading.

**Mitigations**
- Light tier: body capped at 2 MB **after** decompression (`fetch.py`, the cap
  applies to the bytes yielded by `iter_content`, so a gzip bomb is bounded
  too; `MAX_BODY_BYTES`).
- Total read budget of 30 s (`LIGHT_DEADLINE`), in addition to the per-read
  timeout, which does not stop a slow trickle on its own.
- Connect timeout 125 s, read timeout 45 s (`LIGHT_CONNECT_TIMEOUT`,
  `LIGHT_TIMEOUT`).
- Browser tier: 30 s wait for the page body, challenge wait capped at 30 s,
  browser queue capped at 40 pages (`BROWSER_QUEUE_MAX`); when full, the host is
  held back instead of growing memory.
- Workers and prefetch are bounded (`--workers`, `PREFETCH_PER_WORKER`).
- Redirects capped at 5 (`MAX_REDIRECTS`).

**Residual risk:** one browser page can still use a lot of memory before the
time limit applies; Chrome's own limits are the only cap there.

### A6. Redirect and status games

**Goal:** a redirect leads to a clearnet site, or into a loop, or a fake error
page makes a dead host look alive.

**Mitigations**
- Off-onion redirect targets are never contacted and the page is marked failed
  (`store_page`, `handle_light`).
- Loops stop at `TooManyRedirects` (test `test_redirect_loop_stops`).
- Chrome error pages (`chrome-error://`) are recognised and the host is backed
  off.
- Network errors are retried on a spaced schedule before blaming the host
  (`NETWORK_RETRY_DELAYS`), so a single timeout cannot mark a host down.

### A7. Anti-bot challenges

**Goal:** a CAPTCHA or proof-of-work challenge stops the crawl, or the crawler is
used to get past one.

**Position (fixed):** the crawler will not solve a CAPTCHA for any purpose, will
not fill in or submit a form, and will not create or reuse an account. Suspected
illegal material is handled by flagging and keeping the metadata; the crawler has
no reporting channel of its own, so reporting is left to the analyst. Challenges
are classified by context (`login`, `registration`, `challenge`) so the analyst
can see what was encountered, not to get past them.

**Mitigations and position**
- Unsolvable widgets (hCaptcha, reCAPTCHA image challenges) are detected in the
  light tier before any browser is started, flagged, and the host is backed off
  for a longer time (`CAPTCHA_BACKOFF_*`). Detection only flags and measures —
  there is no solver and no third-party solving service.
- JavaScript proof-of-work challenges (Anubis, Cloudflare's browser check) are
  waited out by the browser for up to 30 s, because they run without user
  interaction.
- A page that embeds a widget but is otherwise readable is indexed and the
  detection is recorded (`READABLE_MIN_TEXT`, `READABLE_MIN_LINKS`).

### A8. Poisoning the analysis

**Goal:** make a legitimate site look like a scam, a clone, a phishing copy or
an operator's property, or make a rival look like an abuser.

**Attack variants and mitigations**

| Variant | Mitigation |
| --- | --- |
| Keyword stuffing in the title or excerpt to force a category | Rules are local and explainable; the matched terms are stored; `host_categories` keeps the method and confidence; analyst labels measure accuracy (`/api/eval/*`). |
| Forged wallet addresses or PGP keys published on a site to link it to another operator | Identifiers are checksum-verified before use (`operators.py`), and a cluster needs the same identifier on several sites. Reports show the evidence and the page where it was seen. |
| Cloning a well-known site to trigger the phishing flag | A phishing flag needs wallet or PGP evidence, not only similarity (`mirrors.py`). |
| Publishing CSAM wording on a rival's site, or on the operator's own, to trigger `csam_suspected` | Needs the host's own text or wording from at least two different linking hosts; never inferred from neighbours; the flag is for avoidance and reporting, not a verdict. |
| Hiding text from the crawler (cloaking) | Not detected. The browser tier sees the same content a real visitor sees, which reduces the gap but does not remove it. |

**Residual risk:** an adversary who controls several linking sites can still
create a convincing cluster. Human review is required before any report leaves
the analyst's desk. The case report carries a SHA-256 digest so a changed report
can be detected.

### A9. Terminal and log injection

**Goal:** a crawled title or an error message carries ANSI escape sequences that
rewrite the operator's terminal (hide lines, change the window title, fake
status lines), or carries line breaks that forge log entries.

**Mitigations**
- `console.clean_text()` replaces all C0 and C1 control characters, including
  ESC, with spaces and collapses whitespace. It is applied to every page title
  (`parsing.page_title`), every URL and detail printed by `console.progress()`.
- Selenium error text is shortened to 80 characters, its URLs replaced by
  `<url>` (`parsing.short_error`).
- Tests: `test_control_characters_cannot_reach_the_terminal`,
  `test_browser_error_text_is_short_and_url_free`.

### A10. Attacks on the web explorer

**Goal:** a web page visited by the analyst reads or changes the crawl data
(CSRF, DNS rebinding), or crawled content runs as script in the explorer (XSS),
or the static file handler serves files outside the frontend folder.

**Mitigations**
- **DNS rebinding:** every request must carry a `Host` header in the allowlist
  (`127.0.0.1`, `localhost`, `[::1]`, the bind address, with the port). Otherwise
  403 (`Handler.host_allowed`).
- **CSRF:** the only write endpoints (`POST /api/eval/label`, `/api/watch/*`,
  `/api/alerts/ack`, `/api/tag`) require a custom `X-DarkCrawl: 1` header and a
  JSON body.
  Cross-site pages cannot add that header without a CORS preflight, and the
  server never answers preflights. Writes go only to `analyst.sqlite`, never to
  the crawl database.
- **XSS:** every crawled string is escaped before insertion in the frontend
  (`esc()` in `app.js`), and the report escapes with `_e()` (`report.py`). The
  Content-Security-Policy is `script-src 'self'` with no inline scripts and
  `connect-src 'self'`.
- **Path traversal:** static files are resolved and must be inside the `static`
  folder (`handle_static`, `is_relative_to`).
- **Read-only data:** the explorer opens the database with `mode=ro` and
  `query_only=ON` (`ReadOnlyDatabase`).
- **Bind address:** loopback by default; binding elsewhere prints a warning.
- Request bodies are capped at 64 KB.
- Security headers: `X-Content-Type-Options: nosniff`, `Referrer-Policy:
  no-referrer`, `Cache-Control: no-store`.

**Residual risk:** the CSP allows the style hashes the two vendored graph
libraries (force-graph, 3d-force-graph) need, and the frontend builds HTML with
template strings. Escaping is a convention enforced by review, not by the type
system (see O-5).

### A11. Wallet privacy

**Goal:** an operator or network observer learns which Bitcoin addresses the
analyst is investigating.

**Mitigations**
- Wallet lookups use an Electrum server, by default only on loopback
  (`wallets.check_server`). A remote server requires
  `--allow-remote-electrum`, which must be given explicitly.
- The explorer does not call any external service.

### A12. Local data theft and tampering

**Goal:** someone with read access to the analyst's files reads the crawl data
or changes analyst labels.

**Mitigations**
- Exports are written atomically (temporary file, then `os.replace`), so a
  half-written file never replaces a good one.
- Case reports carry a SHA-256 digest.
- The analyst database is separate from the crawl database.

**Residual risk:** neither database is encrypted. The analyst database, the
seed-search state file and compaction backups are created mode 0600; the crawl
database and exports keep the operating system's default. Use an encrypted disk
for investigation work (O-6).

### A12b. Hostile images (site icons)

**Goal:** a crafted icon exploits the image decoder, is used to fingerprint the analyst, or delivers content the analyst did not intend to store.

**Mitigations**
- Icons are downloaded only after triage — inline by the crawl's low-priority drainer thread or by the `--icons` backfill — through Tor, and only for hosts not flagged `csam_suspected`. The queue includes only categorised, non-flagged hosts and re-checks the flag per host right before each download (`db_icons.icon_queue`, `icon_host_cleared`); `drop_flagged_icons` and the read path `icon_png` also filter on the flag.
- The file signature must be PNG, GIF, ICO or JPEG, and the size is capped at `ICON_MAX_BYTES` (32 KB); SVG and anything else is refused before decoding. The pixel count is checked before Pillow decodes the image, and a complete decode must succeed.
- The original bytes are stored and served with their own MIME type plus `nosniff`, so the browser renders them as images only.
- Redirects are not followed for icons; at most `ICON_CANDIDATES` URLs are tried, all onion.
- The explorer serves icons from the database with `img-src 'self' data:`.

**Residual risk:** Pillow decodes each accepted image once, and the browser renders the stored original; both are accepted risks, so keep Pillow and the browser updated. The icon request itself reaches the host, as any crawl request does.

### A13. Attacks on the crawler's own stability

**Goal:** a page or a host sequence stops the crawl, deletes its progress, or
makes it lose pending work.

**Mitigations**
- Each light worker runs inside a `try` block; a crashing worker is isolated
  (`iter_completed`, test `test_worker_exception_is_isolated`).
- Pages left in progress by a crash are requeued at the next start
  (`reset_running`).
- Tor outages are detected and the crawl waits for recovery instead of marking
  hosts dead (`wait_for_tor_light`, test `test_network_error_with_tor_down_requeues_and_stops`).
- The database is in WAL mode; checkpoints keep the WAL file bounded.
- Opening a database whose schema is already complete writes nothing to the file, so
  `--stats` and exports never need the write lock and never block the crawler. The schema
  is applied only when an object is missing (a new or an older database), and the explorer
  opens the crawl database with `mode=ro`, which never writes
  (`Database.__init__`, test `test_reopening_a_complete_database_writes_nothing`).

## 4. Safety measures at a glance

| Layer | Measure | Where |
| --- | --- | --- |
| Network | All light traffic through `socks5h` Tor proxy | `fetch.make_session` |
| Network | No environment proxies used | `fetch.make_session` (`trust_env=False`) |
| Network | Clearnet redirects never contacted | `fetch.fetch_light` |
| Network | Onion URLs require a v3 host and the scheme's own default port (links and redirects) | `urls.is_crawlable_url`, `parsing._canonical_onion_url` |
| Network | Connect / read / total timeouts | `config.LIGHT_*` |
| Browser | Proxy-only egress, no local DNS, no loopback bypass | `browser.make_driver` |
| Browser | Off-onion main document refused | `crawler._browser_fetch` |
| Browser | WebRTC IP leak blocked | `browser.make_driver` |
| Browser | Binary and media resources blocked | `config.BLOCKED_RESOURCE_PATTERNS` |
| Browser | Optional bubblewrap sandbox; `/etc/tor` masked | `browser.sandbox_args`, `--browser-sandbox` |
| Tor | Bridge lines redacted, never stored or served; file 0600 | `tor_manager.py` |
| Tor | Managed torrc/DataDirectory 0700, removed on stop | `tor_manager.TorInstance` |
| Browser | Selenium Manager offline | `browser.py` (`SE_OFFLINE`) |
| Crawl | Per-host cooldown and exponential backoff | `db.mark_host_failure`, `--host-cooldown` |
| Crawl | Seed search queries go to onion search services only: no exit node, no clearnet host is ever contacted; the engine operator sees the queries (generic a-z enumeration reveals no investigative interest) but not the analyst's IP; result pages are light-only and never stored | `seed_search.py`, `--search-seeds` |
| Crawl | Captcha-specific backoff | `config.CAPTCHA_BACKOFF_*` |
| Crawl | Pattern, path, host and depth caps | `--max-per-pattern`, `MAX_PATH_LENGTH`, `--max-per-host`, `--max-depth` |
| Crawl | Body cap after decompression, total deadline | `fetch.fetch_light`, `MAX_BODY_BYTES`, `LIGHT_DEADLINE` |
| Crawl | Records metadata, not content | `crawler.store_page`, `db.set_content` |
| Output | Terminal-control characters removed | `console.clean_text` |
| Output | Spreadsheet formula prefixes neutralised in CSV exports | `exporters.tables._cell` |
| Explorer | Host allowlist (DNS rebinding) | `web/server.py` `host_allowed` |
| Explorer | Custom-header requirement for writes (CSRF) | `web/server.py` `do_POST` |
| Explorer | Strict CSP, escaping, read-only DB | `web/server.py`, `web/static/app.js`, `web/data.py` |
| Analysis | Explainable rules, evidence, digests | `categorize.py`, `report.py` |
| Analysis | CSAM flag needs two independent sources | `categorize.py` |
| Wallets | Electrum on loopback only by default | `wallets.check_server` |

## 5. How the claims are verified

The offline suite (`python -m unittest discover -s tests`) covers the measures
above. Notable tests:

| Claim | Test |
| --- | --- |
| Clearnet redirect never contacted | `TestFetch.test_clearnet_redirect_is_never_requested` |
| Redirect loops stop | `TestFetch.test_redirect_loop_stops` |
| Worker crash isolated | `TestCrawl.test_worker_exception_is_isolated` |
| Tor outage does not blame hosts | `TestCrawl.test_network_error_with_tor_down_requeues_and_stops` |
| `light-only` never starts Selenium | `TestCrawl.test_light_only_never_starts_browser` |
| Terminal control characters removed | `TestProgress.test_control_characters_cannot_reach_the_terminal` |
| Browser error text short and URL-free | `TestProgress.test_browser_error_text_is_short_and_url_free` |
| Opening a complete database writes nothing (the explorer is read-only) | `TestDatabaseOpen.test_reopening_a_complete_database_writes_nothing` |
| Explorer rejects foreign Host headers, requires the custom header for writes, serves only static files | `tests/test_web.py` (the web suite) |
| Documentation stays in sync (flags, categories, API routes, test names, links) | `tests/test_docs.py` |

Measures that have no automated test (bubblewrap arguments, WebRTC policy,
resource blocking) are checked by hand against `chrome://sandbox`,
`chrome://webrtc-internals` and the browser's network log during setup.
