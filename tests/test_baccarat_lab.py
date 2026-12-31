from unittest.mock import patch
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from baccarat.engine import ingest, initialize, parse
from baccarat.models import predict, NAMES
from baccarat.replay import replay
from baccarat.report import snapshot
from web_server import create_app


def post(n, player="7♣️8♠️", banker="K♠️9♥️"):
    return f"#N{(n-1)%1440+1}. ✅8({player}) - 9({banker}) (ID: {n})"


class LabTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"test.sqlite"
        initialize(self.path)
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)

    def send(self, n, player="7♣8♠", eligible=True):
        return ingest(self.db, post(n, player), n*60, n, eligible)

    def original(self):
        return snapshot(self.path)["rows"][0]

    def test_parser_keeps_low_cards_in_both_hands(self):
        g = parse(post(1,"2♣6♠","3♥4♦"))
        self.assertEqual(g["original"], "♠")
        self.assertEqual(g["suits"], "♣♠")
        self.assertIsNone(parse(post(1, "7♣?8♠")))
        self.assertIsNone(parse(post(1).replace("✅","")))
        self.assertIsNone(parse(post(1)+" #X")["original"])

    def test_no_future_labels_and_banker_does_not_win(self):
        self.send(1)
        self.assertIsNone(self.original()["d0"])
        self.send(16,"8♦9♣",False)
        self.assertEqual(self.original()["profit"], -25)
        self.send(17,"2♠3♣",False)
        r = self.original()
        self.assertEqual((r["profit"],r["missed"],r["dd"]), (20,0,25))
        self.assertEqual((r["d0"],r["series"],r["flat"]), (0,100,-100))
        self.assertEqual(r["wins"], [0,1,0,0])
        self.assertEqual(r["roi"],26.67)

    def test_all_four_losses(self):
        self.send(1)
        for n in range(16,20):
            self.send(n, "A♥K♣", False)
        r = self.original()
        self.assertEqual((r["loss"],r["profit"],r["roi"]), (1,-375,-100))
        self.assertEqual(r["bank"],19625)

    def test_gap_preserves_cost_without_fake_loss(self):
        self.send(1)
        self.send(16, "7♥8♦", False)
        self.send(18,eligible=False)
        r = self.original()
        self.assertEqual((r["gap"],r["loss"],r["profit"]), (1,0,-25))
        self.assertIsNone(r["series"])
        self.assertEqual(self.send(17),"late")

    def test_restart_cycle_duplicate(self):
        self.send(1426)
        self.db.close()
        initialize(self.path)
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.send(1441,eligible=False)
        self.assertEqual(self.send(1441),"duplicate")
        self.assertEqual(self.original()["wins"],[1,0,0,0])
        self.assertEqual(snapshot(self.path)["recent"][0]["target"],1)

    def test_night_and_outage(self):
        self.send(1,eligible=False)
        self.assertEqual(self.original()["open"],0)
        self.send(2)
        self.send(1457,eligible=False)
        self.assertEqual(self.original()["gap"],1)

    def test_learning_and_reproducibility(self):
        history = {i:"♠♣" for i in range(100)}
        a = predict(history, "♣",{},99)
        self.assertEqual(a,predict(history, "♣",{},99))
        self.assertEqual(set(a[0]),set(NAMES)-{"Full Parser","SIX PLAYER","SIX DEALER"})
        self.assertEqual(a[0]["Machine Learning"] in "♠♣",True)
        self.assertEqual(a[0]["Mirror"],"♥")
        self.assertNotIn("Machine Learning",predict({1:"♣♦"},"♦",{},1)[0])

    def test_overlap_and_immutable_picks(self):
        self.send(1)
        self.send(2)
        self.send(3,eligible=False)  # finalize provisional picks
        query = "SELECT source,method,suit FROM signals ORDER BY source,method"
        picks = self.db.execute(query).fetchall()
        self.send(16,"8♦9♣",False)
        self.send(17,eligible=False)
        self.assertEqual(self.db.execute(query).fetchall(),picks)
        self.assertEqual(self.original()["wins"],[1,1,0,0])
        self.assertEqual(self.original()["profit"],42.5)

    def test_offline_replay_is_separate(self):
        lines = [json.dumps(dict(text=post(i),date=i*60,eligible=i==1,message_id=i))
                 for i in range(1,17)]
        result = replay(lines,self.path.with_name("offline.sqlite"))
        self.assertEqual(result["rows"][0]["n"],1)
        self.assertEqual(snapshot(self.path)["total"],0)
        with self.assertRaises(FileExistsError):
            replay(lines,self.path)

    def test_web(self):
        self.send(1)
        client = create_app(self.path).test_client()
        with client.get("/") as home:
            self.assertIn(b"Baccarat Intelligence", home.data)
        for url in ("/","/index.html","/health","/lab","/lab/"):
            with client.get(url) as res:
                self.assertEqual(res.status_code,200)
        for url in ("/katya.html","/config.py","/bank_bas.json","/baccarat_lab.sqlite3","/.git/config"):
            self.assertEqual(client.get(url).status_code,404)
        self.assertEqual(client.get("/lab/data?model=wrong").status_code,400)
        for model in NAMES:
            data = client.get("/lab/data",query_string={"model":model}).get_json()
            self.assertEqual(data["recent"],[])
            self.assertEqual(data["total"],1)
            self.assertNotIn("suit",data["rows"][0])

    def test_six_independent_hands(self):
        from baccarat.models import six_picks
        for suit, expected in zip("♠♦♣♥", "♦♠♥♣"):
            for hand in ("6"+suit+"10♣", "10♥6"+suit, "A♦K♣6"+suit):
                self.assertEqual(dict(six_picks(dict(player=hand, banker="6♠6♠"))),
                                 {"SIX PLAYER":expected})
        self.assertEqual(dict(six_picks(dict(player="6♦6♣6♥", banker="6♦K♣"))),
                         {"SIX DEALER":"♠"})

    def test_six_r_and_dealer(self):
        self.send(1213,"2♣3♣K♣",False)
        text = "#N1214 0 (6♠️4♣️) - ✅8 (9♥️9♥️) #П2 #T8 #R (ID: 782732610)"
        self.assertEqual(ingest(self.db,text,1214*60,1214),"ok")
        self.send(1215,"2♣3♣K♣",False)
        self.send(1229,"A♥2♣",False)
        self.send(1230,"K♦K♦9♠",False)
        self.assertEqual(snapshot(self.path,"SIX PLAYER")["recent"],[])
        self.send(1425,"2♣3♣K♣",False)
        ingest(self.db,post(1426,"6♠6♦","K♥6♣"),1426*60,1426)
        initialize(self.path)
        self.send(1427,"2♣3♣K♣",False)
        self.send(1441,"A♣2♣",False)
        self.send(1442,"A♥2♣",False)
        item = snapshot(self.path,"SIX DEALER")["recent"][0]
        self.assertEqual((item["hand"],item["target"],item["step"],item["state"]),
                         ("K♥6♣",1,1,"win"))
        self.assertEqual(len(snapshot(self.path,"SIX PLAYER")["recent"]),0)

    def test_six_publish_and_reopen(self):
        from baccarat.publication import choices
        self.send(1)
        self.send(16,"6♠6♣2♣")
        before = self.original()
        initialize(self.path)
        self.assertEqual(before,self.original())
        self.send(17,"6♠K♥A♣")
        self.send(18,"2♣3♣K♣",False)
        self.send(32,"A♦K♥2♣")
        self.send(33,"6♠K♥A♣")
        self.send(34,"2♣3♣K♣",False)
        self.assertIn("SIX PLAYER",str(choices(self.db,48)))

    def test_double_restart_stop(self):
        for start in (1,21,41):
            self.send(start)
            for i in range(start+15,start+19):
                self.send(i,"A♥K♣",False)
            initialize(self.path)
        amounts = [v/100 for v, in self.db.execute(
            "SELECT stake FROM bets WHERE method='Original' ORDER BY seq")]
        self.assertEqual(amounts,[25,50,100,200,400,800,1600,3200,0,0,0,0])
        self.assertEqual(self.original()["stopped"],"losses")
        self.assertEqual(self.original()["bank"],13625)

    def test_double_reset_after_hit(self):
        self.send(1)
        for i in range(16,20):
            self.send(i,"A♥K♣",False)
        self.send(21)
        self.send(36,"A♠K♣",False)
        self.assertEqual(self.original()["profit"],-15)
        self.assertEqual(self.original()["nextStake"],25)

    def test_shared_funds(self):
        from baccarat import progression
        with patch.object(progression,"START_BALANCE",90):
            self.send(1)
            self.send(2)
            self.send(16,"A♥K♣",False)
            self.send(17,"A♥K♣",False)
            self.assertEqual(self.original()["profit"],-75)
            self.assertEqual(self.original()["stopped"],"funds")
