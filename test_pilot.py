import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pilot
import codex_read


class Pilot(unittest.TestCase):
    def setUp(self):
        self.case = json.loads(Path("demo.json").read_text())
        self.cfg = self.case["config"]
        self.bucket = {"limitId":"codex","primary":{"windowDurationMins":10080,
                       "resetsAt":999,"usedPercent":88},"secondary":None}
        self.snap = {"observed":100,"accountId":"example","ordinaryUsageAllowed":True,
                     "rateLimitsByLimitId":{"codex":self.bucket}}

    def choose(self):
        return pilot.plan(self.cfg,self.snap,100)

    def test_backfill(self):
        self.assertEqual(self.choose()["segment"], "review-1")
        self.cfg["backfill"] = False
        self.assertEqual(self.choose()["decision"], "WAIT")

    def test_manual_stop(self):
        self.cfg["floor"] = 0
        self.assertEqual(self.choose()["segment"], "compile-1")
        self.assertEqual(self.choose()["effort"], "high")

    def test_denied(self):
        for flag in [False,None,1,"true"]:
            self.snap["ordinaryUsageAllowed"] = flag
            self.assertEqual(self.choose()["decision"],"HOLD")

    def test_stale(self):
        for t in [39,101]:
            self.snap["observed"] = t
            self.assertEqual(self.choose()["decision"],"HOLD")

    def test_account(self):
        self.snap["accountId"] = "another"
        self.assertEqual(self.choose()["decision"],"HOLD")

    def test_two_windows(self):
        self.cfg["windows"]["codex"].append(300)
        self.assertEqual(self.choose()["decision"],"HOLD")
        self.bucket["secondary"] = dict(self.bucket["primary"],windowDurationMins=300,usedPercent=0)
        for job in self.cfg["jobs"]:
            job["cost"]["codex:300"] = 3
        self.bucket["primary"]["usedPercent"] = 100
        self.assertEqual(self.choose()["decision"],"WAIT")
        self.bucket["primary"]["usedPercent"] = 0
        self.assertEqual(self.choose()["segment"],"compile-1")

    def test_eta(self):
        self.bucket["primary"]["resetsAt"] = 100
        self.assertEqual(self.choose()["decision"],"HOLD")

    def test_tab_requires_approval(self):
        self.cfg["jobs"][1].pop("tab_approved")
        self.assertEqual(self.choose()["decision"],"WAIT")

    def test_high_observed_cost(self):
        self.cfg["jobs"][1]["isolated"] = {"codex:10080":[1,2,7]}
        self.assertEqual(self.choose()["decision"],"WAIT")

    def test_pending(self):
        self.cfg["pending"]["codex:10080"] = 3
        self.assertEqual(self.choose()["decision"],"WAIT")

    def test_idle_day(self):
        self.cfg["jobs"] = []
        with patch("subprocess.Popen",side_effect=AssertionError), patch("socket.socket.connect",side_effect=AssertionError):
            for t in range(100,86500,60):
                self.snap["observed"] = t
                self.bucket["primary"]["resetsAt"] = t+100
                self.assertEqual(pilot.plan(self.cfg,self.snap,t)["decision"],"IDLE")

    def test_concurrent_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/"state.db"
            def attempt(_):
                with closing(sqlite3.connect(path)) as db:
                    return pilot.lease(db,self.cfg,self.snap,100)["decision"]
            with ThreadPoolExecutor(4) as pool:
                self.assertEqual(sorted(pool.map(attempt,range(4))),["PROPOSE"]+["RECONCILE"]*3)
            with closing(sqlite3.connect(path)) as db:
                pilot.settle(db,"review-1",101)
                self.assertEqual(pilot.lease(db,self.cfg,self.snap,102)["decision"],"HOLD")
                self.snap["observed"] = 102
                self.assertEqual(pilot.lease(db,self.cfg,self.snap,102)["decision"],"WAIT")

    def test_independent_replay(self):
        out = pilot.replay(self.case)
        self.assertEqual([r["expired_points"] for r in out],[2,8,11,11])
        self.assertTrue(all(r["trace"][2][1]=="HOLD" for r in out))
        self.assertTrue(all(r["completed"]==2 for r in out))

    def test_fake_server(self):
        fake = """
import json,sys
for line in sys.stdin:
    msg=json.loads(line)
    if msg['method']=='initialized': continue
    data={'initialize':{},'thread/list':{'data':[{'id':'private','cwd':'home','preview':'secret'}]},
          'account/rateLimits/read':{'accountId':'secret','credits':{'balance':100}}}[msg['method']]
    print(json.dumps({'id':msg['id'],'result':data}),flush=True)
"""
        r = codex_read.inspect_account([sys.executable,"-u","-c",fake])
        self.assertEqual(len(r["threads"]),1)
        for field in ["secret","private","home","credits"]:
            self.assertNotIn(field,json.dumps(r))
        self.assertIsNone(r["ordinaryUsageAllowed"])


if __name__ == "__main__":
    unittest.main()
