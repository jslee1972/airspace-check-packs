"""`tw_ann_collect.get` against a local server that drops connections."""
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from airspace_etl import tw_ann_collect as c

OLD, NEW = b"a" * 400_000, b"b" * 500_000


@pytest.fixture
def serve(monkeypatch):
    monkeypatch.setattr(c, "RETRY_SECONDS", 0)
    servers = []

    def start(cut, ranges=True, change=False, lie=False):
        seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                rng = self.headers.get("Range")
                seen.append(rng)
                body = NEW if change and len(seen) > 1 else OLD
                at = int(rng[6:-1]) if rng and ranges and not lie else 0
                self.send_response(206 if at else 200)
                if ranges:
                    self.send_header("Accept-Ranges", "bytes")
                if at:
                    self.send_header("Content-Range", f"bytes {at}-{len(body) - 1}/{len(body)}")
                self.send_header("Content-Length", str(len(body) - at))
                self.end_headers()
                self.wfile.write(body[at:][:cut] if cut else body[at:])

        s = HTTPServer(("127.0.0.1", 0), H)
        servers.append(s)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{s.server_port}/x.pdf", seen

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def test_resumes_where_it_broke(serve):
    url, seen = serve(cut=150_000)
    assert c.get(url, timeout=5) == OLD
    assert seen == [None, "bytes=150000-", "bytes=300000-"]


def test_short_file_is_never_accepted(serve):
    url, seen = serve(cut=150_000, ranges=False)
    with pytest.raises(ConnectionError, match="150000 of 400000"):
        c.get(url, timeout=5)
    assert seen == [None, None]


def test_two_versions_are_never_joined(serve):
    url, seen = serve(cut=150_000, change=True)
    assert c.get(url, timeout=5) == NEW
    assert seen[:3] == [None, "bytes=150000-", None]


def test_server_that_ignores_ranges_is_given_up_on(serve):
    url, seen = serve(cut=150_000, lie=True)
    with pytest.raises(ConnectionError):
        c.get(url, timeout=5)
    assert len(seen) <= 4
