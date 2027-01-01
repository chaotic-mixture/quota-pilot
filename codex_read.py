"""Optional read-only Codex app-server adapter. No prompts or control RPCs."""
import hashlib
import json
import os
import queue
import shutil
import subprocess
import threading
import time


CAPABILITIES = dict(observe=True, block_dispatch=False, pause=False,
                    resume=False, hard_limit=False)


def alias(value):
    if not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def project(raw, threads, observed):
    buckets = {}
    for key, bucket in (raw.get("rateLimitsByLimitId") or {}).items():
        clean = {k: bucket.get(k) for k in ("limitId", "rateLimitReachedType", "spendControlReached")}
        for field in ("primary", "secondary"):
            w = bucket.get(field)
            clean[field] = None if w is None else {
                k: w.get(k) for k in ("windowDurationMins", "usedPercent", "resetsAt")}
        buckets[key] = clean
    return dict(mode="observe_only", capabilities=CAPABILITIES.copy(),
                observed=observed, accountId=alias(raw.get("accountId")),
                ordinaryUsageAllowed=raw.get("ordinaryUsageAllowed"),
                rateLimitsByLimitId=buckets,
                threads=[dict(thread=alias(t.get("id")), project=alias(t.get("projectId") or t.get("cwd")),
                              status=(t.get("status") or {}).get("type"))
                         for t in threads])


def inspect_account(command=None, *, timeout=15):
    if command is None:
        # Windows PATH can put npm .cmd shims ahead of the desktop binary.
        # Do not launch a shell or leave a wrapper's child holding stdout open.
        name = "codex.exe" if os.name == "nt" else "codex"
        executable = shutil.which(name)
        if not executable:
            raise FileNotFoundError("Codex executable unavailable")
        command = (executable, "app-server")
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf8") as proc:
        inbox = queue.Queue()
        def read():
            try:
                for line in proc.stdout:
                    inbox.put(line)
            except (OSError, UnicodeError):
                pass
            finally:
                inbox.put(None)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()

        def send(**payload):
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()

        def rpc(i, method, **params):
            send(id=i, method=method, params=params)
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(method)
                try:
                    line = inbox.get(timeout=remaining)
                except queue.Empty:
                    raise TimeoutError(method) from None
                if not line:
                    raise RuntimeError("app-server closed")
                reply = json.loads(line)
                if reply.get("id") == i and "method" not in reply:
                    if "error" in reply:
                        raise RuntimeError("RPC failed: " + method)
                    return reply["result"]
        try:
            rpc(1, "initialize", clientInfo={"name":"quota_pilot","version":"0.2.0"})
            send(method="initialized")
            # The oldest evidence includes the first thread page, not only the meter.
            observed = time.time()
            rows = []
            cursor = None
            for i in range(2, 12):
                page = rpc(i, "thread/list", limit=50, archived=False, cursor=cursor,
                           currentAccountOnly=True, useStateDbOnly=True)
                if not isinstance(page["data"], list) or len(page["data"]) > 50:
                    raise RuntimeError("invalid thread page")
                rows.extend(page["data"])
                cursor = page.get("nextCursor")
                if cursor is None:
                    break
                if not isinstance(cursor, str) or not cursor:
                    raise RuntimeError("invalid thread cursor")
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
                    proc.wait()
            reader.join(timeout=1)
