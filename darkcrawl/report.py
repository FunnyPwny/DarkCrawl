# report.py
"""Self-contained case reports (HTML, printable to PDF) for a host or its operator.

``python -m darkcrawl --report <onion> [--report-scope operator] -o case.html``,
or the "Download case report" button in the explorer. A report gathers what
the database holds about a host -- triage verdicts with their reasons,
published identifiers (with wallet enrichment when available), operator
cluster, mirrors, phishing relations, redirects, links, pages with content
hashes, fetch history, CAPTCHA history, alerts -- with timestamps, and ends
with the SHA-256 of its own body so later edits are detectable.

The excerpt of a host flagged as suspected CSAM is never included.
"""
import base64
import hashlib
import html
import os
import platform
import time
from datetime import datetime, timezone

from . import __version__
from .categorize import CATEGORIES
from .icons import sniff_type
from .web import data as store

CSS = """
body { font: 13px/1.45 system-ui, sans-serif; color: #111; max-width: 1000px; margin: 24px auto; padding: 0 16px; }
h1 { font-size: 20px; margin: 0 0 4px; } h2 { font-size: 15px; margin: 22px 0 6px; border-bottom: 1px solid #ccc; }
h3 { font-size: 13px; margin: 14px 0 4px; }
table { border-collapse: collapse; width: 100%; margin: 4px 0 8px; }
th, td { border: 1px solid #ddd; padding: 3px 6px; text-align: left; vertical-align: top; font-size: 12px; }
th { background: #f3f3f3; } .mono { font-family: ui-monospace, Menlo, Consolas, monospace; word-break: break-all; } .icon { width: 24px; height: 24px; vertical-align: middle; margin-right: 8px; }
.warn { border: 2px solid #c00; padding: 8px 10px; color: #900; margin: 10px 0; }
.meta { color: #666; font-size: 12px; } .excerpt { white-space: pre-wrap; background: #fafafa; padding: 8px; }
@media print { body { margin: 0; } h2 { page-break-after: avoid; } }
"""


def _e(value) -> str:
    return html.escape("" if value is None else str(value))


def _t(ts) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (TypeError, ValueError, OSError, OverflowError):
        return "—"


def _table(headers: list, rows: list, mono: tuple = ()) -> str:
    if not rows:
        return '<p class="meta">None recorded.</p>'
    out = ["<table><tr>" + "".join(f"<th>{_e(h)}</th>" for h in headers) + "</tr>"]
    for row in rows:
        out.append("<tr>" + "".join(
            f'<td class="mono">{_e(v)}</td>' if i in mono else f"<td>{_e(v)}</td>"
            for i, v in enumerate(row)) + "</tr>")
    return "".join(out) + "</table>"


def _label(cat) -> str:
    return CATEGORIES.get(cat, (cat or "unknown",))[0]


def _host_section(d: dict, full: bool, alerts: list) -> str:
    cat = d.get("category") or {}
    csam = cat.get("key") == "csam_suspected"
    icon = d.get("icon_png")
    badge = (f'<img class="icon" alt="" src="data:{sniff_type(icon) or "image/png"};base64,'
             f'{base64.b64encode(icon).decode()}">' if icon else "")
    parts = [f'<h2 id="{_e(d["domain"])}">{badge}Host <span class="mono">{_e(d["domain"])}</span></h2>']
    if csam:
        parts.append('<div class="warn"><b>Suspected child sexual abuse material.</b> Do not visit this '
                     "host. Report it to the competent authority via your national hotline "
                     "(inhope.org lists them). Its page excerpt is deliberately omitted.</div>")
    for f in d.get("flags", []):
        if f["flag"] == "phishing_suspected":
            parts.append(f'<div class="warn">Suspected phishing copy of <span class="mono">{_e(f["related"])}</span>: '
                         f'{_e(f["detail"])} (score {f["score"]:.0%}).</div>')
    summary = [
        ("Title", d.get("title") or "(none)"), ("Language", d.get("lang") or "—"),
        ("First seen", _t(d.get("first_seen"))), ("Last seen", _t(d.get("last_seen"))),
        ("Consecutive failures", d.get("failures", 0)),
        ("Category", f'{_label(cat.get("key"))} — confidence {cat.get("score", 0):.0%}, '
                     f'decided by {cat.get("method", "—")}' if cat else "not categorised"),
    ]
    if cat.get("secondary"):
        summary.append(("Secondary category", _label(cat["secondary"])))
    if cat.get("terms") and not csam:
        summary.append(("Evidence (matched terms)", ", ".join(cat["terms"])))
    for f in d.get("flags", []):
        if f["flag"] in ("copy_of", "mirror_of", "mirror_budget"):
            summary.append((f["flag"].replace("_", " "), f'{f["related"]} — {f["detail"]}'))
    parts.append(_table(["Field", "Value"], summary))

    parts.append("<h3>Published identifiers</h3>")
    parts.append(_table(["Kind", "Value", "Pages", "First seen", "Last seen", "Wallet (local Electrum)"],
                        [(i["label"], i["value"], i["pages"], _t(i["first_seen"]), _t(i["last_seen"]),
                          i.get("wallet") or "") for i in d.get("identifiers", [])], mono=(1,)))
    if d.get("operator"):
        op = d["operator"]
        parts.append(f"<h3>Operator cluster {op['id']} ({op['size']} hosts)</h3>")
        parts.append(_table(["Shared identifier", "Value", "Hosts publishing it"],
                            [(x["label"], x["value"], x["hosts"]) for x in op.get("shared", [])], mono=(1,)))
        parts.append(_table(["Same-operator host", "Title"],
                            [(m["domain"], m["title"]) for m in op["members"]], mono=(0,)))
    if d.get("mirror_family"):
        mf = d["mirror_family"]
        parts.append(f"<h3>Mirror family {mf['id']} ({mf['size']} identical or near-identical hosts)</h3>")
        parts.append(_table(["Host", "Title"], [(m["domain"], m["title"]) for m in mf["members"][:100]], mono=(0,)))
    if d.get("copies"):
        parts.append("<h3>Copies of this host</h3>")
        parts.append(_table(["Host", "Relation", "Detail", "Score"],
                            [(c["domain"], c["flag"], c["detail"], f'{c["score"]:.0%}') for c in d["copies"]], mono=(0,)))
    if d.get("redirects_to") or d.get("redirected_from"):
        parts.append("<h3>Redirects</h3>")
        parts.append(_table(["Direction", "Host"],
                            [("redirects to", h) for h in d.get("redirects_to", [])]
                            + [("redirected to from", h) for h in d.get("redirected_from", [])], mono=(1,)))
    if alerts:
        parts.append("<h3>Watchlist alerts</h3>")
        parts.append(_table(["When", "Watch", "What"],
                            [(_t(a["created_at"]), f'{a["watch"]["kind"]} {a["watch"]["value"]}', a["detail"])
                             for a in alerts]))
    if d.get("history"):
        parts.append("<h3>Triage history</h3>")
        parts.append(_table(["Run", "Category", "Status", "Phishing"],
                            [(_t(h["at"]), _label(h["category"]),
                              {1: "up", 0: "down"}.get(h["alive"], "—"), "yes" if h["phishing"] else "")
                             for h in d["history"]]))
    if not full:
        return "".join(parts)
    if d.get("excerpt") and not csam:
        parts.append(f'<h3>Homepage excerpt (fetched {_t(d["excerpt"]["fetched_at"])})</h3>'
                     f'<div class="excerpt">{_e(d["excerpt"]["text"])}</div>')
    parts.append("<h3>Links out (top)</h3>")
    parts.append(_table(["Host", "Page links"], [(link["domain"], link["weight"]) for link in d.get("out_links", [])], mono=(0,)))
    parts.append("<h3>Links in (top)</h3>")
    parts.append(_table(["Host", "Page links"], [(link["domain"], link["weight"]) for link in d.get("in_links", [])], mono=(0,)))
    parts.append("<h3>Pages</h3>")
    parts.append(_table(["Path", "HTTP", "Fetched", "Bytes", "SHA-256 of the body"],
                        [(p["path"], p["status"] if p["status"] is not None else "—", _t(p["fetched_at"]),
                          p["bytes"] or "", p.get("hash", "")) for p in d.get("pages", [])[:200]], mono=(0, 4)))
    parts.append("<h3>Fetch attempts (latest)</h3>")
    parts.append(_table(["When", "Tier", "HTTP", "Error", "Seconds"],
                        [(_t(a["at"]), a["source"], a["status"] if a["status"] is not None else "—",
                          a["error"], f'{a["duration"]:.1f}' if a["duration"] is not None else "")
                         for a in d.get("attempts", [])]))
    if d.get("captchas"):
        parts.append("<h3>CAPTCHA detections</h3>")
        parts.append(_table(["When", "Kind", "Tier", "Signals"],
                            [(_t(c["at"]), c["kind"], c["tier"], c["signals"]) for c in d["captchas"]]))
    return "".join(parts)


def build_report(db, domain: str, scope: str = "host", analyst=None, db_path=None) -> str:
    """HTML case report for ``domain`` (scope 'host') or its whole operator cluster."""
    detail = store.host_detail(db, domain, fresh=True)  # reports must see the latest triage state
    if detail is None:
        raise ValueError(f"unknown host: {domain}")
    detail["icon_png"] = db.icon_png(domain)
    alerts = analyst.alerts(include_acknowledged=True, limit=10000) if analyst else []
    def by_host(h):
        return [a for a in alerts if a["domain"] == h or a["watch"]["value"] == h]
    hosts = [detail]
    if scope == "operator" and detail.get("operator"):
        for m in detail["operator"]["members"]:
            other = store.host_detail(db, m["domain"], fresh=True)
            if other:
                other["icon_png"] = db.icon_png(m["domain"])
                hosts.append(other)
    title = (f"Operator cluster of {domain}" if scope == "operator" and len(hosts) > 1
             else f"Host {domain}")
    body = [f"<h1>DarkCrawl case report — {_e(title)}</h1>",
            f'<p class="meta">Generated {_t(time.time())} by DarkCrawl {_e(__version__)} on '
            f'{_e(platform.node())} from <span class="mono">{_e(os.path.abspath(db_path or ""))}</span> '
            f"(read-only). {len(hosts)} host(s).</p>",
            '<p class="meta">Automated triage: categories, operator links and phishing flags are '
            "computed from keyword rules, shared identifiers and link structure (see TRIAGE.md in "
            "the tool). Verify before relying on them. Times are UTC.</p>"]
    for i, d in enumerate(hosts):
        body.append(_host_section(d, full=(i == 0 or scope == "operator"), alerts=by_host(d["domain"])))
    content = "".join(body)
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<title>{_e(title)}</title><style>{CSS}</style></head><body>{content}"
            f'<hr><p class="meta">SHA-256 of the report body above: <span class="mono">{digest}</span></p>'
            "</body></html>")
