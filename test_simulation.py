import json
import unittest
from copy import deepcopy
from pathlib import Path

from cadence import conditional_frequency, next_poll
from simulation import compare, replay, simulate
from test_scheduling import WEEK


class Polling(unittest.TestCase):
    def test_conditional_risk_set(self):
        day = 86400
        stats = conditional_frequency([day, 2*day] + [3*day]*12 + [4*day]*28, 2*day, day)
        self.assertEqual(stats, {"at_risk": 40, "hits": 12, "frequency": .3})
        self.assertIsNone(conditional_frequency([day], day, day)["frequency"])

    def test_forecasts_are_optional_and_never_change_the_minimum(self):
        self.assertEqual(next_poll(300, 500)["seconds"], 300)
        self.assertEqual(next_poll(300, 500, {"announcement": 550})["seconds"], 60)
        self.assertEqual(next_poll(300, 500, {"announcement": 499})["seconds"], 300)
        forecast = dict(last_reset=100, intervals=[401, 600], horizon=1, threshold=.5)
        self.assertEqual(next_poll(300, 500, forecast)["seconds"], 60)
        self.assertEqual(next_poll(300, 500, dict(forecast, threshold=.6))["seconds"], 300)
        self.assertEqual(next_poll(300, 500, dict(forecast, last_reset=600))["seconds"], 300)
        self.assertEqual(next_poll(60, 500, forecast)["seconds"], 60)


class Simulations(unittest.TestCase):
    def setUp(self):
        self.demo = json.loads(Path("demo.json").read_text())
        self.suite = json.loads(Path("scenarios.json").read_text())

    def test_all_scenarios_independent_and_same_initial_information(self):
        before = deepcopy(self.suite)
        for name, events in self.suite["scenarios"].items():
            with self.subTest(name=name):
                rows = compare(dict(self.suite, events=events), trace=True)
                self.assertEqual(len(rows), 6)
                self.assertEqual([r["floor_breaches"] for r in rows], [1, 1, 0, 0, 0, 0])
                self.assertEqual([r["expired_points"] for r in rows], [6, 6, 17, 14, 17, 14])
                self.assertEqual([r["high_rate"] for r in rows], [1] * 6)
                self.assertEqual(rows[2]["steps"][0]["decision"], "WAIT")
                self.assertEqual(rows[3]["steps"][0]["segment"], "review")
                for dynamic, forecast in zip(rows[2:4], rows[4:]):
                    self.assertGreater(forecast["polls"], dynamic["polls"])
                    self.assertEqual(dynamic["steps"][0]["decision"],
                                     forecast["steps"][0]["decision"])
                    self.assertEqual(dynamic["steps"][0]["budget"], forecast["steps"][0]["budget"])
                if name == "early":
                    self.assertEqual(rows[4]["steps"][2]["decision"], "HOLD")
                    self.assertEqual(rows[4]["steps"][3]["segment"], "build")
                if name == "delayed":
                    self.assertEqual(rows[0]["steps"][5]["decision"], "HOLD")
                    self.assertEqual(rows[0]["steps"][8]["decision"], "RECONCILE")
        self.assertEqual(self.suite, before)

    def test_future_events_do_not_influence_current_decision(self):
        case = dict(self.suite, events=self.suite["scenarios"]["delayed"])
        altered = dict(case, events=case["events"][:2] + [dict(at=100120, reset=100)])
        a = simulate(case, case["config"], timed=True, trace=True)
        b = simulate(altered, altered["config"], timed=True, trace=True)
        self.assertEqual(a["steps"][:2], b["steps"][:2])

    def test_reset_of_short_window_does_not_reset_week(self):
        case = self.demo
        cfg = case["config"]
        cfg["windows"]["codex"].append(300)
        case["initial"] = {WEEK: 7, "codex:300": 1}
        case["events"] = [dict(reset={"codex:300": 100}, allowed=True), dict(allowed=True)]
        for j in cfg["jobs"]:
            j["cost"]["codex:300"] = 1
        row = simulate(case, cfg, trace=True)
        self.assertEqual(row["completed"], 0)
        self.assertEqual(row["expired_points"], {WEEK: 0, "codex:300": 1})
        self.assertEqual(row["steps"][-1]["decision"], "WAIT")

    def test_cost_miss_and_checkpoint_loss(self):
        self.demo["actual"]["compile-1"] = 15
        self.demo["events"] = [dict(lost_checkpoint=True, allowed=True)]
        row = replay(self.demo)[0]
        self.assertEqual(row["floor_breaches"], 1)
        self.assertEqual(row["overrun_points"], 3)
        self.assertEqual(row["checkpoint_losses"], 1)
        self.assertEqual(row["completed"], 0)

    def test_stale_and_unavailable_never_allow(self):
        cfg = self.demo["config"]
        case = dict(self.demo, events=[dict(age=61, allowed=True), dict(age=-1, allowed=True),
                                       dict(truncated=True, allowed=True), dict(reset=100),
                                       dict(allowed=None), dict(allowed=False)])
        out = simulate(case, cfg)
        self.assertTrue(all(r[1] == "HOLD" for r in out["trace"]))
        self.assertEqual(out["expired_points"], 12)

    def test_crash_reconciliation_and_fresh_sample(self):
        self.demo["events"] = [
            dict(unsettled=True, allowed=True), dict(restart=True, reset=100, allowed=True),
            dict(settle=True, allowed=True), dict(allowed=True),
        ]
        result = simulate(self.demo, self.demo["config"])
        self.assertEqual([r[1] for r in result["trace"]],
                         ["PROPOSE", "RECONCILE", "HOLD", "PROPOSE"])
        self.assertEqual(result["completed"], 2)

    def test_no_credit_for_unsettled_work_and_external_breaches_are_separate(self):
        self.demo["events"] = [dict(allowed=True, unsettled=True), dict(external=5)]
        result = simulate(self.demo, self.demo["config"])
        self.assertTrue(result["unresolved"])
        self.assertEqual(result["completed"], 0)
        self.assertEqual(result["external_floor_breaches"], 1)
        self.assertEqual(result["floor_breaches"], 0)

    def test_pause_and_manual_stop_on_restart(self):
        case = json.loads(Path("examples/resume.json").read_text())
        cfg = case["config"]
        rows = simulate(case, cfg, trace=True)["steps"]
        self.assertEqual(rows[0]["checkpoint"]["windows"], [WEEK])
        self.assertEqual(rows[0]["checkpoint"]["advice"], "stop_at_checkpoint")
        self.assertEqual(rows[4]["reason"], "verified_resume")
        case["events"][2]["manual_stop"] = "continued"
        rows = simulate(case, cfg, trace=True)["steps"]
        self.assertEqual(rows[4]["segment"], "fresh")
        self.assertEqual(rows[4]["excluded"]["continued"], "manual_stop")

    def test_unattributed_drift_is_a_buffer_not_job_cost(self):
        cfg = self.demo["config"]
        cfg["risk"] = {WEEK: dict(rounding=1, stop=1, drift=[])}
        self.demo["events"] = [dict(observed_drift={WEEK: 5}, allowed=True),
                               dict(reset=100, allowed=True)]
        result = simulate(self.demo, cfg, trace=True)
        self.assertEqual(result["steps"][0]["decision"], "WAIT")
        self.assertEqual(result["steps"][1]["budget"][WEEK]["margin"], 7)
        self.assertEqual(result["steps"][1]["reserve"][WEEK], 8)

    def test_failed_or_wrong_pause_cannot_create_a_resume(self):
        for change in [dict(ok=False), dict(window="codex:300"), dict(controller="other")]:
            with self.subTest(change=change):
                case = json.loads(Path("examples/resume.json").read_text())
                case["events"][1]["pause"].update(change)
                result = simulate(case, case["config"], trace=True)
                self.assertEqual(result["completed"], 0)
                self.assertEqual(result["steps"][4]["decision"], "HOLD")
