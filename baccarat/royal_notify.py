"""Optional, isolated Telegram notifications for the virtual ROYAL experiment."""
import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from urllib.request import Request, urlopen

THRESHOLD = 97
MIN_SERIES = 100
CYCLE = 1440
SCHEMA = """
CREATE TABLE IF NOT EXISTS royal_posts(
    source INTEGER PRIMARY KEY, target INTEGER NOT NULL, chat TEXT NOT NULL,
    base TEXT NOT NULL, message INTEGER, shown TEXT NOT NULL DEFAULT '',
    done INTEGER NOT NULL DEFAULT 0);
"""


def number(seq):
    return (seq-1) % CYCLE + 1


def gate(db):
    n, hits = db.execute("""SELECT count(*),coalesce(sum(hit),0) FROM (
       SELECT max(o.hit) AS hit FROM royal_observations o
       JOIN royal_signals s ON s.source=o.source
       WHERE o.step BETWEEN 0 AND 3 GROUP BY s.source HAVING count(*)=4
       )""").fetchone()
    return {"n":n,"hits":hits,"percent":round(100*hits/n,2) if n else None,
            "threshold":THRESHOLD,"minimum":MIN_SERIES,
            "allowed":n>=MIN_SERIES and 100*hits>=THRESHOLD*n}


def settings():
    chat=os.getenv("ROYAL_TELEGRAM_CHAT_ID","").strip()
    token=os.getenv("ROYAL_TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or os.getenv("BOT_TOKEN_PROGNOZ")
    # Require numeric IDs, with a different destination from every existing channel.
    blocked=[os.getenv(k,"").strip() for k in ("CHAT_ID_21","CHANNEL_PROGNOZ","CHANNEL_STATS")]
    if not chat or not token or not chat.lstrip("-").isdigit():
        return None
    if any(v and (not v.lstrip("-").isdigit() or int(v)==int(chat)) for v in blocked):
        return None
    return chat,token


def telegram(token,method,payload):
    """No exception or response body containing a token is ever logged."""
    try:
        req=Request("https://api.telegram.org/bot"+token+"/"+method,
                    data=json.dumps(payload).encode(),headers={"Content-Type":"application/json"})
        with urlopen(req,timeout=8) as response:
            result=json.load(response)
        return result.get("result") if result.get("ok") else None
    except Exception:
        logging.warning("ROYAL Telegram: request failed")
        return None


def state(db,target,suit,latest):
    hands=dict(db.execute("SELECT seq,player FROM rounds WHERE seq BETWEEN ? AND ?",(target,target+3)))
    for step in range(4):
        seq=target+step
        label=f"Д{step} · #N{number(seq)}"
        if seq>latest:
            return ("⏳ "+label,False)
        if seq not in hands:
            return ("⚠️ Пропуск данных · "+label,True)
        if suit in hands[seq]:
            return ("✅ Совпало · "+label+" · "+hands[seq],True)
    return ("❌ Не совпало Д0–Д3 · "+label+" · "+hands[seq],True)


def publish(source,output,now=None,send=telegram,credentials=None):
    """Only live, not-yet-due signals; no duplicate send after ambiguous failure."""
    creds=credentials if credentials is not None else settings()
    if not creds:
        return
    chat,token=creds
    now=time.time() if now is None else now
    with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True)) as src, closing(sqlite3.connect(output,timeout=10)) as db:
        db.executescript(SCHEMA)
        row=src.execute("SELECT seq,stamp FROM games ORDER BY seq DESC LIMIT 1").fetchone()
        if not row:
            return
        latest,stamp=row
        cursor=db.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()
        if not cursor or cursor[0]!=latest:
            return
        status=gate(db)
        if status["allowed"] and 0<=now-stamp<50:
            candidates=db.execute("""SELECT s.source,s.due,s.rule,s.suit,r.player,r.banker
                FROM royal_signals s JOIN rounds r ON r.seq=s.source
                WHERE s.cohort='live' AND s.due=?""",(latest+1,)).fetchall()
            for origin,target,rank,suit,p,b in candidates:
                base=(f"♛ ROYAL +5 · ВИРТУАЛЬНО\n"
                      f"Триггер #N{number(origin)} · {rank}\nИгрок: {p}\nБанкир: {b}"
                      + (" · #R" if rank=="Q" else "")
                      + f"\nЦель #N{number(target)} · масть игрока {suit}\n"
                        f"Д0–Д3 по закрытым сериям: {status['hits']}/{status['n']} ({status['percent']:.2f}%)\n")
                # Re-read source before sending, not after a target has already arrived.
                if src.execute("SELECT max(seq) FROM games").fetchone()[0]!=latest:
                    break
                with db:
                    claimed=db.execute("""INSERT OR IGNORE INTO royal_posts(source,target,chat,base)
                       VALUES(?,?,?,?)""",(origin,target,chat,base)).rowcount
                if claimed:
                    shown=f"⏳ Д0 · #N{number(target)}"
                    response=send(token,"sendMessage",{"chat_id":chat,"text":base+shown})
                    mid=response.get("message_id") if isinstance(response,dict) else None
                    with db:
                        db.execute("UPDATE royal_posts SET message=?,shown=?,done=? WHERE source=?",
                                   (mid,shown,int(not mid),origin))
        # Already sent messages settle regardless of later gate changes.
        for origin,target,base,mid,shown,suit in db.execute("""SELECT p.source,p.target,p.base,
                p.message,p.shown,s.suit FROM royal_posts p JOIN royal_signals s ON s.source=p.source
                WHERE p.chat=? AND p.done=0 AND p.message IS NOT NULL AND p.target<=?""",
                (chat,latest)).fetchall():
            text,done=state(db,target,suit,latest)
            if text!=shown:
                if send(token,"editMessageText",{"chat_id":chat,"message_id":mid,"text":base+text}):
                    with db:
                        db.execute("UPDATE royal_posts SET shown=?,done=? WHERE source=?",(text,int(done),origin))
