# fetch.py
import logging
import re
import socket
import time
from dataclasses import dataclass
from urllib.parse import urljoin

import requests

from . import config
from .codes import Onion
from .runtime import stop_event
from .urls import is_crawlable_url

SCRIPT_RE = re.compile(r"<script\b", re.IGNORECASE)
NOSCRIPT_RE = re.compile(r"<noscript\b", re.IGNORECASE)
CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([\w.-]+)", re.IGNORECASE)

# A real browser will not turn these into a usable page, so do not pay for it.
NO_BROWSER_STATUSES = frozenset({400, 404, 410})

# Small, useful subset of headers kept alongside the fetch metadata.
HEADER_KEYS = ("Content-Type", "Server", "Last-Modified", "ETag", "Retry-After")


@dataclass
class LightResult:
    final_url: str
    html: str
    responses: list  # (url, status, "Document"), same shape as drain_network_log
    error: str | None = None
    status_code: int | None = None
    blocked: bool = False  # True when the fetch must not be escalated (e.g. redirect off .onion)
    truncated: bool = False
    headers: dict | None = None
    duration: float = 0.0
    tor_instance: str | None = None
    tor_transport: str | None = None


def make_session(tor_port: int | None = None) -> requests.Session:
    proxy = config.TOR_SOCKS_URL if tor_port is None else f"socks5h://127.0.0.1:{tor_port}"
    session = requests.Session()
    # Ignore HTTP(S)_PROXY / NO_PROXY from the environment; they could route traffic around Tor.
    session.trust_env = False
    session.proxies = {"http": proxy, "https": proxy}
    session.headers.update({
        "User-Agent": config.USER_AGENT,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
    })
    session.max_redirects = config.MAX_REDIRECTS
    return session


def is_onion_url(url: str) -> bool:
    return is_crawlable_url(url)


def _control_command(sock, reader, command: str) -> list[str]:
    """Send one control-port command and return its reply lines (up to the final one)."""
    sock.sendall(command.encode("ascii") + b"\r\n")
    lines = []
    while True:
        raw = reader.readline()
        if not raw:
            raise OSError("control port closed")
        line = raw.decode("ascii", "replace").rstrip("\r\n")
        lines.append(line)
        if len(line) >= 4 and line[3] == " ":  # the final reply line is "250 OK"
            return lines


def _control_cookie_candidates(cookie_path: str | None) -> list[str]:
    if cookie_path:
        return [cookie_path]
    if config.TOR_CONTROL_COOKIE:
        return [config.TOR_CONTROL_COOKIE]
    return list(config.TOR_CONTROL_COOKIE_PATHS)


def _read_control_cookie(cookie_path: str | None) -> bytes | None:
    for path in _control_cookie_candidates(cookie_path):
        try:
            with open(path, "rb") as fh:
                return fh.read(64)
        except OSError:
            continue
    return None


def control_port_for(tor_port: int | None) -> int:
    """Control port matching a SOCKS port, or 0 when the shortcut must be skipped.

    Only the system daemon's control port is implied by its SOCKS port. Another
    daemon (Tor Browser on 9150) may have a different control port, and probing
    9051 would then ask the wrong Tor whether circuits are ready.
    """
    if tor_port is None or tor_port == config.TOR_SOCKS_PORT:
        return config.TOR_CONTROL_PORT
    return 0


def control_circuits_ready(port: int | None = None, cookie_path: str | None = None,
                           timeout: float = 5.0) -> bool | None:
    """Ask the local Tor daemon whether it has working circuits. Sends no traffic.

    None when the control port cannot be used (not listening, no readable cookie,
    authentication refused): the caller then falls back to the other probes.
    A ``port`` of 0 disables the shortcut.
    """
    port = config.TOR_CONTROL_PORT if port is None else port
    if port == 0:
        return None
    cookie = _read_control_cookie(cookie_path)
    if cookie is None:
        return None
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            with sock.makefile("rb") as reader:
                auth = _control_command(sock, reader, "AUTHENTICATE " + cookie.hex())
                if not auth[-1].startswith("250"):
                    return None
                lines = _control_command(sock, reader, "GETINFO status/circuit-established")
    except OSError:
        return None
    return "250-status/circuit-established=1" in lines


def _answers(session: requests.Session, url: str) -> bool:
    """True when the host sends any HTTP answer through Tor (its content is not read).

    Uses the short health-probe budget: a broken Tor must not block the crawl
    for the full page-fetch timeouts (125 s connect each, up to three probes).
    """
    probe = config.TOR_PROBE_TIMEOUT
    try:
        with session.get(url, timeout=(probe, probe), stream=True,
                         allow_redirects=False):
            return True  # headers arrived; the body is never downloaded for a probe
    except requests.RequestException:
        return False


def tor_ok_light(session: requests.Session, references=None,
                 control_port: int | None = None,
                 cookie_path: str | None = None) -> bool:
    """Is Tor working? ``references`` returns hosts the crawl reached recently.

    Order: the control port (no traffic); then the reference hosts, any one of which
    answering proves the circuits; then the Tor Project's own onion service. A failed
    reference host never counts as "Tor is down" by itself.

    ``control_port``/``cookie_path`` select a managed instance's control socket;
    the defaults are the system daemon's.
    """
    ready = control_circuits_ready(control_port, cookie_path)
    if ready is not None:
        return ready
    hosts = list(references() if references else [])[:config.TOR_REFERENCE_PROBES]
    if any(_answers(session, f"http://{host}/") for host in hosts):
        return True
    return _answers(session, f"http://{config.TOR_ONION_CHECK}/")


def wait_for_tor_light(session: requests.Session, delay: float = 30.0,
                       max_delay: float = 300.0,
                       deadline: float | None = None, references=None,
                       control_port: int | None = None,
                       cookie_path: str | None = None) -> bool:
    """Poll the light Tor check until Tor is back, the crawl is stopped or the
    deadline passes. Patient by design: a local outage (captive portal, Tor
    restart) can last hours, and the frontier must not be burned meanwhile.
    """
    wait = delay
    while not stop_event.is_set():
        if deadline is not None and time.time() >= deadline:
            return False
        if deadline is not None:
            wait = min(wait, max(0.0, deadline - time.time()))
            if wait <= 0:
                return False  # do not overshoot --max-hours by a long backoff sleep
        stop_event.wait(wait)
        if stop_event.is_set():
            return False
        if deadline is not None and time.time() >= deadline:
            return False  # a probe can take a while: do not overshoot --max-hours
        if tor_ok_light(session, references, control_port=control_port,
                        cookie_path=cookie_path):
            logging.info("Tor is back, resuming the crawl.")
            return True
        wait = min(wait * 2, max_delay)
        logging.warning("Tor still down, next check in %.0fs", wait)
    return False


def _decode(body: bytes, content_type: str) -> str:
    match = CHARSET_RE.search(content_type)
    encoding = match.group(1) if match else "utf-8"
    try:
        return body.decode(encoding, errors="replace")
    except LookupError:  # unknown charset label from the server
        return body.decode("utf-8", errors="replace")


def _headers(response) -> dict | None:
    kept = {key: response.headers[key] for key in HEADER_KEYS if key in response.headers}
    return kept or None


def fetch_light(session: requests.Session, url: str) -> LightResult:
    responses: list = []
    started = time.monotonic()

    def done(**kwargs) -> LightResult:
        kwargs.setdefault("duration", time.monotonic() - started)
        return LightResult(**kwargs)

    try:
        # Redirects are followed by hand so each target is checked *before* it is
        # requested: an automatic follow would already have contacted a clearnet
        # host by the time we could inspect the redirect chain.
        current = url
        for _hop in range(config.MAX_REDIRECTS + 1):
            # (connect, read): a dead onion fails its circuit/rendezvous early;
            # waiting the full read timeout for it wasted a third of worker time.
            r = session.get(current, timeout=(config.LIGHT_CONNECT_TIMEOUT, config.LIGHT_TIMEOUT),
                            stream=True, allow_redirects=False)
            responses.append((r.url, r.status_code, "Document"))
            if not r.is_redirect:
                break
            target = urljoin(r.url, r.headers.get("Location", ""))
            status, headers = r.status_code, _headers(r)
            r.close()
            if not is_onion_url(target):
                return done(final_url=target, html="", responses=responses,
                            error="redirect to non-onion host", status_code=status,
                            headers=headers, blocked=True)
            current = target
        else:
            r.close()
            return done(final_url=current, html="", responses=responses,
                        error="TooManyRedirects",
                        # The last status keeps this a page-level failure, not a
                        # network one (no Tor health probe for a redirect loop).
                        status_code=responses[-1][1] if responses else None)

        with r:
            headers = _headers(r)

            if r.status_code >= 400:
                return done(final_url=r.url, html="", responses=responses,
                            error=f"HTTP {r.status_code}", status_code=r.status_code,
                            headers=headers)

            content_type = r.headers.get("Content-Type", "")
            if "html" not in content_type.lower():
                # Not a page: nothing to parse, but record the status and headers.
                return done(final_url=r.url, html="", responses=responses,
                            status_code=r.status_code, headers=headers)

            # iter_content yields decoded bytes, so the cap also bounds gzip/deflate expansion.
            body = bytearray()
            truncated = False
            deadline = time.monotonic() + config.LIGHT_DEADLINE
            for chunk in r.iter_content(chunk_size=config.CHUNK_SIZE):
                if chunk:
                    body.extend(chunk)
                if len(body) > config.MAX_BODY_BYTES:
                    # >, not >=: a complete body exactly at the cap is not truncated.
                    del body[config.MAX_BODY_BYTES:]
                    truncated = True
                    break
                # The per-read timeout does not stop slow-drip bodies, so enforce a total budget.
                if time.monotonic() > deadline:
                    truncated = True
                    break

            html = _decode(bytes(body), content_type)
            return done(final_url=r.url, html=html, responses=responses,
                        status_code=r.status_code, headers=headers, truncated=truncated)

    except requests.RequestException as exc:
        # Log the exception class only; its message can contain untrusted server content.
        # (onion_error reads Tor's SOCKS reply code: no server was reached.)
        return done(final_url=current, html="", responses=responses,
                    error=onion_error(exc) or type(exc).__name__)


# Tor's extended SOCKS5 replies for onion services (proposal 304), sent only on
# a SocksPort with the ExtendedErrors flag. Without it every case below is the
# generic 0x04 "Host unreachable" (or a timeout).
ONION_ERRORS = {
    0xF0: Onion.OFFLINE,            # descriptor not found: the service is not published
    0xF1: Onion.BAD_DESCRIPTOR,
    0xF2: Onion.INTRO_FAILED,
    0xF3: Onion.RENDEZVOUS_FAILED,
    0xF4: Onion.AUTH_REQUIRED,      # up, but restricted to authorized clients
    0xF5: Onion.AUTH_WRONG,
    0xF6: Onion.INVALID_ADDRESS,
    0xF7: Onion.INTRO_TIMEOUT,
}
_SOCKS_REPLY = re.compile(r"\b0x(f[0-7])\b", re.IGNORECASE)


def onion_error(exc: BaseException) -> str | None:
    """``onion:...`` for a Tor extended SOCKS reply in ``exc`` (PySocks raises
    "0xf0: Unknown error", wrapped by urllib3/requests), else None."""
    if not isinstance(exc, (requests.exceptions.ConnectionError, OSError)):
        return None
    match = _SOCKS_REPLY.search(str(exc)[:2000])
    return ONION_ERRORS.get(int(match.group(1), 16)) if match else None


# A syntactically valid but checksum-invalid v3 address: Tor rejects it locally,
# without any network traffic, with 0xF6 when ExtendedErrors is on.
_INVALID_ONION = "a" * 55 + "d.onion"


def extended_errors_enabled(session) -> bool:
    """Whether the Tor SOCKS port reports onion failures in detail."""
    try:
        session.get(f"http://{_INVALID_ONION}/", timeout=(15, 15), allow_redirects=False)
    except requests.RequestException as exc:
        return onion_error(exc) == Onion.INVALID_ADDRESS
    return False


def needs_browser(result: LightResult, link_count: int,
                  browser_tried: bool = False) -> bool:
    """Escalate to Selenium only when a browser can actually change the outcome."""
    if result.blocked:
        return False  # e.g. a redirect off onion space: the browser must not see it
    if browser_tried:
        return False  # already failed once with a browser: never pay for both tiers again
    if result.error == "TooManyRedirects":
        return False  # a redirect loop is not fixed by another user agent
    if result.error:
        if result.status_code in NO_BROWSER_STATUSES:
            return False  # 404/410 stay 404 in a browser too
        if result.status_code is None:
            # No HTTP response at all: connection / timeout / TLS failure. The
            # browser shares the same Tor proxy, so it cannot reach the host
            # either. Escalating these only burns ~30s per dead host and yields
            # error pages titled with the onion domain.
            return False
        return True       # an HTTP error may be UA-specific: a browser can differ
    if result.truncated:
        return True       # we did not see the whole page, so link extraction is incomplete
    if not result.html:
        return False      # non-HTML resource; the browser would not help
    if link_count == 0 and (SCRIPT_RE.search(result.html) or NOSCRIPT_RE.search(result.html)):
        return True
    return False
