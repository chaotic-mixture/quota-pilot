"""Read-only local shadow watcher. Only prints decisions on changes."""
import argparse
import json
import time
from pathlib import Path

from codex_read import inspect_account
from pilot import plan


def decide(cfg, snapshot, now):
    # A stored thread is not sufficient evidence that the user wants to run it.
    inactive = {t["thread"]: t["project"] for t in snapshot["threads"]
                if t.get("status") in ("idle", "notLoaded") and t.get("thread") and t.get("project")}
    allowed = {p["project"]: p for p in cfg.get("projects", [])
               if p.get("enabled") is True and p.get("project")}
    candidates = []
    for job in cfg["jobs"]:
        project = inactive.get(job["thread"])
        if project not in allowed or job.get("project") != project:
            continue
        defaults = allowed[project]
        candidates.append({"priority": defaults.get("priority", 0),
                           "effort": defaults.get("effort", cfg["effort"]), **job})
    return plan(dict(cfg, jobs=candidates), snapshot, now)


def watch(path, interval, once, read=inspect_account):
    last = None
    while True:
        try:
            cfg = json.loads(path.read_text(encoding="utf-8-sig"))["config"]
            if not cfg.get("jobs") or not cfg.get("projects"):
                out = {"decision":"IDLE"}
            else:
                out = decide(cfg, read(), time.time())
        except Exception as err:
            out = {"decision":"HOLD", "reason":type(err).__name__}
        signature = json.dumps(out, sort_keys=True)
        if last != signature:
            print(signature, flush=True)
            last = signature
        if once:
            return
        time.sleep(interval)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=300)
    args = parser.parse_args()
    if args.interval < 60:
        parser.error("minimum interval is 60 seconds")
    watch(args.path, args.interval, args.once)
