import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from baccarat import hunter
from baccarat.engine import initialize, ingest
from baccarat.report import snapshot


class HunterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"test.sqlite"
        initialize(self.path)
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)

    def send(self,n,hand="7♠8♣",eligible=True):
        text = f"#N{(n-1)%1440+1}. ✅({hand}) - (2♣3♦) (ID: {n})"
        return ingest(self.db,text,n*60,n,eligible)

    def test_wait_and_mirror(self):
        self.send(1)
        for i in range(2,17):
            self.send(i,"7♣J♦" if i==3 else "7♥J♦")
        h = hunter.report(self.db)
        r = h["stats"]["♣"][50]
        self.assertEqual((r["avg"],r["median"],r["modes"]),(2,2,[2]))
        self.assertEqual(r["mirror"][:2],[1,0])
        self.assertEqual(r["hits"][:2],[0,1])
        self.assertIsNone(h["active"])
        self.assertEqual(h["bank"],20000)

    def test_start_then_settle_only_one(self):
        for i in range(1,129):
            self.send(i)
        self.assertIsNone(hunter.report(self.db)["active"])
        self.send(129)
        a = snapshot(self.path)["hunter"]["active"]
        self.assertEqual((a["suit"],a["target"]),("♣",130))
        self.send(130,"7♠8♥")
        self.assertEqual(hunter.report(self.db)["active"]["step"],1)
        initialize(self.path)
        self.send(131,eligible=False)
        self.assertEqual(self.send(131),"duplicate")
        self.assertEqual(hunter.report(self.db)["bank"],20035.75)

    def test_no_parallel_series_and_gap(self):
        with patch.object(hunter,"choose",return_value=(2,"selected")):
            self.send(1439)
            self.send(1440)
            h=hunter.report(self.db)
            self.assertEqual(h["active"]["target"],1)
            self.assertEqual(h["counts"]["busy"],1)
            self.send(1442,eligible=False)
            self.assertEqual(hunter.report(self.db)["states"]["gap"],1)

    def test_validation_must_pass(self):
        self.assertEqual(hunter.choose([("abc",1)]*50+[("abc",4)]*50,"abc")[1],"weak")
        self.assertEqual(hunter.choose([("abc",4)]*100,"abc")[0],3)

    def test_backfill_no_virtual_profit(self):
        self.send(1)
        for i in range(2,17):
            self.send(i,eligible=False)
        with self.db:
            self.db.execute("DELETE FROM hunt_marker")
            self.db.execute("DELETE FROM hunt")
        initialize(self.path)
        h=hunter.report(self.db)
        self.assertEqual(h["counts"],{"archive":1})
        self.assertEqual(h["stats"]["♣"][500]["avg"],1)
        self.assertEqual(h["bank"],20000)

    def test_loss_and_first_after_horizon(self):
        with patch.object(hunter,"choose",return_value=(1,"selected")):
            self.send(1)
            for i in range(2,18):
                self.send(i,"7♠9♦",False)
            self.send(18,eligible=False)
        h = hunter.report(self.db)
        self.assertEqual(h["bank"],19233.17)
        self.assertEqual(h["stats"]["♣"][50]["avg"],17)
        self.assertEqual(h["states"]["loss"],1)
