# config.py
import os

from .codes import Onion

# Total failed attempts allowed for one URL before it is marked failed
MAX_RETRIES = 3
TRANSIENT_REASONS = {"Tor/proxy error", "timed out", "unreachable over Tor"}
MAX_PATH_LENGTH = 2048  # guards against pathological query strings
DEFAULT_DB = "urls.sqlite"
# Local Tor SOCKS port. Default 9050 = the system tor daemon (a boot service,
# independent of any GUI); Tor Browser listens on 9150 instead. Override with
# --tor-port or the DARKCRAWL_TOR_PORT environment variable.
TOR_SOCKS_PORT = int(os.environ.get("DARKCRAWL_TOR_PORT", "9050"))
TOR_PROXY = f"socks5://127.0.0.1:{TOR_SOCKS_PORT}"
TOR_SOCKS_URL = f"socks5h://127.0.0.1:{TOR_SOCKS_PORT}"  # socks5h resolves DNS through Tor
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; rv:128.0) Gecko/20100101 Firefox/128.0"
LIGHT_TIMEOUT = 45          # read timeout
# SOCKS connect, including the onion descriptor lookup, introduction and
# rendezvous. Just above Tor's own SocksTimeout (120 s), so Tor always gets to
# give its verdict: measured on 40 sites the crawler had recorded as
# ConnectTimeout at 45 s, 31 were "onion site not found" (half of those answers
# came after 45 s, up to 121 s) and 8 were up (up to 72 s). A dead site now costs
# one wait of at most ~2 min instead of four 45 s attempts over ~14 h.
LIGHT_CONNECT_TIMEOUT = 125
LIGHT_DEADLINE = 30  # total budget for reading one response body
CHUNK_SIZE = 8192
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 5
# Tor health probe, in order, never touching the clearnet:
# 1. the control port (no traffic): circuit-established from the local daemon;
# 2. hosts the crawl already reached (TOR_REFERENCE_PROBES of them);
# 3. the Tor Project's own onion service (address checked on onion.torproject.org).
TOR_CONTROL_PORT = 9051
# Control cookie: DARKCRAWL_TOR_COOKIE overrides. Otherwise both conventional
# paths are tried (Debian's tor service writes /run/tor/control.authcookie,
# while older setups use /var/lib/tor/control_auth_cookie).
TOR_CONTROL_COOKIE = os.environ.get("DARKCRAWL_TOR_COOKIE")
TOR_CONTROL_COOKIE_PATHS = ("/var/lib/tor/control_auth_cookie",
                           "/run/tor/control.authcookie")
TOR_REFERENCE_PROBES = 2
# Budget for one Tor health-probe request. The page-fetch timeouts are tuned
# for onion latency but make a broken-Tor probe block the crawl for minutes.
TOR_PROBE_TIMEOUT = 30
# Hosts that answered over HTTP in this window are valid probes for the Tor
# health check (reference_hosts).
TOR_PROBE_REFERENCE_HOURS = 48
TOR_ONION_CHECK = "2gzyxa5ihm7nsggfxnu52rck2vv4rvmdlkiu3zzui5du4xyclen53wid.onion"
# Skip the Tor probe after a network failure if Tor was verified this recently.
TOR_RECHECK_INTERVAL = 60
# Managed Tor (--tor-mode managed/auto): user-space tor processes started from
# tor_bridges.toml. Each instance gets its own DataDirectory and SOCKS port.
TOR_INSTANCES = 2
TOR_BOOTSTRAP_TIMEOUT = 120.0
TOR_HEALTH_INTERVAL = 30.0
# Managed torrc: with many workers Tor's default (32) saturates and healthy
# hosts time out inside the local daemon.
TOR_MAX_CIRCUITS_PENDING = 128
# Bridged links are slower and more fragile than direct ones: keep fewer
# fetches in flight per worker so one bridge is not asked to build 78 circuits
# at once (run 92: 3.5k pages/h vs 18.6k/h on a healthy direct link).
TOR_BRIDGE_PREFETCH = 3
# A 0xF0 "onion:offline" answer is definitive when it arrives at once. Behind
# a slow HSDir lookup it can also mean "Tor gave up after its 120 s timeout",
# which is not proof that the service is gone: retry those instead of parking
# the host. Fast answers keep the old, definitive behaviour.
SLOW_ONION_OFFLINE = 30.0

# Heavy browser resources that cannot contain links.
BLOCKED_RESOURCE_PATTERNS = [
    "*.png", "*.jpg", "*.jpeg", "*.gif", "*.webp", "*.svg", "*.ico",
    "*.woff", "*.woff2", "*.ttf", "*.otf", "*.mp3", "*.mp4", "*.webm",
]

# Cap on pages discovered per templated path pattern (0 = unlimited).
MAX_PER_PATTERN = 50
# Crawl breadth limits (0 = unlimited); also settable via --max-per-host /
# --max-depth, whose defaults come from here so a settings file can set them.
# MAX_PER_HOST caps pages *stored* per host: failures and challenges are not pages.
MAX_PER_HOST = 0
# 10 keeps the frontier finishable: at depth 12 the pending backlog reached
# 4.5M pages (~9 days at the time), while real sites rarely need more than 10.
MAX_DEPTH = 10
# Failed hosts are retried after base * 2**failures seconds, capped at max.
HOST_BACKOFF_BASE = 60
HOST_BACKOFF_MAX = 86400
# Challenged hosts get a gentler backoff: we were fingerprinted, not blocked by an outage.
CAPTCHA_BACKOFF_BASE = 300
CAPTCHA_BACKOFF_MAX = 21600
# A page carrying a challenge widget (e.g. reCAPTCHA on a login/comment form) is
# still indexed when its content is readable anyway: at least this much visible
# text and this many onion links. The detection is recorded either way.
READABLE_MIN_TEXT = 500
READABLE_MIN_LINKS = 3
# Visible-text excerpt kept per host (homepage preferred) for --categorize.
EXCERPT_CHARS = 2000
# Results are committed in batches: at most COMMIT_BATCH results or COMMIT_SECONDS
# apart (a page touched by several results is then written once, not once each).
COMMIT_BATCH = 50
# --strategy wiki: a link-list host's yield (not-yet-fetched hosts it links to) is
# multiplied by this when it is wiki-like (category 'links' or a wiki/directory title).
WIKI_BOOST = 2.0
COMMIT_SECONDS = 2.0
# Site icons (--icons): candidates tried per host, largest accepted download (the
# original file is stored as is), and the largest image (width x height) decoded;
# bigger ones are refused unread.
ICON_CANDIDATES = 3
# Short timeouts for icons: a Ctrl-C waits for at most the requests in flight, and
# an icon is not worth a two-minute wait on a host that went quiet.
ICON_CONNECT_TIMEOUT = 30
ICON_READ_TIMEOUT = 20
ICON_MAX_BYTES = 32 * 1024
ICON_PIXELS_MAX = 2048 * 2048
# Inline icon drainer: during a crawl, one low-priority thread downloads a small
# batch of pending icons every ICON_INLINE_SECONDS, only for hosts the triage has
# cleared. Set to 0 to disable (--no-inline-icons); --icons stays as a backfill.
ICON_INLINE_SECONDS = 30.0
ICON_INLINE_BATCH = 8
# Page selection: one host-diverse candidate query (homepages first) is consumed
# from memory and refreshed after CANDIDATE_TTL seconds or when exhausted.
CANDIDATE_WINDOW = 3000
CANDIDATES_PER_HOST = 3
CANDIDATE_TTL = 120
CANDIDATE_EMPTY_RETRY = 10   # nothing eligible: wait this long before querying again
# Mirror-family budget (set by --triage): re-read the list of budgeted hosts this often.
MIRROR_BUDGET_REFRESH = 600
# How often the crawler looks for watched homepages due for a re-check (seconds).
WATCH_CHECK_EVERY = 900
# Search-engine seeding (--search-seeds): result pages per query, new hosts per
# query, and the pause between two search queries (politeness; the per-host
# cooldown and backoff apply on top).
SEED_MAX_PAGES = 10
SEED_MAX_NEW = 200
SEED_DELAY = 5.0
# Light fetches kept in flight per worker (queued + running), so workers stay
# busy while the main thread writes results.
PREFETCH_PER_WORKER = 8
# Log a status line (workers busy, queue depth, pages/min, pauses) this often (s).
STATUS_EVERY = 60
# Seconds to let a self-solving JS challenge (Anubis, Cloudflare) complete.
CHALLENGE_WAIT = 30
# On stop, how long to wait for the browser thread to finish its current page.
BROWSER_JOIN_TIMEOUT = 120
# Pages waiting for the browser thread; beyond this, escalations are retried
# later (host held back BROWSER_QUEUE_RETRY seconds) instead of queueing.
BROWSER_QUEUE_MAX = 40
BROWSER_QUEUE_RETRY = 600
# Browser hygiene: restart the browser after this many pages or this many
# seconds, whichever comes first. A long-lived Chrome keeps growing until the
# kernel's data rlimit (often 8 GiB) makes every renderer crash ("tab
# crashed"); a periodic restart keeps it far below that limit.
BROWSER_RESTART_PAGES = 500
BROWSER_RESTART_SECONDS = 3600.0
# Consecutive renderer crashes ("tab crashed") on one browser before it is
# restarted even though chromedriver still answers: a wedged browser.
BROWSER_WEDGE_RESTART = 3
# Network-level light failures (no HTTP response). Retried after these delays
# (seconds) before the page is marked failed and the host backed off: most such
# hosts answer on a later try (measured: 77% of ConnectTimeout hosts were up).
# Generic failures (no detail from Tor): treated as network-level errors.
GENERIC_NETWORK_ERRORS = frozenset({"ConnectTimeout", "ConnectionError", "ReadTimeout",
                                    "ProxyError", "ChunkedEncodingError"})
# With Tor's ExtendedErrors (torrc: SocksPort 9050 ExtendedErrors), failures are
# precise. The service exists but the connection failed: retried like the above.
ONION_TRANSIENT_ERRORS = frozenset({Onion.BAD_DESCRIPTOR, Onion.INTRO_FAILED,
                                    Onion.RENDEZVOUS_FAILED, Onion.INTRO_TIMEOUT})
NETWORK_ERRORS = GENERIC_NETWORK_ERRORS | ONION_TRANSIENT_ERRORS
# Definitive answers (not published, invalid address) are not retried: the
# general failure path backs the host off at once. A slow 0xF0 is the exception
# (see SLOW_ONION_OFFLINE).
# The service is up but needs client authorization: the page fails, the host is
# not blamed.
ONION_PRIVATE_ERRORS = frozenset({Onion.AUTH_REQUIRED, Onion.AUTH_WRONG})
NETWORK_RETRY_DELAYS = (15 * 60, 2 * 3600, 12 * 3600)
# The former Tor congestion guard (throttling in-flight fetches when many
# network-level failures looked like local Tor saturation) was removed: it
# misfired on crawls of dead hosts. Raise MaxClientCircuitsPending in torrc
# instead if fetches time out inside Tor.


# Numeric tunables that a settings file may override (name -> int or float).
TUNABLES = {name: type(value) for name, value in list(globals().items())
            if name.isupper() and type(value) in (int, float)}


def load_overrides(path) -> dict:
    """Apply the tunables of a TOML settings file (see config.example.toml).

    Only the numeric tunables above are accepted; unknown names, wrong types and
    negative values are refused before anything is changed. Returns the values
    applied. Consumers read these attributes at call time, so the override
    reaches the whole crawl.
    """
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        raise ValueError("settings files need Python 3.11 or newer (tomllib)") from None
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
    checked = {}
    for name, value in data.items():
        if name not in TUNABLES:
            raise ValueError(f"{path}: unknown or non-tunable setting {name!r}")
        kind = TUNABLES[name]
        if kind is float and type(value) is int:
            value = float(value)
        if type(value) is not kind:
            raise ValueError(f"{path}: {name} must be a {kind.__name__}, got {value!r}")
        if value < 0:
            raise ValueError(f"{path}: {name} must not be negative, got {value!r}")
        checked[name] = value
    globals().update(checked)
    if "TOR_SOCKS_PORT" in checked:
        # TOR_PROXY / TOR_SOCKS_URL are derived from the port: recompute them or
        # make_session(None) / make_driver(None) keep using the old one.
        port = checked["TOR_SOCKS_PORT"]
        globals()["TOR_PROXY"] = f"socks5://127.0.0.1:{port}"
        globals()["TOR_SOCKS_URL"] = f"socks5h://127.0.0.1:{port}"
    return checked
