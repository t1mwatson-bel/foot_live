import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import closing
from baccarat import royal, royal_notify as notify


class NotifyTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source=Path(self.temp.name)/"source.sqlite3"
        self.output=Path(self.temp.name)/"output.sqlite3"
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("CREATE TABLE games(seq INTEGER PRIMARY KEY, uid TEXT, player TEXT, banker TEXT, eligible INTEGER, stamp INTEGER)")
        with closing(sqlite3.connect(self.output)) as db,db:
            db.executescript(royal.SCHEMA)
            db.execute("INSERT INTO meta VALUES('cursor',1000)")
            db.execute("INSERT INTO rounds VALUES(996,'g996','J♦Q♣K♠','6♥8♠',1)")
            db.execute("INSERT INTO royal_signals VALUES(996,'J','♣','♥',1001,'live',0)")
        self.round(1000)
        self.calls=[]

    def round(self,seq,p="2♠3♠"):
        with closing(sqlite3.connect(self.source)) as db,db:
            db.execute("INSERT INTO games VALUES(?,?,?,?,?,?)",(seq,"g"+str(seq),p,"4♣5♣",0,100))
        with closing(sqlite3.connect(self.output)) as db,db:
            db.execute("INSERT OR REPLACE INTO rounds VALUES(?,?,?,?,?)",(seq,"g"+str(seq),p,"4♣5♣",0))
            db.execute("UPDATE meta SET value=? WHERE key='cursor'",(seq,))

    def history(self,n,hits):
        with closing(sqlite3.connect(self.output)) as db,db:
            for i in range(n):
                db.execute("INSERT INTO royal_signals VALUES(?,?,?,?,?,?,?)",(i,"J","♣","♥",i+5,"history",0))
                db.executemany("INSERT INTO royal_observations VALUES(?,?,?,?)",[(i,d,int(i<hits and d==0),0) for d in range(4)])

    def send(self,token,method,payload):
        self.calls.append((method,payload))
        return {"message_id":51}

    def publish(self,now=101):
        notify.publish(self.source,self.output,now=now,send=self.send,credentials=("-10099","fake"))

    def test_exact_threshold_and_dedup(self):
        self.history(100,97)
        self.publish()
        self.publish()
        self.assertEqual(len(self.calls),1)
        self.assertIn("97.00%",self.calls[0][1]["text"])
        self.assertIn("#N996",self.calls[0][1]["text"])
        self.assertIn("#N1001",self.calls[0][1]["text"])
        self.round(1001)
        self.publish()
        self.assertIn("Д1",self.calls[-1][1]["text"])
        self.round(1002,"2♣3♠")
        self.publish()
        self.assertIn("Совпало",self.calls[-1][1]["text"])
        self.assertIn("Д1",self.calls[-1][1]["text"])
        n=len(self.calls)
        self.publish()
        self.assertEqual(n,len(self.calls))

    def test_below_threshold(self):
        self.history(100,96)
        self.publish()
        self.assertEqual(self.calls,[])

    def test_small_sample(self):
        self.history(99,99)
        self.publish()
        self.assertEqual(self.calls,[])

    def test_no_stale_or_history_publication(self):
        self.history(100,99)
        self.publish(now=151)
        self.assertEqual(self.calls,[])
        with closing(sqlite3.connect(self.output)) as db,db:
            db.execute("UPDATE royal_signals SET cohort='history' WHERE source=996")
        self.publish()
        self.assertEqual(self.calls,[])

    def test_existing_channel(self):
        with patch.dict(os.environ,{"BOT_TOKEN":"fake","CHAT_ID_21":"-1001",
             "CHANNEL_PROGNOZ":"-1002","ROYAL_TELEGRAM_CHAT_ID":"-1003"},clear=True):
            self.assertEqual(notify.settings(),("-1001","fake"))
        with patch.dict(os.environ,{"BOT_TOKEN_PROGNOZ":"fake","CHANNEL_PROGNOZ":"@test"},clear=True):
            self.assertEqual(notify.settings(),("@test","fake"))
        with patch.dict(os.environ,{"BOT_TOKEN":"fake","ROYAL_TELEGRAM_CHAT_ID":"-1003"},clear=True):
            self.assertIsNone(notify.settings())

    def test_gap(self):
        self.history(100,97)
        self.publish()
        self.round(1002)
        self.publish()
        self.assertIn("Пропуск данных",self.calls[-1][1]["text"])


if __name__=="__main__":
    unittest.main()
