"""One SQLite transaction per finalized round. No Telegram or bank access."""
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import parsers
from . import hunter, six_trial
from config import GAME_CYCLE, MOSCOW_TZ, WIN_COEF, DOGON_MULT, DOGON_GAMES
from .models import OFFSET, NAMES, predict, six_picks, SIX_HANDS

DB = Path(__file__).resolve().parent.parent / "baccarat_lab.sqlite3"
from . import progression
from .progression import STAKES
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
        db.executescript(SCHEMA + progression.SCHEMA)
        hunter.initialize(db)
        six_trial.initialize(db)
        db.execute("CREATE TABLE IF NOT EXISTS anomaly_start(id INTEGER PRIMARY KEY, boundary INTEGER)")
        db.execute("INSERT OR IGNORE INTO anomaly_start SELECT 1,coalesce(max(seq),0) FROM games")
        db.commit()


def parse(text):
    game = parsers.parse_game_message(text)
    if not game or not game["is_finished"]:
        return None
    result = parsers.get_baccarat_prediction(game, GAME_CYCLE)
    player, banker = game["player_cards"], game["dealer_cards"]

    def cards_text(hand):
        return "".join(c["rank"] + c["suit"][0] for c in hand)

    return dict(number=game["game_number"], gid=game["game_id"],
                player=cards_text(player), banker=cards_text(banker),
                suits="".join(c["suit"][0] for c in player),
                low=int(any(c["rank"] in "2345" for c in player + banker)),
                original=result["predicted_suit"][0] if result else None)


def recent_accuracy(db):
    past = {}
    for name in NAMES:
        if name in SIX_HANDS:
            continue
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
                       WHERE state='open' AND due=? ORDER BY step DESC""", (seq,)).fetchall()
    # Allocate all simultaneous bets before observing any of their outcomes.
    plans, reserved = [], {}
    for src, method, suit, step in rows:
        prior = reserved.get(method, 0)
        stake = progression.plan(db, method, src, step, prior)
        reserved[method] = prior + stake
        plans.append((src, method, suit, step, stake))
    for source, method, suit, step, stake in plans:
        hit = suit in game["suits"]
        pnl = round(stake * (WIN_COEF-1)) if hit else -stake
        db.execute("INSERT INTO bets VALUES(?,?,?,?,?,?,?,?)",
                   (seq, source, method, step, stake, pnl, hit,
                    int(not stake)))
        state = "win" if hit else "loss" if step == DOGON_GAMES else "open"
        progression.finish(db, method, state, stake)
        db.execute("""UPDATE signals SET state=?,step=?,due=?
                      WHERE source=? AND method=?""",
                   (state, step + (state == "open"), seq+1, source, method))
    db.execute("UPDATE windows SET hit=instr(?,suit)>0 WHERE source=?",
               (game["suits"], seq-OFFSET))


FILTERED = ("Mirror", "First Card", "Frequency", "SIX PLAYER", "SIX DEALER")


def anomalous(player, banker):
    def score(hand):
        return sum(1 if c == "A" else int(c) if c in "23456789" else 0
                   for c in hand[::2]) % 10

    p, b = player.replace("10", "T"), banker.replace("10", "T")
    return len(p) == len(b) == 4 or score(p) == score(b)


def filter_trigger(db, source, seq, game):
    boundary = db.execute("SELECT boundary FROM anomaly_start WHERE id=1").fetchone()[0]
    if source <= boundary:
        return
    left = db.execute("SELECT player,banker FROM games WHERE seq=?", (source-1,)).fetchone()
    hand = db.execute("SELECT player,banker FROM games WHERE seq=?", (source,)).fetchone()
    missing = seq != source+1 or not left
    for method in FILTERED:
        if missing:
            reason = "missing_neighbor"
        elif anomalous(*left) or anomalous(game["player"], game["banker"]):
            reason = "neighbor"
        elif (method == "SIX PLAYER" or six_trial.classify(method, *hand) == 0) and anomalous(*hand):
            reason = "trigger"
        else:
            continue
        # Only provisional signals, before any bet or publication.
        if db.execute("""DELETE FROM signals WHERE source=? AND method=?
                         AND state='open' AND step=0 AND due=?""",
                      (source, method, source+OFFSET)).rowcount:
            db.execute("""INSERT INTO audit VALUES(?,1) ON CONFLICT(reason)
                          DO UPDATE SET total=total+1""", (f"filter:{method}:{reason}",))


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
                    None, g["low"], 0, missing,
                    eligible, g["original"], None))
        if prev:
            filter_trigger(db, prev[0], seq, g)
        settle(db, seq, g)
        hunter.update(db, seq, g, eligible)
        if eligible:
            db.executemany("INSERT INTO signals(source,method,suit,due) VALUES(?,?,?,?)",
                           [(seq, m, suit, seq+OFFSET) for m, suit in six_picks(g)])
        if eligible and g["original"]:
            history = dict(db.execute("SELECT seq,suits FROM games WHERE seq>? ORDER BY seq",
                                      (seq-600,)))
            picks, windows = predict(history, g["original"],
                                     recent_accuracy(db), seq)
            db.executemany("INSERT INTO signals(source,method,suit,due) VALUES(?,?,?,?)",
                           [(seq, m, s, seq+OFFSET) for m,s in picks.items()])
            db.executemany("INSERT INTO windows(source,size,suit) VALUES(?,?,?)",
                           [(seq, k, v) for k,v in windows.items()])
        return "ok"


def moscow(stamp):
    return datetime.fromtimestamp(stamp, MOSCOW_TZ).strftime("%d.%m %H:%M")
