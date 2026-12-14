# ADR 0293: Custody calls survive a slow guardian; a late guardian is recorded per frame

## Status

Accepted (amended by review rounds 1 and 2 and by ADR 0315, below). Guardian `reservations.workload_late`,
`workload_late_at`, `workload_late_last`, `begun_key` and `retain_attempted` columns added in place (additive,
defaults keep every existing row's meaning; no control schema change, no control migration, no
spec, plan or contract digest change). New failure class
`infra_salad_guardian_late`. Amends the ADR 0278 follow-up of 2026-12-10 (runtime custody
retries) for `begin_once` and the legacy `retain`. The runtime part takes effect only after a
new GPU runtime image is built and its digest pinned, so it applies to the next round, not the
running one. No image was built for this change.

## Context

The guardian answers workload HTTPS calls on its single loop thread, between frames (ADR 0286).
With several machines open a pass can take longer than the runtime's 10 s custody timeout. The
runtime retried `begin_once` and `retain` only on a refused connection, so one slow answer ended
the container with exit 1 and `{"reason":"custody"}` (both XGBoost baselines on 2026-12-12). A
non-zero exit is never retried in-campaign, so it became a counted rerun. The guardian kept only
a service-level pass-gap counter, so nothing trustworthy said "this exit was the platform's
fault", and the runtime's own status line is forgeable.

## Decision

1. **Runtime (`workloads/gpu_runtime_v1/runtime.py`).** `begin_once` and `retain` use a keyed
   retry: 30 s per attempt, transport failures (timeout, reset, refused, cut reply,
   429/502/503/504) retried after exponential pauses (1, 2, 4, 8 s cap) times a jitter factor in
   [0.5, 1), the whole call inside 90 s and the custody deadline. A definite answer (400/401, a
   malformed or oversize body) is never retried; an exhausted budget is still
   `Failure("custody")`, exit 1.
2. **Idempotency key.** `begin_once` sends `key`, a per-process random 32-hex token. The guardian
   stores it as `begun_key` with the begin. A replay of the same key on a frame already begun with
   that key is answered `granted` again and changes nothing (no second `first_running_at`, no
   regrant to anyone else). A keyless begin (older images), another key, or a replacement
   container is refused `operation_consumed` exactly as before. A malformed key is refused.
   `retain` (the legacy single output, not used by `gpu_runtime_v1`'s chunked upload) needs no
   key: a replay the guardian already stored is refused by its one-file ticket cap, never stored
   twice. Retrying `retain` therefore helps only when the timed-out attempt never reached the
   guardian; when it did land, the replay is refused, the run still ends `custody`, and control
   sees the output kept and leaves the exit permanent, as before this change.
3. **Guardian per-frame record.** The loop keeps when it last attended its HTTPS listener: the
   end of every HTTPS drain (whatever ended it: an empty listener, a spent pass budget or a
   vanished connection), and every drain point it skipped because the pass's budget was spent.
   When a drain begins it keeps how long the listener went unattended before it, which is time
   the loop spent on its own frame and provider work (and unix IPC) in one contiguous stretch.
   One of the frame's own **authenticated** begin-once or retain calls (token verified for the
   bound machine) is counted on that frame (`workload_late` +1, `workload_late_at`,
   `workload_late_last` = 1) when it is served in a drain whose unattended stretch exceeded
   `WORKLOAD_CLIENT_TIMEOUT_SECONDS` (10 s, the shortest shipped client timeout), or when it is
   refused because the control heartbeat is older than `WORKLOAD_HEARTBEAT_FRESH_SECONDS`. Of
   such a drain only the **first request served** can be recorded: it waited through the
   stretch, or arrived within the after-pass drain's first wait (up to `server.timeout`, about
   0.2 s, which still counts it against the stretch before that wait), while a later one may
   have been sent after the drain started (for example by a workload that timed a cheap probe to find a slow pass), so its wait
   is unknown and it neither adds a record nor clears one. A begin-once is recorded only while
   the frame is **not yet begun**, so repeated begins after the one that applied (replayed or
   refused) never add a record, and a retain only on the frame's **first retain attempt**
   (`retain_attempted`, set by any authenticated retain whatever its timing), so repeated retains
   cannot fish for a slow pass either. A first retain that is refused or answered on time
   spends the frame's only chance of a late record: a later late retain of that frame is never
   recorded, so this fails closed (fewer `infra_salad_guardian_late` excuses, never more). Any later authenticated call of the frame served on time
   clears `workload_late_last`; a later call whose wait is unknown (not first in a late drain)
   clears nothing, so `workload_late_last` approximates "the frame's last authenticated call",
   and the 360 s lead bound (item 4) limits how far that approximation reaches. Time spent
   serving HTTPS, for any request of any frame, never counts, so neither a flood of connections
   (authenticated or not) nor another frame's slow calls can produce a record. Unauthenticated or
   unbound calls, and other paths (input, output plan and chunks, failure report), are never
   recorded. The record never refuses or stops anything. Guardian `status` adds
   `workload_late`, `workload_late_at`, `workload_late_last` and `workload_late_lead_seconds`
   (whole seconds from the latest late call to the guardian's first recorded stop of the frame,
   its `container_exited_nonzero` or `stop_requested` frame record; present only while
   `workload_late_last` holds and the stop is not earlier than the call). The executor's final
   keeps `workload_late` and the lead.

   The unattended stretch is still an upper bound on one call's wait, not a measured wait: a
   call that arrived during the stretch waited less. What it does establish is that the
   guardian itself spent that long on its own frame and provider work without attending HTTPS,
   which the workload does not control. It can also miss real lateness: a call that waited
   behind other HTTPS requests (any request ahead of it in the same drain), or across several
   passes whose drains ran out of budget, is not recorded, and its exit stays permanent as
   before this change.

4. **Control.** A recorded non-zero exit on a frame the provider did not move is classed
   `infra_salad_guardian_late` (`failed_transient`, in `PLACEMENT_RETRY_CLASSES`, retried within
   `retry.infra_retries`) only when all hold: the guardian's own final has `workload_late >= 1` and
   `workload_late_lead_seconds` between 0 and `GUARDIAN_LATE_WINDOW_SECONDS` (360 s: the runtime's
   90 s keyed custody budget, the exit watch's longest 240 s read interval, and 30 s for the read
   and loop pacing), so no later call of the run was served on time and the latest late call
   fell at most 360 s before the guardian recorded the stop;
   no output was kept (the final has no `retained_before_move`, and the live receipt is a dict
   naming no pass, outputs, output digest or retained cancel; an unreadable receipt counts as
   kept); the runtime's last failed status line in the guardian's container-log tail names
   `custody`, and no status line names `entry`/`entry_timeout`. The tail only narrows the
   guardian's record; the workload's text alone never classes an exit. Earlier rules (provider
   move, safety stop, provider read failure) keep precedence. Settlement is unchanged (the whole
   bounded hold on a clean final), retries stay bounded by `retry.infra_retries`, and budget
   checks are unchanged. The stop-retry path (`campaign_salad_stop_retry`) still refuses any
   receipt naming a non-zero exit; this class is decided earlier, in the provider's `observe`.

## Mixed versions and deploy order

- New guardian, old image: keyless begins behave as before; late calls are recorded and the new
  class can apply to old-image custody exits.
- New image, old guardian: the old guardian refuses a begin-once body with `key`, so every run
  would end `custody`. **Deploy the guardian before pinning a new runtime image.**
- New guardian, old control: the extra status fields are ignored by older projections.

## Consequences

A slow guardian pass no longer ends a run at its first custody call, and when it still does, the
rerun is an in-campaign infra retry rather than a counted loss. The record is still coarse: an
unattended stretch before the drain, not a measured per-request wait (that would need the kernel
accept-queue time). So it can excuse a custody failure that happened shortly after a genuinely
slow guardian stretch for another reason, including a workload that fails on purpose just after
one. A wrongly excused exit costs an infra retry at the usual hold, and the stage can be retried
this way up to `retry.infra_retries` extra attempts (0 to 3; 2 when a Salad stage leaves it
unset), shared with every other infra class; nothing here adds retries beyond that bound. Whether
round 3's loss rule adopts this class is a separate, disclosed decision, not made here.

## Review round 1 amendments

- The first version counted a call late when it was accepted more than 10 s after the listener
  was last found empty. A workload could spend the drain budget by flooding the listener, so the
  listener never emptied, and make its own call look late; the stamp was also service-wide, so
  one frame's flood marked other frames' calls. The record now uses only the unattended stretch
  before a drain (item 3), and a skipped or budget-cut drain counts as attended.
- Only the first request a drain serves can be recorded, and a begin-once only while the frame
  is not yet begun, so a workload can neither time a probe and slip its call into an
  already-late drain nor fish for a slow pass with repeated begins. What remains is stated in
  Consequences: a workload cannot cause the unattended stretch, but a call of its own that
  genuinely sat at the head of the listener through one is recorded, and it may then fail on
  purpose; that costs infra retries within `retry.infra_retries`, never more.
- Only begin-once and retain are recorded, and the late call must be the frame's last
  authenticated call and fall at most 360 s before the guardian's first recorded stop (item 4),
  so a late call earlier in the frame's life cannot relabel a later, unrelated custody exit.
- The first version said the gap was "the platform's own condition, not the workload's" and
  that a wrong excuse cost "one bounded infra retry". Both were inaccurate and are corrected
  above.

## Review round 2 amendments

- A retain is now recorded late only on the frame's first retain attempt (`retain_attempted`),
  mirroring the begin-once not-yet-begun gate, so a workload cannot send retains in a loop until
  one lands after a slow stretch. A first retain that is refused or answered on time spends the
  frame's only chance of a late record (fails closed: a later late retain adds nothing).
- Wording: the first request of a drain is not strictly "known to have been pending when the
  drain began": the after-pass drain waits up to `server.timeout` (about 0.2 s) for its first
  request, and one arriving in that wait is still judged against the stretch before it (a window
  of about 0.2 s that needs a genuinely slow pass). And `workload_late_last` is "the frame's last
  authenticated call" only approximately, since a later call of unknown wait clears nothing; the
  360 s lead bound limits it. Item 3 says both.

## Amendment (ADR 0315, 2026-12-14)

- The late record itself is unchanged: still begin-once and the first retain only, within the
  360 s lead. Extending it to input and output-chunk calls is a listed follow-up of ADR 0315.
- A late record now also excuses a *reported* `input` or `custody` failure (no exit code, no
  output kept) as `infra_salad_custody_unavailable`, within the same 360 s window and the same
  `retry.infra_retries` bound
  ([ADR 0315](0315-salad-start-up-and-custody-channel-failures-retryable.md) decision 4).
- To make silent call loss visible next to lateness, the guardian now counts per frame the
  workload calls authenticated and bound to it, the replies fully written and those cut off
  mid-write, and reports the guardian-wide header-alarm drops since the frame was first bound
  (`workload_connections` on the recorded final; with `input_pull`, input ranges served against
  planned). These are diagnostics: no class reads the connection counters. Like the late record
  they are coarse, a count and not a measured per-request wait.
