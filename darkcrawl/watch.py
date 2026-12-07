# watch.py
"""Watchlist alerts, generated at the end of every ``--triage`` run.

Watch kinds (stored in analyst.sqlite):

* ``host`` (a domain): new phishing copies / unverified copies of it, new members
  of its mirror family or operator cluster, category changes, going offline
  and coming back;
* ``identifier`` (wallet, PGP fingerprint, e-mail, handle): every host publishing it;
* ``keyword``: hosts whose title or homepage excerpt contains it;
* ``operator`` (a domain): every host in the same operator cluster as it.

Alerts are de-duplicated on (watch, kind, host, detail), so a fact is reported
once; state transitions (offline / online, category change) carry the date of the
run, so each new transition is reported again.
"""
import time

MAX_KEYWORD_HITS = 200


def generate_alerts(analyst, ctx: dict) -> int:
    """Create alerts for the current triage state; returns how many are new.

    ``ctx`` keys: domain_of, site_of, titles, texts, identifiers, flags,
    family_of, operator_of, category_of, alive, previous (site -> history row).
    """
    watches = analyst.watches()
    if not watches:
        return 0
    domain_of, site_of = ctx["domain_of"], ctx["site_of"]
    day = time.strftime("%Y-%m-%d %H:%M")
    rows = []

    def members(mapping: dict, sid: int) -> list:
        cid = mapping.get(sid)
        return [] if cid is None else [s for s, c in mapping.items() if c == cid and s != sid]

    for w in watches:
        wid, kind, value = w["id"], w["kind"], w["value"]
        if kind == "host":
            sid = site_of.get(value)
            if sid is None:
                continue
            for copy, flag, related, detail, _score in ctx["flags"]:
                if related == sid and flag in ("phishing_suspected", "copy_of"):
                    label = "suspected phishing copy" if flag == "phishing_suspected" else "unverified copy"
                    rows.append((wid, "copy", domain_of[copy], label))
            for m in members(ctx["family_of"], sid):
                rows.append((wid, "mirror", domain_of[m], "new member of its mirror family"))
            for m in members(ctx["operator_of"], sid):
                rows.append((wid, "operator", domain_of[m], "same operator (shared identifier)"))
            prev = ctx["previous"].get(sid)
            if prev is not None:
                old_cat, *_rest, old_alive = prev
                new_cat = ctx["category_of"].get(sid)
                if old_cat and new_cat and old_cat != new_cat:
                    rows.append((wid, "category", value, f"category {old_cat} → {new_cat} ({day})"))
                new_alive = ctx["alive"].get(sid)
                if old_alive == 1 and new_alive == 0:
                    rows.append((wid, "offline", value, f"went offline ({day})"))
                elif old_alive == 0 and new_alive == 1:
                    rows.append((wid, "online", value, f"back online ({day})"))
        elif kind == "identifier":
            needle = value.lower()
            for sid, ikind, ivalue in ctx["identifiers"]:
                if ivalue.lower() == needle:
                    rows.append((wid, "identifier", domain_of[sid], f"publishes {ikind} {ivalue}"))
        elif kind == "keyword":
            hits = 0
            for sid, domain in domain_of.items():
                text = (ctx["titles"].get(sid) or "") + "\n" + (ctx["texts"].get(sid) or "")
                if value in text.lower():
                    rows.append((wid, "keyword", domain, f"mentions “{value}”"))
                    hits += 1
                    if hits >= MAX_KEYWORD_HITS:
                        break
        elif kind == "operator":
            sid = site_of.get(value)
            if sid is not None:
                for m in members(ctx["operator_of"], sid):
                    rows.append((wid, "operator", domain_of[m], f"same operator as {value}"))
    return analyst.add_alerts(rows) if rows else 0
