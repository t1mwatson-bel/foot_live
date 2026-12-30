"""Forward-only views over the two existing SIX journals. No new signals."""
from .models import OFFSET

LABELS = (
    "Дилер · 6 первая из 2, у игрока 3",
    "Дилер · 6 третья из 3, у игрока 3",
    "Игрок · 6 любая из 2, у дилера 3",
)


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS six_trial_start(
            id INTEGER PRIMARY KEY CHECK(id=1), boundary INTEGER, started INTEGER);
        INSERT OR IGNORE INTO six_trial_start
        SELECT 1, coalesce(max(seq),0), cast(strftime('%s','now') as integer) FROM games;
    """)


def classify(method, player, banker):
    # Normalized rank + suit pairs. Collapse 10 before checking positions.
    p, b = player.replace("10", "T"), banker.replace("10", "T")
    if method == "SIX DEALER" and len(p) == 6 and b.count("6") == 1:
        if len(b) == 4 and b.startswith("6"):
            return 0
        if len(b) == 6 and b[-2] == "6":
            return 1
    if method == "SIX PLAYER" and len(p) == 4 and len(b) == 6 and p.count("6") == 1:
        return 2


def report(db, percent, moscow):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='six_trial_start'").fetchone():
        return None
    boundary, started = db.execute("SELECT boundary,started FROM six_trial_start").fetchone()
    rows = [dict(name=name, wins=[0]*4, loss=0, gap=0, open=0, n=0) for name in LABELS]
    for method, p, b, state, step, attempted in db.execute("""
        SELECT s.method,g.player,g.banker,s.state,s.step,t.hit
        FROM signals s JOIN games g ON g.seq=s.source
        LEFT JOIN bets t ON t.seq=s.source+? AND t.method=s.method AND t.source=s.source
        WHERE s.source>? AND g.stamp>=? AND s.method IN ('SIX DEALER','SIX PLAYER')
    """, (OFFSET, boundary, started)):
        idx = classify(method, p, b)
        if idx is None:
            continue
        row = rows[idx]
        row['n'] += int(attempted is not None)
        if state == 'win':
            row['wins'][step] += 1
        else:
            row[state] += 1
    for row in rows:
        won = sum(row['wins'])
        closed = won + row['loss']
        row.update(closed=closed, d0=percent(row['wins'][0], row['n']),
                   series=percent(won, closed))
    return dict(start=moscow(started), rows=rows)
