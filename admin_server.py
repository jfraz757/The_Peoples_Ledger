"""
Local launcher for the admin page.

Supabase refuses the new secret key (sb_secret_...) whenever a request comes from a
browser, so admin.html can no longer hold a key. This serves admin.html on 127.0.0.1
and forwards its /rest/v1/ calls to Supabase, adding the secret key from .env on the way
out. The key never reaches the browser.

    python admin_server.py             # start (if needed) and open the admin page
    pythonw admin_server.py --no-open  # start in the background; notify_pending.ps1 does this

It stops by itself after IDLE_HOURS without a request. Ctrl+C stops it sooner.

Each launch makes a random token that is written into the served page and required on
every forwarded call. Other websites open in the same browser can send requests to
127.0.0.1 but cannot read the page, so they never learn the token. The Host check blocks
DNS-rebinding tricks that would otherwise let a website pose as 127.0.0.1.
"""

import http.server
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

BASE_DIR = Path(__file__).parent
sys.path.insert(0, str(BASE_DIR / "pipeline"))
from common import require_service_credentials  # noqa: E402

HOST, PORT = "127.0.0.1", 8765
ADMIN_URL = f"http://{HOST}:{PORT}/"
IDLE_HOURS = 12
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
FORWARD_HEADERS = ("Content-Type", "Prefer", "Accept", "Range")
RETURN_HEADERS = ("Content-Type", "Content-Range", "Preference-Applied")

TOKEN = secrets.token_urlsafe(32)
SUPABASE_URL, SECRET_KEY = require_service_credentials("serves the admin page")
last_request = time.time()


class Handler(http.server.BaseHTTPRequestHandler):
    def _allowed(self):
        global last_request
        last_request = time.time()
        if self.headers.get("Host") not in ALLOWED_HOSTS:
            self.send_error(403, "Wrong host")
            return False
        return True

    def do_GET(self):
        if not self._allowed():
            return
        if self.path.startswith("/rest/v1/"):
            self._proxy()
        elif self.path in ("/", "/admin.html"):
            html = (BASE_DIR / "admin.html").read_text(encoding="utf-8")
            body = html.replace("__ADMIN_TOKEN__", TOKEN).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def do_POST(self):
        if self._allowed():
            self._proxy()

    do_PATCH = do_DELETE = do_POST

    def _proxy(self):
        if not self.path.startswith("/rest/v1/"):
            self.send_error(404)
            return
        if not secrets.compare_digest(self.headers.get("X-Admin-Token", ""), TOKEN):
            self.send_error(403, "Missing or stale admin token -- reload the page")
            return

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        # Only these headers go upstream. Forwarding the browser's User-Agent or Origin
        # would make Supabase treat the call as a browser and refuse the secret key.
        headers = {"apikey": SECRET_KEY, "Authorization": f"Bearer {SECRET_KEY}"}
        headers.update({h: self.headers[h] for h in FORWARD_HEADERS if self.headers.get(h)})
        req = urllib.request.Request(SUPABASE_URL + self.path, data=body,
                                     headers=headers, method=self.command)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                status, resp_headers, data = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            status, resp_headers, data = e.code, e.headers, e.read()
        except urllib.error.URLError as e:
            self.send_error(502, f"Could not reach Supabase: {e.reason}")
            return

        self.send_response(status)
        for h in RETURN_HEADERS:
            if resp_headers.get(h):
                self.send_header(h, resp_headers[h])
        # Responses carry submitter names and emails: never let the browser cache them.
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass  # pythonw has no console; request paths also carry business names


class Server(http.server.ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows, reuse would let a second copy share the port
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _stop_when_idle(server):
    while time.time() - last_request < IDLE_HOURS * 3600:
        time.sleep(60)
    server.shutdown()


def main():
    open_browser = "--no-open" not in sys.argv
    try:
        server = Server((HOST, PORT), Handler)
    except OSError:
        # Already running: just show the page.
        if open_browser:
            webbrowser.open(ADMIN_URL)
        return

    threading.Thread(target=_stop_when_idle, args=(server,), daemon=True).start()
    print(f"Admin page: {ADMIN_URL}")
    print(f"Leave this window open while you work. Ctrl+C stops it; it also stops after {IDLE_HOURS}h idle.")
    if open_browser:
        webbrowser.open(ADMIN_URL)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
