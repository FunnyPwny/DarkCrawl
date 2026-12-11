# urls.py
import base64
import functools
import hashlib
import re
import unicodedata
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
    """Percent-decode a path, keeping reserved escapes and re-encoding controls.

    Decoding is idempotent: ``%2F``-style reserved escapes stay as they are, and
    decoded C0/C1/format characters (``%0A``, ``%09``…) are percent-encoded again
    because ``urlparse`` would strip or reinterpret them on the next pass.
    """
    parts = RESERVED_ESCAPE_RE.split(path)
    out = []
    for i, part in enumerate(parts):
        if i % 2:
            out.append(part.upper())  # reserved escape: keep %XX
            continue
        decoded = unquote(part).replace("%", "%25")  # a leftover % would decode next pass
        out.append("".join(
            ch if unicodedata.category(ch)[0] != "C"
            else "".join(f"%{b:02X}" for b in ch.encode("utf-8"))
            for ch in decoded))
    return "".join(out)


@functools.lru_cache(maxsize=65536)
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


def is_crawlable_url(url: str) -> bool:
    """True for an http(s) v3 onion URL on its scheme's default port.

    The same rule the link parser applies: a redirect target must not be
    contacted on a port whose content would be stored under another identity.
    """
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        port = p.port
    except ValueError:
        return False
    return (p.scheme in ("http", "https") and is_v3_onion(host)
            and port in (None, 80 if p.scheme == "http" else 443))


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 §5.2.4: /a/../b -> /b, /a/./b -> /a/b."""
    out: list[str] = []
    for segment in path.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if out:
                out.pop()
            continue
        out.append(segment)
    leading = path.startswith("/")
    trailing = path.endswith(("/", "/.", "/.."))
    result = ("/" if leading else "") + "/".join(out)
    if trailing and result and not result.endswith("/"):
        result += "/"
    return result or ("/" if leading else "")


def canonical_path(parsed) -> str:
    """Normalise a URL path+query so equivalent pages share one DB identity.

    Idempotent: canonicalising the rebuilt URL gives the same path. ``urlparse``
    keeps ``;params`` out of ``path``, so they are folded back in (otherwise a
    stored ``/a;b`` would come back as ``/a`` on the next fetch).
    """
    raw = parsed.path or "/"
    params = getattr(parsed, "params", "")
    if params:
        raw = f"{raw};{params}"
    path = _unquote_path(raw)
    # Fixed point: stripping a trailing ";" can expose a trailing "/" or "."
    # that the previous step already normalised ("./%3b" -> "/." -> "/").
    for _ in range(5):
        cleaned = _remove_dot_segments(path)
        cleaned = SLASH_RE.sub("/", cleaned)
        if not cleaned.startswith("/"):
            cleaned = "/" + cleaned
        if len(cleaned) > 1 and cleaned.endswith("/"):
            cleaned = cleaned.rstrip("/") or "/"
        if cleaned.endswith(";"):
            # An empty trailing ;param is dropped by urlparse on the next pass.
            cleaned = cleaned.rstrip(";") or "/"
        if cleaned == path:
            break
        path = cleaned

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
    if p.port not in (None, 80 if p.scheme == "http" else 443):
        # The port is not part of the page identity, so a mismatched default
        # would silently contact a different service than the one given.
        raise ValueError(f"Non-default port is not supported: {url}")
    return host, p.scheme, canonical_path(p)
