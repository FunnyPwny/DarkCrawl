"""Optional, dependency-free colouring for DarkCrawl's console output.

Colour is off by default when stdout is not a TTY (so logs and piped output stay
clean) and can be forced on/off with ``--color`` or the ``NO_COLOR`` /
``FORCE_COLOR`` environment variables (https://no-color.org).
"""
import copy
import logging
import os
import re
import sys
from datetime import datetime

from .codes import Onion, Tag

# C0/C1 control characters, ESC included, plus bidi/zero-width format
# characters (Cf): text from crawled sites must never be able to drive the
# operator's terminal (colours, cursor moves, window titles) or reorder it.
_CONTROL_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


def clean_text(text) -> str:
    """Single printable line: control characters become spaces, whitespace collapses."""
    return " ".join(_CONTROL_RE.sub(" ", str(text or "")).split())

_MODE = "auto"
_ENABLED = False

_RESET = "\033[0m"
_CODES = {
    "debug": "2;37",
    "info": "36",
    "ok": "32",
    "warning": "33",
    "warn": "33",
    "error": "31",
    "heading": "1;36",
    "label": "1",
    "number": "35",
    "dim": "2",
    "magenta": "35",
    "plain": "0",
}


def configure(mode: str = "auto") -> None:
    """Set the colour mode: ``auto``, ``always`` or ``never``."""
    global _MODE, _ENABLED
    mode = (mode or "auto").lower()
    if mode not in ("auto", "always", "never"):
        mode = "auto"
    _MODE = mode

    if mode == "never":
        enabled = False
    elif mode == "always":
        enabled = True
    else:  # auto
        enabled = bool(getattr(sys.stdout, "isatty", lambda: False)()) \
            and os.environ.get("NO_COLOR") is None

    if mode == "auto" and os.environ.get("FORCE_COLOR"):
        # The environment only decides in auto mode: an explicit --color never
        # (e.g. for a log file) must not be overridden.
        enabled = True
    _ENABLED = enabled


def enabled() -> bool:
    return _ENABLED


def paint(text, role: str = "info") -> str:
    """Wrap *text* in an ANSI colour sequence when colour is enabled."""
    if not _ENABLED or role == "plain":
        return str(text)
    code = _CODES.get(role.lower(), _CODES["info"])
    return f"\033[{code}m{text}{_RESET}"


def _timestamp() -> str:
    now = datetime.now()
    return now.strftime("%Y-%m-%d %H:%M:%S,") + f"{now.microsecond // 1000:03d}"


def emit(level: str = "INFO", message: str = "", role: str | None = None) -> None:
    """Print one message using the same layout as the logging formatter."""
    level = (level or "INFO").upper()
    if role is None:
        role = {"DEBUG": "debug", "INFO": "info", "WARNING": "warning",
                "WARN": "warning", "ERROR": "error", "CRITICAL": "error"}.get(level, "info")
    line = f"{_timestamp()} {level} {message}"
    print(paint(line, role))


TAGS = {
    Tag.SUCCESS: "success",
    Tag.BROWSER: "browser",
    Tag.CAPTCHA: "warning",
    Tag.NETFAIL: "error",
    Tag.RETRY: "warning",
    Tag.SKIPPED: "dim",
}
TAG_WIDTH = max(len(tag) for tag in TAGS) + 2  # brackets included
DETAIL_CHARS = 40

# Colour of a detail, from its content: Tor replies, captcha outcomes, network errors.
ONION_ROLES = {
    "offline": "error", "invalid-address": "error",
    "bad-descriptor": "warning", "intro-failed": "warning",
    "rendezvous-failed": "warning", "intro-timeout": "warning",
    "auth-required": "magenta", "auth-wrong": "magenta",
}
NETWORK_DETAILS = frozenset({"ConnectTimeout", "ConnectionError", "ReadTimeout", "ProxyError",
                             "ChunkedEncodingError", "timed out", "unreachable",
                             "Tor/proxy"})
CAPTCHA_ROLES = {"solved": "ok", "readable": "warning", "blocked": "error"}


def detail_role(tag: str, detail: str) -> str:
    """Colour role for a detail: titles stay plain, errors and outcomes are coloured."""
    if detail.startswith(Onion.PREFIX):
        return ONION_ROLES.get(detail[len(Onion.PREFIX):], "warning")
    if tag == Tag.CAPTCHA and ":" in detail:
        return CAPTCHA_ROLES.get(detail.rsplit(":", 1)[1], "plain")
    if detail == "tor-down":
        return "error"
    if detail.startswith(tuple(NETWORK_DETAILS)):
        return "warning"
    if detail.startswith("HTTP "):
        return "dim"
    if tag == Tag.SUCCESS:
        return "plain"
    return "magenta" if detail.startswith("captcha:") else "plain"


def progress(tag: str, url: str, detail: str | None = None,
             level: int = logging.INFO) -> None:
    """Log one crawl event as ``[TAG] url | detail``; tags come from TAGS only."""
    if tag not in TAGS:
        raise ValueError(f"unknown progress tag {tag!r}")
    label = paint(f"[{tag}]".ljust(TAG_WIDTH), TAGS[tag])
    url = clean_text(url)
    message = f"{label} {url}"
    if detail:
        detail = clean_text(detail)[:DETAIL_CHARS]
        message += f" | {paint(detail, detail_role(tag, detail))}"
    logging.log(level, message)


class ColorFormatter(logging.Formatter):
    """Logging formatter that colours the level name only."""

    def format(self, record):
        if _ENABLED:
            record = copy.copy(record)
            record.levelname = paint(record.levelname, record.levelname.lower())
        return super().format(record)


def setup_logging(debug: bool, quiet: bool, color: str = "auto",
                  fmt: str = "%(asctime)s %(levelname)s %(message)s") -> None:
    configure(color)
    level = logging.DEBUG if debug else (logging.ERROR if quiet else logging.INFO)
    handler = logging.StreamHandler()
    handler.setFormatter(ColorFormatter(fmt))
    logging.basicConfig(level=level, handlers=[handler], force=True)
    logging.getLogger("urllib3").setLevel(logging.ERROR)  # hide Selenium's retry chatter
    logging.getLogger("selenium").setLevel(logging.ERROR)


__all__ = ["clean_text", "configure", "enabled", "paint", "emit", "progress",
           "ColorFormatter", "setup_logging"]
