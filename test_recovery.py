import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import ledger
from test_scheduling import fixture, WEEK


def pause_fixture():
    cfg, snap = fixture()
    job = cfg["jobs"][1]
    job.update(task="task-1", state="pilot_paused", priority=1)
    thread = snap["threads"][1]
    thread.update(task="task-1", status="paused", pause_receipt="r1")
    snap["rateLimitsByLimitId"]["codex"]["primary"]["usedPercent"] = 0
    proof = dict(ok=True, controller="quota_pilot", prior_state="active", reason="quota",
                 account="example", segment=job["id"], thread=job["thread"], project="p",
                 task="task-1", receipt="r1", window=WEEK, checkpoint="ck-1", paused_at=99)
    return cfg, snap, proof


def request_stop(db, cfg, snap):
    active_cfg, active = deepcopy((cfg, snap))
    active_cfg["jobs"][1]["state"] = "running"
    active["observed"] = 98
    active["threads"][1]["status"] = "active"
    active["rateLimitsByLimitId"]["codex"]["primary"]["usedPercent"] = 98
    result = ledger.lease(db, active_cfg, active, 98)
    if result["checkpoint"]["advice"] != "stop_at_checkpoint":
        raise AssertionError(result)
    return active_cfg["jobs"][1]


def confirm_pause(db, cfg, snap, proof):
    running = request_stop(db, cfg, snap)
    ledger.record_pause(db, cfg, running, snap["threads"][1], proof, 100)


class Recovery(unittest.TestCase):
    def setUp(self):
        self.cfg, self.snap = fixture()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "shadow.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)

    def test_two_processes_exit_then_reconcile(self):
        worker = """
import json, os, sqlite3, sys, ledger
cfg,snap=json.loads(sys.stdin.readline())
with sqlite3.connect(sys.argv[1]) as db:
    result=ledger.lease(db,cfg,snap,100)
print(result['decision'],flush=True)
os._exit(0)
"""
        procs = [subprocess.Popen([sys.executable, "-c", worker, str(self.path)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True) for _ in range(2)]
        try:
            for proc in procs:
                proc.stdin.write(json.dumps([self.cfg, self.snap]) + "\n")
                proc.stdin.flush()
            results = [proc.communicate(timeout=20)[0].strip() for proc in procs]
            self.assertEqual(sorted(results), ["PROPOSE", "RECONCILE"])
            self.assertTrue(all(p.returncode == 0 for p in procs))
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        result = ledger.evaluate(self.db, {}, None, 101)
        self.assertEqual(result["outstanding"], ["review-1"])
        self.assertEqual(result["decision"], "RECONCILE")
        self.assertRaises(ValueError, ledger.settle, self.db, "review-1", 99)
        self.assertRaises(ValueError, ledger.settle, self.db, "wrong", 101)
        ledger.settle(self.db, "review-1", 101)
        self.assertRaises(ValueError, ledger.settle, self.db, "review-1", 102)
        self.snap["observed"] = 102
        self.assertEqual(ledger.lease(self.db, self.cfg, self.snap, 102)["decision"], "WAIT")

    def test_after_settlement_invalid_samples_hold(self):
        ledger.lease(self.db, self.cfg, self.snap, 100)
        ledger.settle(self.db, "review-1", 101)
        for stamp in (None, "102", False, {}, 101, 100, 104):
            with self.subTest(stamp=stamp):
                snap = dict(self.snap, observed=stamp)
                self.assertEqual(ledger.lease(self.db, self.cfg, snap, 102)["decision"], "HOLD")
        self.assertEqual(ledger.lease(self.db, self.cfg, None, 102)["decision"], "HOLD")

    def test_time_rechecked_after_lock(self):
        decision = ledger.lease(self.db, self.cfg, self.snap, lambda: 161)
        self.assertEqual(decision["decision"], "HOLD")
        self.assertEqual(self.db.execute("SELECT count(*) FROM leases").fetchone()[0], 0)

    def test_input_read_happens_inside_transaction(self):
        def load_queue():
            self.assertTrue(self.db.in_transaction)
            self.cfg["jobs"][1]["approved"] = False
            return self.cfg, self.snap
        result = ledger.evaluate_inputs(self.db, load_queue, 101, source="reserve")
        self.assertEqual(result["decision"], "WAIT")
        self.assertFalse(self.db.in_transaction)

    def test_valid_plan_binds_account_before_first_reservation(self):
        ledger.evaluate(self.db, self.cfg, self.snap, 100)
        result = ledger.lease(self.db, dict(self.cfg, account="other"),
                              dict(self.snap, accountId="other"), 101)
        self.assertEqual(result["reason"], "wrong ledger account")

    def test_account_bound_even_if_new_config_and_snapshot_match(self):
        ledger.lease(self.db, self.cfg, self.snap, 100)
        ledger.settle(self.db, "review-1", 101)
        cfg = dict(self.cfg, account="other")
        result = ledger.lease(self.db, cfg, dict(self.snap, accountId="other", observed=102), 102)
        self.assertEqual(result["reason"], "wrong ledger account")

    def test_legacy_requires_explicit_binding(self):
        with self.db:
            self.db.execute("CREATE TABLE leases(id TEXT PRIMARY KEY, status TEXT, stamp REAL)")
            self.db.execute("INSERT INTO leases VALUES('review-1','done',98)")
        self.assertEqual(ledger.lease(self.db, self.cfg, self.snap, 100)["decision"], "HOLD")
        ledger.bind_legacy(self.db, "example", 100)
        self.assertEqual(ledger.lease(self.db, self.cfg, self.snap, 100)["decision"], "WAIT")
        self.assertRaises(ValueError, ledger.bind_legacy, self.db, "other", 101)

    def test_watch_deduplicates_and_never_reserves(self):
        for now in (100, 101):
            ledger.evaluate(self.db, self.cfg, self.snap, now, source="watch")
        self.assertEqual(len(ledger.history(self.db)), 1)
        self.assertIn("budget", ledger.history(self.db)[0]["result"])
        self.assertNotIn("List findings", json.dumps(ledger.history(self.db)))
        self.assertEqual(ledger.lease(self.db, self.cfg, self.snap, 102)["decision"], "PROPOSE")
        self.assertEqual(ledger.watch_status(self.db, 102)["decision"], "RECONCILE")
        self.assertEqual(len(ledger.history(self.db, 2)), 2)

    def test_audit_failure_rolls_back_reservation(self):
        ledger.evaluate(self.db, self.cfg, self.snap, 100)
        self.db.execute("CREATE TRIGGER fail BEFORE INSERT ON events "
                        "BEGIN SELECT RAISE(ABORT,'test failure'); END")
        self.assertRaises(sqlite3.IntegrityError, ledger.lease, self.db, self.cfg, self.snap, 100)
        self.assertEqual(self.db.execute("SELECT count(*) FROM leases").fetchone()[0], 0)

    def test_receipt_survives_restart_and_outranks_new_work(self):
        cfg, snap, proof = pause_fixture()
        self.assertEqual(ledger.evaluate(self.db, cfg, snap, 100)["segment"], "compile-1")
        confirm_pause(self.db, cfg, snap, proof)
        self.db.close()
        with closing(sqlite3.connect(self.path)) as db:
            result = ledger.lease(db, cfg, snap, 101)
            self.assertEqual(result["reason"], "verified_resume")
            self.assertEqual(result["segment"], "review-1")
            self.assertEqual(ledger.lease(db, cfg, snap, 102)["decision"], "RECONCILE")
            ledger.settle(db, "review-1", 103)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pauses").fetchone()[0], 0)
            self.assertNotIn("ck-1", json.dumps(ledger.history(db)))

    def test_not_proof_of_pause(self):
        cfg, snap, proof = pause_fixture()
        job, thread = dict(cfg["jobs"][1], state="running"), snap["threads"][1]
        self.assertRaises(ValueError, ledger.record_pause, self.db, cfg, job, thread, proof, 100)
        request_stop(self.db, cfg, snap)
        for change in [dict(ok=False), dict(controller="external"), dict(prior_state="resting"),
                       dict(reason="user"), dict(receipt="another"), dict(window="codex:300"),
                       dict(account="unknown"), dict(task="different"), dict(paused_at=110),
                       dict(paused_at=97)]:
            with self.subTest(change=change):
                self.assertRaises(ValueError, ledger.record_pause, self.db, cfg, job, thread,
                                  dict(proof, **change), 100)
        for state in ("resting", "active", "notLoaded", None):
            self.assertRaises(ValueError, ledger.record_pause, self.db, cfg, job,
                              dict(thread, status=state), proof, 100)

    def test_revoked_receipt_cannot_be_reused(self):
        for key, value in [("state", "manual_stop"), ("approved", False), ("tab_approved", False),
                           ("expires_at", 100), ("project", "other"), ("task", "different")]:
            with self.subTest(key=key), closing(sqlite3.connect(":memory:")) as db:
                cfg, snap, proof = pause_fixture()
                job = cfg["jobs"][1]
                confirm_pause(db, cfg, snap, proof)
                previous = job[key]
                job[key] = value
                ledger.evaluate(db, cfg, dict(snap, ordinaryUsageAllowed=False), 100)
                job[key] = previous
                self.assertEqual(ledger.evaluate(db, cfg, snap, 101)["segment"], "compile-1")
                self.assertIn("INVALIDATED", [e["result"]["decision"] for e in ledger.history(db)])

    def test_only_fresh_still_paused_matching_task(self):
        cfg, snap, proof = pause_fixture()
        confirm_pause(self.db, cfg, snap, proof)
        for state in ("notLoaded", "resting", None):
            snap["threads"][1]["status"] = state
            self.assertEqual(ledger.evaluate(self.db, cfg, snap, 100)["segment"], "compile-1")
        snap["threads"][1]["status"] = "paused"
        self.assertEqual(ledger.evaluate(self.db, cfg, dict(snap, mode="observe_only"),
                                         100)["segment"], "compile-1")
        snap["threads"][1]["pause_receipt"] = "newer"
        self.assertEqual(ledger.evaluate(self.db, cfg, snap, 100)["segment"], "compile-1")
        snap["threads"][1]["pause_receipt"] = "r1"
        self.assertEqual(ledger.evaluate(self.db, cfg, snap, 100)["segment"], "compile-1")
