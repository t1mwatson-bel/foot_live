"""Virtual amounts in cents. One carry per method, consumed on the next D0."""
from config import DOGON_MULT, START_BALANCE

STAKES = tuple(2500 * DOGON_MULT**k for k in range(4))
SCHEMA = """
CREATE TABLE IF NOT EXISTS progression(
 method TEXT PRIMARY KEY, losses INTEGER DEFAULT 0, carry INTEGER DEFAULT 0,
 stopped TEXT DEFAULT '');
"""


def status(db, method):
    return db.execute("SELECT losses,carry,stopped FROM progression WHERE method=?",
                      (method,)).fetchone() or (0,0,'')


def available(db, method):
    if method == 'ML Hunter':
        sql, args = "SELECT sum(net) FROM hunt_cash", ()
    else:
        sql, args = "SELECT sum(profit) FROM bets WHERE method=?", (method,)
    return START_BALANCE*100 + (db.execute(sql,args).fetchone()[0] or 0)


def next_amount(db, method, source, step):
    _, carry, stopped = status(db, method)
    if not step:
        return 0 if stopped else carry or STAKES[0]
    if method == 'ML Hunter':
        row = db.execute("SELECT amount FROM hunt_cash WHERE src=? AND step=?",
                         (source,step-1)).fetchone()
    else:
        row = db.execute("SELECT stake FROM bets WHERE source=? AND method=? AND step=?",
                         (source,method,step-1)).fetchone()
    return row[0]*DOGON_MULT if row else STAKES[step]


def plan(db, method, source, step, reserved=0):
    amount = next_amount(db,method,source,step)
    if not amount:
        return 0
    db.execute("INSERT OR IGNORE INTO progression(method) VALUES(?)",(method,))
    if amount + reserved > available(db,method):
        db.execute("UPDATE progression SET stopped='funds' WHERE method=?",(method,))
        return 0
    if not step:
        db.execute("UPDATE progression SET carry=0 WHERE method=?",(method,))
    return amount


def finish(db, method, state, amount):
    if not amount or state == 'open':
        return
    if state == 'win':
        db.execute("UPDATE progression SET losses=0,carry=0 WHERE method=?",(method,))
    else:
        db.execute("""UPDATE progression SET losses=losses+1,carry=?,
                   stopped=CASE WHEN losses>=1 THEN 'losses' ELSE stopped END
                   WHERE method=?""",(amount*DOGON_MULT,method))
