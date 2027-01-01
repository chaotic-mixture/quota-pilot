"""Local input and inert config templates. Never persist a raw server response."""
import json
from collections import Counter

from scheduler import identifier, unique, window_keys


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _invalid_constant(_):
    raise ValueError("non-finite JSON number")


def load(path):
    # json detects the BOM used by both legacy Windows PowerShell and PowerShell 7.
    return json.loads(path.read_bytes(), object_pairs_hook=_object,
                      parse_constant=_invalid_constant)


def summarize(snapshot):
    """Diagnostics without account, project, thread aliases or usage totals."""
    return dict(mode=snapshot["mode"], capabilities=snapshot["capabilities"],
                account_present=bool(snapshot["accountId"]),
                ordinaryUsageAllowed=snapshot["ordinaryUsageAllowed"],
                windows={key: [b[k]["windowDurationMins"] for k in ("primary", "secondary") if b[k]]
                         for key, b in snapshot["rateLimitsByLimitId"].items()},
                statuses=dict(Counter(t.get("status") or "unknown" for t in snapshot["threads"])),
                truncated=snapshot["truncated"])


def template(snapshot):
    if snapshot.get("truncated") is not False:
        raise ValueError("incomplete thread list")
    account = identifier(snapshot["accountId"])
    projects = {}
    for tid, row in unique(snapshot["threads"], "thread").items():
        project = identifier(row["project"])
        projects.setdefault(project, []).append(tid)
    windows = {}
    for key, bucket in snapshot["rateLimitsByLimitId"].items():
        if key != bucket["limitId"]:
            raise ValueError("bucket mismatch")
        windows[key] = [bucket[k]["windowDurationMins"] for k in ("primary", "secondary")
                        if bucket[k] is not None]
    window_keys(windows)
    return {"config": dict(account=account, windows=windows, floor=10, margin=2, pending={},
                           effort="medium", backfill=False, jobs=[],
                           projects=[dict(project=p, enabled=False, priority=50,
                                          effort="medium", threads=ids)
                                     for p, ids in projects.items()])}
