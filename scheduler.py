"""Pure, fail-closed decisions. No network, database or task control."""
import math
from decimal import Decimal


ORDER = {"running": 0, "pilot_paused": 1, "queued": 2}


def number(x, low=0, high=100):
    if type(x) not in (int, float) or not math.isfinite(x) or not low <= x <= high:
        raise ValueError("invalid numeric input")
    return x


def timestamp(value):
    return number(value, 1, 1e11)


def identifier(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError("invalid identifier")
    return value


def unique(rows, key):
    if not isinstance(rows, list):
        raise ValueError("expected a list")
    result = {}
    for row in rows:
        name = identifier(row[key])
        if name in result:
            raise ValueError("duplicate " + key)
        result[name] = row
    return result


def p95(samples):
    if not isinstance(samples, list):
        raise ValueError("expected a sample list")
    recent = sorted(number(v) for v in samples[-50:])
    return recent[math.ceil(.95 * len(recent)) - 1] if recent else 0


def bound(job, window, samples=(), effort=None):
    """Use job-specific samples or the matching isolated model/effort/work group."""
    base = number(job["cost"][window], 0.001)
    group = (job.get("model"), effort, job.get("work_type"))
    history = job.get("isolated", {}).get(window, [])
    if samples and all(group):
        history = history + [
            row["cost"][window] for row in samples
            if row.get("isolated") is True
            and (row.get("model"), row.get("effort"), row.get("work_type")) == group
            and window in row["cost"]
        ]
    return max(base, p95(history))


def window_keys(windows):
    if not isinstance(windows, dict) or not windows:
        raise ValueError("no windows configured")
    keys = []
    for bucket, durations in windows.items():
        identifier(bucket)
        if (not isinstance(durations, list) or not 1 <= len(durations) <= 2
                or any(type(m) is not int or m <= 0 for m in durations)
                or len(set(durations)) != len(durations)):
            raise ValueError("invalid window durations")
        keys.extend(f"{bucket}:{m}" for m in durations)
    return keys


def subtract(amount, *deductions):
    # Avoid a floating point boundary changing a decision at the last 0.1 point.
    return float(Decimal(str(amount)) - sum(Decimal(str(x)) for x in deductions))


def add(*amounts):
    return float(sum(Decimal(str(x)) for x in amounts))


def window_budget(cfg, key, window, now):
    reset = timestamp(window["resetsAt"])
    if reset <= now:
        raise ValueError("refresh after reset time")
    remaining = subtract(100, number(window["usedPercent"]))
    pending = cfg["pending"].get(key, 0)
    if isinstance(pending, dict):
        if type(pending["reflected"]) is not bool:
            raise ValueError("unknown commitment status")
        pending = 0 if pending["reflected"] else pending["points"]
    pending = number(pending)
    margin = number(cfg["margin"], 1)
    risk = cfg.get("risk", {}).get(key)
    if risk is not None:
        # Only additive sources of uncertainty, never reduce the user's minimum.
        margin = max(margin, add(number(risk["rounding"]), number(risk["stop"]),
                                 p95(risk["drift"])))
    held = 0
    flex = cfg.get("flex", {}).get(key)
    if flex is not None:
        held = number(flex["hold"])
        release = number(flex["release"], 0, held)
        if reset - now <= number(flex["within_seconds"], 1, 1e11):
            held = subtract(held, release)
    free = subtract(remaining, cfg["floor"], margin, pending, held)
    return dict(remaining=remaining, floor=cfg["floor"], margin=margin, pending=pending,
                flex=held, free=free)


def budgets(cfg, snap, now):
    if snap.get("accountId") != identifier(cfg["account"]):
        raise ValueError("account mismatch")
    if snap.get("ordinaryUsageAllowed") is not True:
        raise ValueError("included usage unavailable")
    if ("mode" in snap and "truncated" not in snap) or snap.get("truncated", False) is not False:
        raise ValueError("incomplete thread list")
    if not 0 <= timestamp(now) - timestamp(snap["observed"]) <= 60:
        raise ValueError("stale or future snapshot")
    if type(cfg["floor"]) is not int or cfg["floor"] not in (0, 5, 10, 15):
        raise ValueError("invalid floor")
    keys = window_keys(cfg["windows"])
    if set(snap["rateLimitsByLimitId"]) != set(cfg["windows"]):
        raise ValueError("bucket set changed")
    for name in ("pending", "risk", "flex"):
        mapping = cfg.get(name, {})
        if not isinstance(mapping, dict) or mapping.keys() - set(keys):
            raise ValueError("unknown budget window")
    result = {}
    for bucket, durations in cfg["windows"].items():
        data = snap["rateLimitsByLimitId"][bucket]
        if (data.get("limitId") != bucket or data.get("rateLimitReachedType") is not None
                or (data.get("spendControlReached") is not None and data["spendControlReached"] is not False)):
            raise ValueError("bucket mismatch or limit reached")
        seen = set()
        for field in ("primary", "secondary"):
            window = data[field]
            if window is None:
                continue
            mins = window["windowDurationMins"]
            if type(mins) is not int or mins not in durations or mins in seen:
                raise ValueError("ambiguous or unexpected window")
            seen.add(mins)
            key = f"{bucket}:{mins}"
            result[key] = window_budget(cfg, key, window, now)
        if seen != set(durations):
            raise ValueError("window set changed")
    return result


def headroom(cfg, snap, now):
    return {k: v["free"] for k, v in budgets(cfg, snap, now).items()}


def valid_pause(receipt, cfg, job, thread, observed):
    """Only a prior controller receipt AND a fresh, matching pause may qualify."""
    if not receipt or not thread or thread.get("status") != "paused":
        return False
    return (receipt["ok"] is True and receipt["controller"] == "quota_pilot"
            and receipt["prior_state"] == "active" and receipt["reason"] == "quota"
            and receipt["account"] == cfg["account"] and receipt["segment"] == job["id"]
            and receipt["project"] == job["project"] and receipt["thread"] == job["thread"]
            and identifier(receipt["task"]) == thread.get("task") == job["task"]
            and identifier(receipt["receipt"]) == thread.get("pause_receipt")
            and receipt["window"] in window_keys(cfg["windows"])
            and bool(identifier(receipt["checkpoint"]))
            and timestamp(receipt["paused_at"]) <= observed)


def settings(cfg, job, project):
    project = project or {}
    override = project.get("overrides", {}).get(job["thread"], {})
    priority = job.get("priority", override.get("priority", project.get("priority", 0)))
    default_effort = project.get("effort", cfg.get("effort"))
    effort = job.get("effort", override.get("effort", default_effort))
    return number(priority), identifier(effort)


def authorization(job, project, stopped, scoped, now):
    if job["thread"] in stopped:
        return "manual_stop"
    if job.get("approved") is not True or job.get("origin") not in ("manual", "tab"):
        return "not_approved"
    if job.get("state") not in ORDER:
        return "not_queued"
    if job["origin"] == "tab" and (job.get("tab_approved") is not True or "expires_at" not in job):
        return "tab_not_approved_or_undated"
    if "expires_at" in job and timestamp(job["expires_at"]) <= now:
        return "expired"
    if scoped:
        if not project or project.get("enabled") is not True:
            return "project_disabled"
        override = project.get("overrides", {}).get(job["thread"], {})
        if override.get("enabled", True) is not True:
            return "thread_disabled"
        if "threads" in project:
            allowed = project["threads"]
            if not isinstance(allowed, list):
                raise ValueError("invalid project thread list")
            if job["thread"] not in {identifier(t) for t in allowed}:
                return "thread_disabled"
    return None


def candidates(cfg, snap, now, finished, receipts):
    jobs = unique(cfg["jobs"], "id")
    scoped = ("projects" in cfg or "threads" in snap or "mode" in snap
              or any("project" in j for j in jobs.values()))
    projects = unique(cfg.get("projects", []), "project")
    threads = unique(snap["threads"], "thread") if scoped else {}
    stopped = {j["thread"] for j in jobs.values() if j.get("state") == "manual_stop"}
    stopped.update(t for t, row in threads.items() if row.get("manual_stop") is True)
    excluded = {}
    ranked = []
    for sid, job in jobs.items():
        thread_id = identifier(job["thread"])
        project = projects.get(job.get("project"))
        thread = threads.get(thread_id)
        state = job.get("state")
        reason = "settled" if sid in finished else authorization(job, project, stopped, scoped, now)
        if reason:
            excluded[sid] = reason
            continue
        if state == "running":
            if (not scoped or not thread or job["project"] != thread.get("project")
                    or thread.get("status") != "active"
                    or ("task" in job and identifier(job["task"]) != thread.get("task"))):
                raise ValueError("cannot verify tracked activity")
        elif scoped and (not thread or job["project"] != thread.get("project")):
            reason = "outside_scope"
        elif state == "pilot_paused":
            if (snap.get("mode") == "observe_only"
                    or not valid_pause(receipts.get(sid), cfg, job, thread, snap["observed"])):
                reason = "unverified_pause"
        elif scoped and thread.get("status") != "idle":
            reason = "thread_active" if thread.get("status") == "active" else "state_unverified"
        if reason:
            excluded[sid] = reason
            continue
        if not all(isinstance(job.get(k), str) and job[k].strip() for k in ("acceptance", "stop")):
            raise ValueError("missing acceptance or stop condition")
        priority, effort = settings(cfg, job, project)
        ranked.append((ORDER[state], -priority, job, effort))
    if sum(row[0] == ORDER["running"] for row in ranked) > 1:
        raise ValueError("multiple tracked segments require reconciliation")
    ranked.sort(key=lambda row: row[:2])  # stable input order on ties
    return ranked, excluded


def plan(cfg, snap, now, finished=(), *, receipts=None):
    try:
        budget = budgets(cfg, snap, now)
        free = {k: v["free"] for k, v in budget.items()}
        ranked, excluded = candidates(cfg, snap, now, finished, receipts or {})
        skipped, shortfalls = [], {}
        report = dict(free=free, budget=budget, skipped=skipped, shortfalls=shortfalls,
                      excluded=excluded)
        for _, negative_priority, job, effort in ranked:
            costs = {k: bound(job, k, cfg.get("samples", []), effort) for k in free}
            after = {k: subtract(free[k], costs[k]) for k in free}
            deficits = {k: -v for k, v in after.items() if v < 0}
            if deficits:
                shortfalls[job["id"]] = deficits
            if job["state"] == "running":
                # Already committed work belongs in pending. Estimate only the next
                # increment. An advisory never creates a reservation or a receipt.
                advice = "stop_at_checkpoint" if deficits else "observe"
                checkpoint = dict(segment=job["id"], project=job["project"], thread=job["thread"],
                                  task=job.get("task"), advice=advice, windows=list(deficits),
                                  next_cost=costs)
                return dict(decision="WAIT", reason="tracked work in progress",
                            checkpoint=checkpoint, **report)
            if not deficits:
                reason = "backfill" if skipped else "priority"
                if job["state"] == "pilot_paused":
                    reason = "verified_resume"
                return dict(decision="PROPOSE", reason=reason, segment=job["id"],
                            thread=job["thread"], priority=-negative_priority, effort=effort,
                            reserve=costs, after=after, **report)
            skipped.append(job["id"])
            if cfg.get("backfill") is not True:
                break
        if skipped:
            return dict(decision="WAIT", reason="insufficient budget", **report)
        return dict(decision="IDLE", reason="no eligible work", **report)
    except ValueError as exc:
        return dict(decision="HOLD", reason=str(exc))
    except (TypeError, KeyError, AttributeError, OverflowError):
        return dict(decision="HOLD", reason="invalid or missing input")
