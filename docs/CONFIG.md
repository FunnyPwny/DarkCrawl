# Configuration

Numeric tunables live in `darkcrawl/config.py` and can be overridden with a TOML
file (`--config FILE`). `config.example.toml` is the template; `config.toml` next
to the database is the local, git-ignored override.

## Rules

- Only the **numeric** uppercase settings listed below are accepted. Unknown
  names, wrong types and negative values are refused before anything changes
  (exit code 2).
- An integer is accepted for a float setting (`STATUS_EVERY = 30`).
- The file is applied **before** the command-line defaults are read, so e.g.
  `MAX_DEPTH` becomes the default of `--max-depth`; an explicit flag still wins.
- Values are process-global and read at use time: one `--config` per invocation.
- Strings, scope, authentication, proxy and credential settings are not here:
  they come from the command line (see the [README](../README.md)).

## What to tune first

- **Tor capacity**: `TOR_MAX_CIRCUITS_PENDING`, `TOR_BRIDGE_PREFETCH`,
  `TOR_PROBE_TIMEOUT`.
- **Throughput vs. politeness**: `PREFETCH_PER_WORKER`, `HOST_BACKOFF_BASE/MAX`,
  `SLOW_ONION_OFFLINE` (the retry delays themselves are code constants).
- **Breadth**: `MAX_DEPTH`, `MAX_PER_HOST`, `MAX_PER_PATTERN`,
  `CANDIDATES_PER_HOST`, `CANDIDATE_WINDOW`.
- **Browser tier**: `BROWSER_*` (restart cadence, queue size, join timeout).
- **Icons and seeding**: `ICON_*`, `SEED_*`, `SEARCH`-related values.

## Every tunable

| Name | Default | Type |
|---|---:|---|
| `BROWSER_JOIN_TIMEOUT` | `120` | int |
| `BROWSER_QUEUE_MAX` | `40` | int |
| `BROWSER_QUEUE_RETRY` | `600` | int |
| `BROWSER_RESTART_PAGES` | `500` | int |
| `BROWSER_RESTART_SECONDS` | `3600.0` | float |
| `BROWSER_WEDGE_RESTART` | `3` | int |
| `CANDIDATES_PER_HOST` | `3` | int |
| `CANDIDATE_EMPTY_RETRY` | `10` | int |
| `CANDIDATE_TTL` | `120` | int |
| `CANDIDATE_WINDOW` | `3000` | int |
| `CAPTCHA_BACKOFF_BASE` | `300` | int |
| `CAPTCHA_BACKOFF_MAX` | `21600` | int |
| `CHALLENGE_WAIT` | `30` | int |
| `CHUNK_SIZE` | `8192` | int |
| `COMMIT_BATCH` | `50` | int |
| `COMMIT_SECONDS` | `2.0` | float |
| `EXCERPT_CHARS` | `2000` | int |
| `HOST_BACKOFF_BASE` | `60` | int |
| `HOST_BACKOFF_MAX` | `86400` | int |
| `ICON_CANDIDATES` | `3` | int |
| `ICON_CONNECT_TIMEOUT` | `30` | int |
| `ICON_INLINE_BATCH` | `8` | int |
| `ICON_INLINE_SECONDS` | `30.0` | float |
| `ICON_MAX_BYTES` | `32768` | int |
| `ICON_PIXELS_MAX` | `4194304` | int |
| `ICON_READ_TIMEOUT` | `20` | int |
| `LIGHT_CONNECT_TIMEOUT` | `125` | int |
| `LIGHT_DEADLINE` | `30` | int |
| `LIGHT_TIMEOUT` | `45` | int |
| `MAX_BODY_BYTES` | `2097152` | int |
| `MAX_DEPTH` | `10` | int |
| `MAX_PATH_LENGTH` | `2048` | int |
| `MAX_PER_HOST` | `0` | int |
| `MAX_PER_PATTERN` | `50` | int |
| `MAX_REDIRECTS` | `5` | int |
| `MAX_RETRIES` | `3` | int |
| `MIRROR_BUDGET_REFRESH` | `600` | int |
| `PREFETCH_PER_WORKER` | `8` | int |
| `READABLE_MIN_LINKS` | `3` | int |
| `READABLE_MIN_TEXT` | `500` | int |
| `SEED_DELAY` | `5.0` | float |
| `SEED_MAX_NEW` | `200` | int |
| `SEED_MAX_PAGES` | `10` | int |
| `SLOW_ONION_OFFLINE` | `30.0` | float |
| `STATUS_EVERY` | `60` | int |
| `TOR_BOOTSTRAP_TIMEOUT` | `120.0` | float |
| `TOR_BRIDGE_PREFETCH` | `3` | int |
| `TOR_CONTROL_PORT` | `9051` | int |
| `TOR_HEALTH_INTERVAL` | `30.0` | float |
| `TOR_INSTANCES` | `2` | int |
| `TOR_MAX_CIRCUITS_PENDING` | `128` | int |
| `TOR_PROBE_REFERENCE_HOURS` | `48` | int |
| `TOR_PROBE_TIMEOUT` | `30` | int |
| `TOR_RECHECK_INTERVAL` | `60` | int |
| `TOR_REFERENCE_PROBES` | `2` | int |
| `TOR_SOCKS_PORT` | `9050` | int |
| `WATCH_CHECK_EVERY` | `900` | int |
| `WIKI_BOOST` | `2.0` | float |
