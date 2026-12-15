# Crawling

How DarkCrawl selects pages, what it records and how the browser tier runs.

# Crawl order

The crawler works through the frontier in a fixed order. This is the whole rule set,
and the code is the authority if it ever differs.

**1. Eligibility.** A pending page is eligible when its host:

- was not fetched less than `--host-cooldown` seconds ago (default 1 s), and
- is not in a backoff or retry window (`next_retry_at` in the future).

Pages held back by a network retry wait in the database until their time comes.

**2. The candidate list.** Every 2 minutes (or when it runs out), one query builds
up to 3,000 eligible pages, with at most 3 per host. The list is ordered:

- **Homepages first.** Every eligible host's `/` comes before any deeper page.
- **Then, round by round, the next page of each host:** the first deep page of every
  host, then the second, and so on. Within a host, deep pages follow the strategy's
  page order (below).
- **Between hosts**, the strategy decides which host comes first.

**3. Taking pages.** Workers take pages from the list in order. A host is skipped if a
worker has picked it within `--host-cooldown`, or if it already has a fetch in flight.
A page is also dropped before the fetch when:

- the host has reached `--max-per-host` (the page becomes `skipped`),
- its last fetch is newer than `--recrawl-days` (the page becomes `done`), or
- it is a deep page of a mirror-family member that is not the one crawled in depth
  (the page becomes `skipped`, reason `mirror budget`; see *Triage*).

**Strategies** (`--strategy`):

| Strategy | Host order | Page order inside a host |
| --- | --- | --- |
| `shallow` (default) | Hosts never fetched first, then the least recently fetched. A rotation: no host is starved. | Lowest depth first. |
| `site-first` | Hosts with the fewest finished pages first, to cover new ground. Never-fetched hosts come next. | Lowest depth first. |
| `popular` | Hosts with the most inbound links first. | Most inbound links first. |
| `wiki` | Hosts with the highest *yield* first: the number of not-yet-fetched hosts they link to, multiplied by `WIKI_BOOST` (2) for link lists and wiki/directory-titled hosts. Clone families count once (their best member), and flagged hosts get no yield. Needs `--categorize`. | Lowest depth first. |

**What limits discovery.** A new onion address is found when a fetched page links to
it (or when it is a seed), so a new host is reached only through a fetched page that links to it. The order
above favours breadth, and the knobs below change it:

- `--max-depth N`: links deeper than N are not queued at all, so the crawl stays near
  its seeds.
- `--max-per-host N`: caps the pages stored from any single host (failed fetches do
  not consume the budget).
- `--max-per-pattern N`: caps templated families such as `/item/{id}` at queue time.
- `--host-cooldown S`: the minimum gap between two requests to the same host.
- `--recrawl-days N`: when finished pages become due again.

The status line (every minute) reports how many candidates are cached, which shows
whether the crawl is waiting for the list to refill.

## What the crawler records

- **Canonical URLs** — tracking parameters are dropped, query keys sorted,
  duplicate slashes and trailing slashes collapsed, so the same page is not
  stored twice.
- **Link provenance** — every link is tagged `href`, `text`, `dom` or `frame`.
  Bare onions found in scripts/text are still discovered, as before.
- **Site titles** — only the document `<title>` is used; nested SVG/icon
  `<title>` labels are ignored instead of being concatenated into the label. A title
  is kept to 200 characters, and challenge pages, error pages (4xx/5xx or a title such
  as "502 Bad Gateway") and bare onion addresses are not stored as titles. Every change
  of a homepage title is kept in `title_history`.
- **Fetch metadata** — status, source tier, error, duration, response headers
  and timestamps are kept per page *and* as an append-only attempt history.
- **Host health** — repeatedly failing hosts get exponential backoff; a
  successful fetch clears it. Templated path traps are capped per host.
- **Resilient parallelism** — `--workers N` keeps one `requests.Session` per
  thread and a deep queue of light fetches (`PREFETCH_PER_WORKER × workers`,
  default 8 per worker), so workers stay busy while results are written.
  **Selenium runs in its own thread**: a slow page, a JavaScript challenge or a
  browser restart never pauses the light workers (before, the browser ran on the
  main thread and froze the crawl ~23% of the time). Pages the browser fails on
  transiently are re-queued with a per-host delay instead of sleeping. A
  renderer crash ("tab crashed") requeues the page without blaming the host,
  and repeated crashes restart the browser; it is also restarted proactively
  every `BROWSER_RESTART_PAGES` pages / `BROWSER_RESTART_SECONDS` seconds,
  because a long-lived Chrome grows until the kernel's data rlimit kills every
  renderer. Light fetches use a **125 s connect timeout** (just above Tor's own
  120 s `SocksTimeout`, so Tor returns a verdict instead of the crawler guessing)
  and a 45 s read timeout: a dead onion costs one wait of at most ~2 min, not
  four 45 s attempts over ~14 h (see the comment on `LIGHT_CONNECT_TIMEOUT` in
  `config.py`).
- **A timeout is not a verdict** — a fetch that gets no HTTP response
  (`ConnectTimeout`, `ConnectionError` incl. Tor's "host unreachable",
  `ReadTimeout`) is retried 15 min, 2 h and 12 h later before the page is marked
  failed and the host backed off (`NETWORK_RETRY_DELAYS`). Measured on this crawl:
  re-fetching hosts marked down after one such error found 77% of the
  `ConnectTimeout` ones, 37% of `ConnectionError` and 27% of `ReadTimeout` up.
- **Tor saturation** — Tor builds at most `MaxClientCircuitsPending` circuits at
  once and each onion connection needs two, so with many workers fetches queue
  *inside the local Tor* and time out on healthy hosts (Tor logs "we already have
  N general-purpose client circuits pending"). There is no automatic throttling:
  if that happens, raise the Tor limit (see *Tor settings* below) or lower
  `--workers`.
- **Status line** — every minute: workers busy, fetches queued, browser queue,
  pages indexed per minute, candidates cached, longest main-loop pause. Use it
  to see where the crawl is limited before changing `--workers`.
- **CAPTCHA policy** — CAPTCHAs are detected, recorded and classified by where they
  sit (`login`, `registration` or `challenge`, from the page's form), and the host backs
  off. The crawler never solves a CAPTCHA, never fills in or submits a form, and never
  creates an account. `--export-captchas` lists each site with its contexts.
- **CAPTCHA detection** — challenge pages are recognized in the light pass
  *before* escalation, so unsolvable image/text CAPTCHAs never pay for a browser.
  JavaScript proof-of-work challenges (Anubis, Cloudflare, Turnstile) escalate
  and are re-checked after load. Flagged pages get a dedicated `captcha` state
  and a gentler host backoff instead of silently polluting the graph. A page that
  merely *embeds* a widget (e.g. reCAPTCHA on a login or comment form) but is
  readable anyway — at least `READABLE_MIN_TEXT` visible characters and
  `READABLE_MIN_LINKS` onion links (`config.py`) — is indexed normally; the
  detection is still recorded, so the host shows amber. Detection only flags and
  measures — no automated solving or third-party solvers. Run once with
  `--retry-captcha` to re-evaluate pages flagged before this rule existed.
- **JavaScript challenges are solved by waiting** — Anubis (proof-of-work) and
  Cloudflare's browser check finish on their own in a real browser; the browser
  tier now waits up to `CHALLENGE_WAIT` (30 s) for them instead of recording the
  challenge page. Anubis sets `Secure` cookies that Chromium drops on plain-http
  `.onion` (Tor Browser treats onions as secure origins), so the challenge always
  failed; the crawler re-plants those cookies through DevTools without the
  `Secure` flag (`browser.rescue_secure_cookies`). Run `--retry-captcha` once to
  re-fetch the hosts flagged as Anubis before this existed.
- **Conservative escalation** — a page is sent to Selenium only when a browser
  can plausibly change the outcome. If the light pass got **no HTTP response at
  all** (connection / timeout / TLS failure), it is *not* escalated: the browser
  shares the same Tor proxy and cannot reach the host either, so escalating just
  burns ~30s per dead host and yields error pages titled with the onion domain.
  Use `--light-only` to skip Selenium entirely.
- **Privacy hardening** — one consistent User-Agent for both tiers, Chrome
  host-resolver rules that only allow the SOCKS proxy's localhost, loopback forced
  through the proxy (crawled JavaScript cannot reach local services), WebRTC leak
  protection, and blocking of images/fonts/media in the browser tier. The light
  pass follows redirects by hand and checks every target *before* requesting it,
  so a redirect to the clearnet is never contacted.

# Browser sandbox

The browser tier runs hostile JavaScript. On an investigation machine, pass
`--browser-sandbox on`: the crawl then refuses to start the browser tier at all
when `bwrap` is missing, instead of running it unsandboxed. With `bwrap` installed
(`apt install bubblewrap`), chromedriver and the Chromium it starts run inside a
[bubblewrap](https://github.com/containers/bubblewrap) sandbox
(`browser.sandbox_args`):

- the system (`/usr`, `/etc`) is mounted **read-only**; `/home`, `/root`, `/tmp`,
  `/run`, `/var` are **empty throwaway** filesystems — your files, the crawl
  databases, SSH keys and browser profiles do not exist inside;
- private **PID, IPC, UTS and user namespaces**: no other process is visible, no
  session bus, no X/Wayland display;
- killed with the crawler (`--die-with-parent`); Chromium's own sandbox still runs
  inside (`chrome://sandbox` reports "adequately sandboxed").

The network namespace is shared, because Chrome must reach Tor and chromedriver's
port on localhost; its traffic is already forced through Tor by the proxy flags
and loopback is not exempt. A Chrome exploit would therefore land in an empty
box with only Tor-proxied network access. Without `bwrap`, `auto` logs a warning
and runs the browser unsandboxed; `--browser-sandbox on` refuses to.
