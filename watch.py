"""Foreground shadow observation. No dispatch, pause, resume or automatic startup."""
import argparse
import json
import sqlite3
import time
from contextlib import closing, nullcontext
from pathlib import Path

import ledger
from cadence import next_poll
from codex_read import inspect_account
from local_io import load
from scheduler import authorization, plan, unique


def decide(cfg, snapshot, now):
    return plan(cfg, snapshot, now)


def _cycle(path, read, db):
    def local(result=None, *, cfg=None):
        return ledger.watch_status(db, time.time(), result, cfg=cfg) if db is not None else result

    try:
        cfg = load(path)["config"]
        pending = local(cfg=cfg)
        if pending:
            return pending, None
        jobs = unique(cfg["jobs"], "id")
        projects = unique(cfg.get("projects", []), "project")
        stopped = {j["thread"] for j in jobs.values() if j.get("state") == "manual_stop"}
        if not any(authorization(j, projects.get(j.get("project")), stopped, True, time.time())
                   is None for j in jobs.values()):
            return local(dict(decision="IDLE", reason="no authorized work")), None
        snap = read()

        def inputs():
            # A user can stop work while the server is paging or SQLite is busy.
            latest = load(path)["config"]
            if latest != cfg:
                raise ValueError("configuration changed during read")
            return latest, snap

        if db is None:
            latest, snap = inputs()
            out = decide(latest, snap, time.time())
            out["ledger"] = "unchecked"
        else:
            out = ledger.evaluate_inputs(db, inputs, time.time, source="watch")
        return out, cfg.get("forecast")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as err:
        return local(dict(decision="HOLD", reason=type(err).__name__)), None


def watch(path, interval, once, read=inspect_account, *, db_path=None):
    last = None
    while True:
        try:
            with closing(ledger.connect(db_path)) if db_path else nullcontext() as db:
                out, forecast = _cycle(path, read, db)
        except (sqlite3.Error, ValueError):
            out, forecast = dict(decision="HOLD", reason="ledger unavailable"), None
        poll = next_poll(interval, time.time(), forecast)
        if forecast:
            out["poll"] = poll
        signature = json.dumps(out, sort_keys=True)
        if last != signature:
            print(signature, flush=True)
            last = signature
        if once:
            return
        time.sleep(poll["seconds"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=300)
    parser.add_argument("--db", type=Path, help="Check reservations and log changes in the shared ledger")
    args = parser.parse_args()
    if args.interval < 60:
        parser.error("minimum interval is 60 seconds")
    try:
        watch(args.path, args.interval, args.once, db_path=args.db)
    except KeyboardInterrupt:
        pass
