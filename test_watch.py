from pathlib import Path
import json
import unittest
from unittest.mock import Mock, patch
from watch import decide, watch


class Discovery(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads(Path("demo.json").read_text())["config"]
        self.cfg["jobs"] = [dict(self.cfg["jobs"][0],project="repo")]
        self.cfg["jobs"][0].pop("priority")
        self.cfg["jobs"][0].pop("effort")
        self.cfg["projects"] = [dict(project="repo",priority=99,enabled=True,effort="low")]
        self.s = dict(accountId="example",ordinaryUsageAllowed=True, observed=95,
                      threads=[dict(project="repo",thread="project-a",status="idle")],
                      rateLimitsByLimitId={"codex":dict(limitId="codex",primary=dict(
                          windowDurationMins=10080,usedPercent=5,resetsAt=500), secondary=None)})

    def test_inherit(self):
        self.assertEqual(decide(self.cfg,self.s,100)["effort"],"low")

    def test_busy_or_unknown(self):
        for state in ["active","resting",None]:
            self.s["threads"][0]["status"] = state
            self.assertEqual(decide(self.cfg,self.s,100)["decision"],"IDLE")

    def test_wrong_project(self):
        self.s["threads"][0]["project"] = "different"
        self.assertEqual(decide(self.cfg,self.s,100)["decision"],"IDLE")

    def test_empty_queue_never_reads_server(self):
        read = Mock()
        with patch("builtins.print") as printer:
            watch(Path("demo.json"), 60, True, read)
        read.assert_not_called()
        self.assertIn("IDLE",printer.call_args.args[0])
