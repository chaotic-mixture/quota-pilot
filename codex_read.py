"""Optional read-only Codex app-server adapter. No prompts or control RPCs."""
import hashlib
import json
import queue
import subprocess
import threading
import time


def alias(value):
    if not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def project(raw, threads, observed):
    buckets = {}
    for key, bucket in (raw.get("rateLimitsByLimitId") or {}).items():
        clean = {k: bucket.get(k) for k in ("limitId", "rateLimitReachedType")}
        for field in ("primary", "secondary"):
            w = bucket.get(field)
            clean[field] = None if w is None else {
                k: w.get(k) for k in ("windowDurationMins", "usedPercent", "resetsAt")}
        buckets[key] = clean
    return dict(observed=observed, accountId=alias(raw.get("accountId")),
                ordinaryUsageAllowed=raw.get("ordinaryUsageAllowed"),
                rateLimitsByLimitId=buckets,
                threads=[dict(thread=alias(t.get("id")), project=alias(t.get("cwd")),
                              status=(t.get("status") or {}).get("type"))
                         for t in threads])


def inspect_account(command=("codex", "app-server")):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf8") as proc:
        inbox = queue.Queue()
        def read():
            for line in proc.stdout:
                inbox.put(line)
            inbox.put(None)

        threading.Thread(target=read, daemon=True).start()

        def send(**payload):
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()

        def rpc(i, method, **params):
            send(id=i, method=method, params=params)
            deadline = time.monotonic() + 15
            while True:
                line = inbox.get(timeout=max(0, deadline-time.monotonic()))
                if not line:
                    raise RuntimeError("app-server closed")
                reply = json.loads(line)
                if reply.get("id") == i and "method" not in reply:
                    if "error" in reply:
                        raise RuntimeError("RPC failed: " + method)
                    return reply["result"]
        try:
            rpc(1, "initialize", clientInfo={"name":"quota_pilot","version":"0.1.0"})
            send(method="initialized")
            rows = []
            cursor = None
            for i in range(2, 12):
                page = rpc(i, "thread/list", limit=50, archived=False, cursor=cursor)
                rows.extend(page["data"])
                cursor = page.get("nextCursor")
                if not cursor:
                    break
            observed = time.time()
            result = project(rpc(12, "account/rateLimits/read"), rows, observed)
            result["truncated"] = bool(cursor)
            return result
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
