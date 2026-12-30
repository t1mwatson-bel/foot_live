"""ROYAL +5: read-only shadow monitor of finalized baccarat lab games."""
import argparse
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from . import royal_notify

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "baccarat_lab.sqlite3"
DB = ROOT / "royal_plus5.sqlite3"
SUITS = "♠♣♦♥"
RULES = {"J": "♣", "Q": "♦", "K": "♥", "A": "♠"}
OFFSET = 5
STEPS = 4
CARD = re.compile(r"(10|[2-9JQKA])([♠♣♦♥])")
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS rounds(seq INTEGER PRIMARY KEY, uid TEXT UNIQUE NOT NULL,
    player TEXT NOT NULL, banker TEXT NOT NULL, eligible INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS royal_signals(
    source INTEGER PRIMARY KEY, rule TEXT NOT NULL, suit TEXT NOT NULL,
    control TEXT NOT NULL, due INTEGER NOT NULL, cohort TEXT NOT NULL,
    recorded_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS royal_observations(
    source INTEGER NOT NULL, step INTEGER NOT NULL, hit INTEGER NOT NULL,
    control_hit INTEGER NOT NULL, PRIMARY KEY(source, step));
CREATE INDEX IF NOT EXISTS royal_due ON royal_signals(due);
"""
_thread = None


def hand(raw):
    raw = raw.replace("\ufe0f", "")
    cards = CARD.findall(raw)
    if len(cards) not in (2, 3) or "".join(a+b for a,b in cards) != raw:
        raise ValueError("Invalid finalized hand")
    return cards


def pick(player, banker):
    p, b = hand(player), hand(banker)
    rank = p[0][0]
    # The upstream statistics producer emits #R exactly for two cards on BOTH
    # sides. Its raw tag isn't stored by the existing lab; this is equivalent
    # for that producer and must be revisited if the producer changes.
    if rank == "Q" and len(p) == len(b) == 2:
        return rank, RULES[rank]
    if rank in ("J", "K", "A") and len(p) == 3:
        return rank, RULES[rank]
    return None


def random_control(uid):
    # Fixed independent uniform choice for the entire four-round series.
    return SUITS[hashlib.sha256(("royal-control-v1:" + uid).encode()).digest()[0] % 4]


def open_source(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)


def sync(source, output, batch_size=1000):
    """Import finalized games; keep the source untouched. Exact seq, no gap shifts."""
    if source.resolve() == output.resolve():
        raise ValueError("Source and output must be different files")
    with closing(open_source(source)) as src, closing(sqlite3.connect(output, timeout=10)) as dst:
        dst.execute("PRAGMA journal_mode=WAL")
        dst.executescript(SCHEMA)
        src.execute("BEGIN")
        latest = src.execute("SELECT max(seq) FROM games").fetchone()[0]
        if latest is None:
            return 0
        with dst:
            dst.execute("INSERT OR IGNORE INTO meta VALUES('initial_watermark',?)", (latest,))
        initial = dst.execute("SELECT value FROM meta WHERE key='initial_watermark'").fetchone()[0]
        cursor = dst.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()
        last = cursor[0] if cursor else -1
        total = 0
        while True:
            rows = src.execute("""SELECT seq,uid,player,banker,eligible FROM games
                                  WHERE seq>? AND seq<=? ORDER BY seq LIMIT ?""",
                               (last, latest, batch_size)).fetchall()
            if not rows:
                break
            with dst:
                for seq, uid, player, banker, eligible in rows:
                    try:
                        suits = {s for _,s in hand(player)}
                        hand(banker)
                    except (ValueError, AttributeError):
                        logging.warning("ROYAL: invalid round seq=%s, treated as gap", seq)
                        continue
                    dst.execute("INSERT INTO rounds VALUES(?,?,?,?,?)",
                                (seq,uid,player,banker,eligible))
                    for origin, suit, control, due in dst.execute(
                            "SELECT source,suit,control,due FROM royal_signals WHERE due BETWEEN ? AND ?",
                            (seq-STEPS+1,seq)).fetchall():
                        dst.execute("INSERT INTO royal_observations VALUES(?,?,?,?)",
                                    (origin,seq-due,int(suit in suits),int(control in suits)))
                    chosen = pick(player,banker) if eligible else None
                    if chosen:
                        rank,suit = chosen
                        cohort = "history" if seq <= initial or seq+OFFSET <= latest else "live"
                        dst.execute("INSERT INTO royal_signals VALUES(?,?,?,?,?,?,?)",
                                    (seq,rank,suit,random_control(uid),seq+OFFSET,cohort,int(time.time())))
                last = rows[-1][0]
                dst.execute("INSERT INTO meta VALUES('cursor',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (last,))
            total += len(rows)
        return total


def summarize(output):
    """Compare against control on identical complete prefixes, not survivorship-selected attempts."""
    with closing(sqlite3.connect(output.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()
        latest = row[0] if row else -1
        result = {"mode":"virtual_only", "last_source_seq":latest,
                  "rounds":db.execute("SELECT count(*) FROM rounds").fetchone()[0],
                  "cohorts":{}}
        for cohort in ("history","live"):
            result["cohorts"][cohort] = {}
            rows = db.execute("""SELECT s.source,s.rule,s.due,o.step,o.hit,o.control_hit
                FROM royal_signals s LEFT JOIN royal_observations o ON s.source=o.source
                WHERE s.cohort=? ORDER BY s.source,o.step""",(cohort,)).fetchall()
            series = {}
            for source,rule,due,step,hit,control in rows:
                record = series.setdefault(source,(rule,due,{}))
                if step is not None:
                    record[2][step]=(hit,control)
            for rule in ("ALL",*RULES):
                selected = [s for s in series.values() if rule=="ALL" or s[0]==rule]
                stats = {"signals":len(selected),"horizons":{}}
                for d in range(STEPS):
                    hits=controls=n=gap=pending=first=control_first=0
                    for _,due,obs in selected:
                        if not all(i in obs for i in range(d+1)):
                            if any(i not in obs and due+i<=latest for i in range(d+1)):
                                gap+=1
                            else:
                                pending+=1
                            continue
                        n+=1
                        hits+=any(obs[i][0] for i in range(d+1))
                        controls+=any(obs[i][1] for i in range(d+1))
                        first+=bool(obs[d][0] and not any(obs[i][0] for i in range(d)))
                        control_first+=bool(obs[d][1] and not any(obs[i][1] for i in range(d)))
                    stats["horizons"]["D"+str(d)] = {
                        "n":n,"hits":hits,"control_hits":controls,"first_hits":first,
                        "control_first_hits":control_first,"misses":n-hits,
                        "gap":gap,"pending":pending,
                        "hit_rate":round(hits/n,6) if n else None,
                        "control_rate":round(controls/n,6) if n else None}
                result["cohorts"][cohort][rule]=stats
        result["publication_gate"] = royal_notify.gate(db)
        result["telegram_configured"] = bool(royal_notify.settings())
        result["recent_signals"] = []
        for origin,due,rank,suit,p,b,cohort in db.execute("""SELECT s.source,s.due,s.rule,s.suit,
            r.player,r.banker,s.cohort FROM royal_signals s JOIN rounds r ON r.seq=s.source
            ORDER BY s.source DESC LIMIT 30"""):
            status,done=royal_notify.state(db,due,suit,latest)
            attempts=[]
            for seq,player in db.execute("SELECT seq,player FROM rounds WHERE seq BETWEEN ? AND ? ORDER BY seq",(due,due+3)):
                attempts.append({"step":seq-due,"number":royal_notify.number(seq),
                                 "player":player,"hit":suit in player})
            result["recent_signals"].append({"source":royal_notify.number(origin),
                "target":royal_notify.number(due),"source_seq":origin,"rule":rank,"suit":suit,
                "player":p,"banker":b,"cohort":cohort,"status":status,"done":done,"attempts":attempts})
        return result


def watch(source=SOURCE, output=DB, interval=15):
    while True:
        try:
            n=sync(source,output)
            if n:
                logging.info("ROYAL +5: imported %s finalized rounds", n)
            royal_notify.publish(source,output)
        except Exception:
            logging.exception("ROYAL +5 isolated worker failed; retrying")
        time.sleep(interval)


def start():
    global _thread
    if os.getenv("ROYAL_PLUS5","1") != "1" or (_thread and _thread.is_alive()):
        return
    _thread=threading.Thread(target=watch,daemon=True,name="royal-plus5")
    _thread.start()


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source",type=Path,default=SOURCE)
    cli.add_argument("--output",type=Path,default=DB)
    cli.add_argument("command",choices=("once","watch","report"))
    args=cli.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.command=="watch":
        watch(args.source,args.output)
    else:
        if args.command=="once":
            sync(args.source,args.output)
        print(json.dumps(summarize(args.output),ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()
