"""One SQLite transaction per finalized round. No Telegram or bank access."""
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import parsers
from config import GAME_CYCLE, MOSCOW_TZ, WIN_COEF, DOGON_MULT, DOGON_GAMES
from .models import OFFSET, NAMES, predict

DB = Path(__file__).resolve().parent.parent / "baccarat_lab.sqlite3"
STAKES = tuple(round(5000 * DOGON_MULT**k) for k in range(DOGON_GAMES+1))
CARD = re.compile(r"(10|[2-9AJQKА])\s*([♠♣♥♦])\ufe0f?")
SCHEMA = """
CREATE TABLE IF NOT EXISTS games(
 seq INTEGER PRIMARY KEY, number INTEGER, uid TEXT UNIQUE, stamp INTEGER,
 player TEXT, banker TEXT, suits TEXT, legacy TEXT, low INTEGER,
 changed INTEGER, missing INTEGER, eligible INTEGER, original TEXT, full TEXT);
CREATE TABLE IF NOT EXISTS signals(
 source INTEGER, method TEXT, suit TEXT, due INTEGER, step INTEGER DEFAULT 0,
 state TEXT DEFAULT 'open', PRIMARY KEY(source,method));
CREATE INDEX IF NOT EXISTS due ON signals(due) WHERE state='open';
CREATE TABLE IF NOT EXISTS bets(
 seq INTEGER, source INTEGER, method TEXT, step INTEGER, stake INTEGER,
 profit INTEGER, hit INTEGER, missed INTEGER, PRIMARY KEY(seq,source,method));
CREATE INDEX IF NOT EXISTS model ON bets(method,step,seq);
CREATE TABLE IF NOT EXISTS windows(
 source INTEGER, size TEXT, suit TEXT, hit INTEGER, PRIMARY KEY(source,size));
CREATE INDEX IF NOT EXISTS window_history ON windows(size,source) WHERE hit IS NOT NULL;
CREATE INDEX IF NOT EXISTS ledger ON bets(method,seq);
CREATE TABLE IF NOT EXISTS audit(reason TEXT PRIMARY KEY, total INTEGER);
"""


def initialize(path=DB):
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)


def parse(text):
    number = re.search(r"#N(\d+)\b", text)
    groups = re.findall(r"\(([^()]*)\)", text)
    if not number or len(groups) < 2 or not re.search("[✅🔰]", text):
        return None
    n = int(number[1])
    if not 1 <= n <= GAME_CYCLE:
        return None
    hands = []
    for group in groups[:2]:
        if CARD.sub("", group).strip(" ,\t\n"):
            return None
        cards = [{"rank": r.replace("А", "A"), "suit": parsers.normalize_suit(s)}
                 for r, s in CARD.findall(group)]
        if len(cards) < 2:
            return None
        hands.append(cards)
    old = parsers.parse_game_message(text)
    game = dict(old or {}, game_number=n, player_cards=hands[0], dealer_cards=hands[1],
                player_score=0, dealer_score=0, is_draw="#X" in text,
                is_r="#R" in text, is_ochko="#O" in text)

    def signal(g):
        result = g and parsers.get_classic_21_prediction(g, GAME_CYCLE)
        return result["predicted_suit"][0] if result else None

    def cards_text(hand):
        return "".join(c["rank"] + c["suit"][0] for c in hand)

    gid = re.search(r"ID:\s*(\d+)", text)
    return dict(number=n, gid=gid[1] if gid else None,
                player=cards_text(hands[0]), banker=cards_text(hands[1]),
                suits="".join(c["suit"][0] for c in hands[0]),
                legacy="".join(c["suit"][0] for c in (old or {}).get("player_cards", [])),
                low=int(any(c["rank"] in "2345" for h in hands for c in h)),
                original=signal(old), full=signal(game))


def recent_accuracy(db):
    past = {}
    for name in NAMES:
        past[name] = db.execute("""
            SELECT coalesce(sum(hit),0), count(*) FROM (SELECT hit FROM bets
            WHERE method=? AND step=0 ORDER BY seq DESC LIMIT 100)
        """, (name,)).fetchone()
    for size in ("20", "60"):
        hits, count = db.execute("""
            SELECT sum(hit),count(*) FROM (SELECT hit FROM windows
            WHERE size=? AND hit IS NOT NULL ORDER BY source DESC LIMIT 100)
        """, (size,)).fetchone()
        past[size] = (hits or 0, count)
    return past


def settle(db, seq, game):
    db.execute("UPDATE signals SET state='gap' WHERE state='open' AND due<?", (seq,))
    rows = db.execute("""SELECT source,method,suit,step FROM signals
                       WHERE state='open' AND due=?""", (seq,)).fetchall()
    for source, method, suit, step in rows:
        hit = suit in game["suits"]
        stake = STAKES[step]
        pnl = round(stake * (WIN_COEF-1)) if hit else -stake
        db.execute("INSERT INTO bets VALUES(?,?,?,?,?,?,?,?)",
                   (seq, source, method, step, stake, pnl, hit,
                    hit and suit not in game["legacy"]))
        state = "win" if hit else "loss" if step == DOGON_GAMES else "open"
        db.execute("""UPDATE signals SET state=?,step=?,due=?
                      WHERE source=? AND method=?""",
                   (state, step + (state == "open"), seq+1, source, method))
    db.execute("UPDATE windows SET hit=instr(?,suit)>0 WHERE source=?",
               (game["suits"], seq-OFFSET))


def ingest(db, text, stamp, message_id, eligible=True):
    """stamp = original Telegram publication unix time, never an edit timestamp."""
    with db:
        db.execute("BEGIN IMMEDIATE")

        def reject(reason):
            db.execute("""INSERT INTO audit VALUES(?,1) ON CONFLICT(reason)
                          DO UPDATE SET total=total+1""", (reason,))
            return reason

        g = parse(text)
        if not g:
            return reject("invalid")
        uid = "g"+g["gid"] if g["gid"] else "m"+str(message_id)
        if db.execute("SELECT 1 FROM games WHERE uid=?", (uid,)).fetchone():
            return reject("duplicate")
        prev = db.execute("""SELECT seq,number,stamp FROM games
                             ORDER BY seq DESC LIMIT 1""").fetchone()
        missing = 0
        if prev:
            last, number, ts = prev
            if stamp < ts:
                return reject("late")
            delta = (g["number"] - number) % GAME_CYCLE
            if not delta and stamp-ts < 12*3600:
                return reject("duplicate")
            # A full round takes one minute. Resolve whole missed days by timestamp.
            elapsed = (stamp-ts)/60
            if delta > elapsed + GAME_CYCLE/2:
                return reject("late")
            delta += max(0, round((elapsed-delta)/GAME_CYCLE)) * GAME_CYCLE
            if not delta:
                return reject("duplicate")
            missing = delta-1
            seq = last + delta
        else:
            seq = g["number"]
        db.execute("INSERT INTO games VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (seq, g["number"], uid, stamp, g["player"], g["banker"], g["suits"],
                    g["legacy"], g["low"], g["original"] != g["full"], missing,
                    eligible, g["original"], g["full"]))
        settle(db, seq, g)
        if eligible and (g["original"] or g["full"]):
            history = dict(db.execute("SELECT seq,suits FROM games WHERE seq>? ORDER BY seq",
                                      (seq-600,)))
            picks, windows = predict(history, g["original"], g["full"],
                                     recent_accuracy(db), seq)
            db.executemany("INSERT INTO signals(source,method,suit,due) VALUES(?,?,?,?)",
                           [(seq, m, s, seq+OFFSET) for m,s in picks.items()])
            db.executemany("INSERT INTO windows(source,size,suit) VALUES(?,?,?)",
                           [(seq, k, v) for k,v in windows.items()])
        return "ok"


def moscow(stamp):
    return datetime.fromtimestamp(stamp, MOSCOW_TZ).strftime("%d.%m %H:%M")
