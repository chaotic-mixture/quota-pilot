"""QuotaPilot 0.2: local shadow decisions, reconciliation and offline comparison."""
import argparse
import getpass
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from codex_read import alias, inspect_account
from ledger import bind_legacy, connect, evaluate_inputs, history, lease, settle
from local_io import load, summarize, template
from scheduler import bound, headroom, number, plan
from simulation import compare, replay

# Retain the original public Python entry points as well as the CLI.
__all__ = ["bound", "headroom", "lease", "number", "plan", "replay", "settle"]


def arguments():
    p = argparse.ArgumentParser(description=__doc__)
    commands = p.add_subparsers(dest="command", required=True)
    for name, default in (("demo", "demo.json"), ("compare", "scenarios.json")):
        cmd = commands.add_parser(name, help="replay synthetic events" if name == "demo"
                                  else "compare three policies with and without backfill")
        cmd.add_argument("--file", type=Path, default=Path(__file__).with_name(default))
        cmd.add_argument("--trace", action="store_true", help="include per-event decision details")
    inspect = commands.add_parser("inspect", help="read-only Codex observation")
    inspect.add_argument("--summary", action="store_true", help="omit aliases and usage totals")
    for name, help_text in (
        ("init", "print a disabled queue template from an observation"),
        ("identify", "look up a known thread ID locally without printing the raw ID"),
    ):
        cmd = commands.add_parser(name, help=help_text)
        cmd.add_argument("--snapshot", required=True, type=Path)
    for name, help_text in (
        ("plan", "explain one decision, optionally consulting the ledger"),
        ("reserve", "atomically record one shadow reservation"),
        ("settle", "retire a manually reconciled segment"),
        ("history", "show recent ledger decisions, newest first"),
        ("bind", "confirm the account for an existing 0.1 ledger"),
    ):
        cmd = commands.add_parser(name, help=help_text)
        cmd.add_argument("--db", type=Path, required=name != "plan")
        if name in ("plan", "reserve", "bind"):
            cmd.add_argument("--file", type=Path, required=True, help="local queue JSON")
        if name in ("plan", "reserve"):
            cmd.add_argument("--snapshot", required=True, type=Path)
        elif name == "settle":
            cmd.add_argument("--segment", required=True)
        elif name == "history":
            cmd.add_argument("--limit", type=int, default=20)
    return p.parse_args()


def run(args):
    cmd = args.command
    if cmd == "inspect":
        snap = inspect_account()
        return summarize(snap) if args.summary else snap
    if cmd == "init":
        return template(load(args.snapshot))
    if cmd == "identify":
        snap = load(args.snapshot)
        target = alias(getpass.getpass("Local Codex thread ID: ").strip())
        matches = [row for row in snap["threads"] if target and row.get("thread") == target]
        if len(matches) != 1:
            raise ValueError("thread missing or ambiguous")
        return {key: matches[0][key] for key in ("thread", "project", "status")}
    if cmd in ("demo", "compare"):
        case = load(args.file)
        if cmd == "demo":
            return replay(case, trace=args.trace)
        if "scenarios" in case:
            return {name: compare(dict(case, events=events), trace=args.trace)
                    for name, events in case["scenarios"].items()}
        return compare(case, trace=args.trace)
    if cmd in ("settle", "history", "bind"):
        if not args.db.is_file():
            raise ValueError("existing ledger required")
        with closing(connect(args.db)) as db:
            if cmd == "history":
                return history(db, args.limit)
            if cmd == "bind":
                bind_legacy(db, load(args.file)["config"]["account"], time.time())
                return {"decision": "BOUND"}
            settle(db, args.segment, time.time())
            return {"settled": args.segment}
    def inputs():
        return load(args.file)["config"], load(args.snapshot)

    if args.db is None:
        cfg, snap = inputs()
        return dict(ledger="unchecked", **plan(cfg, snap, time.time()))
    with closing(connect(args.db)) as db:
        return evaluate_inputs(db, inputs, time.time, source=cmd)


def main():
    args = arguments()
    try:
        out = run(args)
        print(json.dumps(out, indent=2, allow_nan=False))
    except (OSError, EOFError, RuntimeError, sqlite3.Error, ValueError, KeyError, TypeError,
            AttributeError, OverflowError, IndexError) as exc:
        # Never print raw RPC replies, file contents, paths or credentials on errors.
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(json.dumps(dict(decision="HOLD", reason=reason)))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
