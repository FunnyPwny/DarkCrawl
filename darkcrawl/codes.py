"""Named constants for page states, progress tags and Tor error replies.

The values are stored in the database and printed in the log, so changing a
value here changes existing data: keep them stable. This module imports nothing,
so every other module can use it.
"""


class State:
    """Frontier states (stored in frontier.state through STATE_CODES)."""
    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"
    RUNNING = "running"
    CAPTCHA = "captcha"


class Tag:
    """Progress tags printed by console.progress(), one per crawl event."""
    SUCCESS = "success"
    BROWSER = "browser"
    CAPTCHA = "CAPTCHA"
    NETFAIL = "NetFail"
    RETRY = "retry"
    SKIPPED = "skipped"


class Onion:
    """Tor's extended SOCKS replies for onion services (ExtendedErrors)."""
    PREFIX = "onion:"
    OFFLINE = "onion:offline"
    BAD_DESCRIPTOR = "onion:bad-descriptor"
    INTRO_FAILED = "onion:intro-failed"
    RENDEZVOUS_FAILED = "onion:rendezvous-failed"
    INTRO_TIMEOUT = "onion:intro-timeout"
    AUTH_REQUIRED = "onion:auth-required"
    AUTH_WRONG = "onion:auth-wrong"
    INVALID_ADDRESS = "onion:invalid-address"
