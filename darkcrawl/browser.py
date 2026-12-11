# browser.py
import json
import logging
import os
import shutil
import time
from urllib.parse import urlsplit

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.driver_finder import DriverFinder
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from . import config
from .fetch import control_circuits_ready
from .runtime import stop_event

# Selenium Manager (which locates chromedriver) otherwise contacts
# googlechromelabs.github.io and sends usage statistics to plausible.io on every
# browser start -- directly over the clearnet, not through Tor. Keep it offline
# and silent; it then uses the chromedriver already installed or cached.
os.environ.setdefault("SE_AVOID_STATS", "true")
os.environ.setdefault("SE_OFFLINE", "true")

# Injected before any page script: messages to Web Workers are delivered 2 s
# late. Proof-of-work challenges (Anubis) solve in well under a second and
# submit at once; the delay lets drain_network_log re-plant the challenge's
# Secure cookie first (see rescue_secure_cookies). Harmless for crawling.
WORKER_DELAY_JS = """
(() => {
  const Native = window.Worker;
  if (!Native) return;
  function Delayed(...args) {
    const worker = new Native(...args);
    const post = worker.postMessage.bind(worker);
    worker.postMessage = (...msg) => { setTimeout(() => post(...msg), 2000); };
    return worker;
  }
  Delayed.prototype = Native.prototype;
  window.Worker = Delayed;
})();
"""


def parse_set_cookie(line: str):
    """``name=value; Attr; Attr=x`` -> (name, value, {attr_lower: value or True})."""
    parts = [p.strip() for p in line.split(";")]
    name, sep, value = parts[0].partition("=")
    if not sep or not name.strip():
        return None
    attrs = {}
    for part in parts[1:]:
        key, _, val = part.partition("=")
        if key:
            attrs[key.strip().lower()] = val.strip() if "=" in part else True
    return name.strip(), value.strip(), attrs


def onion_http(url: str | None) -> bool:
    if not url:
        return False
    parts = urlsplit(url)
    return parts.scheme == "http" and (parts.hostname or "").endswith(".onion")


def rescue_secure_cookies(driver, url: str, header: str) -> int:
    """Store ``Secure`` cookies Chrome silently dropped on a plain-http onion.

    Tor Browser treats .onion as a secure origin, so sites (Anubis in
    particular) set ``Secure; SameSite=None; Partitioned`` cookies over http.
    Chrome refuses them, which made every Anubis challenge fail ("Oh noes!
    cookies disabled") even though the proof-of-work was solved. Re-planting
    them through CDP without the Secure flag lets the challenge pass.
    """
    planted = 0
    for line in header.split("\n"):
        parsed = parse_set_cookie(line)
        if not parsed:
            continue
        name, value, attrs = parsed
        if "secure" not in attrs:
            continue  # Chrome stored it itself
        if attrs.get("max-age") in ("0", "-1") or not value:
            # Deletions are not replayed: Anubis's challenge page deletes the auth
            # cookie just obtained when it is read in the same batch. A stale
            # cookie is harmless (the server validates every one).
            continue
        try:
            cookie = {"name": name, "value": value, "url": url, "path": attrs.get("path") or "/",
                      "secure": False, "httpOnly": "httponly" in attrs, "sameSite": "Lax"}
            max_age = attrs.get("max-age")
            if isinstance(max_age, str) and max_age.isdigit():
                cookie["expires"] = time.time() + int(max_age)
            driver.execute_cdp_cmd("Network.setCookie", cookie)
            planted += 1
        except Exception as e:  # a bad cookie must never break the page fetch
            logging.debug("Could not re-plant cookie %s for %s: %s", name, url, e)
    return planted


def drain_network_log(driver) -> list:
    """Return (url, status_code, resource_type) for every response since the last call.

    Also re-plants Secure cookies Chrome dropped on plain-http onions (see
    rescue_secure_cookies), so it must be called while a page is loading.
    """
    responses = []
    request_urls = getattr(driver, "_darkcrawl_request_urls", None)
    if request_urls is None or len(request_urls) > 5000:
        request_urls = {}
        try:
            driver._darkcrawl_request_urls = request_urls
        except Exception:
            pass
    cookie_headers = []  # (url, status, set-cookie) captured at the hop that sent it
    for entry in driver.get_log("performance"):
        try:
            message = json.loads(entry["message"])["message"]
        except (KeyError, ValueError, TypeError):
            continue  # malformed performance-log entry: skip, do not crash the pass
        method = message.get("method")
        params = message.get("params") or {}
        if method == "Network.requestWillBeSent":
            request_urls[params.get("requestId")] = (params.get("request") or {}).get("url")
        elif method == "Network.responseReceivedExtraInfo":
            # CDP reuses one requestId for a whole redirect chain: resolve the
            # URL and status *now*, or a later hop overwrites this one.
            url = request_urls.get(params.get("requestId"))
            status = params.get("statusCode")
            for key, value in (params.get("headers") or {}).items():
                if key.lower() == "set-cookie" and isinstance(value, str):
                    cookie_headers.append((url, status, value))
        elif method == "Network.responseReceived":
            response = params.get("response")
            if not response:
                continue
            request_urls.setdefault(params.get("requestId"), response.get("url"))
            responses.append((response.get("url"), response.get("status"), params.get("type")))
    for url, status, header in cookie_headers:
        if url and onion_http(url) and rescue_secure_cookies(driver, url, header):
            if 300 <= (status or 0) < 400:
                # Chrome followed this redirect before the cookies it sets could be
                # re-planted (e.g. Anubis's pass-challenge -> page): load again.
                try:
                    driver._darkcrawl_reload = True
                except Exception:
                    pass
    return responses


def take_reload_request(driver) -> bool:
    """True once after drain_network_log re-planted cookies from a redirect."""
    if getattr(driver, "_darkcrawl_reload", False):
        driver._darkcrawl_reload = False
        return True
    return False

def quit_driver(driver):
    try:
        driver.quit()
    except Exception:
        pass  # chromedriver usually died from the same Ctrl+C

def driver_alive(driver) -> bool:
    try:
        driver.window_handles  # raises if chromedriver or Chrome has died
        return True
    except Exception:
        return False

def restart_after_crash(driver, page: str, tor_port: int | None = None,
                        control_port: int | None = None,
                        cookie_path: str | None = None):
    """Replace a dead browser. Returns the new driver, or None if Tor cannot be reached
    with a fresh browser. Page state is handled by the caller."""
    if stop_event.is_set():
        return None
    if driver is None:
        logging.info("Starting browser for %s", page)
    else:
        logging.warning("Browser stopped responding on %s, restarting", page)
    quit_driver(driver)

    for attempt in range(1, 4):
        if stop_event.is_set():
            return None
        try:
            new_driver = make_driver(tor_port)
        except Exception as e:
            logging.error("Could not start browser (%d/3): %s", attempt, e)
        else:
            if tor_ok(new_driver, control_port=control_port, cookie_path=cookie_path):
                return new_driver
            quit_driver(new_driver)
            logging.warning("Browser restarted but Tor is not ready (%d/3)", attempt)
        if attempt < 3:  # no point sleeping after the final failed attempt
            stop_event.wait(10 * attempt)

    logging.error("Could not restart the browser with Tor working. Pending URLs are kept.")
    return None

# Browser sandbox: "auto" uses bubblewrap when installed, "on" requires it,
# "off" runs Chrome directly. Set from the command line (--browser-sandbox).
SANDBOX = {"mode": "auto", "warned": False}


def bwrap_path() -> str | None:
    return shutil.which("bwrap")


def sandbox_args(driver_path: str) -> list[str]:
    """bubblewrap arguments running chromedriver (and the Chrome it starts) with
    the system read-only and an empty, throwaway home, /tmp and /run.

    Crawled pages run hostile JavaScript: a Chrome exploit would land in a
    private PID/IPC/user namespace that cannot see the user's files, the crawl
    databases, other processes or the session bus. The network namespace is
    shared because Chrome must reach Tor and chromedriver's port on localhost;
    its traffic is already forced through Tor by the proxy flags.
    """
    args = ["--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc",
            "--ro-bind", "/sys", "/sys"]
    # /etc must be readable, but it is not harmless: Tor's bridge lines live in
    # /etc/tor/torrc. Shadow the Tor config directories with empty tmpfs so a
    # browser exploit cannot read them.
    for hidden in ("/etc/tor", "/etc/tor-browser"):
        if os.path.isdir(hidden):
            args += ["--tmpfs", hidden]
    for top in ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32"):
        if os.path.islink(top):
            args += ["--symlink", os.readlink(top), top]
        elif os.path.isdir(top):
            args += ["--ro-bind", top, top]
    for extra in ("/opt",):  # browsers installed outside /usr
        if os.path.isdir(extra):
            args += ["--ro-bind", extra, extra]
    args += ["--proc", "/proc", "--dev", "/dev",
             "--tmpfs", "/tmp", "--tmpfs", "/run", "--tmpfs", "/home", "--tmpfs", "/root",
             "--tmpfs", "/var", "--dir", "/tmp/home",
             "--ro-bind", driver_path, "/run/chromedriver",
             "--setenv", "HOME", "/tmp/home", "--setenv", "XDG_CONFIG_HOME", "/tmp/home/.config",
             "--setenv", "XDG_CACHE_HOME", "/tmp/home/.cache",
             "--unsetenv", "DBUS_SESSION_BUS_ADDRESS", "--unsetenv", "XAUTHORITY",
             "--unsetenv", "DISPLAY", "--unsetenv", "WAYLAND_DISPLAY",
             "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
             "--unshare-cgroup-try", "--die-with-parent", "--new-session",
             "/run/chromedriver"]
    return args


class SandboxedService(Service):
    """chromedriver started as ``bwrap <sandbox args> chromedriver --port=N``."""

    def __init__(self, bwrap: str, driver_path: str, **kwargs):
        super().__init__(executable_path=bwrap, **kwargs)
        # Selenium's Service honours SE_CHROMEDRIVER and would replace the bwrap
        # executable with it, silently running chromedriver outside the sandbox.
        self._path = bwrap
        self._sandbox = sandbox_args(driver_path)

    def env_path(self):
        return None

    def command_line_args(self) -> list[str]:
        return self._sandbox + super().command_line_args()


def _service(options) -> Service:
    mode = SANDBOX["mode"]
    bwrap = bwrap_path() if mode != "off" else None
    if mode == "off" or (bwrap is None and mode == "auto"):
        if mode == "auto" and not SANDBOX["warned"]:
            from .console import emit
            logging.error("bubblewrap (bwrap) not found: the browser runs UNSANDBOXED. "
                          "Install it (apt install bubblewrap), or pass --browser-sandbox on "
                          "to refuse running the browser tier at all.")
            emit("ERROR", "browser tier is running unsandboxed (bwrap not found) — "
                          "hostile JavaScript is not isolated", "error")
            SANDBOX["warned"] = True
        return Service()
    if bwrap is None:
        raise RuntimeError("--browser-sandbox on, but bubblewrap (bwrap) is not installed")
    finder = DriverFinder(Service(), options)
    driver_path, browser_path = finder.get_driver_path(), finder.get_browser_path()
    if browser_path:
        options.binary_location = browser_path
    logging.debug("Browser sandboxed with bubblewrap (%s)", driver_path)
    return SandboxedService(bwrap, driver_path)


def make_driver(tor_port: int | None = None):
    proxy = config.TOR_PROXY if tor_port is None else f"socks5://127.0.0.1:{tor_port}"
    options = webdriver.ChromeOptions()
    for arg in (
        "--headless=new",
        "--disable-dev-shm-usage",
        "--disable-extensions",
        "--disable-gpu",
        f"--user-agent={config.USER_AGENT}",
        # Never resolve anything outside the SOCKS proxy, except the proxy itself.
        "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
        f"--proxy-server={proxy}",
        # Chrome bypasses the proxy for loopback by default, which would let a
        # crawled page's JavaScript reach local services (this explorer, the Tor
        # control port...). "<-loopback>" removes that implicit bypass.
        "--proxy-bypass-list=<-loopback>",
    ):
        options.add_argument(arg)
    # Ask Chrome to keep a performance log, which contains network events
    options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    # Disable WebRTC leaks of real IP
    options.add_experimental_option("prefs", {"webrtc.ip_handling_policy": "disable_non_proxied_udp"})

    driver = webdriver.Chrome(service=_service(options), options=options)
    try:
        driver.execute_cdp_cmd("Network.enable", {})
        driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": config.BLOCKED_RESOURCE_PATTERNS})
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": WORKER_DELAY_JS})
        driver.set_page_load_timeout(90)
    except Exception:
        quit_driver(driver)  # do not leak a half-configured Chrome
        raise
    return driver

def tor_ok(driver, references=None, control_port: int | None = None,
           cookie_path: str | None = None) -> bool:
    """Is Tor working? Same order as fetch.tor_ok_light, but the fallbacks load pages
    in the browser: the control port first (no traffic), then the reference hosts,
    then the Tor Project's own onion service. Never a clearnet site."""
    ready = control_circuits_ready(control_port, cookie_path)
    if ready is not None:
        return ready
    hosts = list(references() if references else [])[:config.TOR_REFERENCE_PROBES]
    for url in [f"http://{host}/" for host in hosts] + [f"http://{config.TOR_ONION_CHECK}/"]:
        try:
            driver.get(url)
            WebDriverWait(driver, 30).until(EC.presence_of_element_located((By.TAG_NAME, "body")))
            if not driver.current_url.startswith("chrome-error://"):
                return True
        except Exception as e:
            logging.debug("Tor probe through %s failed: %s", url, e)
    return False


def wait_for_tor(driver, attempts: int = 3, delay: float = 20,
                 control_port: int | None = None,
                 cookie_path: str | None = None) -> bool:
    """Poll the Tor check page until Tor is back, or give up."""
    for attempt in range(1, attempts + 1):
        if stop_event.wait(delay):
            return False
        if tor_ok(driver, control_port=control_port, cookie_path=cookie_path):
            return True
        logging.warning("Tor not ready (attempt %d/%d)", attempt, attempts)
    return False