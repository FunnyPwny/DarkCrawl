# parsing.py
"""HTML/link parsing helpers shared by the light and browser fetch passes."""
import logging
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlparse

from . import config
from .console import clean_text
from .urls import ONION_RE, canonical_path, is_v3_onion


@dataclass
class PageData:
    """A page fetched either by the light pass or by Selenium."""
    final_url: str
    html: str
    responses: list  # (url, status, resource_type)
    title: str | None
    source: str  # "light" or "browser"
    links: dict[str, str] | None = None  # extracted during the fetch pass
    anchors: dict[str, str] | None = None  # canonical URL -> anchor text


@dataclass
class LightFetch:
    """Result of one light fetch, parsed off the crawler thread."""
    result: object
    links: dict[str, str]
    title: str | None
    anchors: dict[str, str] | None = None


# ------------------------------------------------------------ link finding

MAX_TITLE_CHARS = 200
TITLE_SCAN_CHARS = 2000  # the parser stops collecting a title after this much text

# Titles that describe the anti-bot or error page, not the site (stored as no title).
_CHALLENGE_TITLE_RE = re.compile(
    r"not a bot|checking your browser|just a moment|ddos-guard|attention required|"
    r"verify you are human|please wait\.{0,3}$", re.IGNORECASE)
_ERROR_PHRASES = (r"bad gateway|service unavailable|forbidden|not found|gateway timeout|"
                  r"internal server error|access denied|bad request")
# "502 Bad Gateway", "403", or the bare phrase alone; a site called "Forbidden Fruit" stays.
_ERROR_TITLE_RE = re.compile(
    rf"^\s*(?:[1-5]\d{{2}}\s*(?:{_ERROR_PHRASES})?\s*$|(?:{_ERROR_PHRASES})\s*[.!]?\s*$)",
    re.IGNORECASE)


def collapse_repeats(text: str, max_repeats: int = 3) -> str:
    """'buy buy buy buy buy shop' -> 'buy buy buy shop'. Keyword stuffing is kept
    visible in the stored title, but matching sees at most ``max_repeats`` in a row."""
    out, run, last = [], 0, None
    for word in text.split():
        key = word.lower()
        run = run + 1 if key == last else 1
        last = key
        if run <= max_repeats:
            out.append(word)
    return " ".join(out)


_ONION_ONLY_TITLE_RE = re.compile(
    r"^\s*(?:https?://)?[a-z2-7]{56}\.onion(?::\d+)?(?:/\S*)?\s*$", re.IGNORECASE)


def is_placeholder_title(title: str) -> bool:
    """True for titles that describe a challenge, an error page or a bare onion address."""
    if _ONION_ONLY_TITLE_RE.match(title):
        return True  # a title that merely mentions .onion ("Best .onion directory") is real
    return bool(_CHALLENGE_TITLE_RE.search(title) or _ERROR_TITLE_RE.search(title))


def stored_title(title: str | None, status: int | None = None) -> str | None:
    """The title to keep for a site: None for error pages, challenge pages and placeholders."""
    if not title or (status is not None and status >= 400):
        return None
    title = clean_text(title)[:MAX_TITLE_CHARS]
    if not title or is_placeholder_title(title):
        return None
    return title


class _LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.anchors = []  # (href, anchor_text) in document order
        self.title = None
        self._in_title = False
        self._title_done = False
        self._svg_depth = 0
        self._title_parts = []
        self._title_chars = 0
        self._anchor_href = None
        self._anchor_parts = []
        self.base_href = None
        self.refresh_urls = []  # <meta http-equiv="refresh" content="N; url=...">

    def _flush_anchor(self):
        if self._anchor_href is not None:
            text = " ".join("".join(self._anchor_parts).split())
            self.anchors.append((self._anchor_href, text))
        self._anchor_href = None
        self._anchor_parts = []

    def handle_starttag(self, tag, attrs):
        # Only the document title counts. Modern pages often contain many
        # nested SVG <title> elements (icon labels, social links); concatenating
        # them produced labels like "CIA...Arrow Right Icon...Instagram".
        if tag == "svg":
            self._svg_depth += 1
        if tag == "title" and not self._title_done and not self._svg_depth:
            self._in_title = True
        elif tag == "a":
            # Sloppy markup often omits </a>: a new anchor closes the previous one.
            self._flush_anchor()
            href = next((v for n, v in attrs if n == "href" and v), None)
            if href:
                self._anchor_href = href
        elif tag == "base" and self.base_href is None:
            self.base_href = next((v for n, v in attrs if n == "href" and v), None)
        elif tag == "meta":
            a = {n.lower(): v for n, v in attrs if n}
            if (a.get("http-equiv") or "").strip().lower() == "refresh":
                target = meta_refresh_url(a.get("content") or "")
                if target:
                    self.refresh_urls.append(target)

    def handle_endtag(self, tag):
        if tag == "svg" and self._svg_depth:
            self._svg_depth -= 1
        if tag == "title" and self._in_title:
            self._in_title = False
            self._title_done = True
        elif tag == "a":
            self._flush_anchor()

    def close(self):
        super().close()
        self._flush_anchor()  # an anchor still open at end of document

    def handle_data(self, data):
        # A title whose closing tag is missing would otherwise swallow the whole page.
        if self._in_title and self._title_chars < TITLE_SCAN_CHARS:
            self._title_parts.append(data)
            self._title_chars += len(data)
        if self._anchor_href is not None:
            self._anchor_parts.append(data)

    @property
    def page_title(self) -> str | None:
        return clean_text("".join(self._title_parts))[:MAX_TITLE_CHARS] or None


def _canonical_onion_url(link: str) -> str | None:
    """Return the canonical http(s) onion URL for *link*, or None if invalid."""
    try:
        parsed = urlparse(urldefrag(link)[0])
        host = (parsed.hostname or "").lower()
        port = parsed.port  # raises ValueError on a malformed port
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not is_v3_onion(host):
        return None
    # Page identity has no port: accept only the scheme's own default, or a
    # link to :8080 would be fetched on :80 (and :443 on http is a different service).
    if port not in (None, 80 if parsed.scheme == "http" else 443):
        return None
    path = canonical_path(parsed)
    if len(path) > config.MAX_PATH_LENGTH:
        return None
    return f"{parsed.scheme}://{host}{path}"


MAX_ANCHOR_CHARS = 200


class _IconParser(HTMLParser):
    """Collects the href of every <link rel="...icon..."> in the document."""

    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag != "link":
            return
        attrs = {k.lower(): (v or "") for k, v in attrs}
        rel = attrs.get("rel", "").lower().split()
        if "icon" in rel or "apple-touch-icon" in rel:
            self.hrefs.append(attrs.get("href", "").strip())


def icon_urls(html: str, page_url: str) -> list[str]:
    """Candidate icon URLs of a page, onion-only and in document order.

    The <link rel="icon"> hrefs come first, then the conventional /favicon.ico of the
    same host. Anything that is not an onion http(s) URL is dropped.
    """
    parser = _IconParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # a malformed page yields no icon, never an error
        pass
    found = []
    page_canonical = _canonical_onion_url(page_url)
    for href in parser.hrefs[:config.ICON_CANDIDATES]:
        if not href or href.strip() in ("", "#"):
            continue  # <link rel="icon"> with no real href means the page itself
        try:
            url = urljoin(page_url, href)
        except ValueError:
            continue
        canonical = _canonical_onion_url(url)
        if canonical and canonical != page_canonical and canonical not in found:
            found.append(canonical)
    fallback = _canonical_onion_url(urljoin(page_url, "/favicon.ico"))
    if fallback and fallback not in found:
        found.append(fallback)
    return found


def meta_refresh_url(content: str) -> str | None:
    """Target of <meta http-equiv="refresh" content="N; url=...">, or None.

    ``content="5"`` (no URL) only reloads the same page, so it is not a redirect.
    """
    parts = re.split(r"[;,]", content or "", maxsplit=1)
    if len(parts) < 2:
        return None
    target = re.sub(r"^\s*url\s*=\s*", "", parts[1], flags=re.I).strip().strip("'\"").strip()
    return target or None

# location = "...", location.href = '...', location.replace("..."), location.assign(...)
JS_REDIRECT_RE = re.compile(
    r"""\blocation(?:\.href)?\s*=\s*["']([^"']+)["']"""
    r"""|\blocation\.(?:replace|assign)\(\s*["']([^"']+)["']""", re.I)


def parse_page_links(html: str, page_url: str):
    """Return (links, title, anchors) from static HTML.

    ``links`` maps canonical onion URL -> provenance ("href" for anchors, "text"
    for bare onion addresses); explicit anchors win over bare text addresses.
    ``anchors`` maps canonical URL -> the anchor's visible text (whitespace
    collapsed, truncated), useful for categorising a target without fetching it.
    """
    parser = _LinkParser()
    parser.feed(html)
    parser.close()
    links: dict[str, str] = {}
    anchors: dict[str, str] = {}

    base_url = page_url
    if parser.base_href:
        try:
            base_url = urljoin(page_url, parser.base_href)
        except ValueError:
            pass
    for href, text in parser.anchors:
        try:
            absolute = urldefrag(urljoin(base_url, href))[0]
        except ValueError:
            continue
        canonical = _canonical_onion_url(absolute)
        if canonical:
            links.setdefault(canonical, "href")
            if text:
                anchors.setdefault(canonical, text[:MAX_ANCHOR_CHARS])

    # Kept intentionally: onion addresses in scripts/text are useful discovery hints.
    for match in ONION_RE.finditer(html):
        canonical = _canonical_onion_url(f"http://{match.group(0).lower()}")
        if canonical:
            links.setdefault(canonical, "text")

    # Redirects declared in the page (meta refresh, JS location): tagged
    # "redirect", which takes precedence because it says what the page *does*.
    targets = list(parser.refresh_urls)
    targets += [a or b for a, b in JS_REDIRECT_RE.findall(html)]
    for target in targets:
        try:
            canonical = _canonical_onion_url(urldefrag(urljoin(base_url, target.strip()))[0])
        except ValueError:
            continue
        if canonical:
            links[canonical] = "redirect"

    return links, parser.page_title, anchors


_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "title"})
_SPACE_RE = re.compile(r"\s+")


class _TextParser(HTMLParser):
    """Collect the text a reader sees, in one linear pass.

    A regex removing ``<script>…</script>`` blocks backtracks quadratically on
    hostile HTML (an unclosed tag scans to the end of the document), which a
    crawled page could use to stall the crawl for minutes. HTMLParser is linear
    and already tolerant of malformed pages.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)  # entities are decoded once
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        self.parts.append(" ")  # tags separate words, like the old regex

    def handle_startendtag(self, tag, attrs):
        self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        self.parts.append(" ")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


def visible_text(html: str, limit: int | None = None) -> str:
    """The text a reader would see: no scripts, styles, head or markup, whitespace collapsed."""
    if not html:
        return ""
    parser = _TextParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # a malformed page yields the text collected so far
        pass
    text = _SPACE_RE.sub(" ", parser.text()).strip()
    return text[:limit] if limit else text


LANG_RE = re.compile(r"<html[^>]*\blang\s*=\s*[\"']([^\"']+)", re.IGNORECASE)

# ISO 639-1 codes; anything else two-letter is a typo or a country code.
ISO_639_1 = frozenset("""
aa ab ae af ak am an ar as av ay az ba be bg bh bi bm bn bo br bs ca ce ch co cr cs
cu cv cy da de dv dz ee el en eo es et eu fa ff fi fj fo fr fy ga gd gl gn gu gv ha
he hi ho hr ht hu hy hz ia id ie ig ii ik io is it iu ja jv ka kg ki kj kk kl km kn
ko kr ks ku kv kw ky la lb lg li ln lo lt lu lv mg mh mi mk ml mn mr ms mt my na nb
nd ne ng nl nn no nr nv ny oc oj om or os pa pi pl ps pt qu rm rn ro ru rw sa sc sd
se sg si sk sl sm sn so sq sr ss st su sv sw ta te tg th ti tk tl tn to tr ts tt tw
ty ug uk ur uz ve vi vo wa wo xh yi yo za zh zu""".split())
# Country codes and deprecated / macro-language codes commonly found in lang="".
LANG_ALIASES = {"us": "en", "gb": "en", "jp": "ja", "cn": "zh", "cmn": "zh", "yue": "zh",
                "ua": "uk", "cz": "cs", "dk": "da", "gr": "el", "iw": "he", "in": "id",
                "ji": "yi", "eng": "en", "rus": "ru", "fra": "fr", "fre": "fr", "deu": "de",
                "ger": "de", "spa": "es", "por": "pt", "zho": "zh", "chi": "zh", "ara": "ar"}


def normalize_lang(raw: str | None) -> str | None:
    """Primary language of a BCP 47 tag: "en-US", "en_us", "EN-en", "us" -> "en".

    Region and script are dropped (they split one language into many buckets).
    Two-letter codes must be a known ISO 639-1 code. Three-letter codes are kept
    on purpose -- a niche language can identify a peculiar site, and zxx/und/
    mul/mis ("no linguistic content", undetermined, multiple, uncoded) describe
    the page too. Placeholders ("${lang}") give None.
    """
    if not raw:
        return None
    tag = raw.strip().lower().replace("_", "-").split(",")[0].split(";")[0].strip()
    primary = LANG_ALIASES.get(tag.split("-")[0], tag.split("-")[0])
    if len(primary) == 2:
        return primary if primary in ISO_639_1 else None
    if len(primary) == 3 and primary.isalpha():
        # Every 3-letter code is kept, zxx/und/mul/mis included: "no linguistic
        # content", "undetermined", "multiple", "uncoded" describe the page too,
        # and a niche language can identify a peculiar site.
        return primary
    return None


MAX_LANG_CHARS = 64


def extract_lang(html: str) -> str | None:
    """The document language exactly as declared in <html lang=...>, cleaned and capped.

    Deliberately *not* normalised: collection keeps what the site says, and the
    analysis layer (host_langs, exports, explorer) normalises and filters on read.
    """
    if not html:
        return None
    match = LANG_RE.search(html[:2000])
    if not match:
        return None
    raw = clean_text(match.group(1))[:MAX_LANG_CHARS].strip()
    return raw or None


# JavaScript executed through Selenium without importing selenium here.
# Each script is self-contained (separate execute_script calls let us keep
# results already gathered if a later call fails).
_WALK_JS = """
function walkOnionLinks(root, kind, out) {
    const seen = new WeakSet();
    function visit(node, label) {
        if (!node || seen.has(node)) return;
        seen.add(node);
        let anchors = [];
        try { anchors = node.querySelectorAll('a[href]'); } catch (e) { return; }
        for (const anchor of anchors) {
            try {
                if (anchor.href) out.push([anchor.href, label, anchor.textContent || ""]);
            } catch (e) {}
        }
        let elements = [];
        try { elements = node.querySelectorAll('*'); } catch (e) {}
        for (const element of elements) {
            if (element.shadowRoot) visit(element.shadowRoot, label);
        }
    }
    visit(root, kind);
}
"""

_DOM_JS = _WALK_JS + """
const onionLinks = [];
walkOnionLinks(document, 'dom', onionLinks);
return onionLinks;
"""

_FRAME_JS = _WALK_JS + """
const onionLinks = [];
for (const frame of document.querySelectorAll('iframe')) {
    try {
        const doc = frame.contentDocument;
        if (doc) walkOnionLinks(doc, 'frame', onionLinks);
    } catch (e) {}
}
return onionLinks;
"""


def extract_dom_links(driver, page_url: str):
    """Return (links, anchors) from live anchors in the DOM.

    ``links`` maps canonical onion URL -> provenance, including anchors inside open
    shadow roots ("dom") and same-origin iframes ("frame"); ``anchors`` maps URL ->
    anchor text. A failing script call discards only its own results.
    """
    links: dict[str, str] = {}
    anchors: dict[str, str] = {}
    for script, label in ((_DOM_JS, "DOM"), (_FRAME_JS, "iframe")):
        try:
            collected = driver.execute_script(script)
        except Exception as e:
            logging.debug("Could not collect %s links from %s: %s", label, page_url, e)
            continue
        for entry in collected or []:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            raw_url, kind = entry[0], entry[1]
            text = entry[2] if len(entry) > 2 else None
            if kind not in ("dom", "frame") or not isinstance(raw_url, str):
                continue
            canonical = _canonical_onion_url(raw_url)
            if canonical:
                links.setdefault(canonical, kind)
                if isinstance(text, str) and text.strip():
                    anchors.setdefault(canonical,
                                       " ".join(text.split())[:MAX_ANCHOR_CHARS])
    return links, anchors


# ----------------------------------------------------------------- errors

_URL_RE = re.compile(r"\w+://\S+")


def short_error(e: Exception) -> str:
    """Return a one-line, human-readable reason for a Selenium error."""
    if "Timeout" in e.__class__.__name__:
        return "timed out"
    lines = str(e).strip().splitlines()
    if not lines:
        return e.__class__.__name__
    first_line = lines[0].replace("Message: ", "").strip() or e.__class__.__name__
    normalised = first_line.upper().replace("_", " ")

    if "ERR_SOCKS_CONNECTION_FAILED" in first_line:
        return "unreachable over Tor"
    if "ERR_TOR_" in first_line or "ERR_PROXY" in first_line:
        return "Tor/proxy error"
    if "TIMED OUT" in normalised:
        return "timed out"
    # Selenium messages can echo URLs or page text: keep a short, plain reason.
    return clean_text(_URL_RE.sub("<url>", first_line))[:80] or e.__class__.__name__


def response_status(responses: list) -> int | None:
    """Status of the final Document response, if one is available."""
    for url, status, kind in reversed(responses):
        if kind == "Document":
            return status
    return None


def light_error_message(light) -> str | None:
    if light.blocked:
        return "redirect off onion"
    return light.error
