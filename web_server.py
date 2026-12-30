import os
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic

from flask import Flask, abort, jsonify, request, send_from_directory
from werkzeug.serving import make_server

from config import STATS_HTML_FILE, STATS_ADDITIONAL_HTML_FILE
from baccarat.engine import DB
from baccarat.models import NAMES
from baccarat.report import snapshot
from baccarat import royal

ROOT = Path(__file__).resolve().parent


def create_app(path=DB):
    app = Flask(__name__, static_folder=None)
    cache = {}
    lock = Lock()

    @app.get("/health")
    def health():
        return "OK", 200, {"Content-Type": "text/plain; charset=utf-8"}

    @app.get("/")
    @app.get("/index.html")
    @app.get("/lab")
    @app.get("/lab/")
    def lab():
        return send_from_directory(ROOT / "baccarat", "panel.html")

    @app.get("/lab/data")
    def data():
        method = request.args.get("model", "Original")
        if method not in NAMES:
            abort(400)
        try:
            with lock:
                if method not in cache or cache[method][0] < monotonic():
                    cache[method] = monotonic()+15, snapshot(path, method)
                return jsonify(cache[method][1]), 200, {"Cache-Control":"no-store"}
        except sqlite3.Error:
            return jsonify(error="Нет доступа к лаборатории"), 503

    royal_cache = {}
    royal_lock = Lock()

    @app.get("/lab/royal/view")
    def royal_view():
        return send_from_directory(ROOT / "baccarat", "royal_panel.html")

    @app.get("/lab/royal")
    def royal_data():
        try:
            with royal_lock:
                if not royal_cache or royal_cache["until"] < monotonic():
                    royal_cache.update(until=monotonic()+60, data=royal.summarize(royal.DB))
                return jsonify(royal_cache["data"]), 200, {"Cache-Control":"no-store"}
        except sqlite3.Error:
            return jsonify(error="ROYAL +5: сбор данных ещё не начался"), 503

    # Keep the existing reports and logo. Never serve the project tree.
    @app.get("/additional", strict_slashes=False)
    def additional():
        return send_from_directory(ROOT, STATS_ADDITIONAL_HTML_FILE)

    @app.get("/<filename>")
    def legacy(filename):
        allowed = {STATS_HTML_FILE, STATS_ADDITIONAL_HTML_FILE,
                   "ChatGPT Image 5 окт. 2026 г., 22_04_47.png"}
        if filename not in allowed:
            abort(404)
        return send_from_directory(ROOT, filename)

    return app


def start_web_server():
    port = int(os.getenv("PORT", 8000))
    try:
        with make_server("0.0.0.0", port, create_app(), threaded=True) as server:
            print(f"🌐 Веб-сервер запущен на порту {port}, лаборатория /lab", flush=True)
            server.serve_forever()
    except (Exception, SystemExit) as exc:
        print(f"⚠️ Ошибка веб-сервера на порту {port}: {exc}", flush=True)

