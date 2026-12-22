"""Serve Next Watch on loopback and launch it in the default browser."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socket
import sys
import threading
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, build_opener
from uuid import NAMESPACE_URL, uuid5
import webbrowser

import requests

from trakt_media import cached_poster, preview
from web_engine import AppError, WatchApp, clean_error, configured, history_rows, read_settings


PORT = 8123
DASHBOARD = f"http://127.0.0.1:{PORT}/"
ASSETS = Path(__file__).resolve().parent / "web"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/observatory.webp": ("observatory.webp", "image/webp"),
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
}
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


class Server(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class IPv6Server(Server):
    address_family = socket.AF_INET6


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        # Callback query strings contain temporary authorization codes.
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def allowed(self):
        port = self.server.server_port
        return self.headers.get("Host") in (f"localhost:{port}", f"127.0.0.1:{port}", f"[::1]:{port}")

    def send(self, status, content, mime, **headers):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        for key, value in {**SECURITY_HEADERS, **headers}.items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def json(self, status, data):
        self.send(status, json.dumps(data, ensure_ascii=True).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        if not self.allowed():
            self.json(403, {"error": "Use the local Next Watch address."})
            return
        try:
            url = urlsplit(self.path)
            if url.netloc or url.scheme:
                raise ValueError
        except ValueError:
            self.json(400, {"error": "Invalid request URL."})
            return
        app = self.server.app
        if url.path in STATIC:
            file, mime = STATIC[url.path]
            try:
                content = (ASSETS / file).read_bytes()
            except OSError:
                self.json(404, {"error": "Application asset missing."})
                return
            self.send(200, content, mime)
            return
        media = re.fullmatch(r"/api/(media|poster)/(movie|show)/([1-9][0-9]{0,11})", url.path)
        if media:
            self.get_preview(*media.groups())
            return
        if url.path == "/callback":
            try:
                query = {key: values[0] for key, values in parse_qs(url.query, max_num_fields=20).items()}
                with app.lock:
                    app.finish_trakt(query)
            except (AppError, ValueError) as error:
                app.set_error(error)
            self.send(303, b"", "text/plain", Location=DASHBOARD + "#settings")
            return
        try:
            with app.lock:
                if url.path == "/api/state":
                    data = app.state()
                elif url.path == "/api/settings":
                    data = app.settings()
                elif url.path == "/api/history":
                    data = {"rows": history_rows()}
                elif url.path == "/api/launcher":
                    data = {"id": self.server.launcher_id}
                else:
                    self.json(404, {"error": "Page not found."})
                    return
            self.json(200, data)
        except AppError as error:
            self.json(400, {"error": str(error)})

    def get_preview(self, resource, kind, identifier):
        try:
            client_id = read_settings()["trakt_client_id"]
            if not configured(client_id):
                raise AppError("Set your Trakt client ID in Settings to load previews.")
            item = preview(client_id, kind, int(identifier))
            if not item:
                self.json(404, {"error": "Trakt details are unavailable for this title."})
                return
            source = item["poster_source"]
            if resource == "poster":
                poster = cached_poster(source) if source else None
                if poster:
                    self.send(200, *poster)
                else:
                    self.json(404, {"error": "Trakt has no poster for this title."})
                return
            data = {key: value for key, value in item.items() if key != "poster_source"}
            data["poster"] = f"/api/poster/{kind}/{identifier}" if source else None
            self.json(200, data)
        except AppError as error:
            self.json(400, {"error": str(error)})
        except (requests.RequestException, ValueError, RuntimeError):
            self.json(502, {"error": "Trakt preview is temporarily unavailable."})

    def do_POST(self):
        origin = self.headers.get("Origin")
        if (not self.allowed() or self.headers.get("X-Next-Watch") != "1" or
                (origin is not None and origin != "http://" + self.headers["Host"])):
            self.json(403, {"error": "Request blocked. Use the local Next Watch tab."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if self.headers.get_content_type() != "application/json" or not 0 < length <= 32000:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, UnicodeError, TimeoutError):
            self.json(400, {"error": "Invalid or oversized request."})
            return

        app = self.server.app
        actions = {
            "/api/start": lambda: app.start(body.get("demo") is True),
            "/api/recommend": lambda: app.recommend(body),
            "/api/feedback": lambda: app.feedback(body),
            "/api/reset": app.reset,
            "/api/theatres": app.load_theatres,
            "/api/settings": lambda: app.save_settings(body),
            "/api/trakt": lambda: {"url": app.begin_trakt()},
            "/api/quit": app.ensure_idle,
        }
        action = actions.get(self.path)
        if action is None:
            self.json(404, {"error": "Page not found."})
            return
        try:
            with app.lock:
                data = action()
            self.json(200, data or {"ok": True})
        except AppError as error:
            self.json(400, {"error": str(error)})
            return
        except Exception as error:
            self.json(500, {"error": clean_error(error)})
            return
        if self.path == "/api/quit":
            threading.Thread(target=self.server.primary.shutdown, daemon=True).start()


def notify(message):
    if sys.stderr is not None:
        print(message, file=sys.stderr)
    elif sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, "Next Watch", 0x10)


def open_dashboard(url):
    try:
        if sys.platform == "win32":
            import os
            os.startfile(url)
            return
        if webbrowser.open(url):
            return
    except OSError:
        pass
    notify(f"Open Next Watch in your browser at {url}")


def existing_instance(url, launcher_id):
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(url + "api/launcher", timeout=2) as response:
            return json.load(response).get("id") == launcher_id
    except (OSError, ValueError, AttributeError):
        return False


def main():
    parser = argparse.ArgumentParser(description="Start the Next Watch local web application.")
    parser.add_argument("--no-browser", action="store_true", help="Start without opening the browser.")
    args = parser.parse_args()
    frozen = getattr(sys, "frozen", False)
    directory = Path(sys.executable if frozen else __file__).resolve().parent
    launcher_id = str(uuid5(NAMESPACE_URL, str(directory).casefold()))
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        if existing_instance(DASHBOARD, launcher_id):
            if not args.no_browser:
                open_dashboard(DASHBOARD)
            return 0
        notify(f"Next Watch could not open port {PORT}. Close the app using that port and try again.")
        return 1
    with server:
        server.app = WatchApp(directory)
        server.launcher_id = launcher_id
        server.primary = server
        # Trakt redirects to the registered localhost URI, which some browsers
        # resolve to IPv6 first. The normal dashboard uses IPv4 explicitly.
        try:
            callback_server = IPv6Server(("::1", PORT), Handler)
        except OSError:
            callback_server = None
        if callback_server:
            callback_server.app = server.app
            callback_server.launcher_id = launcher_id
            callback_server.primary = server
            threading.Thread(target=callback_server.serve_forever, daemon=True).start()
        try:
            if not args.no_browser:
                open_dashboard(DASHBOARD)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if callback_server:
                callback_server.shutdown()
                callback_server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

