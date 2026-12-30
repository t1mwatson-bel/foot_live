import sqlite3
import tempfile
import unittest
from pathlib import Path
from contextlib import closing

from baccarat import royal


class RoyalTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name)/"source.sqlite3"
        self.output = Path(self.temp.name)/"output.sqlite3"
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("CREATE TABLE games(seq INTEGER PRIMARY KEY, uid TEXT, player TEXT, banker TEXT, eligible INTEGER)")

    def add(self,seq,p="2♠3♠",b="4♣5♣",eligible=1):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO games VALUES(?,?,?,?,?)",(seq,"g"+str(seq),p,b,eligible))

    def test_rules(self):
        for p,b,expected in [
            ("J♦Q♣K♠","6♥8♠",("J","♣")),
            ("Q♦9♥","10♣9♠",("Q","♦")),
            ("K♦10♣8♠","Q♦Q♥K♦",("K","♥")),
            ("A♠K♣4♦","7♠7♥K♣",("A","♠")),
            ("Q♦9♥","10♣9♠2♦",None),
            ("Q♦9♥2♣","10♣9♠",None),
            ("J♦Q♣","6♥8♠",None),
            ("2♦K♣A♠","6♥8♠",None),
            ("A♦Q♣","6♥8♠",None)]:
            self.assertEqual(royal.pick(p,b),expected)

    def test_d0_to_d3(self):
        for d in range(4):
            seq=100+d*20
            self.add(seq,"J♦Q♣K♠")
            for step in range(4):
                self.add(seq+5+step,"2♣3♠" if step==d else "2♠3♠",eligible=0)
        self.assertEqual(royal.sync(self.source,self.output),20)
        result=royal.summarize(self.output)["cohorts"]["history"]["J"]
        for d in range(4):
            h=result["horizons"]["D"+str(d)]
            self.assertEqual((h["n"],h["hits"],h["first_hits"]),(4,d+1,1))
        self.assertEqual(royal.sync(self.source,self.output),0)
        self.assertEqual(royal.summarize(self.output)["rounds"],20)

    def test_examples_sparse(self):
        rows=[(856,"J♦Q♣K♠","6♥8♠"),(861,"A♥7♣","J♣Q♥"),
              (919,"Q♦9♥","10♣9♠"),(925,"3♣Q♦2♠","J♠7♥"),
              (930,"A♠K♣4♦","7♠7♥K♣"),(936,"2♣8♠10♥","6♦8♦"),
              (956,"K♦10♣8♠","Q♦Q♥K♦"),(961,"5♥K♣A♦","4♥K♥")]
        for seq,p,b in rows:
            self.add(seq,p,b,eligible=int(seq in (856,919,930,956)))
        royal.sync(self.source,self.output)
        r=royal.summarize(self.output)["cohorts"]["history"]
        for rank in ("J","K"):
            self.assertEqual(r[rank]["horizons"]["D0"]["hits"],1)
        for rank in ("Q","A"):
            self.assertEqual(r[rank]["horizons"]["D1"]["gap"],1)
        with closing(sqlite3.connect(self.output)) as db:
            self.assertEqual(db.execute("SELECT hit FROM royal_observations WHERE source=919 AND step=1").fetchone(),(1,))
            self.assertEqual(db.execute("SELECT hit FROM royal_observations WHERE source=930 AND step=1").fetchone(),(1,))

    def test_live_and_day_boundary(self):
        self.add(1439)
        royal.sync(self.source,self.output)
        self.add(1440,"A♦Q♣K♠")
        royal.sync(self.source,self.output)
        self.add(1445,"2♠3♠")
        royal.sync(self.source,self.output)
        r=royal.summarize(self.output)["cohorts"]["live"]["A"]
        self.assertEqual(r["horizons"]["D0"]["hits"],1)
        self.assertEqual(r["horizons"]["D1"]["pending"],1)

    def test_late_backfill_and_control(self):
        self.add(10)
        royal.sync(self.source,self.output)
        self.add(11,"K♦Q♣A♠")
        control=royal.random_control("g11")
        self.add(16,"2"+control+"3"+control)
        royal.sync(self.source,self.output)
        r=royal.summarize(self.output)["cohorts"]["history"]["K"]["horizons"]["D0"]
        self.assertEqual((r["n"],r["control_hits"]),(1,1))
        self.assertEqual(royal.summarize(self.output)["cohorts"]["live"]["K"]["signals"],0)

    def test_source_untouched(self):
        self.add(10,"J♦Q♣A♠")
        before=self.source.read_bytes()
        royal.sync(self.source,self.output)
        self.assertEqual(before,self.source.read_bytes())
        with self.assertRaises(ValueError):
            royal.sync(self.source,self.source)

    def test_invalid_is_gap(self):
        self.add(1,"J♦Q♣K♠")
        self.add(6,"2♣3♠4♦5♥")
        self.add(7,"2♣3♠")
        royal.sync(self.source,self.output)
        h=royal.summarize(self.output)["cohorts"]["history"]["J"]["horizons"]["D1"]
        self.assertEqual((h["n"],h["gap"]),(0,1))


if __name__=="__main__":
    unittest.main()
