"""Bounded background queue so an unavailable lab cannot stop the polling loop."""
import logging
import os
import sqlite3
import threading
from contextlib import closing
from queue import Queue, Full

from . import publication
import telegram_api
from .engine import initialize, ingest, DB

_q = Queue(maxsize=256)
_running = False


def start():
    global _running
    if _running or os.getenv("BACCARAT_LAB", "1") != "1":
        return
    try:
        initialize()
        with closing(sqlite3.connect(DB)) as db:
            db.executescript(publication.SCHEMA)
        threading.Thread(target=_worker, daemon=True, name="baccarat-lab").start()
        _running = True
    except Exception:
        logging.exception("Лаборатория недоступна")
    if _running:
        try:
            from . import royal
            royal.start()
        except Exception:
            logging.exception("ROYAL +5 не запущен; основная лаборатория работает")


def submit(text, info, eligible):
    if not _running:
        return
    try:
        _q.put_nowait((text, info["stamp"], info["message_id"], eligible))
    except (Full, KeyError):
        logging.warning("Пропуск события лаборатории")


def _worker():
    while True:
        item = _q.get()
        try:
            with closing(sqlite3.connect(DB)) as db:
                if ingest(db, *item) == "ok":
                    publication.publish(db, telegram_api)
        except Exception:
            logging.exception("Ошибка обработки раздачи в лаборатории")
        finally:
            _q.task_done()

