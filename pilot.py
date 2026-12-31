"""QuotaPilot: read-only planning and durable, single-flight shadow leases."""
import argparse
import json
import math
import sqlite3
import time
from pathlib import Path


def number(x, low=0, high=100):
    if type(x) not in (int, float) or not math.isfinite(x) or not low <= x <= high:
        raise ValueError("invalid numeric input")
    return x


def bound(job, window):
    """Nearest-rank p95 from trusted, isolated observations only."""
    base = number(job["cost"][window], 0.001)
    history = [number(v, 0.001) for v in job.get("isolated", {}).get(window, [])[-50:]]
    if not history:
        return base
    rank = math.ceil(.95 * len(history))
    return max(base, sorted(history)[rank - 1])


def headroom(cfg, snap, now):
    if not cfg.get("account") or snap.get("accountId") != cfg["account"]:
        raise ValueError("account mismatch")
    if snap.get("ordinaryUsageAllowed") is not True:
        raise ValueError("included usage unavailable")
    number(now - number(snap["observed"], 1, 1e11), 0, 60)
    if type(cfg["floor"]) is not int or cfg["floor"] not in (0, 5, 10, 15):
        raise ValueError("invalid floor")
    if not cfg["windows"]:
        raise ValueError("no windows configured")
    free = {}
    for bucket, durations in cfg["windows"].items():
        data = snap["rateLimitsByLimitId"][bucket]
        if data.get("limitId") != bucket or data.get("rateLimitReachedType") is not None:
            raise ValueError("bucket mismatch or limit reached")
        seen = set()
        for field in ("primary", "secondary"):
            w = data[field]
            if w is None:
                continue
            mins = w["windowDurationMins"]
            if type(mins) is not int or mins <= 0 or mins in seen:
                raise ValueError("ambiguous window")
            seen.add(mins)
            if number(w["resetsAt"], 1, 1e11) <= now:
                raise ValueError("refresh after reset time")
            k = f"{bucket}:{mins}"
            free[k] = (100 - number(w["usedPercent"]) - cfg["floor"]
                       - number(cfg["margin"], 1) - number(cfg["pending"].get(k, 0)))
        if not seen or sorted(seen) != sorted(durations):
            raise ValueError("window set changed")
    return free


def plan(cfg, snap, now, finished=()):
    try:
        free = headroom(cfg, snap, now)
        jobs = cfg["jobs"]
        ids = [j["id"] for j in jobs]
        if len(set(ids)) != len(ids) or not all(type(i) is str and i.strip() for i in ids):
            raise ValueError("invalid segment ids")
        skipped = []
        for j in sorted(jobs, key=lambda x: -number(x["priority"])):
            if j["id"] in finished or j.get("approved") is not True:
                continue
            if j.get("state") not in ("queued", "pilot_paused"):
                continue
            if j.get("origin") not in ("manual", "tab"):
                continue
            if j["origin"] == "tab" and j.get("tab_approved") is not True:
                continue
            costs = {k: bound(j, k) for k in free}
            if all(costs[k] <= free[k] for k in free):
                return dict(decision="PROPOSE", segment=j["id"], thread=j["thread"],
                            effort=j.get("effort", cfg["effort"]), reserve=costs,
                            free=free, skipped=skipped)
            skipped.append(j["id"])
            if cfg.get("backfill") is not True:
                break
        return dict(decision="WAIT" if skipped else "IDLE", free=free, skipped=skipped)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        return dict(decision="HOLD", reason=str(exc))


def lease(db, cfg, snap, now):
    """Serialize across processes; never retry an unknown delivery automatically."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS leases(id TEXT PRIMARY KEY, status TEXT, stamp REAL)")
        rows = db.execute("SELECT * FROM leases").fetchall()
        if any(status != "done" for _, status, _ in rows):
            return dict(decision="RECONCILE")
        if rows and snap.get("observed", 0) <= max(r[2] for r in rows):
            return dict(decision="HOLD", reason="need post-settlement sample")
        result = plan(cfg, snap, now, {r[0] for r in rows})
        if result["decision"] == "PROPOSE":
            db.execute("INSERT INTO leases VALUES (?, 'reserved', ?)", (result["segment"], now))
        return result


def settle(db, segment, now):
    with db:
        cur = db.execute("UPDATE leases SET status='done', stamp=? WHERE id=? "
                         "AND status='reserved' AND stamp<=?", (now, segment, now))
        if cur.rowcount != 1:
            raise ValueError("no matching outstanding reservation")


def replay(case):
    """Each policy sees its own simulated meter and the same external events."""
    outputs = []
    for floor in (0, 5, 10, 15):
        cfg = dict(case["config"], floor=floor)
        done, trace = set(), []
        balance = case["initial"]
        spill = expired = 0
        for i, event in enumerate(case["events"]):
            now = 100000 + i
            if "reset" in event:
                expired += balance
                balance = number(event["reset"])
            balance = max(0, balance - number(event.get("external", 0)))
            snap = {"accountId": cfg["account"], "observed": now,
                    "ordinaryUsageAllowed": event.get("allowed", balance > 0),
                    "rateLimitsByLimitId": {"codex": {"limitId": "codex", "secondary": None,
                    "primary": {"usedPercent": 100-balance, "resetsAt": now+500,
                                "windowDurationMins": 10080}}}}
            result = plan(cfg, snap, now, done)
            key = result.get("segment")
            if key:
                cost = number(case["actual"][key])
                spill += max(0, cost-balance)
                balance = max(0, balance-cost)
                done.add(key)
            trace.append([event.get("label", i), result["decision"], key, balance])
        outputs.append(dict(floor=floor, trace=trace, completed=len(done),
                            expired_points=expired, overrun_points=spill))
    return outputs


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=["demo", "plan", "reserve", "settle", "inspect"])
    p.add_argument("--file", type=Path, default=Path(__file__).with_name("demo.json"))
    p.add_argument("--snapshot", type=Path)
    p.add_argument("--db", type=Path)
    p.add_argument("--segment")
    args = p.parse_args()
    if args.command == "inspect":
        from codex_read import inspect_account
        out = inspect_account()
    elif args.command == "demo":
        out = replay(json.loads(args.file.read_text(encoding="utf8")))
    else:
        if args.command != "plan" and not args.db:
            p.error("explicit --db required")
        if args.command == "settle":
            if not args.segment or not args.db.exists():
                p.error("existing --db and --segment required")
            from contextlib import closing
            with closing(sqlite3.connect(args.db)) as db:
                settle(db, args.segment, time.time())
            out = {"settled": args.segment}
        else:
            if not args.snapshot:
                p.error("--snapshot required")
            cfg = json.loads(args.file.read_text(encoding="utf8"))["config"]
            snap = json.loads(args.snapshot.read_text(encoding="utf8"))
            if args.command == "plan":
                out = plan(cfg, snap, time.time())
            else:
                from contextlib import closing
                with closing(sqlite3.connect(args.db)) as db:
                    out = lease(db, cfg, snap, time.time())
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
