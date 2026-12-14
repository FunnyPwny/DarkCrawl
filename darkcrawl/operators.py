# operators.py
"""Operator attribution: identifiers a site publishes, and who shares them.

At crawl time, :func:`extract_identifiers` pulls from each indexed page:

* crypto addresses: Bitcoin (base58check / bech32 checksums verified), Monero,
  Ethereum, Tron (base58check verified);
* PGP public keys: the real key fingerprint, computed from armored key blocks,
  plus fingerprints written out in text;
* contacts: e-mail, XMPP/Jabber, Telegram, Session IDs.

Checksums matter: without them random 34-character strings would create fake
"same operator" links. During ``--categorize``, :func:`operator_clusters` joins
hosts that publish the same identifier into operator clusters. Identifiers
quoted by sites that talk about *other* sites (link lists, forums, search,
news, file archives) are shown but do not join clusters, and an identifier seen
on too many independent sites (a tutorial example, a famous donation address)
is ignored.
"""
import base64
import hashlib
import re
from collections import defaultdict
from html import unescape

# Relative strength of a shared identifier as an operator signal.
STRENGTH = {"pgp": 1.0, "xmr": 0.9, "btc": 0.9, "eth": 0.8, "trx": 0.8, "session": 0.8,
            "xmpp": 0.7, "telegram": 0.7, "email": 0.6}
KIND_LABELS = {"pgp": "PGP key", "btc": "Bitcoin", "xmr": "Monero", "eth": "Ethereum",
               "trx": "Tron", "email": "e-mail", "xmpp": "XMPP/Jabber",
               "telegram": "Telegram", "session": "Session"}
# Categories that quote other sites' identifiers: they never join a cluster.
QUOTING_CATEGORIES = {"links", "search", "forum", "news", "files"}
MAX_SHARED_ENTITIES = 25   # shared by more independent sites => not an operator signal
MAX_PER_PAGE = 50          # a page listing hundreds of addresses is a directory

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
B58_INDEX = {c: i for i, c in enumerate(B58)}
BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"

BTC_LEGACY_RE = re.compile(r"(?<![0-9A-Za-z])[13][1-9A-HJ-NP-Za-km-z]{25,34}(?![0-9A-Za-z])")
BTC_BECH32_RE = re.compile(r"(?<![0-9A-Za-z])bc1[02-9ac-hj-np-z]{11,71}(?![0-9A-Za-z])", re.I)
XMR_RE = re.compile(r"(?<![0-9A-Za-z])[48][0-9AB][1-9A-HJ-NP-Za-km-z]{93}(?:[1-9A-HJ-NP-Za-km-z]{11})?(?![0-9A-Za-z])")
ETH_RE = re.compile(r"(?<![0-9A-Za-z])0x[0-9a-fA-F]{40}(?![0-9A-Za-z])")
TRX_RE = re.compile(r"(?<![0-9A-Za-z])T[1-9A-HJ-NP-Za-km-z]{33}(?![0-9A-Za-z])")
SESSION_RE = re.compile(r"(?<![0-9A-Za-z])05[0-9a-f]{64}(?![0-9A-Za-z])", re.I)
EMAIL_RE = re.compile(r"(?<![\w.+-])([A-Za-z0-9._%+-]{1,64})@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24})(?![\w-])")
TELEGRAM_RE = re.compile(r"(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?@?([A-Za-z0-9_]{5,32})"
                         r"|tg://resolve\?domain=([A-Za-z0-9_]{5,32})", re.I)
PGP_BLOCK_RE = re.compile(r"-----BEGIN PGP PUBLIC KEY BLOCK-----(.*?)-----END PGP PUBLIC KEY BLOCK-----", re.S)
PGP_FPR_RE = re.compile(
    # v5/v6 fingerprints are 64 hex characters (16 groups), v4 ones 40 (10
    # groups). Try 16 first: with only 10, the trailing lookahead would stop at
    # the space before the 11th group and store a fabricated short fingerprint.
    r"fingerprint[^0-9A-Fa-f]{0,40}"
    r"((?:[0-9A-Fa-f]{4}\s*){16}|(?:[0-9A-Fa-f]{4}\s*){10})(?![0-9A-Fa-f])", re.I)
TAG_RE = re.compile(r"<[^>]+>")

XMPP_HINT_RE = re.compile(r"(?:jabber|xmpp|jid|omemo|otr)\W{0,20}$", re.I)
XMPP_SERVERS = {
    "jabber.de", "jabber.ccc.de", "xmpp.jp", "exploit.im", "jabb.im", "404.city", "xmpp.is",
    "thesecure.biz", "jabber.ru", "jabber.cz", "jabber.sk", "creep.im", "conversations.im",
    "yax.im", "blabber.im", "jabber.calyxinstitute.org", "draugr.de", "magicbroccoli.de",
    "jabber.fr", "jabber.at", "xmpp.earth", "jabber.hot-chilli.net", "riseup.net",
}
NOT_EMAIL_DOMAINS = ("example.com", "example.org", "domain.com", "email.com", "yourdomain.com",
                     "sentry.io", "w3.org")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".ico")
TELEGRAM_RESERVED = {"share", "joinchat", "addstickers", "proxy", "socks", "iv", "setlanguage",
                     "addtheme", "login", "contact"}


# ------------------------------------------------------------ validation

def _b58decode(text: str) -> bytes | None:
    num = 0
    for ch in text:
        if ch not in B58_INDEX:
            return None
        num = num * 58 + B58_INDEX[ch]
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    return b"\x00" * (len(text) - len(text.lstrip("1"))) + raw


def _b58check(text: str, versions: tuple) -> bool:
    raw = _b58decode(text)
    if raw is None or len(raw) != 25 or raw[0] not in versions:
        return False
    return hashlib.sha256(hashlib.sha256(raw[:-4]).digest()).digest()[:4] == raw[-4:]


def _bech32_ok(addr: str) -> bool:
    if addr.lower() != addr and addr.upper() != addr:
        return False  # the spec forbids mixed case
    addr = addr.lower()
    hrp, _, data = addr.rpartition("1")
    if hrp != "bc" or len(data) < 7:  # version + program + 6 checksum chars
        return False
    values = [BECH32.find(c) for c in data]
    if -1 in values:
        return False
    gen = (0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)
    chk = 1
    for v in [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp] + values:
        top = chk >> 25
        chk = (chk & 0x1ffffff) << 5 ^ v
        for i in range(5):
            chk ^= gen[i] if (top >> i) & 1 else 0
    version = values[0]
    if version > 16:
        return False
    # v0 uses bech32, v1+ (taproot) uses bech32m.
    if chk != (1 if version == 0 else 0x2bc830a3):
        return False
    program, acc, bits = [], 0, 0
    for value in values[1:-6]:
        acc = (acc << 5) | value
        bits += 5
        while bits >= 8:
            bits -= 8
            program.append((acc >> bits) & 0xFF)
    if bits >= 5 or (acc << (8 - bits)) & 0xFF:
        return False  # bad padding
    if not 2 <= len(program) <= 40:
        return False
    return not (version == 0 and len(program) not in (20, 32))


def pgp_fingerprints(armored: str) -> list:
    """Fingerprints of the primary key(s) in an ASCII-armored public key block."""
    lines = [ln.strip() for ln in armored.splitlines()]
    body = "".join(ln for ln in lines
                   if ln and not re.match(r"^[A-Za-z-]+:\s", ln) and not re.fullmatch(r"=[A-Za-z0-9+/]{4}", ln))
    body = re.sub(r"[^A-Za-z0-9+/=]", "", body)
    try:
        data = base64.b64decode(body + "=" * (-len(body) % 4))
    except ValueError:
        return []
    found, pos = [], 0
    while pos < len(data):
        first = data[pos]
        if not first & 0x80:
            break
        if first & 0x40:  # new packet format
            tag, pos = first & 0x3F, pos + 1
            if pos >= len(data):
                break
            o1 = data[pos]
            if o1 < 192:
                length, pos = o1, pos + 1
            elif o1 < 224 and pos + 1 < len(data):
                length, pos = ((o1 - 192) << 8) + data[pos + 1] + 192, pos + 2
            elif o1 == 255 and pos + 4 < len(data):
                length, pos = int.from_bytes(data[pos + 1:pos + 5], "big"), pos + 5
            else:
                break
        else:  # old packet format
            tag, ltype, pos = (first >> 2) & 0x0F, first & 3, pos + 1
            if ltype == 3:
                break
            size = (1, 2, 4)[ltype]
            length, pos = int.from_bytes(data[pos:pos + size], "big"), pos + size
        packet = data[pos:pos + length]
        pos += length
        if tag != 6 or not packet:  # primary public key only
            continue
        version = packet[0]
        if version == 4:
            if len(packet) > 0xFFFF:
                continue  # a 2-byte length cannot describe it: malformed/hostile packet
            fpr = hashlib.sha1(b"\x99" + len(packet).to_bytes(2, "big") + packet).hexdigest()
        elif version in (5, 6):
            prefix = b"\x9a" if version == 5 else b"\x9b"
            fpr = hashlib.sha256(prefix + len(packet).to_bytes(4, "big") + packet).hexdigest()
        else:
            continue
        found.append(fpr.upper())
    return found


# ------------------------------------------------------------ extraction

def extract_identifiers(html: str) -> set:
    """{(kind, value), ...} published on a page (normalised values)."""
    if not html:
        return set()
    text = unescape(TAG_RE.sub("\n", html))  # tags -> line breaks keeps PGP armor lines
    pgp_text = text
    # Attributes matter too (href="mailto:...", "https://t.me/...", "bitcoin:..."):
    # scan the visible text and the raw markup together.
    text = text + "\n" + unescape(html)
    found = set()
    for m in BTC_LEGACY_RE.finditer(text):
        if _b58check(m.group(0), (0x00, 0x05)):
            found.add(("btc", m.group(0)))
    for m in BTC_BECH32_RE.finditer(text):
        if _bech32_ok(m.group(0)):
            found.add(("btc", m.group(0).lower()))
    for m in TRX_RE.finditer(text):
        if _b58check(m.group(0), (0x41,)):
            found.add(("trx", m.group(0)))
    for m in XMR_RE.finditer(text):
        found.add(("xmr", m.group(0)))
    for m in ETH_RE.finditer(text):
        found.add(("eth", m.group(0).lower()))
    for m in SESSION_RE.finditer(text):
        found.add(("session", m.group(0).lower()))
    for block in PGP_BLOCK_RE.findall(pgp_text):
        for fpr in pgp_fingerprints(block):
            found.add(("pgp", fpr))
    for m in PGP_FPR_RE.finditer(text):
        found.add(("pgp", re.sub(r"\s", "", m.group(1)).upper()))
    for m in EMAIL_RE.finditer(text):
        local, domain = m.group(1).lower(), m.group(2).lower()
        if (domain.endswith(IMAGE_SUFFIXES) or domain in NOT_EMAIL_DOMAINS or "@2x" in m.group(0)
                or local.endswith(IMAGE_SUFFIXES)):
            continue
        before = text[max(0, m.start() - 30):m.start()]
        kind = "xmpp" if domain in XMPP_SERVERS or XMPP_HINT_RE.search(before) else "email"
        found.add((kind, f"{local}@{domain}"))
    for m in TELEGRAM_RE.finditer(text):
        handle = (m.group(1) or m.group(2) or "").lower()
        if handle and handle not in TELEGRAM_RESERVED:
            found.add(("telegram", handle))
    if len(found) > MAX_PER_PAGE:  # a page listing everyone's addresses says nothing about its operator
        return set()
    return found


# ------------------------------------------------------------ clustering

class UnionFind:
    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def operator_clusters(identifiers: list, entity_of: dict, category_of: dict) -> dict:
    """site_id -> cluster id (0 = largest) for hosts sharing an identifier.

    ``identifiers``: (site_id, kind, value) rows. ``entity_of`` maps a host to
    its mirror family (identical / near-identical sites count as one entity when
    judging how widely an identifier is shared). ``category_of`` excludes hosts
    that quote other sites' identifiers.
    """
    holders = defaultdict(set)
    for sid, kind, value in identifiers:
        if category_of.get(sid) not in QUOTING_CATEGORIES:
            holders[(kind, value)].add(sid)
    uf = UnionFind()
    for _key, sites in holders.items():
        if len(sites) < 2:
            continue
        if len({entity_of.get(s, ("host", s)) for s in sites}) > MAX_SHARED_ENTITIES:
            continue
        first, *rest = sorted(sites)
        for other in rest:
            uf.union(first, other)
    groups = defaultdict(list)
    for sid in uf.parent:
        groups[uf.find(sid)].append(sid)
    ranked = sorted((g for g in groups.values() if len(g) > 1), key=lambda g: (-len(g), min(g)))
    return {sid: cid for cid, members in enumerate(ranked) for sid in members}

