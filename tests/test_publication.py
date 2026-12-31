import sqlite3
import unittest
from unittest.mock import Mock
from baccarat import engine, hunter, publication as pub


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(engine.SCHEMA+hunter.SCHEMA+pub.SCHEMA)
        self.api = Mock()
        self.api.telegram_send.return_value = 10
        self.game(1440)
        for method in ("Original","Random Control","Pattern","Mirror"):
            self.db.executemany("INSERT INTO signals VALUES(?,?,?,?,?,?)",
                [(i,method,"♣",i+15,0,"win" if i<98 else "loss") for i in range(100)])
            self.db.execute("INSERT INTO signals VALUES(1426,?,'♣',1441,0,'open')",(method,))

    def game(self, seq, suits="♦♥"):
        self.db.execute("INSERT INTO games(seq,stamp,suits) VALUES(?,100,?)",(seq,suits))

    def test_strict(self):
        self.db.execute("UPDATE signals SET state='loss' WHERE source=97")
        pub.publish(self.db,self.api,100)
        self.api.telegram_send.assert_not_called()
        self.db.execute("UPDATE signals SET state='gap' WHERE source=97")
        self.assertIn("♣",pub.choices(self.db,1441))

    def test_delivery(self):
        for _ in range(2):
            pub.publish(self.db,self.api,101)
        self.api.telegram_send.assert_called_once()
        msg = self.api.telegram_send.call_args.args[0]
        for word in ("Pattern","Mirror","#N1"):
            self.assertIn(word,msg)
        for word in ("Original","Random Control"):
            self.assertNotIn(word,msg)
        self.db.execute("UPDATE signals SET state='loss'")
        self.game(1441)
        pub.publish(self.db,self.api,102)
        self.assertIn("Д1",self.api.telegram_edit.call_args.args[1])
        self.game(1442,"♣♦")
        pub.publish(self.db,self.api,103)
        self.assertIn("✅ Д1",self.api.telegram_edit.call_args.args[1])

    def test_gap(self):
        pub.publish(self.db,self.api,100)
        self.game(1442,"♣")
        pub.publish(self.db,self.api,100)
        self.assertIn("Нет результата",self.api.telegram_edit.call_args.args[1])

    def test_stale(self):
        pub.publish(self.db,self.api,160)
        self.api.telegram_send.assert_not_called()

    def add_six(self, method):
        self.db.execute("""INSERT INTO signals SELECT source,?,suit,due,step,state
            FROM signals WHERE method='Mirror'""", (method,))

    def test_d0_skips_non_six(self):
        from unittest.mock import patch
        with patch.dict("os.environ", BACCARAT_D0_CHANNEL_ID="-123"):
            pub.publish(self.db,self.api,101)
            self.api.telegram_send.assert_called_once()
            self.assertEqual(self.api.telegram_send.call_args.kwargs,{})
            self.assertIn("Pattern",self.api.telegram_send.call_args.args[0])

    def test_d0_channel(self):
        self.add_six("SIX PLAYER")
        self.add_six("SIX DEALER")
        from unittest.mock import patch
        with patch.dict("os.environ", BACCARAT_D0_CHANNEL_ID="-123"):
            for _ in range(2):
                pub.publish(self.db,self.api,101)
            self.assertEqual(self.api.telegram_send.call_count,2)
            self.assertEqual(self.api.telegram_send.call_args.kwargs,{"channel":"-123"})
            title = self.api.telegram_send.call_args.args[0]
            self.assertIn("SIX PLAYER",title)
            self.assertIn("SIX DEALER",title)
            self.assertNotIn("Mirror",title)
            self.assertNotIn("Pattern",title)
            self.game(1441)
            pub.publish(self.db,self.api,102)
            self.game(1442,"♣")
            pub.publish(self.db,self.api,103)
            edits = [c.args[1] for c in self.api.telegram_edit.call_args_list
                     if c.kwargs.get("channel") == "-123"]
            self.assertEqual(len(edits),1)
            self.assertTrue(edits[0].endswith("❌ Д0"))

    def test_d0_same_channel(self):
        self.add_six("SIX PLAYER")
        from unittest.mock import patch
        with patch.dict("os.environ", BACCARAT_D0_CHANNEL_ID="-123"), patch.object(pub,"CHANNEL_PROGNOZ","-123"):
            pub.publish(self.db,self.api,101)
            self.api.telegram_send.assert_called_once()
            self.assertEqual(self.api.telegram_send.call_args.kwargs,{})
