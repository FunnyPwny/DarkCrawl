"""Shared fixtures for the offline test suite: host constants, seeding and fakes."""
import socket
import sys
import threading
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from darkcrawl import config  # noqa: E402

HOST_A = "27m3p2uv7igmj6kvd4ql3cct5h3sdwrsajovkkndeufumzyfhlfev4qd.onion"

HOST_B = "27zjwyzy2fykq7xwgzi5jjmrzaewvqh2b2447e5mwas5em2b5luseiqd.onion"

HOST_C = "2bugxw3e257bhppkxk257v5y2fsyv42lgmwhotzbro2gfdkv4hmfstyd.onion"

NOW = 1_700_000_000.0

def seed(db, host, path="/", scheme="http", depth=0, parent=None):
    pid = db.page_id(db.site_id(host, NOW), scheme, path)
    db.add_frontier_many([(pid, depth, parent)])
    db.commit()
    return pid

class FakeDriver:
    """Minimal Selenium stand-in with live DOM and iframe anchors."""

    def __init__(self, target=HOST_C, captcha_html=None):
        self.target = target
        self.current_url = ""
        self.title = "JS page"
        self.page_source = ""
        self.captcha_html = captcha_html
        self.visited = []

    def get(self, url):
        self.visited.append(url)
        self.current_url = url
        self.page_source = self.captcha_html or (
            "<html><head><title>JS page</title></head><body>"
            f'<a href="http://{self.target}/from_html">html</a>'
            f'<script>var x="{self.target}/from_text";</script>'
            "</body></html>"
        )

    def execute_script(self, script):
        if "iframe" in script:
            return [[f"http://{self.target}/from_frame", "frame"]]
        return [[f"http://{self.target}/from_dom", "dom"]]

    def quit(self):
        pass

class FakeResponse:
    def __init__(self, url, status, headers=None, body=b""):
        self.url, self.status_code, self.body = url, status, body
        self.headers = headers or {}
        self.closed = False

    @property
    def is_redirect(self):
        return self.status_code in (301, 302, 303, 307, 308) and "Location" in self.headers

    def iter_content(self, chunk_size=1):
        yield self.body

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

class FakeSession:
    def __init__(self, routes):
        self.routes, self.requested = routes, []

    def get(self, url, **kwargs):
        assert kwargs.get("allow_redirects") is False, "redirects must be followed manually"
        assert kwargs.get("timeout") == (config.LIGHT_CONNECT_TIMEOUT, config.LIGHT_TIMEOUT)
        self.requested.append(url)
        return self.routes[url]

class FakeControlPort:
    """A Tor control port that speaks the real protocol: AUTHENTICATE, then GETINFO."""

    def __init__(self, cookie: bytes, circuits: str = "1"):
        self.cookie, self.circuits, self.commands = cookie, circuits, []
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        try:
            conn, _ = self.server.accept()
        except OSError:
            return
        with conn, conn.makefile("rb") as reader:
            for raw in reader:
                line = raw.decode("ascii").strip()
                self.commands.append(line)
                if line.startswith("AUTHENTICATE "):
                    ok = bytes.fromhex(line.split(" ", 1)[1]) == self.cookie
                    conn.sendall(b"250 OK\r\n" if ok else b"515 Authentication failed\r\n")
                elif line == "GETINFO status/circuit-established":
                    conn.sendall(f"250-status/circuit-established={self.circuits}\r\n250 OK\r\n"
                                 .encode())
                else:
                    conn.sendall(b"510 Unrecognized command\r\n")

    def close(self):
        self.server.close()

class ProbeSession:
    """Records every URL a probe requests; answers or fails per host."""

    def __init__(self, answering=()):
        self.answering, self.requested = set(answering), []

    def get(self, url, **kwargs):
        self.requested.append(url)
        host = url.split("//", 1)[1].split("/", 1)[0]
        if host not in self.answering:
            raise requests.exceptions.ConnectionError("no answer")
        return FakeResponse(url, 200)

HOST_D = "2d7ybilhlvj2ab6m6v3rlj22sv4ajk3e5aasf6ve3jzgsaeubi65eeid.onion"

def _armor_pgp_key(body: bytes) -> str:
    """ASCII-armor a single v4 public-key packet (new format, one-octet length)."""
    import base64 as b64
    packet = bytes([0xC0 | 6, len(body)]) + body
    data = b64.b64encode(packet).decode()
    lines = [data[i:i + 64] for i in range(0, len(data), 64)]
    return ("-----BEGIN PGP PUBLIC KEY BLOCK-----\nComment: test\n\n" + "\n".join(lines) +
            "\n=abcd\n-----END PGP PUBLIC KEY BLOCK-----")
