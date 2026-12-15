# Tor

How DarkCrawl reaches Tor: the external daemon, managed bridge instances
and the transport diagnostics.

# Tor settings

These lines are for the **external Tor daemon** (what `--tor-mode auto` uses when
it is healthy). With managed Tor (`--tor-mode managed`, see *Managed Tor and
bridge diagnostics* below) DarkCrawl writes its own torrc with the same
essentials and none of this is needed.

Lines in `/etc/tor/torrc` (root required), then `sudo systemctl restart tor`:

```
MaxClientCircuitsPending 128
SocksPort 9050 ExtendedErrors
ControlPort 9051
CookieAuthentication 1
```

`ControlPort` lets the crawler ask Tor directly whether its circuits are working
(`GETINFO status/circuit-established`), without sending any traffic. The crawler
reads the authentication cookie from the first readable of
`/var/lib/tor/control_auth_cookie` and `/run/tor/control.authcookie` (override
with `DARKCRAWL_TOR_COOKIE`); on Debian that file belongs to the
`debian-tor` group, so the user running the crawler must be in that group.
Without the control port, the crawler probes hosts it already reached, then the
Tor Project's own onion service (`www.torproject.org`, as listed on
onion.torproject.org). It never contacts a clearnet site for this check. Each
probe is bounded by `TOR_PROBE_TIMEOUT` (30 s), so a broken Tor delays the crawl
by at most about a minute and a half instead of several minutes.

- `MaxClientCircuitsPending` — with `--workers` above ~10, the default (32) is
  saturated and healthy hosts time out inside the local Tor;
  `journalctl -u tor@default | grep "circuits pending"` shows whether it is hit.
- `ExtendedErrors` — Tor then says *why* an onion connection failed instead of a
  generic "host unreachable" or a timeout. The crawler records it as the page's
  error: `onion:offline` (descriptor not found: not published) and
  `onion:invalid-address` fail at once; `onion:auth-required` / `onion:auth-wrong`
  (the service is up but private) fail the page without blaming the host;
  `onion:intro-failed`, `onion:rendezvous-failed`, `onion:intro-timeout`,
  `onion:bad-descriptor` (the service exists) are retried like timeouts.
  At start the crawler checks the flag with an
  invalid address that Tor rejects locally (no traffic) and warns if it is off.

## Managed Tor and bridge diagnostics

The settings above use the system daemon. For bridged access — or when the
system daemon cannot reach the network — DarkCrawl can start its own Tor
processes instead (no root, no `/etc/tor` edits, no AppArmor friction):

```bash
# Show what the pluggable transport supports and which bridges bootstrap.
.venv/bin/python -m darkcrawl --tor-check

# Two independent Tor processes; bridge lines come from tor_bridges.toml.
.venv/bin/python -m darkcrawl --tor-mode managed --tor-instances 2 \
    --workers 20 -t http://<onion>/ --max-depth 2
```

Copy `tor_bridges.example.toml` to `tor_bridges.toml`, add your bridges, and
`chmod 600` it: the file contains private bridge certificates. Supported
transports are `obfs4`, `snowflake`, `meek_lite` and `webtunnel`; `prefer`
sets the order. Each instance gets its own `DataDirectory`, SOCKS port,
control port and bridge, so two instances actually add circuit capacity
(two `SocksPort` lines on one daemon would not). Duplicate bridge lines are
ignored unless `allow_duplicate_bridges = true` (they separate circuits but do
not add bridge capacity).

**Where bridges come from.** There is no "request more meek": meek is a
transport with a small set of CDN-fronted bridges, and Tor Browser ships the
built-in one. If only meek works on your network, one instance is the whole
supply; lower `--workers` instead of adding instances. For genuinely new
bridges, request `obfs4`/`webtunnel`/`snowflake` lines from the Tor Project
(https://bridges.torproject.org/, Tor Browser's *Request a bridge*, or mail
`bridges@torproject.org` with `get transport obfs4`). Snowflake needs no
private line: its broker hands out the rendezvous. Networks that only allow a
popular CDN front often block everything else, in which case the stall reason
below tells you which stage was blocked.

A failing bridge reports where Tor stopped, e.g. `stuck at 10% (conn)` (bridge
unreachable) or `stuck at 40% (handshake)` (TLS blocked, often by an
inspecting proxy), followed by a one-line hint in the Problems list.

Several Tor processes can also run **directly** (no bridges), which is what you
want on an unrestricted network when benchmarking instance counts:
`--tor-mode managed --tor-direct --tor-instances 3` (`auto` plus `--tor-direct`
resolves to managed). Each instance gets its own
`DataDirectory`, SOCKS and control port; `TOR_MAX_CIRCUITS_PENDING` (default 128)
sets the per-instance circuit cap.

`--tor-check` prints one line per transport (`OK`, `FAIL`, or `SKIP` when
lyrebird does not advertise it) plus concrete problems (bootstrap timeouts,
CDN reset/502 counts, `No more HSDir`, a transport with no bridge line). All
candidates are checked in parallel, so the check costs about one bootstrap
timeout, not one per bridge. When `--tor-mode auto` cannot reach the external
daemon, the managed pool bootstraps its bridges the same way (in parallel)
before the crawl. `tor_status.json` next to the database holds the live pool
state; the web explorer exposes it at `/api/tor`. The prepared Tor is reused by
`--search-seeds` and `--icons` in the same invocation, so those phases also work
when only a bridge can reach the network.

Bridged links build circuits slowly. With a managed pool the fetch window is
`TOR_BRIDGE_PREFETCH` (default 3) per worker instead of `PREFETCH_PER_WORKER`,
and the crawler warns above ~10–12 workers per bridge. A slow `onion:offline`
answer (≥ `SLOW_ONION_OFFLINE`, default 30 s) is treated as an HSDir timeout and
retried; a fast one still parks the host immediately.
