"""Independent, prequential suit timing experiment. All amounts in cents."""
from collections import Counter
import re
from config import GAME_CYCLE
from parsers import opposite_suit
from statistics import median, mean

SUITS = "♣♦♥♠"
WINDOWS = (50, 100, 300, 500)
from . import progression
START = 2000000
SCHEMA = """
CREATE TABLE IF NOT EXISTS hunt(
 src INTEGER PRIMARY KEY, suit TEXT, features TEXT, first_hit INTEGER,
 mirror_mask INTEGER DEFAULT 0, mirror TEXT, mask INTEGER DEFAULT 0, complete INTEGER DEFAULT 0,
 offset INTEGER, reason TEXT, due INTEGER, step INTEGER DEFAULT 0, state TEXT);
CREATE INDEX IF NOT EXISTS hunt_train ON hunt(suit,complete,src);
CREATE INDEX IF NOT EXISTS hunt_wait ON hunt(src) WHERE first_hit IS NULL;
CREATE INDEX IF NOT EXISTS hunt_open ON hunt(due) WHERE state='open';
CREATE TABLE IF NOT EXISTS hunt_cash(
 seq INTEGER, src INTEGER, step INTEGER, amount INTEGER, net INTEGER,
 PRIMARY KEY(seq,src));
CREATE TABLE IF NOT EXISTS hunt_marker(seq INTEGER);
"""


def initialize(db):
    db.executescript(SCHEMA)
    with db:
        last = db.execute("SELECT max(seq) FROM hunt_marker").fetchone()[0] or 0
        for seq, hand, suits, suit, eligible in db.execute(
                "SELECT seq,player,suits,original,eligible FROM games WHERE seq>? ORDER BY seq", (last,)):
            observe(db, seq, hand, suits, suit if eligible else None, last, True)
            last = seq
        db.execute("DELETE FROM hunt_marker")
        db.execute("INSERT INTO hunt_marker VALUES(?)", (last,))


def choose(samples, features):
    # Most recent 50 are held out. One candidate only, chosen on older data.
    if len(samples) < 100:
        return None, "warmup"
    valid, train = samples[:50], samples[50:]
    scores = [0.] * 15
    for context, mask in train:
        weight = 1 + sum(a == b and a != '-' for a,b in zip(context, features))
        for i in range(15):
            scores[i] += weight * ((mask >> i) & 1)
    best = max(range(15), key=scores.__getitem__)
    hits = sum((mask >> best) & 1 for _,mask in valid)
    if hits < 34 or sum((m >> best) & 1 for _,m in train) < .55 * len(train):
        return None, "weak"
    return best + 1, "selected"


def observe(db, seq, hand, suits, suit, last, archive=False):
    if last and last+1 != seq:
        db.execute("UPDATE hunt SET first_hit=-1 WHERE first_hit IS NULL")
        db.execute("UPDATE hunt SET complete=-1 WHERE complete=0")
    db.execute("""UPDATE hunt SET first_hit=?-src
                  WHERE first_hit IS NULL AND instr(?,suit)>0""",(seq,suits))
    db.execute("""UPDATE hunt SET mirror_mask=mirror_mask | ((instr(?,mirror)>0) << (?-src-1)),
                  mask=mask | ((instr(?,suit)>0) << (?-src-1)),
                  complete=(src=?-15) WHERE src>=?-15 AND complete=0""",(suits,seq,suits,seq,seq,seq))
    if not suit:
        return
    cards = re.findall(r'(10|[2-9AJQK])[♠♣♥♦]', hand)
    if len(cards)<2 or suits[1:2]!=suit or cards[1] not in ('6','7','8','9'):
        return
    prev = dict(db.execute("SELECT seq,suits FROM games WHERE seq BETWEEN ? AND ?",(seq-2,seq-1)))
    features = ''.join([cards[0].replace('10','T'),suits[0],cards[1]]+
                       [str(int(suit in prev[i])) if i in prev else '-' for i in (seq-1,seq-2)])
    offset,reason = None,"archive"
    if not archive:
        samples = db.execute("""SELECT features,mask,src FROM hunt WHERE suit=? AND complete=1
                                ORDER BY src DESC LIMIT 500""",(suit,)).fetchall()
        # No shared outcome rounds between fitting and validation.
        if len(samples)>50:
            samples = samples[:50]+[r for r in samples[50:] if r[2]+15 <= samples[49][2]]
        offset,reason = choose([(f,m) for f,m,_ in samples],features)
        if offset and db.execute("SELECT 1 FROM hunt WHERE state='open'").fetchone():
            offset,reason = None,"busy"
        if offset:
            balance = START + db.execute("SELECT coalesce(sum(net),0) FROM hunt_cash").fetchone()[0]
            if balance < progression.next_amount(db,"ML Hunter",seq,0):
                offset,reason = None,"funds"
    db.execute("""INSERT INTO hunt(src,suit,mirror,features,offset,reason,due,state)
                  VALUES(?,?,?,?,?,?,?,?)""",(seq,suit,opposite_suit(suit)[0],features,offset,reason,
                  seq+offset if offset else None,"open" if offset else "skip"))


def update(db, seq, g, eligible):
    last = db.execute("SELECT seq FROM hunt_marker").fetchone()[0]
    db.execute("UPDATE hunt SET state='gap' WHERE state='open' AND due<?",(seq,))
    due = db.execute("""SELECT src,suit,step FROM hunt WHERE state='open'
                        AND due=? ORDER BY src""",(seq,)).fetchall()
    for src,suit,step in due:
        amount = progression.plan(db,"ML Hunter",src,step)
        hit = suit in g["suits"]
        net = (amount*9+5)//10 if hit else -amount
        db.execute("INSERT INTO hunt_cash VALUES(?,?,?,?,?)",(seq,src,step,amount,net))
        state = "win" if hit else "loss" if step==3 else "open"
        progression.finish(db,"ML Hunter",state,amount)
        db.execute("UPDATE hunt SET state=?,due=?,step=? WHERE src=?",
                   (state,seq+1,step+(state=="open"),src))
    observe(db,seq,g["player"],g["suits"],g["original"] if eligible else None,last)
    db.execute("UPDATE hunt_marker SET seq=?",(seq,))


def report(db):
    stats = {}
    for suit in SUITS:
        rows = db.execute("""SELECT first_hit,mask,mirror_mask FROM hunt WHERE suit=? AND complete=1
                             ORDER BY src DESC LIMIT 500""",(suit,)).fetchall()
        stats[suit] = {}
        for size in WINDOWS:
            block = rows[:size]
            waits = [w for w,_,_ in block if w and w>0]
            counts = Counter(waits)
            stats[suit][size] = dict(n=len(block), observed=len(waits),
                avg=round(mean(waits),2) if waits else None,
                median=median(waits) if waits else None,
                modes=sorted(k for k in counts if counts[k]==max(counts.values())),
                hits=[sum((m>>i)&1 for _,m,_ in block) for i in range(15)],
                mirror=[sum((m>>i)&1 for _,_,m in block) for i in range(15)],
                other=opposite_suit(suit)[0])
    net,turnover = db.execute("SELECT coalesce(sum(net),0),coalesce(sum(amount),0) FROM hunt_cash").fetchone()
    counts = dict(db.execute("SELECT reason,count(*) FROM hunt GROUP BY reason"))
    states = dict(db.execute("SELECT state,count(*) FROM hunt GROUP BY state"))
    wins = dict(db.execute("SELECT step,count(*) FROM hunt WHERE state='win' GROUP BY step"))
    recent = db.execute("""SELECT number,suit,offset,state,step FROM hunt JOIN games ON src=seq
                           WHERE state IN ('win','loss','gap') ORDER BY src DESC LIMIT 10""").fetchall()
    active = db.execute("""SELECT number,suit,offset,step,due,src FROM hunt JOIN games ON src=seq
                           WHERE state='open'""").fetchone()
    if active:
        number,suit,offset,step,due,src = active
        active = dict(number=number,suit=suit,offset=offset,step=step,
                      target=(number+offset+step-1)%GAME_CYCLE+1,stake=progression.next_amount(db,"ML Hunter",src,step)/100)
    return dict(stopped=progression.status(db,"ML Hunter")[2],active=active,stats=stats, bank=(START+net)/100, roi=round(100*net/turnover,2) if turnover else None,
                counts=counts,states=states,wins=[wins.get(i,0) for i in range(4)],recent=recent)
