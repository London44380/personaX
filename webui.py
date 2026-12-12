import hmac
import json
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

INDEX = Path(__file__).with_name("index.html")
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; "
                               "style-src 'unsafe-inline'; connect-src 'self'",
}


class ApiError(Exception):
    pass


class Hub:
    def __init__(self, keep=120):
        self.history = deque(maxlen=keep)
        self.cond = threading.Condition()
        self.seq = 0

    def publish(self, item):
        with self.cond:
            self.seq += 1
            self.history.append((self.seq, item))
            self.cond.notify_all()


def serve(hub, port, api, token):
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    origins = {f"http://{h}" for h in hosts}
    routes = {
        ("GET", "/api/scan"): lambda body: api.scan(),
        ("GET", "/api/ifaces"): lambda body: api.ifaces(),
        ("GET", "/api/state"): lambda body: api.state(),
        ("POST", "/api/start"): api.start,
        ("POST", "/api/stop"): lambda body: api.stop(),
        ("POST", "/api/recalibrate"): lambda body: api.recalibrate(),
        ("POST", "/api/label"): api.label,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, ctype, body=b""):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            for k, v in HEADERS.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, obj):
            self._send(code, "application/json", json.dumps(obj).encode())

        def _api(self, method):
            fn = routes.get((method, self.path))
            if fn is None:
                return self._json(404, {"error": "inconnu"})
            if not hmac.compare_digest(self.headers.get("X-Token", ""), token):
                return self._json(403, {"error": "jeton invalide"})
            body = {}
            if method == "POST":
                if self.headers.get("Origin") not in origins:
                    return self._json(403, {"error": "origine refusée"})
                n = int(self.headers.get("Content-Length") or 0)
                if n > 4096:
                    return self._json(413, {"error": "requête trop grosse"})
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    return self._json(400, {"error": "JSON invalide"})
            try:
                self._json(200, fn(body))
            except ApiError as e:
                self._json(400, {"error": str(e)})
            except Exception as e:
                print(f"[api] {self.path}: {e!r}", flush=True)
                self._json(500, {"error": "erreur interne (voir la console)"})

        def do_GET(self):
            if self.headers.get("Host") not in hosts:
                return self._send(403, "text/plain", b"forbidden")
            path, _, query = self.path.partition("?")
            if path == "/":
                page = INDEX.read_text().replace("__TOKEN__", token)
                return self._send(200, "text/html; charset=utf-8", page.encode())
            if path.startswith("/api/"):
                return self._api("GET")
            if path != "/events":
                return self._send(404, "text/plain", b"not found")
            qtoken = parse_qs(query).get("token", [""])[0]
            if not hmac.compare_digest(qtoken, token):
                return self._send(403, "text/plain", b"forbidden")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            for k, v in HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            last = 0
            try:
                while True:
                    with hub.cond:
                        hub.cond.wait_for(lambda: hub.seq > last, timeout=15)
                        items = [(s, i) for s, i in hub.history if s > last]
                    if not items:
                        self.wfile.write(b": keepalive\n\n")
                    for s, i in items:
                        self.wfile.write(f"data: {json.dumps(i)}\n\n".encode())
                        last = s
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return

        def do_POST(self):
            if self.headers.get("Host") not in hosts:
                return self._send(403, "text/plain", b"forbidden")
            self._api("POST")

    class Server(ThreadingHTTPServer):
        daemon_threads = True

    srv = Server(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
