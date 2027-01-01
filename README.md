# QuotaPilot

Local-first admission planning for coding agents. **0.2 · shadow mode.**
[中文使用说明](README.zh-CN.md) · [Design history](docs/design-discussion.zh-CN.md) · [Validation notes](docs/validation.zh-CN.md)

QuotaPilot proposes one approved, bounded segment at a time. It never starts a
model turn, interrupts or resumes a desktop task, buys credits or installs a
background service. Running work and other clients can still consume quota.
A proposal provides no spending guarantee. No vendor affiliation.

## Try it offline

Python 3.11+ and the standard library only. Run from the project directory.

    python pilot.py demo
    python pilot.py demo --file examples/resume.json --trace
    python pilot.py compare
    python -m unittest -v

- [Basic replay](demo.json) starts with 12 points left. At a 5-point floor
  with a 2-point margin, an 8-point build must wait. Backfill lets an approved
  3-point review go first. Each floor (0/5/10/15) gets its own meter.
- [Two windows and a simulated pause](examples/resume.json) shows why one
  refreshed window is insufficient. A verified continuation takes precedence,
  a restart requires reconciliation and a settled ID cannot run again.
- [Policy comparison](scenarios.json) runs on-time, early and delayed resets
  against fixed, dynamic and dynamic-with-forecast policies. Each keeps a
  10-point floor and independently tests both backfill settings. Add
  `--trace` for per-event evidence.

## Observe a local account

Use a trusted, logged-in Codex executable on PATH. Windows uses the native
`codex.exe`. Redirection overwrites existing files. Initialize a new queue only
once. Keep local files private.

    python pilot.py inspect --summary
    python pilot.py inspect > snapshot.local.json
    python pilot.py init --snapshot snapshot.local.json > queue.local.json
    python pilot.py identify --snapshot snapshot.local.json

Inspection starts a separate local [app-server](https://learn.chatgpt.com/docs/app-server)
over stdio. It requests indexed, non-archived, current-account interactive
history (up to 10 pages of 50) and account limits. Service calls can use the
network and thread responses may contain private text in memory. Output omits
messages, titles, paths, balances of purchased credits and raw identifiers.
Project aliases use the server's project ID when present and the working
directory otherwise. Truncated unsalted SHA-256 aliases remain linkable.
The optional `identify` command prompts locally for a known raw thread ID
and prints its matching aliases and status.

All generated projects are disabled and the queue starts empty. Check the
account and bucket aliases, enable selected projects and trim their `threads`
lists. A missing list permits only explicitly approved jobs matching that
project in the current observation. Add segments to `config.jobs`. Replace
the aliases and provide conservative costs for every window.

```json
{
  "id": "review-01", "project": "PROJECT_ALIAS", "thread": "THREAD_ALIAS",
  "approved": true, "origin": "manual", "state": "queued",
  "acceptance": "Produce one review note", "stop": "Stop before modifying the patch",
  "cost": {"codex:10080": 3}
}
```

- The job overrides `projects[].overrides[THREAD_ALIAS]`, which overrides
  project defaults for priority (0–100) and effort. Higher priority wins,
  then input order. Effort is metadata. Use a new ID for each new segment.
- Set `approved` to false, disable the project or set the thread override's
  `enabled` to false to withdraw eligibility. A job in `manual_stop` blocks
  all work in its thread. Existing reservations still need reconciliation.
- Tab is manual import only. Use `origin: "tab"`, both `approved: true` and
  `tab_approved: true`, and a future `expires_at` in Unix seconds. Withdraw
  the approval if the suggestion changes. There is no Tab scraper.
- For scoped queues an ordinary candidate needs a unique, matching idle thread.
  Active, resting, unknown, error and notLoaded states do not qualify.
  A separate app-server may see only notLoaded even while the desktop is busy.
  Truncated results or duplicate thread aliases block planning.
- To observe one in-flight segment set its state to `running`. Require an
  active thread and a matching task alias if supplied. Put committed amounts
  in pending and only the next increment in cost. No new segment is proposed.
  The checkpoint advice is `stop_at_checkpoint` when a window cannot fit that
  increment, otherwise `observe`. Unverifiable activity produces HOLD.
- Setting `pilot_paused` alone gives no priority. Only the simulator can
  record verified quota pauses. Continuations need a preceding checkpoint
  stop recommendation for that task and window, a controller receipt,
  matching account, project, thread, task, checkpoint, original active state,
  window and fresh evidence of the same pause. Revocation invalidates the proof.
  The live adapter declares observation only.

## Make and reconcile a shadow decision

Use one local SQLite file per account across all processes. Refresh the snapshot
before planning. The watcher obtains fresh reads itself.

    python pilot.py inspect > snapshot.local.json
    python pilot.py plan --file queue.local.json --snapshot snapshot.local.json --db pilot.db
    python watch.py queue.local.json --db pilot.db --once
    python pilot.py history --db pilot.db --limit 10

Remove `--once` for foreground observation. The default interval is 300 seconds,
minimum 60. Ctrl+C stops it. The watcher rereads the queue, skips server reads
when no work is authorized and prints only changes. With `--db`, plan and watch
check prior reservations and log decisions without reserving. Without it they
are stateless previews and cannot exclude settled or outstanding work.

| Result | What to inspect |
|---|---|
| PROPOSE | One segment ID, reason, per-window estimate in reserve and available headroom after it. Check the acceptance and stop fields in the queue. |
| WAIT | Check budget shortfalls or the checkpoint advice for the tracked running segment. |
| HOLD | Missing, stale or contradictory evidence. Fix the source and obtain a new read. Treat process errors as HOLD. |
| IDLE | No eligible work. Check exclusions and project scope. |
| RECONCILE | An outstanding reservation blocks new proposals, including after restart. Verify the outcome before settlement. |

To simulate a reservation, run the first command below, then review history.
Only `reserved: true` confirms a new reservation. After manual reconciliation,
replace the sample ID with the actual segment ID in the last command.

    python pilot.py reserve --file queue.local.json --snapshot snapshot.local.json --db pilot.db
    python pilot.py history --db pilot.db
    python pilot.py settle --db pilot.db --segment review-01

Settlement retires that ID permanently. Obtain an observation strictly newer
than settlement. Never retry by deleting the ledger. Audit records contain
local IDs and decisions, so protect them like queue files.

**Upgrading from 0.1.** Back up the database. Recheck project aliases, add
acceptance and stop conditions, and date imported Tab suggestions. A nonempty
legacy database lacks an account binding. After verifying its owner once, run
`python pilot.py bind --file queue.local.json --db pilot.db`. It preserves all
reservations and retired IDs. New ledgers bind on the first valid decision.

## Budget and timing rules

For each bucket and duration, subtract the floor, unreflected commitments,
margin and optional flexible hold from remaining percentage points. Every
window must fit. Never pool short and weekly balances or include purchased
credits. A matching account, exact buckets and durations, a 0–60 second old
snapshot, future reset times, no reported limit veto and explicit
[ordinaryUsageAllowed](https://github.com/openai/codex/blob/main/codex-rs/app-server-protocol/schema/typescript/v2/GetAccountRateLimitsResponse.ts)
equal to true are required. A full meter cannot substitute for permission.
Local read age does not guarantee backend settlement freshness.

- Set `floor` to 0, 5, 10 or 15. `margin` is at least 1. Each `pending`
  window value is an unreflected amount or an object such as
  `{"points":2,"reflected":true}` to avoid counting posted usage twice.
  `backfill: true` permits smaller eligible segments when the first cannot fit.
- Each cost is the larger of its configured estimate and the nearest-rank P95
  of up to 50 recent isolated observations. Supply job-specific arrays in
  `isolated` keyed by window, then optionally shared `config.samples` with
  matching `model`, effective `effort`, `work_type`, a `cost` map and
  `isolated: true`. Keep samples oldest first. Never attribute a mixed-client
  drop to one job. P95 is an estimate.
- Optional `risk[WINDOW]` raises the minimum margin to at least `rounding`
  plus `stop` plus P95 of recent `drift` samples. Optional `flex[WINDOW]`
  reserves `hold` extra points, releasing only `release` within
  `within_seconds` of the observed window's reset time. The hard floor remains.
- Optional `forecast` only shortens polling to 60 seconds. An `announcement`
  timestamp within the next regular interval or a conditional frequency at
  least `threshold` (default 0.5) triggers faster polling. Use `last_reset`
  and completed comparable `intervals` in seconds. Among intervals strictly
  longer than elapsed time, count those ending within `horizon` (default
  86400 seconds). An empty risk set gives no signal. No prediction can release
  flexible holds or authorize work.

## Replay input and measurements

Use `--file` with a case containing `config`, `initial`, `actual` grouped by
segment and chronological `events`. For multiple windows use a map per amount.
Each event is a sample opportunity with Unix time `at` and explicit `allowed`.
An absent or unknown permission blocks admission. Only `reset` expires points.
`external` debits other usage. `resets_at` updates ETAs. `age`, `truncated`,
`manual_stop`, `observed_drift`, `threads`, `pause`, `unsettled`, `restart`,
`settle` and `lost_checkpoint` model operational events. Compare accepts a
`scenarios` map instead of one event list and polls only at available samples
when due. Demo polls every event. Actual cost is revealed after selection.

Report breaches and overrun points per window, separating external crossings.
Only reconciled segments with intact checkpoints count as completed. High
priority defaults to 80 and the denominator is the initially authorized
high-priority queue. These synthetic points are neither currency nor verified
savings. The optional [checkpoint skill](skills/quota-pilot/SKILL.md) can help
inside an authorized turn. Scheduling itself needs no LLM.
