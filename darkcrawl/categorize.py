# categorize.py
"""Local, explainable host categorisation (``--categorize``).

Each host is scored against a multilingual keyword taxonomy using the text we
have about it, weighted by how much each source says about the site itself:

* its ``<title>``                                  (x3, strongest signal)
* its homepage visible-text excerpt (host_text)    (x1, max 2 hits per term)
* anchor text other hosts use to link to it        (x1.5 per linking host, max 3)
* words in its URL paths                           (x0.5)
* structure: linking to very many onion hosts      (+ "links")

The best category wins when it scores at least ``MIN_SCORE``. Hosts with no
usable text inherit the majority category of their link neighbours
(``method = neighbours``, lower confidence); link lists and search engines do not
vote, since they link to everything.

Redirectors -- hosts whose homepage only sends visitors to another host (HTTP
3xx, ``<meta refresh>`` or a JavaScript ``location`` change) and that publish
(almost) nothing themselves -- get ``redirect``, with the category of the host
they point to as ``secondary`` ("redirector -> marketplace").

Byte-identical clones (same homepage content hash) are the same site: hosts
left without a category take their clone family's majority (``method = clone``).

``csam_suspected`` overrides every other category: it is a **flag for avoidance
and reporting**. It needs the host's own title/excerpt/paths, or CSAM wording in
anchors from at least two different linking hosts; it is never inferred from
link neighbours. Nothing
here fetches or displays content; it only reads text already in the database.
"""
import json
import logging
import math
import re
import time
from collections import Counter, defaultdict
from html import unescape

from . import config
from .mirrors import mirror_families, phishing_flags
from .operators import operator_clusters
from .parsing import collapse_repeats
from .urls import ONION_RE

# key -> (label, colour). Order matters only for display.
CATEGORIES = {
    "csam_suspected": ("Suspected CSAM — do not visit", "#ff1744"),
    "market": ("Marketplaces & shops", "#4f8cff"),
    "drugs": ("Drugs", "#2ecc71"),
    "fraud": ("Carding & fraud", "#f39c12"),
    "hacking": ("Hacking & data leaks", "#e74c3c"),
    "weapons": ("Weapons", "#795548"),
    "documents": ("Counterfeit & documents", "#ff9800"),
    "crypto": ("Crypto, mixers & exchange", "#ffc107"),
    "scam": ("Likely scams", "#e91e63"),
    "gambling": ("Gambling & betting", "#5c6bc0"),
    "adult": ("Adult", "#9b59b6"),
    "forum": ("Forums & chat", "#00bcd4"),
    "links": ("Link lists & directories", "#8bc34a"),
    "search": ("Search engines", "#03a9f4"),
    "services": ("Hosting, mail & services", "#607d8b"),
    "files": ("Files, books & open directories", "#cddc39"),
    "news": ("News, blogs & whistleblowing", "#3f51b5"),
    "redirect": ("Redirectors & mirrors", "#b0bec5"),
    "unknown": ("Unknown", "#9e9e9e"),
}

SHORT = {
    "csam_suspected": "suspected CSAM", "market": "markets", "drugs": "drugs", "fraud": "fraud",
    "hacking": "hacking", "weapons": "weapons", "documents": "documents", "crypto": "crypto",
    "scam": "scams", "gambling": "gambling", "adult": "adult", "forum": "forums", "links": "link lists",
    "search": "search", "services": "services", "files": "files", "news": "news",
    "redirect": "redirectors", "unknown": "uncategorised",
}


def group_name(categories: list, baseline: Counter | None = None) -> str:
    """Name a group of hosts by what characterises it: "crypto & fraud".

    Without ``baseline``: up to two categories holding >= 20% of the categorised
    members. With ``baseline`` (category counts over all hosts), categories are
    ranked by *lift* -- their share in the group divided by their share overall --
    among those holding >= 10% of the group, so a group is named after what is
    over-represented in it rather than after whatever is common everywhere.
    """
    known = Counter(c for c in categories if c and c != "unknown")
    if not known:
        return SHORT["unknown"]
    total = sum(known.values())
    if baseline:
        base_total = sum(n for c, n in baseline.items() if c != "unknown") or 1
        lift = {c: (n / total) / max(baseline.get(c, 0) / base_total, 1e-6)
                for c, n in known.items() if n / total >= 0.1 and n >= 2}
        top = sorted(lift, key=lambda c: -lift[c])[:2]
        # Safety first: a group where suspected CSAM is substantial always says so.
        if known.get("csam_suspected", 0) / total >= 0.2 and "csam_suspected" not in top:
            top = ["csam_suspected"] + top[:1]
        if top:
            top.sort(key=lambda c: -known[c])  # most frequent first in the name
            return " & ".join(SHORT.get(c, c) for c in top)
    top = [c for c, n in known.most_common(2) if n / total >= 0.2] or [known.most_common(1)[0][0]]
    return " & ".join(SHORT.get(c, c) for c in top)


# Regex fragments per category; each match must start at a word boundary.
# csam_suspected comes first so its terms win overlapping matches.
TERMS = {
    "csam_suspected": [
        r"pthc", r"preteens?", r"pre-teens?", r"pedo\w*", r"paedo\w*", r"jailbait",
        r"child ?porn\w*", r"kid ?porn\w*", r"underage (?:sex|porn|girls?|boys?|nude\w*)",
        r"loli(?:ta|tas|con)?\b", r"nonude\w*", r"non-nude", r"hurtcore", r"toddlers? (?:sex|porn)",
        r"cp (?:links|videos?|archive|collection)",
        # bare abbreviations used in titles/domains of such sites (e.g. "World CP",
        # "CPHUB …", "Teen …"): word-bounded so "cpanel"/"cph…base32" do not match
        r"\bcp\b", r"cphub\w*", r"\bteens?\b", r"\bcsam\b", r"young (?:girls?|boys?)",
        r"детск\w* порн\w*", r"педо\w*",
        # es / de / pt / it / zh
        r"pornograf[íi]a infantil", r"kinderporn\w*", r"pornografia infantil", r"儿童色情", r"幼女",
    ],
    "drugs": [
        r"cocain\w*", r"heroin", r"mdma", r"lsd", r"cannabis", r"marijuana", r"weed\b", r"kush",
        r"hash(?:ish)?\b", r"meth(?:amphetamine)?\b", r"amphetamin\w*", r"ketamin\w*", r"fentanyl",
        r"opioids?", r"oxy(?:codone|contin)", r"xanax", r"benzos?\b", r"ecstasy", r"xtc\b",
        r"psychedelic\w*", r"hallucinogen\w*", r"shrooms?", r"dmt\b", r"steroids?", r"pharmacy",
        r"arimidex", r"tritren\w*", r"anabol\w*", r"clenbuterol", r"viagra\b", r"cialis\b",
        r"drugs?\b", r"narcotic\w*", r"кокаин\w*", r"наркот\w*", r"закладк\w*", r"гашиш\w*",
        r"меф\w*", r"амфетамин\w*", r"drogues?",
        # es / de / pt / it / zh
        r"coca[íi]na", r"hero[íi]na", r"marihuana", r"maconha", r"drogas?\b", r"drogen\b", r"kokain", r"haschisch", r"毒品", r"大麻", r"冰毒", r"可卡因", r"海洛因",
    ],
    "fraud": [
        r"carding", r"carders?", r"cvv\w*", r"dumps?\b", r"fullz", r"credit ?cards?",
        r"cc ?shop", r"cloned ?cards?", r"prepaid ?cards?", r"gift ?cards?", r"paypal (?:transfers?|accounts?|logs?)",
        r"bank (?:logs?|accounts?|transfers?|drops?)", r"western union", r"money ?gram",
        r"cash ?app", r"counterfeit ?money", r"fake ?(?:money|banknotes?|bills)", r"кардинг\w*",
        # es / de / pt / it / zh
        r"tarjetas? (?:de cr[ée]dito|clonadas?)", r"kreditkarten?", r"cart(?:ão|ões) (?:de cr[ée]dito|clonados?)", r"carte di credito", r"信用卡",
    ],
    "hacking": [
        r"hack\w*", r"exploits?", r"malware", r"ransomware", r"botnets?", r"ddos", r"0day", r"zero-?day",
        r"stealers?", r"keyloggers?", r"phishing", r"(?:data(?:base)?s?|email|password|combo) ?(?:leaks?|dumps?|lists?)",
        r"leaked", r"breach\w*", r"databases? (?:for sale|download)", r"cracked", r"cracking",
        r"взлом\w*", r"хакер\w*",
        # es / de / pt / it / zh
        r"filtraci[óo]n\w*", r"base de datos", r"datenleck\w*", r"gehackt", r"vazamento\w*", r"invas(?:ão|ao)", r"黑客", r"数据泄露", r"漏洞",
    ],
    "weapons": [
        r"guns?\b", r"firearms?", r"weapons?", r"pistols?", r"rifles?", r"ammo\b", r"ammunition",
        r"glock", r"ak-?47", r"ar-?15", r"handguns?", r"explosives?", r"оружи\w*",
        # es / de / pt / it / zh
        r"armas?\b", r"pistolas?\b", r"waffen?\b", r"armi\b", r"枪支", r"武器",
    ],
    "documents": [
        r"passports?", r"driver'?s? ?licen[cs]es?", r"fake ?ids?", r"id cards?", r"ssn\b",
        r"counterfeit", r"forged", r"documents?\b", r"visa (?:for sale|documents?)", r"diplomas?",
        r"фальшив\w*", r"паспорт\w*",
        # es / de / pt / it / zh
        r"pasaportes?", r"documentos falsos", r"licencia de conducir", r"reisepass\w*", r"ausweis\w*", r"f[üu]hrerschein\w*", r"passaportes?", r"护照", r"假证",
    ],
    "crypto": [
        r"bitcoin ?(?:mixer|tumbler|fog|laundr\w*)", r"mixers?", r"tumblers?", r"mixing service",
        r"wallets?", r"monero", r"xmr\b", r"crypto ?(?:exchange|currenc\w*|wallet)", r"exchangers?",
        r"btc\b", r"bitcoins?", r"ethereum", r"usdt", r"laundr\w*",
        # es / de / pt / it / zh
        r"billeteras?", r"geldw[äa]sche", r"比特币", r"洗钱", r"钱包",
    ],
    "scam": [
        r"bitcoin ?(?:generator|doubler|multiplier|flipp\w*)", r"double your (?:bitcoin|btc|money)",
        r"free (?:bitcoin|btc)", r"btc ?(?:generator|doubler)", r"money ?flip\w*", r"hitm[ae]n",
        r"assassin\w*", r"rent a hacker", r"get rich", r"(?:x10|x100) your",
    ],
    "adult": [
        r"porn\w*", r"xxx", r"sex\w*", r"nude\w*", r"naked", r"erotic\w*", r"escorts?", r"fetish\w*",
        r"onlyfans", r"webcams?", r"milf", r"blowjob\w*", r"hentai", r"порн\w*", r"секс\w*",
        r"cock\w*", r"tits?\b", r"pussy\w*", r"deepthroat\w*", r"hardcore\b", r"nsfw\b",
        r"xvideos\b", r"xnxx\b", r"pornhub\b",
        # es / de / pt / it / zh
        r"sexo\b", r"色情", r"成人",
    ],
    "gambling": [
        r"casino\b", r"betting\b", r"gambling\b", r"poker\b", r"blackjack\b", r"roulette\b",
        r"slots?\b", r"lottery\b", r"lotto\b", r"sportsbook\b", r"dice\b", r"jackpot\w*",
        r"казино\w*", r"ставк\w*",
    ],
    "forum": [
        r"forums?", r"форум\w*", r"imageboards?", r"\w*chan\b", r"bbs\b", r"discussion\w*",
        r"communit(?:y|ies)", r"chat ?rooms?", r"chats?\b", r"messageboards?", r"dread\b",
        # es / de / pt / it / zh
        r"foros?\b", r"f[óo]rum\b", r"论坛",
    ],
    "links": [
        r"hidden ?wiki", r"links?\b", r"link ?lists?", r"directory", r"director(?:y|ies) of",
        r"onion ?(?:sites?|links?|list)", r"v3 ?links?", r"catalog(?:ue)?s?", r"wiki\b",
        r"deep ?web ?links", r"dark ?web ?links", r"ссылк\w*", r"каталог\w*",
        # es / de / pt / it / zh
        r"enlaces\b", r"directorio", r"verzeichnis\w*", r"diret[óo]rio", r"导航", r"链接",
    ],
    "search": [
        r"search ?engines?", r"search\b", r"ahmia", r"torch\b", r"haystak", r"duckduckgo",
        r"excavator", r"поиск\w*", r"recherche",
        # es / de / pt / it / zh
        r"buscador\w*", r"b[úu]squeda", r"suchmaschine\w*", r"suche\b", r"pesquisa\w*", r"busca\b", r"搜索",
    ],
    "services": [
        r"hosting", r"vps\b", r"email", r"e-?mail", r"mail\b", r"vpn\b", r"pastebin", r"paste\b",
        r"file ?(?:sharing|hosting|upload)", r"image ?host\w*", r"upload", r"proxy", r"domains?\b",
        r"secure ?drop", r"messenger", r"xmpp", r"jabber", r"хостинг\w*",
        # es / de / pt / it / zh
        r"alojamiento", r"correo\b", r"邮箱", r"托管",
    ],
    "files": [
        r"index of", r"open director(?:y|ies)", r"files?\b", r"downloads?", r"torrents?", r"e-?books?",
        r"library", r"books?\b", r"pdfs?\b", r"archives?\b", r"библиотек\w*", r"книг\w*",
        # es / de / pt / it / zh
        r"libros?\b", r"descargas?", r"biblioteca", r"b[üu]cher\b", r"bibliothek", r"herunterladen", r"livros?\b", r"下载", r"电子书", r"图书",
    ],
    "news": [
        r"news\w*", r"blogs?\b", r"journal\w*", r"magazines?", r"articles?", r"whistleblow\w*",
        r"securedrop", r"press\b", r"newspapers?", r"privacy", r"censorship", r"activis\w*",
        r"новост\w*",
        # es / de / pt / it / zh
        r"noticias", r"peri[óo]dico", r"nachrichten", r"zeitung", r"not[íi]cias", r"notizie", r"新闻",
    ],
    "market": [
        r"market\w*", r"marketplaces?", r"shops?\b", r"stores?\b", r"vendors?", r"escrow",
        r"buy\b", r"sell\w*", r"for sale", r"orders?\b", r"products?", r"shipping", r"магазин\w*",
        r"маркет\w*", r"boutique",
        # es / de / pt / it / zh
        r"tienda\w*", r"mercado\w*", r"comprar\b", r"vendedor(?:es)?\b", r"markt\w*", r"kaufen\b", r"verk[äa]ufer\w*", r"loja\w*", r"negozio", r"mercato", r"acquista\w*", r"市场", r"商城", r"购买", r"出售",
    ],
}

def _is_cjk(fragment: str) -> bool:
    return "\u3000" <= fragment[0] <= "\u9fff"


def _category_pattern(cat: str, frags: list) -> str:
    """One word-boundary check per category for alphabetic terms (cheap), plus a
    separate branch without it for CJK terms, which are written without spaces."""
    words = [f for f in frags if not _is_cjk(f)]
    cjk = [f for f in frags if _is_cjk(f)]
    branches = [f"(?<!\\w)(?:{'|'.join(words)})"] if words else []
    if cjk:
        branches.append(f"(?:{'|'.join(cjk)})")
    return f"(?P<{cat}>{'|'.join(branches)})"


PATTERN = re.compile("|".join(_category_pattern(c, f) for c, f in TERMS.items()), re.IGNORECASE)

TITLE_WEIGHT, EXCERPT_WEIGHT, ANCHOR_WEIGHT, PATH_WEIGHT = 3.0, 1.0, 1.5, 0.5
# The hostname itself is scanned at this weight: a base32 onion can only start
# with a keyword ("cphub…", "pedo…"), which is specific enough to count strong.
DOMAIN_WEIGHT = 2.0
MIN_SCORE = 2.0
CSAM_MIN_SCORE = 2.0
CSAM_MIN_LINKERS = 2              # anchor-only evidence needs two independent hosts
CLONE_MIN_SHARE = 0.5
LINK_LIST_OUT_HOSTS = 50          # linking to this many onion hosts => link list
LINK_LIST_BONUS = 4.0
NEIGHBOUR_MIN_VOTERS = 2
NEIGHBOUR_MIN_SHARE = 0.6
NON_VOTING = {"links", "search", "csam_suspected", "unknown", "redirect"}
REDIRECTOR_MAX_TEXT = 300         # a redirector publishes (almost) no text itself
GENERIC_ANCHORS = {"here", "link", "click here", "this", "site", "website", "mirror", "url",
                   "onion", "v3", "visit", "enter", "go", "open", "home", "main"}
PATH_SPLIT_RE = re.compile(r"[/\-_.?=&+%]+")


def _matches(text: str):
    """(category, term) for each keyword occurrence in ``text``."""
    for m in PATTERN.finditer(text):
        yield m.lastgroup, m.group(0).lower()


def _clean(text: str) -> str:
    return ONION_RE.sub(" ", unescape(text or "")).lower()


class _Scorer:
    def __init__(self):
        self.score: dict = defaultdict(float)
        self.terms = defaultdict(Counter)  # category -> term -> contribution
        self.own_csam = False              # CSAM wording in the host's own text
        self.csam_linkers = 0              # linking hosts using CSAM wording (approx.)

    def add(self, text: str, weight: float, cap: int):
        """Text the host itself publishes (title, excerpt, paths)."""
        seen: Counter = Counter()
        for cat, term in _matches(text):
            if seen[(cat, term)] < cap:
                seen[(cat, term)] += 1
                self.score[cat] += weight
                self.terms[cat][term] += weight
                if cat == "csam_suspected":
                    self.own_csam = True


def _keyword_scores(db, sites) -> tuple[dict, dict]:
    """Keyword scores per host from titles, homepage excerpts, inbound anchors and paths."""
    conn = db.conn
    scorers = {sid: _Scorer() for sid, _d, _t in sites}

    for sid, domain, title in sites:
        if title:
            scorers[sid].add(_clean(collapse_repeats(title)), TITLE_WEIGHT, 1)  # repeats count once
        # the hostname itself is a signal too ("cphub…" at the start of the base32)
        scorers[sid].add(" ".join(PATH_SPLIT_RE.split(domain.lower())), DOMAIN_WEIGHT, 2)
    texts = db.host_texts()
    for sid, excerpt in texts.items():
        if sid in scorers:
            scorers[sid].add(_clean(excerpt), EXCERPT_WEIGHT, 2)

    anchor_hits: dict = defaultdict(Counter)  # site -> (category, term) -> weight so far
    anchor_hosts: dict = Counter()             # (dst, anchor text) -> distinct linking hosts
    anchor_found: dict = {}             # (dst, anchor text) -> matched (category, term)
    csam_sources = defaultdict(set)      # dst -> distinct hosts linking it with CSAM wording
    for dst, anchor, src in conn.execute(
            "SELECT DISTINCT dst_site_id, anchor, src_site_id FROM links "
            "WHERE anchor IS NOT NULL AND anchor != '' AND src_site_id != dst_site_id"):
        text = _clean(anchor).strip()
        if dst not in scorers or not text or text in GENERIC_ANCHORS:
            continue
        key = (dst, text)
        anchor_hosts[key] += 1  # rows are DISTINCT (dst, anchor, src)
        found = set(_matches(text))
        anchor_found.setdefault(key, found)
        if any(cat == "csam_suspected" for cat, _ in found):
            csam_sources[dst].add(src)  # count hosts, not (host, anchor) pairs
    for (dst, text), hosts in anchor_hosts.items():
        weight = ANCHOR_WEIGHT * min(hosts, 3)
        hits = anchor_hits[dst]
        for cat, term in anchor_found[(dst, text)]:
            if hits[(cat, term)] < 3 * ANCHOR_WEIGHT * 2:  # one term cannot dominate
                hits[(cat, term)] += weight
                scorers[dst].score[cat] += weight
                scorers[dst].terms[cat][term] += weight
    for dst, sources in csam_sources.items():
        scorers[dst].csam_linkers = len(sources)

    path_terms: dict = defaultdict(set)
    for sid, path in conn.execute("SELECT site_id, path FROM pages"):
        if sid in scorers and len(path_terms[sid]) < 200:
            path_terms[sid].add(" ".join(PATH_SPLIT_RE.split(path.lower())))
    for sid, paths in path_terms.items():
        scorers[sid].add(" ".join(paths), PATH_WEIGHT, 2)
    return scorers, texts


def _link_neighbours(conn, scorers) -> dict:
    """Neighbour weights from the host graph; long link lists score their own category."""
    neighbours: dict = defaultdict(Counter)
    out_hosts: Counter = Counter()
    for src, dst, n in conn.execute(
            "SELECT src_site_id, dst_site_id, COUNT(*) FROM links "
            "WHERE src_site_id != dst_site_id GROUP BY src_site_id, dst_site_id"):
        out_hosts[src] += 1
        w = math.log1p(n)
        neighbours[src][dst] += w
        neighbours[dst][src] += w
    for sid, count in out_hosts.items():
        if count >= LINK_LIST_OUT_HOSTS and sid in scorers:
            scorers[sid].score["links"] += LINK_LIST_BONUS
            scorers[sid].terms["links"][f"links to {count} onion hosts"] += LINK_LIST_BONUS
    return neighbours


def _decide_by_rules(scorers) -> dict:
    """site -> (category, score, method, secondary, terms) from the keyword evidence."""
    decided = {}
    for sid, sc in scorers.items():
        if (sc.score.get("csam_suspected", 0) >= CSAM_MIN_SCORE
                and (sc.own_csam or sc.csam_linkers >= CSAM_MIN_LINKERS)):
            others = [c for c, _ in sorted(sc.score.items(), key=lambda kv: -kv[1])
                      if c != "csam_suspected"]
            decided[sid] = ("csam_suspected", 1.0, "rules", others[0] if others else None,
                            sc.terms["csam_suspected"])
            continue
        ranked = [(c, s) for c, s in sorted(sc.score.items(), key=lambda kv: -kv[1])
                  if c != "csam_suspected"]
        if not ranked or ranked[0][1] < MIN_SCORE:
            continue
        best, top = ranked[0]
        total = sum(s for _, s in ranked)
        second = ranked[1][0] if len(ranked) > 1 and ranked[1][1] >= 0.5 * top else None
        decided[sid] = (best, round(top / total, 3), "rules", second, sc.terms[best])
    return decided


def _apply_redirects(db, sites, texts, decided) -> tuple[dict, dict]:
    """Redirectors: the homepage sends visitors on and the host has no content of its own.

    Keyword evidence (usually inbound anchors naming the destination) is kept as the
    secondary category. Returns (redirectors, domain_of).
    """
    redirects_to = defaultdict(list)
    for src, dst, from_root in db.redirect_targets():
        if from_root:
            redirects_to[src].append(dst)
    domain_of = {sid: domain for sid, domain, _t in sites}
    redirectors = {}
    for sid, targets in redirects_to.items():
        if len(texts.get(sid, "")) <= REDIRECTOR_MAX_TEXT:
            redirectors[sid] = targets
    for sid in db.contentless_redirect_roots():
        redirectors.setdefault(sid, [])
    scored = {sid for sid, _d, _t in sites}
    for sid, targets in redirectors.items():
        if sid not in scored or decided.get(sid, ("",))[0] == "csam_suspected":
            continue
        before = decided.get(sid, (None,))[0]
        reason = (Counter({f"redirects to {domain_of.get(t, t)}": 1 for t in targets[:3]})
                  if targets else Counter({"homepage redirects (3xx), no content of its own": 1}))
        decided[sid] = ("redirect", 1.0 if targets else 0.6, "redirect", before, reason)
    return redirectors, domain_of


def _apply_mirror_families(db, sites, texts, decided) -> tuple[dict, set, dict]:
    """Mirror families are the same site: unlabelled members take the family's majority
    label, including the CSAM flag (same content, not a guess from neighbours).
    Returns (family_of, near_pairs, families)."""
    index = {domain: sid for sid, domain, _t in sites}
    exact = [[index[d] for d, _t in members if d in index]
             for _hash, _bytes, members in db.clone_clusters()]
    family_of, near_pairs = mirror_families([g for g in exact if len(g) > 1], texts)
    families = defaultdict(list)
    for sid, fid in family_of.items():
        families[fid].append(sid)
    for ids in families.values():
        labelled = Counter(decided[i][0] for i in ids if i in decided)
        if not labelled:
            continue
        cat, n = labelled.most_common(1)[0]
        share = n / sum(labelled.values())
        if share < CLONE_MIN_SHARE:
            continue
        for i in ids:
            if i not in decided:
                decided[i] = (cat, round(0.8 * share, 3), "clone", None,
                              Counter({f"{n} of {len(ids)} mirrors (identical or near-identical)": share}))
    return family_of, near_pairs, families


def _infer_by_neighbours(sites, decided, neighbours) -> None:
    """Hosts with no evidence of their own take the vote of their categorised neighbours."""
    inferred = {}
    for sid, _d, _t in sites:
        if sid in decided:
            continue
        votes: Counter = Counter()
        voters = 0
        for other, w in neighbours.get(sid, {}).items():
            cat = decided.get(other, (None,))[0]
            if cat and cat not in NON_VOTING:
                votes[cat] += w
                voters += 1
        if voters >= NEIGHBOUR_MIN_VOTERS and votes:
            cat, w = votes.most_common(1)[0]
            share = w / sum(votes.values())
            if share >= NEIGHBOUR_MIN_SHARE:
                inferred[sid] = (cat, round(0.5 * share, 3), "neighbours", None,
                                 Counter({f"{voters} categorised neighbours": share}))
    decided.update(inferred)


def _redirect_secondary(redirectors, decided) -> None:
    """A redirector's secondary category is where it sends you, when known."""
    for sid, targets in redirectors.items():
        cat, score, method, second, terms = decided.get(sid, (None,) * 5)
        if cat != "redirect":
            continue
        for target in targets:
            dest = decided.get(target, ("unknown",))[0]
            if dest not in ("unknown", "redirect"):
                decided[sid] = (cat, score, method, dest, terms)
                break


def _crawl_budget(db, families, inlinks, domain_of, flags, now) -> set:
    """Mirror-family crawl budget: crawl one member in depth (the one with most pages
    done, then most linked); the others only get their homepage fetched. Writes the
    flags, then applies the budget to the frontier. Returns the budgeted site ids."""
    done = dict(db.conn.execute("SELECT id, done_count FROM wiki"))
    budgeted = set()
    for members in families.values():
        rep = max(members, key=lambda m: (done.get(m, 0), inlinks.get(m, 0), -m))
        for m in members:
            if m != rep:
                budgeted.add(m)
                flags.append((m, "mirror_budget", rep,
                              f"deep crawl through {domain_of.get(rep, rep)}", 1.0))
    db.replace_flags(flags, now)
    db.commit()
    return budgeted


WIKI_TITLE_RE = re.compile(
    r"hidden ?wiki|\bwiki\b|director(?:y|ies)|link ?lists?|onion ?links?", re.IGNORECASE)


def _store_wiki_yield(db, sites, family_of, category_of, now, boost: float) -> None:
    """Scores for ``--strategy wiki``: how many not-yet-fetched hosts a host links to,
    boosted for wiki-like hosts. Two rules keep the boost honest:

    - one vote per clone family: a mirror family counts through its best member only
      (most targets), so copies of one link list cannot take the queue by number;
    - flagged hosts get no score at all: link lists are not promoted for what they
      point to when the host itself is flagged.
    """
    targets = db.unfetched_link_targets()
    titles = {sid: title or "" for sid, _domain, title in sites}
    best: dict[int, int] = {}
    for sid, fid in family_of.items():
        current = best.get(fid)
        if current is None or (targets.get(sid, 0), -sid) > (targets.get(current, 0), -current):
            best[fid] = sid
    rows = []
    for sid, _domain, _title in sites:
        n = targets.get(sid, 0)
        if not n or category_of.get(sid) == "csam_suspected":
            continue
        fid = family_of.get(sid)
        if fid is not None and best[fid] != sid:
            continue
        wiki_like = category_of.get(sid) == "links" or bool(WIKI_TITLE_RE.search(titles.get(sid, "")))
        rows.append((sid, n, n * (boost if wiki_like else 1.0)))
    db.replace_host_yield(rows, now)


def _write_alerts(analyst_path, domain_of, titles, texts, identifiers, flags, family_of,
                  operator_of, category_of, alive, previous) -> int:
    from .analyst import AnalystDB
    from .watch import generate_alerts
    analyst = AnalystDB(analyst_path)
    try:
        return generate_alerts(analyst, {
            "domain_of": domain_of, "site_of": {d: s for s, d in domain_of.items()},
            "titles": titles, "texts": texts, "identifiers": identifiers, "flags": flags,
            "family_of": family_of, "operator_of": operator_of, "category_of": category_of,
            "alive": alive, "previous": previous})
    finally:
        analyst.close()


def _apply_manual_labels(rows, sites, analyst_path):
    """Analyst tags win over the keyword rules and are re-applied on every
    triage run (replace_host_categories wipes the table, so without this the
    manual tag would be lost). 'skip' labels are not categories: keep the
    rule-based verdict for those."""
    from .analyst import AnalystDB
    dom_of = {sid: d for sid, d, _t in sites}
    an = AnalystDB(analyst_path)
    try:
        manual = an.labels()
    finally:
        an.close()
    out = []
    for sid, cat, score, method, second, terms in rows:
        tag = manual.get(dom_of.get(sid, ""))
        if tag and tag in CATEGORIES:
            out.append((sid, tag, 1.0, "manual", None, json.dumps(["manual tag"])))
        else:
            out.append((sid, cat, score, method, second, terms))
    return out


def categorize(db, analyst_path=None) -> dict:
    """The triage run: categories, mirror families, operators, phishing, crawl
    budget, a history snapshot and (with ``analyst_path``) watchlist alerts."""
    started = time.monotonic()
    conn = db.conn
    sites = conn.execute("SELECT id, domain, title FROM wiki").fetchall()

    scorers, texts = _keyword_scores(db, sites)
    neighbours = _link_neighbours(conn, scorers)
    decided = _decide_by_rules(scorers)
    redirectors, domain_of = _apply_redirects(db, sites, texts, decided)
    family_of, near_pairs, families = _apply_mirror_families(db, sites, texts, decided)
    _infer_by_neighbours(sites, decided, neighbours)
    _redirect_secondary(redirectors, decided)

    rows = []
    for sid, _d, _t in sites:
        cat, score, method, second, terms = decided.get(
            sid, ("unknown", 0.0, "none", None, Counter()))
        top_terms = [t for t, _ in terms.most_common(8)]
        rows.append((sid, cat, score, method, second, json.dumps(top_terms, ensure_ascii=False)))
    if analyst_path:
        rows = _apply_manual_labels(rows, sites, analyst_path)
    now = time.time()
    db.replace_host_categories(rows, now)

    # Operators: hosts publishing the same wallet / PGP key / contact.
    identifiers = db.all_identifiers()
    category_of = {r[0]: r[1] for r in rows}
    operator_of = operator_clusters(identifiers, family_of, category_of)
    db.replace_clusters("operator", operator_of)
    db.replace_clusters("mirror", family_of)
    _store_wiki_yield(db, sites, family_of, category_of, now, config.WIKI_BOOST)

    # Phishing / mirrors of well-linked sites (same title, compared on operator evidence).
    titles = {sid: title for sid, _d, title in sites if title}
    inlinks = db.inbound_host_counts()
    flags = phishing_flags(titles, inlinks, family_of, near_pairs, identifiers)
    budgeted = _crawl_budget(db, families, inlinks, domain_of, flags, now)
    skipped, reopened = db.apply_mirror_budget(budgeted)

    # History snapshot (for "changes since last run" and per-host timelines),
    # then watchlist alerts, which compare against the previous snapshot.
    alive = db.host_liveness()
    phishing_of = {f[0]: f[2] for f in flags if f[1] == "phishing_suspected"}
    previous_runs = db.triage_runs(1)
    previous = db.history_of_run(previous_runs[0][0]) if previous_runs else {}
    history = [(sid, category_of.get(sid), operator_of.get(sid), family_of.get(sid),
                phishing_of.get(sid), alive.get(sid)) for sid, _d, _t in sites]

    counts = Counter(r[1] for r in rows)
    summary = {
        "hosts": len(rows),
        "by_rules": sum(1 for r in rows if r[3] == "rules"),
        "by_clones": sum(1 for r in rows if r[3] == "clone"),
        "redirectors": sum(1 for r in rows if r[1] == "redirect"),
        "by_neighbours": sum(1 for r in rows if r[3] == "neighbours"),
        "unknown": counts.get("unknown", 0),
        "mirror_families": len(set(family_of.values())),
        "near_duplicates": len(near_pairs),
        "identifiers": len(identifiers),
        "operator_clusters": len(set(operator_of.values())),
        "phishing_suspected": sum(1 for f in flags if f[1] == "phishing_suspected"),
        "copies_of": sum(1 for f in flags if f[1] == "copy_of"),
        "mirrors_of": sum(1 for f in flags if f[1] == "mirror_of"),
        "budgeted_hosts": len(budgeted),
        "budget_skipped_pages": skipped,
        "budget_reopened_pages": reopened,
        "categories": dict(counts.most_common()),
        "seconds": round(time.monotonic() - started, 1),
    }
    summary["run_id"] = db.record_triage_run(history, {k: v for k, v in summary.items()
                                                       if k != "categories"}, now)
    db.commit()
    summary["new_alerts"] = 0
    if analyst_path is not None:
        summary["new_alerts"] = _write_alerts(
            analyst_path, {sid: domain for sid, domain, _t in sites}, titles, texts,
            identifiers, flags, family_of, operator_of, category_of, alive, previous)
    logging.info("Categorised %d hosts in %.1fs: %d by keywords, %d as clones, "
                 "%d from neighbours, %d unknown", summary["hosts"], summary["seconds"],
                 summary["by_rules"], summary["by_clones"], summary["by_neighbours"],
                 summary["unknown"])
    return summary
