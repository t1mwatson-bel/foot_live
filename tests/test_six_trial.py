import sqlite3
import tempfile
import unittest
from pathlib import Path
from baccarat.engine import initialize, ingest
from baccarat.six_trial import classify
from web_server import create_app


class SixTrial(unittest.TestCase):
    def test_positions(self):
        self.assertEqual(classify('SIX DEALER','10♣2♥4♦','6♠10♣'),0)
        self.assertEqual(classify('SIX DEALER','10♣2♥4♦','10♣2♥6♠'),1)
        self.assertEqual(classify('SIX PLAYER','10♣6♥','10♣2♥6♠'),2)
        self.assertEqual(classify('SIX PLAYER','6♣10♥','10♣2♥6♠'),2)
        self.assertIsNone(classify('SIX DEALER','10♣2♥4♦','10♣6♠'))
        self.assertIsNone(classify('SIX DEALER','10♣2♥4♦','6♠6♠'))

    def test_forward_restart_and_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'trial.db'
            initialize(path)
            db = sqlite3.connect(path)
            start = db.execute('select started from six_trial_start').fetchone()[0]

            def add(n,p='2♣3♥4♣',b='6♠10♥'):
                msg = f'#N{n}. ✅8({p}) - 9({b}) (ID: {n})'
                self.assertEqual(ingest(db,msg,start+(n-2)*60,n),'ok')

            add(1)  # old message
            add(2)
            initialize(path)
            add(17,'2♣3♥','7♣8♠')
            add(18,'2♦3♥','7♣8♠')
            add(19)
            add(35)
            db.close()
            r = create_app(path).test_client().get('/lab/data').get_json()['sixTrial']['rows'][0]
            self.assertEqual(r['wins'],[0,1,0,0])
            self.assertEqual((r['open'],r['gap'],r['closed'],r['n']),(1,1,1,1))
            self.assertEqual((r['series'],r['d0']),(100,0))
