"""Independent, event-driven shadow replays. All amounts are points per window."""
import sqlite3
import tempfile
from copy import deepcopy
from pathlib import Path

import ledger
from cadence import next_poll
from scheduler import add, authorization, number, settings, subtract, timestamp, unique, window_keys


def _points(value, keys, *, partial=False):
    if not isinstance(value, dict):
        if len(keys) != 1:
            raise ValueError("multi-window values need explicit window keys")
        value = {keys[0]: value}
    if value.keys() - set(keys) or (not partial and set(keys) != value.keys()):
        raise ValueError("inconsistent replay windows")
    return {key: number(v) for key, v in value.items()}


def _display(values):
    return next(iter(values.values())) if len(values) == 1 else values.copy()


class Meter:
    def __init__(self, cfg, initial, start):
        self.keys = window_keys(cfg["windows"])
        self.balance = _points(initial, self.keys)
        self.expired = dict.fromkeys(self.keys, 0)
        self.overrun = dict.fromkeys(self.keys, 0)
        self.breaches = dict.fromkeys(self.keys, 0)
        self.external_breaches = dict.fromkeys(self.keys, 0)
        self.floor = cfg["floor"]
        self.reset_at = {k: start + self.duration(k) for k in self.keys}

    @staticmethod
    def duration(key):
        return 60 * int(key.rsplit(":", 1)[1])

    def advance(self, event, now):
        for k, v in _points(event.get("reset", {}), self.keys, partial=True).items():
            # Only a realized reset expires points. An ETA by itself never does.
            self.expired[k] = add(self.expired[k], self.balance[k])
            self.balance[k] = v
            self.reset_at[k] = now + self.duration(k)
        for k, v in event.get("resets_at", {}).items():
            if k not in self.balance:
                raise ValueError("unknown window")
            self.reset_at[k] = timestamp(v)
        for k, v in _points(event.get("external", {}), self.keys, partial=True).items():
            left = max(0, subtract(self.balance[k], v))
            if left < self.floor <= self.balance[k]:
                self.external_breaches[k] += 1
            self.balance[k] = left

    def snapshot(self, cfg, event, now, threads):
        buckets = {}
        for name, durations in cfg["windows"].items():
            data = dict(limitId=name, secondary=None)
            for field, mins in zip(("primary", "secondary"), durations):
                key = f"{name}:{mins}"
                data[field] = dict(usedPercent=subtract(100, self.balance[key]),
                                   resetsAt=self.reset_at[key], windowDurationMins=mins)
            buckets[name] = data
        snap = dict(accountId=cfg["account"], observed=now - event.get("age", 0),
                    ordinaryUsageAllowed=event.get("allowed"),
                    rateLimitsByLimitId=buckets, truncated=event.get("truncated", False))
        if threads is not None:
            snap["threads"] = threads
        return snap

    def charge(self, actual):
        for k, v in _points(actual, self.keys).items():
            left = subtract(self.balance[k], v)
            if v and left < self.floor:
                self.breaches[k] += 1
            self.overrun[k] = subtract(self.overrun[k], min(0, left))
            self.balance[k] = max(0, left)


def _run(case, cfg, path, *, timed=False, trace=False):
    interval = number(case.get("interval", 300), 60, 1e11)
    start = case["events"][0].get("at", 100000)
    meter = Meter(cfg, case["initial"], start)
    jobs = unique(cfg["jobs"], "id")
    projects = unique(cfg.get("projects", []), "project")
    stopped = {j["thread"] for j in jobs.values() if j.get("state") == "manual_stop"}
    high = set()
    for job in jobs.values():
        project = projects.get(job.get("project"))
        if (not authorization(job, project, stopped, "projects" in cfg, start)
                and settings(cfg, job, project)[0] >= case.get("high_priority", 80)):
            high.add(job["id"])
    completed, steps, decisions = set(), [], []
    threads = case.get("threads")
    pending = None
    losses = polls = 0
    previous = next_due = 0
    db = sqlite3.connect(path)
    try:
        for i, event in enumerate(case["events"]):
            now = timestamp(event.get("at", start + i * (interval if timed else 1)))
            if now <= previous:
                raise ValueError("events must be strictly chronological")
            previous = now
            meter.advance(event, now)
            if "threads" in event:
                threads = event["threads"]
            if "manual_stop" in event:
                jobs[event["manual_stop"]]["state"] = "manual_stop"
            if event.get("restart"):
                db.close()
                db = sqlite3.connect(path)
                next_due = 0
            if event.get("settle") and pending:
                pending_id, lost = pending
                ledger.settle(db, pending_id, now)
                if not lost:
                    completed.add(pending_id)
                pending = None
            if "pause" in event:
                proof = event["pause"]
                job = jobs[proof["segment"]]
                current = next((t for t in threads or [] if t["thread"] == job["thread"]), None)
                if proof.get("ok") is True and job["id"] not in completed and current:
                    try:
                        ledger.record_pause(db, cfg, job, current, proof, now)
                    except (ValueError, KeyError):
                        # Never turn an unmatched reply into a resume candidate.
                        # A tracked job without fresh active evidence will HOLD.
                        pass
                    else:
                        job["state"] = "pilot_paused"
            if timed and now < next_due:
                if trace:
                    steps.append(dict(at=now, label=event.get("label", i), decision="NO_POLL"))
                continue
            polls += 1
            for key, value in event.get("observed_drift", {}).items():
                if key in cfg.get("risk", {}):
                    cfg["risk"][key]["drift"].append(number(value))
            snap = meter.snapshot(cfg, event, now, threads)
            result = ledger.lease(db, cfg, snap, now)
            sid = result.get("segment")
            if sid:
                # Reveal actual cost only after the policy has chosen the segment.
                meter.charge(case["actual"][sid])
                lost = event.get("lost_checkpoint") is True
                if lost:
                    losses += 1
                if event.get("unsettled") is True:
                    pending = sid, lost
                else:
                    ledger.settle(db, sid, now)
                    if not lost:
                        completed.add(sid)
            poll = next_poll(interval, now, cfg.get("forecast"))
            next_due = now + poll["seconds"]
            label = event.get("label", i)
            decisions.append([label, result["decision"], sid, _display(meter.balance)])
            if trace:
                steps.append(dict(at=now, label=label, remaining=_display(meter.balance),
                                  poll=poll, **result))
    finally:
        db.close()
    report = dict(floor=cfg["floor"], backfill=cfg.get("backfill", False), polls=polls,
                  floor_breaches=_display(meter.breaches), overrun_points=_display(meter.overrun),
                  external_floor_breaches=_display(meter.external_breaches), unresolved=bool(pending),
                  completed=len(completed), high_completed=len(high & completed), high_total=len(high),
                  high_rate=len(high & completed) / len(high) if high else None,
                  expired_points=_display(meter.expired), checkpoint_losses=losses)
    if not timed:
        report["trace"] = decisions
    if trace:
        report["steps"] = steps
    return report


def simulate(case, cfg, **options):
    with tempfile.TemporaryDirectory() as tmp:
        return _run(case, deepcopy(cfg), Path(tmp) / "replay.db", **options)


def replay(case, *, trace=False):
    return [simulate(case, dict(case["config"], floor=floor), trace=trace)
            for floor in (0, 5, 10, 15)]


def compare(case, *, trace=False):
    """Same external timeline, separate balances and histories for each policy."""
    rows = []
    for policy in ("fixed", "dynamic", "dynamic_forecast"):
        for backfill in (False, True):
            cfg = dict(case["config"], floor=10, backfill=backfill)
            if policy == "fixed":
                cfg.pop("risk", None)
            if policy != "dynamic_forecast":
                cfg.pop("forecast", None)
            rows.append(dict(policy=policy, **simulate(case, cfg, timed=True, trace=trace)))
    return rows
