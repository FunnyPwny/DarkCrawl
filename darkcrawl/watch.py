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
# Base58 identifiers: a different case is a different (usually invalid) address.
CASE_SENSITIVE_IDENTIFIERS = {"btc", "xmr", "trx"}


def identifier_matches(kind: str, stored: str, watched: str) -> bool:
    """Compare an identifier the way its encoding requires.

    Base58 values (Bitcoin, Monero, Tron) are case-sensitive: differing case is
    a different, usually invalid, address. Bech32 Bitcoin addresses are the
    exception: they are case-insensitive and stored lowercased. Everything else
    is case-insensitive.
    """
    if kind in CASE_SENSITIVE_IDENTIFIERS:
        if kind == "btc" and stored.lower().startswith("bc1") and watched.lower().startswith("bc1"):
            return stored.lower() == watched.lower()
        return stored == watched
    return stored.lower() == watched.lower()


def generate_alerts(analyst, ctx: dict) -> int:
    """Create alerts for the current triage state; returns how many are new.

    ``ctx`` keys: domain_of, site_of, titles, texts, identifiers, flags,
    family_of, operator_of, category_of, alive, previous (site -> history row).
    """
    watches = analyst.watches()
    if not watches:
        return 0
    domain_of, site_of = ctx["domain_of"], ctx["site_of"]
    day = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    rows = []

    def invert(mapping: dict) -> dict:
        out: dict = {}
        for member, cluster in mapping.items():
            out.setdefault(cluster, []).append(member)
        return out

    # Inverted once per run: scanning every host for every watch is O(watches x hosts).
    family_index = invert(ctx["family_of"])
    operator_index = invert(ctx["operator_of"])

    def members(mapping: dict, index: dict, sid: int) -> list:
        cid = mapping.get(sid)
        return [] if cid is None else [s for s in index.get(cid, ()) if s != sid]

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
            for m in members(ctx["family_of"], family_index, sid):
                rows.append((wid, "mirror", domain_of[m], "new member of its mirror family"))
            for m in members(ctx["operator_of"], operator_index, sid):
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
            for sid, ikind, ivalue in ctx["identifiers"]:
                if identifier_matches(ikind, ivalue, value):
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
                for m in members(ctx["operator_of"], operator_index, sid):
                    rows.append((wid, "operator", domain_of[m], f"same operator as {value}"))
    return analyst.add_alerts(rows) if rows else 0
