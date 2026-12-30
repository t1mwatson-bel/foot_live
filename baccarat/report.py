"""Read-only, reproducible lab summaries. Money in SQLite is in kopecks."""
from contextlib import closing
import sqlite3
from collections import deque

from config import START_BALANCE, WIN_COEF, GAME_CYCLE
from .engine import DB, STAKES, moscow
from . import hunter, progression, six_trial
from .models import NAMES, OFFSET


def percent(part, total):
    return round(100 * part / total, 2) if total else None


def snapshot(path=DB, selected="Original"):
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        total, low, changed, missing = db.execute("""
            SELECT count(*),total(low),total(changed),total(missing) FROM games
        """).fetchone()
        last = db.execute("SELECT stamp FROM games ORDER BY seq DESC LIMIT 1").fetchone()
        rows = {name:dict(name=name, info=info, wins=[0]*len(STAKES),
                          loss=0, gap=0, open=0, n=0, stake=0, profit=0,
                          missed=0, paired=0, edge=0, unique_suits=0)
                for name, info in NAMES.items()}
        for name, state, step, count in db.execute("""
            SELECT method,state,step,count(*) FROM signals GROUP BY method,state,step
        """):
            if state == "win":
                rows[name]["wins"][step] = count
            else:
                rows[name][state] += count
        for name, n, paired, edge, unique_suits in db.execute("""
            SELECT b.method,count(*),count(c.hit),sum(b.hit-c.hit),
                   sum((instr(g.suits,'♠')>0)+(instr(g.suits,'♥')>0)+
                       (instr(g.suits,'♦')>0)+(instr(g.suits,'♣')>0))
            FROM bets b JOIN games g USING(seq)
            LEFT JOIN bets c ON c.seq=b.seq AND c.source=b.source
                  AND c.method='Random Control' AND c.step=0
            WHERE b.step=0 GROUP BY b.method
        """):
            rows[name].update(n=n, paired=paired, edge=percent(edge, paired),
                              unique_suits=percent(unique_suits, 4*n))
        for name, stake, profit, missed in db.execute("""
            SELECT method,sum(stake),sum(profit),sum(missed) FROM bets GROUP BY method
        """):
            rows[name].update(stake=stake/100, profit=profit/100, missed=missed)

        # Group simultaneous settlements to avoid arbitrary intraround peaks.
        curve = deque([START_BALANCE], maxlen=200)
        for name, row in rows.items():
            balance = peak = 100 * START_BALANCE
            drawdown = 0
            for pnl, in db.execute("""SELECT sum(profit) FROM bets WHERE method=?
                                      GROUP BY seq ORDER BY seq""", (name,)):
                balance += pnl
                peak = max(peak, balance)
                drawdown = max(drawdown, peak-balance)
                if name == selected:
                    curve.append(balance/100)
            won = sum(row["wins"])
            _, carry, stopped = progression.status(db,name)
            row.update(stopped=stopped, nextStake=0 if stopped else (carry or STAKES[0])/100)
            row.update(d0=percent(row["wins"][0],row["n"]),
                       series=percent(won,won+row["loss"]),
                       roi=percent(row["profit"], row["stake"]),
                       flat=percent(row["wins"][0]*WIN_COEF-row["n"], row["n"]),
                       bank=balance/100, dd=drawdown/100)
        recent = []
        for source, number, stamp, hand, suit, state, step in db.execute("""
            SELECT source,number,stamp,
                   CASE WHEN method='SIX DEALER' THEN banker ELSE player END,
                   suit,state,step FROM signals
            JOIN games ON games.seq=source WHERE method=? AND state!='open'
            ORDER BY source DESC LIMIT 30
        """, (selected,)):
            bets = [dict(step=k, cards=cards, stake=amount/100, profit=p/100, hit=hit)
                    for k,cards,p,hit,amount in db.execute("""
                SELECT step,player,profit,hit,stake FROM bets JOIN games USING(seq)
                WHERE source=? AND method=? ORDER BY step""", (source,selected))]
            recent.append(dict(number=number, stamp=moscow(stamp), hand=hand, suit=suit,
                               target=(number-1+OFFSET)%GAME_CYCLE+1, state=state,
                               step=step, bets=bets, pnl=round(sum(b["profit"] for b in bets),2)))
        groups = []
        for ten, n, win, loss, closed in db.execute("""
            SELECT (CASE WHEN s.method='SIX DEALER' THEN banker ELSE player END) LIKE '10%', count(*), sum(b.hit),sum(s.state='loss'),
                   sum(s.state IN ('win','loss'))
            FROM signals s JOIN games g ON g.seq=s.source
            JOIN bets b ON s.source=b.source AND s.method=b.method AND b.step=0
            WHERE s.method=? GROUP BY 1
        """, (selected,)):
            groups.append(dict(ten=ten,n=n,d0=percent(win,n),loss=loss,closed=closed))
        hand = db.execute("SELECT number,player,banker FROM games ORDER BY seq DESC LIMIT 1").fetchone()
        active = dict(db.execute("""SELECT step,count(*) FROM signals
                                 WHERE state='open' AND method=? GROUP BY step""",(selected,)))
        amounts = [[] for _ in STAKES]
        for src,k in db.execute("SELECT source,step FROM signals WHERE method=? AND state='open'",(selected,)):
            amounts[k].append(progression.next_amount(db,selected,src,k)/100)
        return dict(sixTrial=six_trial.report(db, percent, moscow),
                    amounts=amounts,hunter=hunter.report(db),hand=hand,cycle=GAME_CYCLE,active=[active.get(k,0) for k in range(len(STAKES))],
                    total=total,low=int(low),changed=int(changed),missing=int(missing),
                    last=moscow(last[0]) if last else None, audit=dict(db.execute("SELECT * FROM audit")),
                    rows=list(rows.values()), recent=recent, groups=groups,
                    curve=list(curve),coef=WIN_COEF,stakes=[s/100 for s in STAKES])
