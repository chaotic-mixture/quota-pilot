import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import codex_read
import ledger
import local_io
import pilot
import scheduler
import watch
from test_scheduling import fixture


class Adapter(unittest.TestCase):
    def test_exact_read_only_calls_account_scope_and_pagination(self):
        fake = """
import json,sys
for line in sys.stdin:
    msg=json.loads(line)
    method=msg['method']
    if method == 'initialized': continue
    if method == 'initialize':
        data = {}
    elif method == 'thread/list':
        p=msg['params']
        assert p['currentAccountOnly'] and p['useStateDbOnly'] and not p['archived']
        assert p['limit']==50
        assert p['cursor']==(None if msg['id']==2 else str(msg['id']-1))
        data={'data':[dict(id=str(msg['id']),projectId='private',cwd='sensitive',
                           status={'type':'idle'},preview='message')],'nextCursor':str(msg['id'])}
    elif method == 'account/rateLimits/read':
        data={'accountId':'real','ordinaryUsageAllowed':True,'credits':{'balance':12}}
    else:
        raise AssertionError(method)
    print(json.dumps({'method':'notification','params':{}}))
    print(json.dumps({'id':msg['id'],'result':data}),flush=True)
"""
        result = codex_read.inspect_account([sys.executable, "-u", "-c", fake])
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["threads"]), 10)
        self.assertEqual(result["threads"][0]["project"], codex_read.alias("private"))
        self.assertEqual(result["mode"], "observe_only")
        self.assertTrue(result["capabilities"]["observe"])
        self.assertEqual(sum(result["capabilities"].values()), 1)
        self.assertNotIn(codex_read.alias("private"), json.dumps(local_io.summarize(result)))
        for value in ("real", "private", "sensitive", "message", "credits"):
            self.assertNotIn(value, json.dumps(result))

    def test_closed_rejected_or_stalled_servers(self):
        for code, error in [
            ("pass", RuntimeError),
            ("import sys;sys.stdin.readline();print('{\"id\":1,\"error\":\"private\"}')", RuntimeError),
            ("import time;time.sleep(10)", TimeoutError),
        ]:
            with self.subTest(code=code), self.assertRaises(error) as raised:
                codex_read.inspect_account([sys.executable, "-u", "-c", code],
                                           timeout=.3 if error == TimeoutError else 3)
            self.assertNotIn("private", str(raised.exception))

    def test_spend_control_is_a_veto_and_credits_are_never_budget(self):
        cfg, snap = fixture()
        bucket = snap["rateLimitsByLimitId"]["codex"]
        bucket.update(spendControlReached=True, credits=dict(balance=9999),
                      individualLimit=dict(limit="unlimited", remainingPercent=100))
        clean = codex_read.project(snap, [], 100)
        self.assertNotIn("9999", json.dumps(clean))
        self.assertNotIn("unlimited", json.dumps(clean))
        snap["rateLimitsByLimitId"] = clean["rateLimitsByLimitId"]
        self.assertEqual(scheduler.plan(cfg, snap, 100)["decision"], "HOLD")


class Interfaces(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / "queue.local.json"
        self.snap_path = Path(d.name) / "snapshot.local.json"
        self.db = Path(d.name) / "state.db"
        self.cfg, self.snap = fixture()
        self.cfg["jobs"][1]["expires_at"] = time.time() + 2000
        self.snap["observed"] = time.time()
        self.snap["rateLimitsByLimitId"]["codex"]["primary"]["resetsAt"] = time.time() + 2000
        self.save()

    def save(self):
        self.path.write_text(json.dumps({"config": self.cfg}), encoding="utf-8-sig")
        self.snap_path.write_text(json.dumps(self.snap), encoding="utf-8")

    def cli(self, *args, code=0):
        process = subprocess.run([sys.executable, "pilot.py", *args], capture_output=True,
                                 text=True, timeout=15)
        self.assertEqual(process.returncode, code, process.stderr)
        self.assertEqual(process.stderr, "")
        return json.loads(process.stdout)

    def observe(self, read):
        with patch("builtins.print") as printer:
            watch.watch(self.path, 300, True, read, db_path=self.db)
        return json.loads(printer.call_args.args[0])

    def test_full_cli_and_pending_before_read(self):
        args = ["--file", self.path, "--snapshot", self.snap_path]
        self.assertFalse(self.cli("init", "--snapshot", self.snap_path)["config"]["projects"][0]["enabled"])
        self.assertEqual(self.cli("plan", *args)["ledger"], "unchecked")
        self.assertFalse(self.db.exists())
        args.extend(["--db", self.db])
        self.assertEqual(self.cli("plan", *args)["decision"], "PROPOSE")
        result = self.cli("reserve", *args)
        self.assertTrue(result["reserved"])
        self.assertEqual(self.cli("reserve", *args)["decision"], "RECONCILE")
        self.assertEqual(self.cli("plan", *args)["decision"], "RECONCILE")
        reader = Mock()
        self.assertEqual(self.observe(reader)["decision"], "RECONCILE")
        reader.assert_not_called()
        self.cli("settle", "--db", self.db, "--segment", result["segment"])
        self.assertEqual(self.cli("plan", *args)["decision"], "HOLD")
        self.snap["observed"] = time.time()
        self.save()
        self.assertEqual(self.cli("plan", *args)["decision"], "WAIT")
        rows = self.cli("history", "--db", self.db, "--limit", "3")
        self.assertEqual([r["source"] for r in rows], ["plan", "plan", "settle"])

    def test_json_error_fails_closed(self):
        for text in ('{"config":{},"config":{}}', '{"config":NaN}', 'not-json'):
            self.path.write_text(text, encoding="utf-8")
            response = self.cli("plan", "--file", self.path, "--snapshot", self.snap_path, code=1)
            self.assertEqual(response["decision"], "HOLD")
            self.assertNotIn(str(self.path), json.dumps(response))

    def test_identify_locally_and_read_windows_utf16(self):
        self.snap["threads"][0]["thread"] = codex_read.alias("raw-id")
        self.snap["threads"][0]["preview"] = "private text"
        self.snap_path.write_text(json.dumps(self.snap), encoding="utf-16")
        args = Mock(command="identify", snapshot=self.snap_path)
        with patch("getpass.getpass", return_value="raw-id"):
            out = pilot.run(args)
        self.assertEqual(out["project"], "p")
        self.assertNotIn("raw-id", json.dumps(out))
        self.assertNotIn("private", json.dumps(out))
        with patch("getpass.getpass", return_value="unknown"):
            self.assertRaises(ValueError, pilot.run, args)

    def test_no_read_when_stopped_or_disabled(self):
        reader = Mock()
        self.cfg["projects"][0]["enabled"] = False
        self.save()
        self.assertEqual(self.observe(reader)["decision"], "IDLE")
        self.cfg["projects"][0]["enabled"] = True
        for job in self.cfg["jobs"]:
            job["state"] = "manual_stop"
        self.save()
        self.assertEqual(self.observe(reader)["decision"], "IDLE")
        reader.assert_not_called()

    def test_changed_config_during_read(self):
        def read():
            self.cfg["jobs"][1]["approved"] = False
            self.save()
            return self.snap
        self.assertEqual(self.observe(read)["decision"], "HOLD")
        self.assertEqual(self.observe(lambda: self.snap)["decision"], "WAIT")

    def test_disconnect_then_recovery_without_repeating_unchanged_output(self):
        reader = Mock(side_effect=[OSError("private"), self.snap, self.snap])
        with patch("watch.time.sleep", side_effect=[None, None, KeyboardInterrupt]), \
             patch("builtins.print") as printer, self.assertRaises(KeyboardInterrupt):
            watch.watch(self.path, 300, False, reader, db_path=self.db)
        self.assertEqual([json.loads(c.args[0])["decision"] for c in printer.call_args_list],
                         ["HOLD", "PROPOSE"])
        with closing(sqlite3.connect(self.db)) as db:
            rows = ledger.history(db)
            self.assertEqual(len(rows), 2)
            self.assertNotIn("private", json.dumps(rows))

    def test_unavailable_ledger_is_not_bypassed(self):
        self.db.write_bytes(b"invalid sqlite database")
        reader = Mock()
        self.assertEqual(self.observe(reader)["decision"], "HOLD")
        reader.assert_not_called()

    def test_pending_survives_missing_snapshot_file_and_no_memory_ledger(self):
        args = ["--file", self.path, "--snapshot", self.snap_path, "--db"]
        self.assertEqual(self.cli("reserve", *args, ":memory:", code=1)["decision"], "HOLD")
        self.assertEqual(self.cli("reserve", *args, self.db)["decision"], "PROPOSE")
        self.snap_path.write_text("{", encoding="utf8")
        self.assertEqual(self.cli("plan", *args, self.db)["decision"], "RECONCILE")

    def test_no_server_reads_when_all_settled(self):
        self.cfg["jobs"] = [self.cfg["jobs"][1]]
        self.save()
        with closing(sqlite3.connect(self.db)) as db:
            result = ledger.lease(db, self.cfg, self.snap, time.time())
            ledger.settle(db, result["segment"], time.time())
        reader = Mock()
        self.assertEqual(self.observe(reader)["reason"], "all segments settled")
        reader.assert_not_called()
