# mirrors.py
"""Mirror families (identical or near-identical sites) and phishing copies.

* **Mirror families** join hosts that serve a byte-identical page (same content
  hash) or near-identical homepage text: a 64-bit SimHash over 3-word shingles
  of the stored excerpt, at most ``SIMHASH_MAX_DISTANCE`` bits apart. Found with
  4 bands of 16 bits (two hashes within 3 bits share at least one band).

* **Phishing** compares hosts that carry the same (non-generic) title as a
  well-linked reference host. Phishing kits copy everything except the money
  and the keys, so operator evidence decides first:

  - same PGP key / wallet as the reference          -> ``mirror_of`` (official)
  - a *different* wallet / PGP key                   -> ``phishing_suspected`` (0.9)
  - near-identical content and few inbound links     -> ``phishing_suspected`` (0.7)
  - only the title and few inbound links             -> ``copy_of`` (unverified, 0.5):
    without wallet / key evidence a copy cannot be told apart from the same
    operator running several shops, so it is not called phishing yet
  - well linked itself                               -> ``mirror_of`` (unclear, 0.3)
"""
import hashlib
import re
from collections import defaultdict

from .operators import STRENGTH, UnionFind

SIMHASH_MAX_DISTANCE = 3
SIMHASH_MIN_TOKENS = 20        # shorter excerpts are too generic to compare
BAND_BUCKET_MAX = 300          # bigger buckets are boilerplate templates
PHISH_MIN_REF_INLINKS = 10     # the imitated site must be well known
PHISH_MAX_INLINK_SHARE = 0.1   # a copy with <10% of the reference's inbound links
PHISH_MAX_GROUP = 60           # titles shared by more hosts are templates/farms
MONEY_KINDS = {"pgp", "btc", "xmr", "eth", "trx"}
GENERIC_TITLES = {
    "index of", "home", "homepage", "login", "log in", "sign in", "welcome", "main page",
    "404 not found", "not found", "403 forbidden", "forbidden", "error", "loading",
    "untitled", "document", "nginx", "welcome to nginx", "apache2 ubuntu default page it works",
    "it works", "default page", "test", "coming soon", "under construction", "onion", "tor",
    "hidden service", "redirecting", "just a moment", "access denied", "site", "website",
}
WORD_RE = re.compile(r"\w{2,}", re.U)
# Error / interstitial pages say nothing about which site they belong to.
ERROR_TITLE_RE = re.compile(
    r"^\d{3}\b|\b(?:error|bad gateway|gateway time-?out|service unavailable|not found|"
    r"forbidden|unauthori[sz]ed|maintenance|privacy error|too many requests|"
    r"default (?:web )?page|it works|suspended)\b", re.I)


def simhash(text: str) -> int | None:
    """64-bit SimHash of word 3-shingles, or None for too little text."""
    words = WORD_RE.findall((text or "").lower())
    if len(words) < SIMHASH_MIN_TOKENS:
        return None
    acc = [0] * 64
    for i in range(len(words) - 2):
        h = int.from_bytes(hashlib.blake2b(" ".join(words[i:i + 3]).encode(), digest_size=8).digest(), "big")
        for bit in range(64):
            acc[bit] += 1 if h >> bit & 1 else -1
    return sum(1 << bit for bit in range(64) if acc[bit] > 0)


def near_duplicate_pairs(hashes: dict) -> list:
    """(a, b) site pairs whose SimHashes are within SIMHASH_MAX_DISTANCE bits."""
    buckets = defaultdict(list)
    for sid, h in hashes.items():
        for band in range(4):
            buckets[(band, h >> (16 * band) & 0xFFFF)].append(sid)
    pairs = set()
    for members in buckets.values():
        if len(members) < 2 or len(members) > BAND_BUCKET_MAX:
            continue
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                if (hashes[a] ^ hashes[b]).bit_count() <= SIMHASH_MAX_DISTANCE:
                    pairs.add((min(a, b), max(a, b)))
    return sorted(pairs)


def mirror_families(exact_groups: list, excerpts: dict) -> tuple:
    """(site -> family id, set of near-duplicate pairs). Families of >= 2 hosts.

    ``exact_groups``: lists of site ids serving a byte-identical page.
    ``excerpts``: site id -> homepage excerpt.
    """
    uf = UnionFind()
    for group in exact_groups:
        first, *rest = group
        uf.find(first)
        for other in rest:
            uf.union(first, other)
    hashes = {sid: h for sid, text in excerpts.items() if (h := simhash(text)) is not None}
    near = near_duplicate_pairs(hashes)
    for a, b in near:
        uf.union(a, b)
    groups = defaultdict(list)
    for sid in uf.parent:
        groups[uf.find(sid)].append(sid)
    ranked = sorted((g for g in groups.values() if len(g) > 1), key=lambda g: (-len(g), min(g)))
    return {sid: fid for fid, members in enumerate(ranked) for sid in members}, set(near)


# Words that copies add or drop without changing which site they claim to be.
DECORATION = {
    "official", "officiel", "mirror", "mirrors", "link", "links", "new", "working", "verified",
    "onion", "v3", "tor", "url", "site", "website", "real", "original", "legit", "the", "and",
    "of", "online", "now", "page", "welcome", "to", "is", "back", "updated", "alternative",
    "backup", "main", "only", "true",
}


def normalize_title(title: str | None) -> str | None:
    """Identity key of a title for copy detection, or None when too generic.

    Fuzzy on purpose: case, punctuation, emoji, word order, numbers/years and
    decoration words ("official", "mirror", "verified", "v3"...) are ignored,
    so "Torrez Market — Official Mirror 2026" and "torrez market" share a key.
    """
    words = WORD_RE.findall((title or "").lower())
    text = " ".join(words)
    if (len(text) < 6 or (len(words) < 2 and len(text) < 10) or text in GENERIC_TITLES
            or ERROR_TITLE_RE.search(text)):
        return None
    core = sorted({w for w in words if w not in DECORATION and not w.isdigit()})
    key = " ".join(core)
    if len(key) < 5 or key in GENERIC_TITLES:
        return None
    if len(core) < 2:
        # One word ("market", "forum", "shop") is shared by unrelated sites; the
        # phishing flag it would trigger is worse than the missed copy.
        return None
    return key


def phishing_flags(titles: dict, inlinks: dict, family_of: dict, near_pairs: set,
                   identifiers: list) -> list:
    """(site_id, flag, related_site_id, detail, score) rows for mirror_of / phishing_suspected."""
    money = defaultdict(set)
    for sid, kind, value in identifiers:
        if kind in MONEY_KINDS:
            money[sid].add((kind, value))
    by_title = defaultdict(list)
    for sid, title in titles.items():
        norm = normalize_title(title)
        if norm:
            by_title[norm].append(sid)
    rows = []
    for _title, sites in by_title.items():
        if len(sites) < 2 or len(sites) > PHISH_MAX_GROUP:
            continue
        ref = max(sites, key=lambda s: (inlinks.get(s, 0), -s))
        ref_in = inlinks.get(ref, 0)
        if ref_in < PHISH_MIN_REF_INLINKS:
            continue
        ref_family = family_of.get(ref)
        for sid in sites:
            if sid == ref:
                continue
            same_family = ref_family is not None and family_of.get(sid) == ref_family
            near = (min(sid, ref), max(sid, ref)) in near_pairs
            shared = money[sid] & money[ref]
            if shared:
                kinds = ", ".join(sorted({k for k, _ in shared}, key=lambda k: -STRENGTH[k]))
                rows.append((sid, "mirror_of", ref, f"same title; shares {kinds} with it", 0.9))
            elif money[sid] and money[ref]:
                rows.append((sid, "phishing_suspected", ref,
                             "same title, different wallet / PGP key", 0.9))
            elif inlinks.get(sid, 0) <= max(2, PHISH_MAX_INLINK_SHARE * ref_in):
                few = f"{inlinks.get(sid, 0)} inbound links vs {ref_in}"
                if near or same_family:
                    rows.append((sid, "phishing_suspected", ref,
                                 f"same title and near-identical content, {few}", 0.7))
                else:
                    rows.append((sid, "copy_of", ref,
                                 f"same title, {few}; no wallet / PGP evidence yet", 0.5))
            else:
                rows.append((sid, "mirror_of", ref, "same title; well linked too (unclear)", 0.3))
    return rows
