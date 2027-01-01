import json
import random
import unittest
from copy import deepcopy
from pathlib import Path

import scheduler
from local_io import template


WEEK = "codex:10080"


def fixture():
    cfg = json.loads(Path("demo.json").read_text())["config"]
    cfg["projects"] = [dict(project="p", enabled=True, priority=80, effort="low",
                            threads=[j["thread"] for j in cfg["jobs"]])]
    threads = []
    for job in cfg["jobs"]:
        job["project"] = "p"
        threads.append(dict(thread=job["thread"], project="p", status="idle"))
    snap = dict(accountId="example", ordinaryUsageAllowed=True, observed=100,
                threads=threads, truncated=False, rateLimitsByLimitId={"codex": dict(
                    limitId="codex", secondary=None,
                    primary=dict(usedPercent=88, resetsAt=500, windowDurationMins=10080))})
    return cfg, snap


class Scheduling(unittest.TestCase):
    def setUp(self):
        self.cfg, self.snap = fixture()
        self.first, self.tab, self.stopped = self.cfg["jobs"]
        self.bucket = self.snap["rateLimitsByLimitId"]["codex"]
        self.meter = self.bucket["primary"]

    def choose(self):
        return scheduler.plan(self.cfg, self.snap, 100)

    def test_explanation_and_backfill(self):
        choice = self.choose()
        self.assertEqual(choice["shortfalls"], {"compile-1": {WEEK: 3}})
        self.assertEqual(choice["after"], {WEEK: 2})
        self.assertEqual(choice["reason"], "backfill")
        self.assertEqual(choice["excluded"], {"paused": "manual_stop"})
        self.cfg["backfill"] = False
        self.assertEqual(self.choose()["decision"], "WAIT")

    def test_first_tie_wins_and_inherits(self):
        self.meter["usedPercent"] = 0
        self.first.pop("priority")
        self.first.pop("effort")
        self.tab["priority"] = 80
        self.assertEqual(self.choose()["segment"], self.first["id"])
        self.assertEqual(self.choose()["effort"], "low")
        self.cfg["jobs"].reverse()
        self.assertEqual(self.choose()["segment"], self.tab["id"])

    def test_thread_defaults_cannot_expand_project_scope(self):
        project = self.cfg["projects"][0]
        override = dict(priority=99, effort="high", enabled=True)
        project["overrides"] = {self.tab["thread"]: override}
        self.tab.pop("priority")
        self.meter["usedPercent"] = 0
        self.assertEqual(self.choose()["segment"], self.tab["id"])
        self.assertEqual(self.choose()["effort"], "high")
        self.tab["effort"] = "low"
        self.assertEqual(self.choose()["effort"], "low")
        override["enabled"] = False
        self.assertEqual(self.choose()["segment"], self.first["id"])
        override["enabled"] = True
        project["enabled"] = False
        self.assertEqual(self.choose()["decision"], "IDLE")

    def test_missing_boundaries_are_not_runnable(self):
        for key in ("stop", "acceptance"):
            with self.subTest(key=key):
                job = dict(self.first, **{key: "  "})
                cfg = dict(self.cfg, jobs=[job])
                self.assertEqual(scheduler.plan(cfg, self.snap, 100)["decision"], "HOLD")

    def test_manual_stop_precedes_all_segments_for_thread(self):
        self.stopped["thread"] = self.tab["thread"]
        self.assertEqual(self.choose()["excluded"][self.tab["id"]], "manual_stop")
        self.assertEqual(self.choose()["decision"], "WAIT")
        self.snap["threads"][0]["manual_stop"] = True
        self.assertEqual(self.choose()["decision"], "IDLE")

    def test_tab_expiry_revocation_and_scope(self):
        cases = [dict(expires_at=100), dict(approved=False), dict(tab_approved=False),
                 dict(project="another"), dict(state="revoked"), dict(tab_approved=1)]
        for changes in cases:
            with self.subTest(changes=changes):
                job = dict(self.tab, **changes)
                cfg = dict(self.cfg, jobs=[job])
                self.assertEqual(scheduler.plan(cfg, self.snap, 100)["decision"], "IDLE")
        self.tab.pop("expires_at")
        self.assertEqual(self.choose()["decision"], "WAIT")

    def test_project_allowlist(self):
        self.cfg["projects"][0]["threads"] = [self.first["thread"]]
        self.assertEqual(self.choose()["decision"], "WAIT")
        self.cfg["projects"][0]["threads"] = self.tab["thread"]
        self.assertEqual(self.choose()["decision"], "HOLD")

    def test_truncation_or_conflicting_duplicate_is_never_eligible(self):
        for flag in (True, None, 0, "false"):
            self.snap["truncated"] = flag
            self.assertEqual(self.choose()["decision"], "HOLD")
        self.snap["truncated"] = False
        self.snap["threads"].append(dict(self.snap["threads"][1], status="active"))
        self.assertEqual(self.choose()["decision"], "HOLD")
        self.snap["threads"].reverse()
        self.assertEqual(self.choose()["decision"], "HOLD")

    def test_duplicate_segment_or_project_cannot_hide_behind_filter(self):
        self.cfg["jobs"].append(dict(self.tab, approved=False))
        self.assertEqual(self.choose()["decision"], "HOLD")
        self.cfg["jobs"].pop()
        self.cfg["projects"].append(dict(self.cfg["projects"][0], enabled=False))
        self.assertEqual(self.choose()["decision"], "HOLD")

    def test_not_loaded_and_resting_are_not_idle(self):
        for state in ("notLoaded", "resting", "paused", None, "active", "unknown"):
            self.snap["threads"][1]["status"] = state
            self.assertEqual(self.choose()["decision"], "WAIT")
        self.snap["threads"].clear()
        self.assertEqual(self.choose()["decision"], "IDLE")

    def test_running_budget_advice_is_not_dispatch(self):
        self.first["state"] = "running"
        row = self.snap["threads"][0]
        row["status"] = "active"
        result = self.choose()
        self.assertEqual(result["decision"], "WAIT")
        self.assertNotIn("segment", result)
        self.assertEqual(result["checkpoint"]["advice"], "stop_at_checkpoint")
        self.meter["usedPercent"] = 85
        self.assertEqual(self.choose()["checkpoint"]["advice"], "observe")
        self.cfg["pending"][WEEK] = 1
        self.assertEqual(self.choose()["checkpoint"]["advice"], "stop_at_checkpoint")
        self.first["task"] = "t"
        self.assertEqual(self.choose()["decision"], "HOLD")
        row["task"] = "t"
        row["status"] = "notLoaded"
        self.assertEqual(self.choose()["decision"], "HOLD")
        row["status"] = "active"
        self.tab["state"] = "running"
        self.snap["threads"][1]["status"] = "active"
        self.assertEqual(self.choose()["decision"], "HOLD")

    def test_revocation_suppresses_checkpoint_advice(self):
        self.first.update(state="running", approved=False)
        self.snap["threads"][0]["status"] = "active"
        result = self.choose()
        self.assertNotIn("checkpoint", result)
        self.assertEqual(result["excluded"][self.first["id"]], "not_approved")

    def test_live_missing_scope_fails_closed(self):
        self.snap["mode"] = "observe_only"
        self.snap.pop("truncated")
        self.assertEqual(self.choose()["decision"], "HOLD")
        self.snap["truncated"] = False
        self.cfg.pop("projects")
        self.assertEqual(self.choose()["decision"], "IDLE")
        self.snap.pop("threads")
        self.assertEqual(self.choose()["decision"], "HOLD")

    def test_template_contains_no_authorizations(self):
        data = template(self.snap)["config"]
        self.assertEqual(data["jobs"], [])
        self.assertEqual(data["windows"], self.cfg["windows"])
        self.assertFalse(data["projects"][0]["enabled"])
        self.assertEqual(len(data["projects"][0]["threads"]), 3)
        self.assertRaises(ValueError, template, dict(self.snap, truncated=True))

    def test_malformed_evidence(self):
        for bad in (False, None, float("nan"), float("inf"), 10**500, "100", {}, []):
            with self.subTest(bad=bad):
                self.snap["observed"] = bad
                self.assertEqual(self.choose()["decision"], "HOLD")
        self.snap["observed"] = 40
        self.assertEqual(self.choose()["decision"], "PROPOSE")
        self.snap["rateLimitsByLimitId"]["surprise"] = {}
        self.assertEqual(self.choose()["decision"], "HOLD")

    def test_two_windows_never_subsidize_one_another(self):
        self.cfg["windows"]["codex"].append(300)
        self.bucket["secondary"] = dict(self.meter, windowDurationMins=300, usedPercent=91)
        for job in self.cfg["jobs"]:
            job["cost"]["codex:300"] = 3
        decision = self.choose()
        self.assertEqual(decision["decision"], "WAIT")
        self.assertEqual(decision["shortfalls"][self.tab["id"]], {"codex:300": 1})
        self.bucket["secondary"]["usedPercent"] = 0
        self.meter["usedPercent"] = 100
        self.assertEqual(self.choose()["decision"], "WAIT")
        self.meter["usedPercent"] = 0
        self.snap["ordinaryUsageAllowed"] = None
        self.assertEqual(self.choose()["decision"], "HOLD")

    def test_reflected_only_once_and_decimal_equality(self):
        self.cfg["pending"] = {WEEK: dict(points=3, reflected=False)}
        self.assertEqual(self.choose()["decision"], "WAIT")
        self.cfg["pending"][WEEK]["reflected"] = True
        self.assertEqual(self.choose()["free"][WEEK], 5)
        self.cfg["pending"] = {WEEK: 1.9}
        self.tab["cost"][WEEK] = 3.1
        self.assertEqual(self.choose()["after"][WEEK], 0)
        self.cfg["pending"] = {"wrong:300": 5}
        self.assertEqual(self.choose()["decision"], "HOLD")

    def test_risk_only_increases_margin_and_flex_only_releases_explicit_amount(self):
        self.cfg["risk"] = {WEEK: dict(rounding=.5, stop=.5, drift=[0, 1, 3])}
        self.assertEqual(self.choose()["budget"][WEEK]["margin"], 4)
        self.cfg["risk"][WEEK]["drift"] = [0]
        self.assertEqual(self.choose()["budget"][WEEK]["margin"], 2)
        self.cfg["flex"] = {WEEK: dict(hold=4, release=2, within_seconds=60)}
        self.cfg["forecast"] = dict(announcement=105)
        self.assertEqual(self.choose()["decision"], "WAIT")
        self.meter["resetsAt"] = 160
        self.assertEqual(self.choose()["free"][WEEK], 3)
        self.assertEqual(self.choose()["after"][WEEK], 0)
        self.meter["resetsAt"] = 100
        self.assertEqual(self.choose()["decision"], "HOLD")
        self.cfg["flex"][WEEK]["release"] = 5
        self.meter["resetsAt"] = 150
        self.assertEqual(self.choose()["decision"], "HOLD")

    def test_sample_group_and_recent_nearest_rank(self):
        self.tab.update(model="m", work_type="review")
        sample = dict(model="m", effort="low", work_type="review", isolated=True, cost={WEEK: 7})
        self.cfg["samples"] = [dict(sample, isolated=False), dict(sample, model="other"),
                               dict(sample, work_type="build"), dict(sample, effort="medium")]
        self.assertEqual(self.choose()["reserve"][WEEK], 3)
        self.cfg["samples"].append(sample)
        self.assertEqual(self.choose()["decision"], "WAIT")
        self.cfg["samples"].extend([dict(sample, cost={WEEK: 1})] * 50)
        self.assertEqual(self.choose()["reserve"][WEEK], 3)
        self.assertEqual(scheduler.p95([1] * 19 + [99]), 1)
        self.assertEqual(scheduler.p95([1] * 18 + [99]), 99)

    def test_plan_is_pure(self):
        before = deepcopy((self.cfg, self.snap))
        self.assertEqual(self.choose(), self.choose())
        self.assertEqual(before, (self.cfg, self.snap))

    def test_randomized_budget_in_tenths(self):
        """Independent integer arithmetic for the two-window admission boundary."""
        rng = random.Random(20270101)
        cfg = self.cfg
        cfg["windows"]["codex"].append(300)
        short = self.bucket["secondary"] = dict(self.meter, windowDurationMins=300)
        cfg.update(risk={}, flex={})
        for _ in range(20000):
            cfg["floor"] = rng.choice([0, 5, 10, 15])
            cfg["margin"] = rng.randrange(10, 61) / 10
            cfg["backfill"] = rng.choice([True, False])
            free = {}
            for key, win in ((WEEK, self.meter), ("codex:300", short)):
                used = rng.randrange(1001)
                win.update(usedPercent=used/10, resetsAt=rng.choice([101, 1000]))
                pending = rng.randrange(101)
                reflected = rng.choice([True, False])
                cfg["pending"][key] = dict(points=pending/10, reflected=reflected)
                drift = rng.randrange(100)
                cfg["risk"][key] = dict(rounding=.5, stop=.8, drift=[drift/10])
                cfg["flex"][key] = dict(hold=3, release=1.5, within_seconds=60)
                free[key] = (1000 - used - 10*cfg["floor"] - (0 if reflected else pending)
                             - max(round(10*cfg["margin"]), 13+drift)
                             - (15 if win["resetsAt"] == 101 else 30))
                for job in cfg["jobs"]:
                    job["cost"][key] = rng.randint(1, 300)/10
            queue = [self.first, self.tab] if cfg["backfill"] else [self.first]
            expected = next((job["id"] for job in queue
                             if all(round(job["cost"][k]*10) <= v for k, v in free.items())), None)
            result = self.choose()
            self.assertEqual(result["decision"], "PROPOSE" if expected else "WAIT")
            self.assertEqual(result.get("segment"), expected)
            self.assertEqual(result["free"], {k: v/10 for k, v in free.items()})
            self.assertEqual(scheduler.plan(dict(cfg, forecast={"announcement": 105}),
                                            self.snap, 100), result)
