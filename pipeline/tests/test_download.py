"""A server that sends one byte now and then must not hold up the update."""
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

from airspace_etl.auto_update import _download_file


class Trickle(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "1000")
        self.end_headers()
        try:
            for _ in range(1000 if self.path == "/slow" else 1):
                self.wfile.write(b"x" if self.path == "/slow" else b"x" * (1000 if self.path == "/ok" else 500))
                time.sleep(0.1 if self.path == "/slow" else 0)
        except OSError:
            pass

    def log_message(self, *a):
        pass


def test_total_time_and_length_are_checked(tmp_path):
    srv = HTTPServer(("127.0.0.1", 0), Trickle)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base, out = f"http://127.0.0.1:{srv.server_port}", tmp_path / "f"
    try:
        assert _download_file(base + "/ok", out) and len(out.read_bytes()) == 1000
        t = time.monotonic()
        assert not _download_file(base + "/slow", out, total=1)
        assert time.monotonic() - t < 3
        assert not _download_file(base + "/short", out)
        assert len(out.read_bytes()) == 1000  # the earlier copy stays
    finally:
        srv.shutdown()
