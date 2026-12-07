# urls.py
import base64
import hashlib
import re
from urllib.parse import parse_qsl, unquote, urlencode, urlparse

ONION_RE = re.compile(r"\b[a-z2-7]{56}\.onion\b", re.IGNORECASE)
V3_HOST_RE = re.compile(r"[a-z2-7]{56}\.onion")
TRACKING_KEYS = frozenset({
    "fbclid", "gclid", "gclsrc", "dclid", "msclkid", "mc_cid", "mc_eid",
    "ref", "ref_src", "source", "utm_source",
})
SLASH_RE = re.compile(r"/{2,}")
# Escapes whose decoding would change the URL's meaning ("/", "?", "#", "%"):
# they stay encoded so a path segment never turns into a query or fragment.
RESERVED_ESCAPE_RE = re.compile(r"(%(?:2[fF]|3[fF]|23|25))")


def _unquote_path(path: str) -> str:
    """Percent-decode a path except reserved escapes (idempotent)."""
    parts = RESERVED_ESCAPE_RE.split(path)
    return "".join(part.upper() if i % 2 else unquote(part) for i, part in enumerate(parts))


def is_v3_onion(host: str) -> bool:
    """Check the format and checksum of a v3 onion hostname (rend-spec-v3)."""
    host = (host or "").lower()
    if not V3_HOST_RE.fullmatch(host):
        return False
    try:
        # 56 base32 characters decode to exactly 35 bytes, so no padding is needed.
        raw = base64.b32decode(host[: -len(".onion")].upper())
    except ValueError:
        return False
    pubkey, checksum, version = raw[:32], raw[32:34], raw[34]
    expected = hashlib.sha3_256(b".onion checksum" + pubkey + bytes([version])).digest()[:2]
    return version == 3 and checksum == expected


def canonical_path(parsed) -> str:
    """Normalise a URL path+query so equivalent pages share one DB identity."""
    path = _unquote_path(parsed.path or "/")
    path = SLASH_RE.sub("/", path)
    if not path.startswith("/"):
        path = "/" + path
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"

    pairs = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        lower = key.lower()
        if lower.startswith("utm_") or lower in TRACKING_KEYS:
            continue
        pairs.append((key, value))
    pairs.sort()
    query = urlencode(pairs, doseq=True)
    return f"{path}?{query}" if query else path


# Pagination suffixes ("page-3", "pg12") are one family, not one each.
_PAGING_RE = re.compile(r"(?:page|pg|p)-?\d+", re.IGNORECASE)
# Minimum length for a random-token segment (see _id_like_segment).
_RANDOM_SEGMENT_MIN = 8


def _id_like_segment(part: str) -> bool:
    """True for segments that stand for a varying id.

    Numeric segments and long hex digests are the classic cases. Random
    base62 tokens (share/file ids like "FDJRa8VGVyGbnX") are recognised by
    length + alphanumeric + at least one digit + both letter cases, so real
    words ("sha256sums" has no upper case, "Download" no digit) stay literal.
    """
    if part.isdigit():
        return True
    if len(part) >= 16 and re.fullmatch(r"[a-f0-9]+", part, re.I):
        return True
    return (len(part) >= _RANDOM_SEGMENT_MIN and part.isalnum()
            and any(c.isdigit() for c in part)
            and any(c.isupper() for c in part)
            and any(c.islower() for c in part))


def path_pattern(path: str) -> str:
    """Replace id-like path segments so templated URL families can be capped."""
    parts = path.split("?")[0].split("/")
    normalised = []
    for part in parts:
        if _PAGING_RE.fullmatch(part):
            normalised.append("page-{id}")
        elif _id_like_segment(part):
            normalised.append("{id}")
        else:
            normalised.append(part)
    return "/".join(normalised)


def parse_seed(url: str):
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or not is_v3_onion(host):
        raise ValueError(f"Not a v3 .onion URL: {url}")
    if p.port not in (None, 80, 443):
        raise ValueError(f"Non-default port is not supported: {url}")  # or keep the port in the identity
    return host, p.scheme, canonical_path(p)
