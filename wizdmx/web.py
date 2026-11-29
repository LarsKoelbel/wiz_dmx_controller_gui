"""Small HTTP server: static web UI + JSON API (stdlib only)."""
import json
import logging
import mimetypes
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .state import ApiError

log = logging.getLogger("web")

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")


class Handler(BaseHTTPRequestHandler):
    server_version = "WizDMX/1"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    def _send(self, code, body: bytes, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _api(self, method, route, body):
        try:
            result = self.server.app.api(method, route, body)
            self._json(200, result)
        except ApiError as e:
            log.warning("%s", e)
            self._json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            log.exception("API error on %s %s", method, route)
            self._json(500, {"error": f"Internal error: {e}"})

    def do_GET(self):
        url = urlparse(self.path)
        path = url.path
        if path.startswith("/api/"):
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            return self._api("GET", path[5:], query)
        if path == "/":
            path = "/index.html"
        full = os.path.abspath(os.path.join(WEB_DIR, path.lstrip("/")))
        if not full.startswith(WEB_DIR + os.sep) or not os.path.isfile(full):
            return self._send(404, b"Not found", "text/plain")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            self._send(200, f.read(), ctype)

    def do_POST(self):
        path = urlparse(self.path).path
        if not path.startswith("/api/"):
            return self._send(404, b"Not found", "text/plain")
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self._json(400, {"error": "Invalid JSON"})
        self._api("POST", path[5:], body)


def make_server(app, host, port):
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    srv.app = app
    return srv
