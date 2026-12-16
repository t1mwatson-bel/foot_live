import os
import http.server
import socketserver

from config import STATS_HTML_FILE, STATS_ADDITIONAL_HTML_FILE


def start_web_server():
    port = int(os.getenv("PORT", 8000))
    try:
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
    except Exception:
        pass

    class StatsHandler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self):
            if self.path in ("/", "/index.html", "/additional", "/additional/"):
                self.path = "/katya.html"
                return super().do_GET()
            if self.path == "/health":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"OK")
                return
            return super().do_GET()

        def log_message(self, format, *args):
            pass

    try:
        with socketserver.TCPServer(("0.0.0.0", port), StatsHandler) as httpd:
            print(f"🌐 Веб-сервер запущен: 0.0.0.0:{port}", flush=True)
            httpd.serve_forever()
    except Exception as e:
        print(f"⚠️ Ошибка веб-сервера на порту {port}: {e}", flush=True)
