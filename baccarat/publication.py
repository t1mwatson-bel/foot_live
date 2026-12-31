"""Publish stored decisions only, after the previous round settles."""
import os
import time
from collections import defaultdict

from config import GAME_CYCLE, CHANNEL_PROGNOZ, CHANNEL_STATS
from .models import NAMES
from . import progression

ACTIVE = set(NAMES) - {"Original", "Full Parser", "Random Control"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS d0_posts(
 channel TEXT, target INTEGER, suit TEXT, title TEXT, message INTEGER,
 done INTEGER DEFAULT 0, PRIMARY KEY(channel,target,suit));
CREATE INDEX IF NOT EXISTS d0_pending ON d0_posts(channel,target) WHERE done=0;
CREATE TABLE IF NOT EXISTS publications(
 target INTEGER, suit TEXT, title TEXT, message INTEGER, shown INTEGER,
 done INTEGER DEFAULT 0, PRIMARY KEY(target,suit));
CREATE INDEX IF NOT EXISTS unfinished_posts ON publications(done) WHERE done=0;
""" + progression.SCHEMA


def number(seq):
    return (seq-1) % GAME_CYCLE + 1


def choices(db, target, *, six_only=False):
    groups = defaultdict(list)
    candidates = db.execute("""
        SELECT method,suit FROM signals WHERE state='open' AND step=0 AND due=?
        UNION ALL SELECT 'ML Hunter',suit FROM hunt
        WHERE state='open' AND step=0 AND due=? ORDER BY 1
    """, (target, target))
    for method, suit in candidates:
        if six_only:
            if method in ("SIX PLAYER", "SIX DEALER"):
                groups[suit].append(method)
            continue
        if method == "ML Hunter":
            wins, total = db.execute("""SELECT sum(state='win'),count(*) FROM hunt
                WHERE state IN ('win','loss')""").fetchone()
        elif method in ACTIVE:
            wins, total = db.execute("""SELECT sum(state='win'),count(*) FROM signals
                WHERE method=? AND state IN ('win','loss')""", (method,)).fetchone()
        else:
            continue
        if total and wins*100 > 97*total:
            amount = progression.next_amount(db, method, None, 0)
            reserved = sum(progression.next_amount(db, method, src, step)
                           for src, step in db.execute("""SELECT source,step FROM signals
                           WHERE method=? AND due=? AND step>0 AND state='open'""",(method,target)))
            if not amount or amount + reserved > progression.available(db, method):
                continue
            groups[suit].append(f"{method} · {wins}/{total} ({100*wins/total:.2f}%)")
    return groups


def publish(db, api, now=None):
    seq, stamp = db.execute("SELECT seq,stamp FROM games ORDER BY seq DESC LIMIT 1").fetchone()
    target = seq+1
    groups = choices(db, target)
    for suit, names in groups.items():
        # Never replay old Telegram updates as live tips.
        if not 0 <= (time.time() if now is None else now)-stamp < 60:
            break
        title = (f"🎯 <b>Баккара · #N{number(target)}</b>\n"
                 f"Масть игрока <b>{suit}️</b>\nСерии Д0–Д3 за всю историю\n"
                 + "\n".join(names))
        with db:
            claimed = db.execute("""INSERT OR IGNORE INTO publications
                (target,suit,title,shown) VALUES(?,?,?,0)""",(target,suit,title)).rowcount
        if claimed:
            mid = api.telegram_send(title + f"\n⏳ Д0 · #N{number(target)}")
            with db:
                db.execute("UPDATE publications SET message=?,done=? WHERE target=? AND suit=?",
                           (mid, int(not mid), target, suit))

    # Same suit and target always have the same outcome, including Hunter.
    for start,suit,title,mid,shown in db.execute("""SELECT target,suit,title,message,shown
            FROM publications WHERE done=0 AND message IS NOT NULL AND target<=?""",(seq,)).fetchall():
        hands = dict(db.execute("SELECT seq,suits FROM games WHERE seq BETWEEN ? AND ?",
                                (start,start+3)))
        done = True
        for step in range(4):
            n = start+step
            label = f"Д{step} · #N{number(n)}"
            if n > seq:
                done = False
                status = "⏳ " + label
                break
            if n not in hands:
                status = "⚠️ Нет результата · " + label
                break
            if suit in hands[n]:
                status = "✅ " + label
                break
        else:
            status = "❌ " + label
        if (done or step != shown) and api.telegram_edit(mid, title+"\n"+status):
            with db:
                db.execute("UPDATE publications SET shown=?,done=? WHERE target=? AND suit=?",
                           (step,done,start,suit))

    channel = os.getenv("BACCARAT_D0_CHANNEL_ID", "").strip()
    if channel and channel.lower() not in {str(c).strip().lower() for c in (CHANNEL_PROGNOZ, CHANNEL_STATS)}:
        if 0 <= (time.time() if now is None else now)-stamp < 60:
            for suit, names in choices(db, target, six_only=True).items():
                title = (f"🎯 <b>Только Д0 · #N{number(target)}</b>\nМасть игрока {suit}\n"
                         "Тест шестёрок +15 · без догонов\n" + "\n".join(names))
                with db:
                    claimed = db.execute("""INSERT OR IGNORE INTO d0_posts
                        (channel,target,suit,title) VALUES(?,?,?,?)""",
                        (channel,target,suit,title)).rowcount
                if claimed:
                    mid = api.telegram_send(title+"\n⏳ Ожидается результат", channel=channel)
                    with db:
                        db.execute("""UPDATE d0_posts SET message=?,done=?
                            WHERE channel=? AND target=? AND suit=?""",
                            (mid,int(not mid),channel,target,suit))

        pending = db.execute("""SELECT p.target,p.suit,p.title,p.message,g.suits
            FROM d0_posts p LEFT JOIN games g ON g.seq=p.target
            WHERE p.channel=? AND p.done=0 AND p.message IS NOT NULL AND p.target<=?""",
            (channel,seq)).fetchall()
        for start,suit,title,mid,hand in pending:
            status = "⚠️ Нет результата" if hand is None else ("✅ Д0" if suit in hand else "❌ Д0")
            if api.telegram_edit(mid, title+"\n"+status, channel=channel):
                with db:
                    db.execute("UPDATE d0_posts SET done=1 WHERE channel=? AND target=? AND suit=?",
                               (channel,start,suit))
