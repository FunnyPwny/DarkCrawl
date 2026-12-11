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

from .operators import BECH32, _b58check, _b58decode, _bech32_ok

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
        if not _bech32_ok(address):
            return None
        data = [CHARSET_INDEX.get(c) for c in address.lower()[3:]]
        if None in data or len(data) < 7:
            return None
        version, program = data[0], _convertbits(data[1:-6], 5, 8)
        if program is None or not 2 <= len(program) <= 40:
            return None
        return bytes([0x50 + version if version else 0, len(program)]) + bytes(program)
    raw = _b58decode(address)
    if raw is None or len(raw) != 25 or not _b58check(address, (0x00, 0x05)):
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


MAX_REPLY_BYTES = 1 << 20  # one JSON-RPC line; a broken server must not eat memory


def _amount(value) -> int:
    """A satoshi/height field from an Electrum reply, tolerating nulls and junk."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class ElectrumClient:
    """Minimal Electrum JSON-RPC client (newline-delimited, plain TCP)."""

    def __init__(self, host: str, port: int, timeout: float = 30.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.file = None
        self.next_id = 0
        try:
            self.file = self.sock.makefile("rwb")
            self.call("server.version", ["darkcrawl", "1.4"])
        except BaseException:  # a failed handshake must not leak the socket
            self.close()
            raise

    def call(self, method: str, params: list):
        file = self.file
        if file is None:
            raise ConnectionError("Electrum client is closed")
        self.next_id += 1
        file.write(json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method,
                               "params": params}).encode() + b"\n")
        file.flush()
        while True:
            line = file.readline(MAX_REPLY_BYTES)
            if not line:
                raise ConnectionError("Electrum server closed the connection")
            if not line.endswith(b"\n") and len(line) >= MAX_REPLY_BYTES:
                raise ConnectionError("Electrum reply is too large")
            reply = json.loads(line)
            if not isinstance(reply, dict):
                raise ValueError("malformed Electrum reply")
            if reply.get("id") == self.next_id:  # skip notifications
                if reply.get("error"):
                    raise RuntimeError(str(reply["error"]))
                return reply.get("result")

    def close(self):
        try:
            if self.file is not None:
                self.file.close()
            self.sock.close()
        except OSError:
            pass


def check_server(host: str, allow_remote: bool):
    """Validate the server address; return the address to connect to.

    Only loopback is accepted by default: querying a public server would tell
    its operator exactly which wallets are being investigated. Resolving once
    and connecting to the validated address avoids a DNS-rebinding window.
    """
    try:
        addresses = sorted({info[4][0] for info in socket.getaddrinfo(host, None)})
    except OSError:
        addresses = []
    loopback = bool(addresses) and all(
        ipaddress.ip_address(a).is_loopback for a in addresses)
    if not loopback and not allow_remote:
        raise ValueError(f"{host} is not a loopback address; querying a remote Electrum server "
                         "reveals the wallets you investigate. Use --allow-remote-electrum to force.")
    if loopback:
        return next((a for a in addresses if ipaddress.ip_address(a).version == 4),
                    addresses[0])
    return host


def enrich_wallets(db, host: str, port: int, allow_remote: bool = False,
                   max_age_hours: float = 24.0) -> dict:
    """Query every Bitcoin identifier not checked within ``max_age_hours``."""
    target = check_server(host, allow_remote)
    values = db.bitcoin_addresses_to_check(time.time() - max_age_hours * 3600)
    client = ElectrumClient(target, port)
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
                if not isinstance(balance, dict) or not isinstance(history, list):
                    raise ValueError("malformed Electrum reply")
            except (RuntimeError, ValueError) as e:
                logging.warning("Electrum lookup failed for %s: %s", address, e)
                failed += 1
                continue
            except OSError as e:  # ConnectionError, timeout, reset
                logging.warning("Electrum connection lost: %s", e)
                break
            heights = [h["height"] for h in history
                       if isinstance(h, dict) and isinstance(h.get("height"), int)
                       and h["height"] > 0]
            db.set_wallet_info(address, _amount(balance.get("confirmed")),
                               _amount(balance.get("unconfirmed")), len(history),
                               min(heights) if heights else None,
                               max(heights) if heights else None, time.time())
            done += 1
    finally:
        try:
            db.commit()  # keep every successful lookup, even if the connection died
        finally:
            client.close()
    logging.info("Wallet enrichment: %d address(es) updated, %d failed", done, failed)
    return {"updated": done, "failed": failed, "candidates": len(values)}
