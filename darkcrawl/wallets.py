# wallets.py
"""Optional Bitcoin wallet enrichment through a *local* Electrum server.

``--enrich-wallets HOST:PORT`` asks an Electrum-protocol server (electrs,
Fulcrum, ElectrumX — run on top of your own Bitcoin node) for the balance and
transaction history of every Bitcoin address found by the crawler, and stores
the result in ``wallet_info``. Only loopback servers are accepted unless
``--allow-remote-electrum`` is given: querying a public server would tell its
operator exactly which wallets you are investigating.

Monero cannot be enriched this way (amounts and addresses are private on its
chain); Ethereum/Tron would need their own indexers and are not covered.
"""
import hashlib
import ipaddress
import json
import logging
import socket
import time

from .operators import BECH32, _b58decode

CHARSET_INDEX = {c: i for i, c in enumerate(BECH32)}


def _convertbits(data, frombits, tobits):
    acc = bits = 0
    out = []
    for value in data:
        acc = (acc << frombits) | value
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            out.append((acc >> bits) & ((1 << tobits) - 1))
    if bits >= frombits or (acc << (tobits - bits)) & ((1 << tobits) - 1):
        return None
    return out


def script_pubkey(address: str) -> bytes | None:
    """Output script for a Bitcoin address (P2PKH, P2SH, SegWit v0, Taproot)."""
    if address.lower().startswith("bc1"):
        data = [CHARSET_INDEX.get(c) for c in address.lower()[3:]]
        if None in data or len(data) < 7:
            return None
        version, program = data[0], _convertbits(data[1:-6], 5, 8)
        if program is None or not 2 <= len(program) <= 40:
            return None
        return bytes([0x50 + version if version else 0, len(program)]) + bytes(program)
    raw = _b58decode(address)
    if raw is None or len(raw) != 25:
        return None
    if raw[0] == 0x00:
        return b"\x76\xa9\x14" + raw[1:21] + b"\x88\xac"
    if raw[0] == 0x05:
        return b"\xa9\x14" + raw[1:21] + b"\x87"
    return None


def scripthash(address: str) -> str | None:
    """Electrum 'scripthash': reversed SHA-256 of the output script, hex."""
    script = script_pubkey(address)
    return hashlib.sha256(script).digest()[::-1].hex() if script else None


class ElectrumClient:
    """Minimal Electrum JSON-RPC client (newline-delimited, plain TCP)."""

    def __init__(self, host: str, port: int, timeout: float = 30.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.file = self.sock.makefile("rwb")
        self.next_id = 0
        self.call("server.version", ["darkcrawl", "1.4"])

    def call(self, method: str, params: list):
        self.next_id += 1
        self.file.write(json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method,
                                    "params": params}).encode() + b"\n")
        self.file.flush()
        while True:
            line = self.file.readline()
            if not line:
                raise ConnectionError("Electrum server closed the connection")
            reply = json.loads(line)
            if reply.get("id") == self.next_id:  # skip notifications
                if reply.get("error"):
                    raise RuntimeError(str(reply["error"]))
                return reply.get("result")

    def close(self):
        try:
            self.file.close()
            self.sock.close()
        except OSError:
            pass


def check_server(host: str, allow_remote: bool):
    try:
        loopback = ipaddress.ip_address(socket.gethostbyname(host)).is_loopback
    except (OSError, ValueError):
        loopback = False
    if not loopback and not allow_remote:
        raise ValueError(f"{host} is not a loopback address; querying a remote Electrum server "
                         "reveals the wallets you investigate. Use --allow-remote-electrum to force.")


def enrich_wallets(db, host: str, port: int, allow_remote: bool = False,
                   max_age_hours: float = 24.0) -> dict:
    """Query every Bitcoin identifier not checked within ``max_age_hours``."""
    check_server(host, allow_remote)
    values = db.bitcoin_addresses_to_check(time.time() - max_age_hours * 3600)
    client = ElectrumClient(host, port)
    done = failed = 0
    try:
        for address in values:
            sh = scripthash(address)
            if sh is None:
                failed += 1
                continue
            try:
                balance = client.call("blockchain.scripthash.get_balance", [sh])
                history = client.call("blockchain.scripthash.get_history", [sh]) or []
            except (RuntimeError, ValueError) as e:
                logging.warning("Electrum lookup failed for %s: %s", address, e)
                failed += 1
                continue
            heights = [h["height"] for h in history if h.get("height", 0) > 0]
            db.set_wallet_info(address, int(balance.get("confirmed", 0)),
                               int(balance.get("unconfirmed", 0)), len(history),
                               min(heights) if heights else None,
                               max(heights) if heights else None, time.time())
            done += 1
        db.commit()
    finally:
        client.close()
    logging.info("Wallet enrichment: %d address(es) updated, %d failed", done, failed)
    return {"updated": done, "failed": failed, "candidates": len(values)}
