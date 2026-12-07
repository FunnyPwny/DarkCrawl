# captcha.py
"""CAPTCHA / anti-bot challenge detection for both fetch tiers.

Detection runs *before* escalation in the light pass: an unsolvable text or
image challenge must not pay for a Selenium start. JavaScript proof-of-work
challenges (Anubis, Cloudflare, Turnstile) are marked as browser-clearable, so
they still escalate — and are re-checked after the browser loads.

We only detect and flag. Automated solving is intentionally out of scope:
third-party solvers would expose the onion URL and our interest in it.
"""
import logging
import re
from dataclasses import dataclass

from . import config
from .parsing import visible_text

PASSWORD_INPUT_RE = re.compile(r"<input[^>]*type\s*=\s*[\"']?password", re.I)
CONFIRM_FIELD_RE = re.compile(
    r"<input[^>]*(?:name|id)\s*=\s*[\"'][^\"']*(?:confirm|repeat|retype|password2|pass2)", re.I)
SIGNUP_TEXT_RE = re.compile(r"sign ?up|register|create (?:an |your )?account|new account", re.I)
LOGIN_TEXT_RE = re.compile(r"log ?in|sign ?in", re.I)


def form_context(html: str) -> str:
    """What kind of form the page offers: 'registration', 'login' or 'none'.

    Read-only classification: the page is inspected, nothing is filled in or submitted.
    A confirm-password field, or sign-up wording without any login wording, means a
    registration form; a password field alone means a login form.
    """
    if not html or not PASSWORD_INPUT_RE.search(html):
        return "none"
    if CONFIRM_FIELD_RE.search(html):
        return "registration"
    if SIGNUP_TEXT_RE.search(html) and not LOGIN_TEXT_RE.search(html):
        return "registration"
    return "login"


def context_of(html: str, challenge=None) -> str | None:
    """Where a CAPTCHA sits: on a login or registration form, or on a page without a form
    (a challenge gate). None when there is no challenge at all."""
    if challenge is None:
        return None
    form = form_context(html)
    return form if form != "none" else "challenge"


@dataclass
class CaptchaInfo:
    kind: str
    signals: int
    browser_can_clear: bool


# A single strong marker is enough to flag a page.
STRONG_PATTERNS = (
    ("recaptcha", re.compile(
        r"\bg-recaptcha\b|g-recaptcha-response|recaptcha[/._-]api|"
        r"google\.com/recaptcha|recaptcha__", re.I)),
    ("hcaptcha", re.compile(
        r"h-captcha-response|hcaptcha\.com|hsandbox\.hcaptcha", re.I)),
    ("turnstile", re.compile(
        r"cf-turnstile-response|challenges\.cloudflare\.com", re.I)),
    ("cloudflare", re.compile(
        r"cf-challenge-running|cf-chl_|__cf_chl_|checking your browser", re.I)),
    ("anubis", re.compile(
        # "proof of work" alone is not a marker: it is everywhere on crypto sites.
        r"making sure you(?:'re| are) not a bot|(?:^|/)anubis(?:\.js|/|$)|"
        r"\.within\.website/", re.I)),
    ("text", re.compile(
        r"<input[^>]*(?:name|id)\s*=\s*[\"']captcha[\"']", re.I)),
)

# Weak hints need two distinct kinds (or three hits) to avoid false positives
# on pages that merely discuss CAPTCHAs.
WEAK_PATTERNS = (
    ("captcha", re.compile(r"\bcaptcha\b", re.I)),
    ("human", re.compile(
        r"verify you(?:'re| are) human|are you a human|prove you(?:'re| are) human", re.I)),
    ("robot", re.compile(r"i(?:'m| am) not a robot", re.I)),
    ("code", re.compile(
        r"enter the (?:security |verification )?code|type the (?:characters|code)", re.I)),
    ("bot", re.compile(r"bot (?:check|protection|verification)|anti[- ]bot", re.I)),
)

BROWSER_CAN_CLEAR = {
    "recaptcha": True,   # invisible v3 clears itself; v2 is re-checked after load
    "hcaptcha": False,
    "turnstile": True,
    "cloudflare": True,
    "anubis": True,
    "text": False,
    "generic": False,
}


def visible_text_length(html: str) -> int:
    """Length of the text a reader would see (scripts/styles/markup removed)."""
    return len(visible_text(html))


def is_readable(html: str, link_count: int) -> bool:
    """True when the page has real content besides a challenge widget.

    A full-page challenge (interstitial, "verify you are human" gate) has little
    text and few links; a forum or market page with a reCAPTCHA on its login form
    has plenty of both, so it can be indexed even though the widget is flagged.
    """
    return (link_count >= config.READABLE_MIN_LINKS
            and visible_text_length(html) >= config.READABLE_MIN_TEXT)


def detect_captcha(html: str) -> CaptchaInfo | None:
    """Return challenge info for an HTML document, or None for a normal page."""
    if not html:
        return None

    strong_hits: dict[str, int] = {}
    for kind, pattern in STRONG_PATTERNS:
        count = len(pattern.findall(html))
        if count:
            strong_hits[kind] = count
    if strong_hits:
        kind = max(strong_hits, key=lambda k: strong_hits[k])
        return CaptchaInfo(kind, strong_hits[kind], BROWSER_CAN_CLEAR.get(kind, False))

    weak_kinds: set[str] = set()
    weak_hits = 0
    for kind, pattern in WEAK_PATTERNS:
        count = len(pattern.findall(html))
        if count:
            weak_kinds.add(kind)
            weak_hits += count
    if len(weak_kinds) >= 2 or weak_hits >= 3:
        kind = weak_kinds.pop() if len(weak_kinds) == 1 else "generic"
        return CaptchaInfo(kind, weak_hits, BROWSER_CAN_CLEAR.get(kind, False))
    return None


# Selenium runs this as a function body: without the leading ``return`` the
# result of the IIFE is discarded and the probe never detects anything.
_DOM_JS = """/* darkcrawl-captcha-probe */
return (function () {
  const kinds = [];
  const selectors = {
    recaptcha: 'iframe[src*="recaptcha"], [name="g-recaptcha-response"], .g-recaptcha',
    hcaptcha: 'iframe[src*="hcaptcha"], [name="h-captcha-response"], .h-captcha',
    turnstile: 'iframe[src*="turnstile"], [name="cf-turnstile-response"], .cf-turnstile'
  };
  for (const kind of Object.keys(selectors)) {
    try { if (document.querySelector(selectors[kind])) kinds.push(kind); } catch (e) {}
  }
  const text = (document.body ? document.body.innerText || '' : '').toLowerCase();
  if (text.indexOf('verify you are human') >= 0 || text.indexOf("you're not a bot") >= 0 ||
      text.indexOf('not a robot') >= 0) {
    kinds.push('text');
  }
  return kinds;
})()
"""


def detect_captcha_dom(driver, page_url: str = "") -> CaptchaInfo | None:
    """Look for challenge widgets injected into the live DOM by JavaScript."""
    try:
        kinds = driver.execute_script(_DOM_JS)
    except Exception as e:
        logging.debug("CAPTCHA DOM probe failed for %s: %s", page_url, e)
        return None
    if not isinstance(kinds, (list, tuple)):
        return None
    valid = [k for k in kinds if isinstance(k, str) and k in BROWSER_CAN_CLEAR]
    if not valid:
        return None
    kind = valid[0]
    return CaptchaInfo(kind, len(valid), BROWSER_CAN_CLEAR[kind])


