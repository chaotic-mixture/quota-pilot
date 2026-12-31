# QuotaPilot

Local-first admission planning for coding-agent queues. **v0.1.0 · shadow mode.**
[中文使用说明](README.zh-CN.md)

A forecast can change when you check. It cannot change what you can spend.
This prototype proposes the next approved segment; it never starts a model turn,
interrupts a desktop session, purchases credits or claims a banked reset.
It is **not** a spending cap. No vendor affiliation.

### Try the offline replay

Python 3.11+, standard library only. Run from the project directory:

    python pilot.py demo
    python -m unittest -v

At 12% remaining with a 5-point floor and 2-point margin, the 8-point
job cannot fit. The approved 3-point review can. At reset the example
first reports a full display with unknown permission: HOLD. Only the
subsequent confirmed reading allows another proposal. Each floor
(0/5/10/15) gets its own virtual balance and identical external events.
The toy simulator models a single weekly window. Overrun is in simulated
percentage points, not dollars, tokens, or verified savings.

### Optional local inspection

With a trusted, logged-in Codex executable on PATH:

    python pilot.py inspect > snapshot.local.json

Use UTF-8 output (PowerShell 7+ or cmd). This runs a separate local
[app-server](https://learn.chatgpt.com/docs/app-server) over stdio, asks for up to
500 non-archived thread records and reads account limits. The CLI may access
its own services. No inference RPC is sent. Thread list responses can contain
private text in process memory. Output omits messages, names, credits, paths
and raw account/thread IDs. Aliases are truncated unsalted hashes, **not**
anonymous. Never publish snapshots, config or ledgers. The client may list
only a subset of desktop activity. Live desktop compatibility is unverified.

Copy demo.json to queue.local.json. Edit its config: set account to the
snapshot alias, specify every applicable bucket and window duration in
minutes, replace demo jobs with your own approved segments and use a separate
database per account. An alias is not a credential. A missing account or
[nullable included permission](https://github.com/openai/codex/blob/main/codex-rs/app-server-protocol/schema/typescript/v2/GetAccountRateLimitsResponse.ts)
means observe only. Never edit a snapshot to force admission.

    python pilot.py plan --file queue.local.json --snapshot snapshot.local.json
    python pilot.py reserve --file queue.local.json --snapshot snapshot.local.json --db pilot.db
    python pilot.py settle --db pilot.db --segment YOUR_CONFIRMED_SEGMENT_ID

- Plan is stateless. Reserve records a shadow decision only; use one local
  SQLite file across processes. An unresolved reservation returns RECONCILE
  even after restart. Settle only after reconciliation; it retires the segment
  permanently. Obtain another snapshot after settlement. Do not reuse IDs.
- Higher priority wins; input order breaks ties. Turn off backfill to wait
  for the top job. Effort is metadata, not a model setting change. Only queued
  or pilot_paused and explicitly approved jobs qualify. Tab is manual import
  with extra approval, not UI scraping. Mark user stops manual_stop.
- Costs, margin and pending are percentage points per window, not tokens.
  Set cost conservatively. Optional job field isolated maps each window key
  to up to 50 recent attributable costs for the same model, effort and work
  type. Use the larger of the configured cost and nearest-rank p95. Do not
  learn from mixed-client drops. Margin covers rounding, latency and drift;
  pending covers other unreflected commitments. A floor of zero still keeps
  the margin. Missing windows, expired ETA, stale (>60 s), future readings
  and unknown eligibility never authorize work. A local timestamp measures
  read age, not backend settlement freshness.
- Decisions: PROPOSE, WAIT (insufficient room), HOLD (missing evidence),
  IDLE (no eligible work), RECONCILE (outstanding reservation). Treat any
  process failure as HOLD. Inputs are trusted local configuration.

### Next integration gates

1. Verify CLI version, window mapping, thread visibility and active account
   on Windows, including lock, sleep/wake and offline recovery.
2. Add observed settlement receipts,
   and authenticated job ownership. Do not infer a pause from cancellation.
3. Only then consider an opt-in worker adapter with an idempotency key,
   manual-stop precedence and recovery tests. Keep Tab suggestions inert
   until provenance and scope can be checked. A provider-side budget limit
   is needed for a hard guarantee. Keep other agents behind the same gate.

The optional [skill](skills/quota-pilot/SKILL.md) describes checkpoint behavior
inside an already authorized turn. It is not a daemon and its text can cost
context tokens. Scheduling itself needs no LLM.

### Project-aware shadow watch

Run the following with a **local** config (not demo credentials):

    python watch.py queue.local.json --once
    python watch.py queue.local.json --interval 300

Add a projects array under config, e.g.
`[{"project":"PROJECT_ALIAS","enabled":true,"priority":70,"effort":"medium"}]`.
Each job must specify matching project and thread aliases from inspect.
Remove priority or effort on a job to inherit the project value. This watcher
only considers idle or notLoaded summaries (not proof of safe resumption).
It reads the file again each cycle, starts no turns, writes no reservations
and prints only changed proposals. It has no dispatch authority; plan and
reserve are separate offline tools that do not check live thread status.
Run Ctrl+C to stop. The CLI may make account API calls. No background
installation or auto-start. The demo lacks enabled projects, so watch on
demo.json intentionally returns IDLE without opening Codex.
