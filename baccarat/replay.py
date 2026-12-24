"""Offline-only replay from chronological, finalized Telegram posts in JSONL."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from .engine import DB, initialize, ingest
from .report import snapshot


def replay(lines, path):
    if path.resolve() == DB.resolve():
        raise ValueError("Для повтора нужна отдельная база")
    path.touch(exist_ok=False)
    initialize(path)
    with closing(sqlite3.connect(path)) as db:
        last = 0
        for line in lines:
            item = json.loads(line)
            stamp = int(item["date"])
            if stamp < last:
                raise ValueError("Нарушена хронология")
            last = stamp
            ingest(db, item["text"], stamp, item["message_id"], item["eligible"])
    return snapshot(path)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("input", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    with args.input.open(encoding="utf-8") as lines:
        print(json.dumps(replay(lines, args.output), ensure_ascii=False, indent=2))
