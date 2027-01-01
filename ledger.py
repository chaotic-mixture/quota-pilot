"""Single-account SQLite shadow ledger. No external actions under the lock."""
import json
import sqlite3

from scheduler import authorization, identifier, plan, timestamp, unique, valid_pause


def connect(path):
    """CLI ledgers must survive process exit, including after an unexpected stop."""
    if str(path) in ("", ":memory:"):
        raise ValueError("persistent ledger path required")
    return sqlite3.connect(path)


def _begin(db):
    db.execute("BEGIN IMMEDIATE")
    # Keep the 0.1 table readable. An unbound nonempty ledger needs confirmation.
    db.execute("CREATE TABLE IF NOT EXISTS leases(id TEXT PRIMARY KEY, status TEXT, stamp REAL)")
    db.execute("CREATE TABLE IF NOT EXISTS owner(singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
               " account TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS pauses(id TEXT PRIMARY KEY, proof TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, stamp REAL NOT NULL,"
               " source TEXT NOT NULL, result TEXT NOT NULL)")


def _owner(db):
    row = db.execute("SELECT account FROM owner WHERE singleton=1").fetchone()
    return row[0] if row else None


def _log(db, now, source, result):
    # Never copy a config, snapshot, task text or checkpoint into the decision log.
    payload = json.dumps(result, sort_keys=True, allow_nan=False)
    if source == "watch":
        last = db.execute("SELECT source,result FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        if last == (source, payload):
            return
    db.execute("INSERT INTO events(stamp,source,result) VALUES (?,?,?)", (now, source, payload))


def history(db, limit=20):
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    rows = db.execute("SELECT seq,stamp,source,result FROM events ORDER BY seq DESC LIMIT ?", (limit,))
    return [dict(seq=i, stamp=t, source=s, result=json.loads(r)) for i, t, s, r in rows]


def bind_legacy(db, account, now):
    """Explicitly attest to the owner of a pre-0.2 ledger, without retiring IDs."""
    with db:
        _begin(db)
        if _owner(db) or not db.execute("SELECT 1 FROM leases LIMIT 1").fetchone():
            raise ValueError("expected an unbound legacy ledger")
        db.execute("INSERT INTO owner VALUES(1,?)", (identifier(account),))
        _log(db, timestamp(now), "bind", dict(decision="BOUND"))


def record_pause(db, cfg, job, thread, receipt, now):
    """Internal adapter boundary for replay. Codex has no verified pause RPC here."""
    project = unique(cfg["projects"], "project").get(job["project"])
    stopped = {j["thread"] for j in cfg["jobs"] if j.get("state") == "manual_stop"}
    if (job.get("state") != "running" or authorization(job, project, stopped, True, now)
            or thread.get("manual_stop") is True or thread.get("thread") != job["thread"]
            or thread.get("project") != job["project"]
            or not valid_pause(receipt, cfg, job, thread, timestamp(now))):
        raise ValueError("unverified pause")
    with db:
        _begin(db)
        previous = history(db, 1)
        advice = previous[0]["result"].get("checkpoint", {}) if previous else {}
        if (advice.get("advice") != "stop_at_checkpoint"
                or previous[0]["stamp"] > receipt["paused_at"]
                or receipt["window"] not in advice["windows"]
                or any(advice[k] != receipt[k] for k in ("segment", "project", "thread", "task"))):
            raise ValueError("pause has no matching checkpoint decision")
        if _owner(db) != cfg["account"] or db.execute(
                "SELECT 1 FROM leases WHERE id=?", (job["id"],)).fetchone():
            raise ValueError("pause conflicts with ledger")
        fields = ("ok", "controller", "prior_state", "reason", "account", "segment", "project",
                  "thread", "task", "receipt", "window", "checkpoint", "paused_at")
        proof = {k: receipt[k] for k in fields}
        db.execute("INSERT INTO pauses VALUES (?,?)", (job["id"], json.dumps(proof)))
        _log(db, now, "pause", dict(decision="PAUSED", segment=job["id"],
                                    window=receipt["window"]))


def _proofs(db, cfg, snap, now):
    """A withdrawn authorization must not spring back to life with an old receipt."""
    proofs = {k: json.loads(v) for k, v in db.execute("SELECT id,proof FROM pauses")}
    if not proofs:
        return {}
    jobs = unique(cfg["jobs"], "id")
    projects = unique(cfg.get("projects", []), "project")
    stopped = {j["thread"] for j in jobs.values() if j.get("state") == "manual_stop"}
    observed = snap.get("observed")
    fresh = (snap.get("accountId") == cfg["account"] and snap.get("truncated", False) is False
             and type(observed) in (int, float) and 0 <= now - observed <= 60)
    threads = unique(snap.get("threads", []), "thread") if fresh else {}
    for sid, proof in list(proofs.items()):
        job = jobs.get(sid)
        thread = threads.get(proof["thread"])
        invalid = (not job or job.get("state") != "pilot_paused"
                   or any(job.get(k) != proof[k] for k in ("thread", "project", "task"))
                   or authorization(job, projects.get(proof["project"]), stopped, True, now))
        if thread and observed >= proof["paused_at"]:
            invalid = (invalid or thread.get("manual_stop") is True
                       or thread.get("project") != proof["project"]
                       or thread.get("status") in ("active", "idle")
                       or (thread.get("status") == "paused"
                           and thread.get("pause_receipt") != proof["receipt"]))
        if invalid:
            del proofs[sid]
            db.execute("DELETE FROM pauses WHERE id=?", (sid,))
            _log(db, now, "pause", dict(decision="INVALIDATED", segment=sid))
    return proofs


def _pending(db):
    pending = db.execute("SELECT id FROM leases WHERE status IS NOT 'done'").fetchall()
    if pending:
        return dict(decision="RECONCILE", reason="unsettled reservation",
                    outstanding=[r[0] for r in pending])


def watch_status(db, now, fallback=None, *, cfg=None):
    """Check unresolved entries even on an empty queue or a failed observation."""
    with db:
        _begin(db)
        result = _pending(db)
        owner = _owner(db)
        if cfg and owner:
            if owner != cfg.get("account"):
                result = result or dict(decision="HOLD", reason="wrong ledger account")
            else:
                _proofs(db, cfg, {}, now)
                jobs = unique(cfg["jobs"], "id")
                done = {r[0] for r in db.execute("SELECT id FROM leases WHERE status='done'")}
                if not result and jobs and jobs.keys() <= done:
                    result = dict(decision="IDLE", reason="all segments settled")
        result = result or fallback
        if result:
            _log(db, timestamp(now), "watch", result)
        return result


def _check(db, cfg, snap, now, reserve):
    owner = _owner(db)
    last = db.execute("SELECT MAX(stamp) FROM leases").fetchone()[0]
    if last is not None and owner is None:
        return dict(decision="HOLD", reason="confirm legacy ledger account")
    if owner and cfg.get("account") != owner:
        return dict(decision="HOLD", reason="wrong ledger account")
    proofs = _proofs(db, cfg, snap, now)
    if last is not None and timestamp(snap["observed"]) <= timestamp(last):
        return dict(decision="HOLD", reason="need post-settlement sample")
    done = {r[0] for r in db.execute("SELECT id FROM leases")}
    result = plan(cfg, snap, now, done, receipts=proofs)
    if owner is None and result["decision"] != "HOLD":
        db.execute("INSERT INTO owner VALUES(1,?)", (cfg["account"],))
    if reserve and result["decision"] == "PROPOSE":
        db.execute("INSERT INTO leases VALUES (?, 'reserved', ?)", (result["segment"], now))
        result["reserved"] = True
    return result


def evaluate_inputs(db, read_inputs, now, *, source):
    """Only read local inputs after the write lock. Never wait on the network here."""
    if source not in ("plan", "watch", "reserve"):
        raise ValueError("invalid source")
    with db:
        _begin(db)
        pending = _pending(db)
        try:
            cfg, snap = read_inputs()
            stamp = timestamp(now() if callable(now) else now)
            if pending and _owner(db) == cfg.get("account"):
                _proofs(db, cfg, snap, stamp)
            result = pending or _check(db, cfg, snap, stamp, source == "reserve")
        except (OSError, TypeError, AttributeError, KeyError, ValueError, OverflowError):
            stamp = timestamp(now() if callable(now) else now)
            result = pending or dict(decision="HOLD", reason="invalid ledger, queue or snapshot input")
        _log(db, stamp, source, result)
        return result


def evaluate(db, cfg, snap, now, *, source="plan"):
    return evaluate_inputs(db, lambda: (cfg, snap), now, source=source)


def lease(db, cfg, snap, now):
    return evaluate(db, cfg, snap, now, source="reserve")


def settle(db, segment, now):
    with db:
        _begin(db)
        stamp = timestamp(now)
        cur = db.execute("UPDATE leases SET status='done', stamp=? WHERE id=? "
                         "AND status='reserved' AND stamp<=?", (stamp, identifier(segment), stamp))
        if cur.rowcount != 1:
            raise ValueError("no matching outstanding reservation")
        db.execute("DELETE FROM pauses WHERE id=?", (segment,))
        _log(db, stamp, "settle", dict(decision="SETTLED", segment=segment))
