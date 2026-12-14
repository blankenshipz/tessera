# ADR 0317: The runtime reports `input_fetch` and backs off on transient custody failures

## Status

Accepted (contract, guardian, control and runtime source). Implements the items under
"Deferred (needs runtime image rebuild)" of
[ADR 0315](0315-salad-start-up-and-custody-channel-failures-retryable.md) and amends its
decisions 4 and 6, [ADR 0198](0198-workload-failure-custody.md) (closed reasons) and
[ADR 0306](0306-runtime-identity-token-retry.md) (identity budget). One new closed workload
failure reason `input_fetch`; new closed status-line keys `identity_tries`, `identity_seconds`,
`identity_last` and `imds`; one optional field `input_verification_failed` on the stored guardian
final; one response header `Tessera-Workload-Failure-Reasons` on every guardian JSON reply. No
database schema change, no migration, no new failure class, no new image capability, no spec,
plan or contract digest change. The runtime parts take effect only in
a rebuilt image (see Rollout); no image digest is pinned in the repository.

## Context

ADR 0315 made a reported custody-channel failure retryable only next to guardian-side evidence,
because the runtime folded every `input_*` code into `input`: a pull that stalled part way and
a corrupt chunk sent the same report. The runtime also gave a transient
refusal about 2 s of patience (`input_request` and `put_chunk` posted without retry; `fetch_input`
and `_put_file` retried any failure, a 401 too, three times with 1 s pauses), and a start-up that
timed out fetching its identity token left nothing but `identity_timeout` to diagnose.

## Decision

### 1. `input_fetch` is its own reason, with a fallback for an older guardian (runtime, guardian)

- `input_fetch` joins `WORKLOAD_FAILURE_REASONS` (`salad_workload_contract.py`) and the
  runtime's `FAILURE_REASONS` (kept equal). It is a reason value, not a fourth body key: the
  guardian's `_failed` still requires exactly `binding`, `reason`, `exit_code`, so the stop
  cause `workload_failed:input_fetch` flows through the existing plumbing.
- `fetch_input` raises `input_fetch` when an input call cannot be completed: transport retries
  exhausted, or a definite refusal. Neither says the input is bad. The integrity codes
  (`input_digest`, `input_size`, `input_item`, `input_chunk`, `input_file`) and the
  manifest-shape `input` still fold to `input`.
- **The guardian advertises the reasons it accepts.** Every guardian JSON reply, refusals
  included, carries the response header `Tessera-Workload-Failure-Reasons` (its accepted reasons,
  space separated; `WORKLOAD_REASONS_HEADER`). Reply bodies are closed and an older runtime checks
  their exact keys, so a header is the only additive channel; an older runtime ignores it. The
  two bare protocol errors (414 for an overlong request line, 501 for an unsupported method)
  carry no header; the runtime never sends such a request and has the header from begin-once. The
  runtime keeps the known closed tokens from any reply, begin-once included.
- `_report` sends `input_fetch` only to a guardian that advertised it. To any other guardian (one
  from v0.149.0 or earlier sends no header) the pull failure is reported as `input` from the
  start, with no refused attempt: such a guardian refuses the unknown reason, and a refused bound
  call also resets its record that the last refusal was a failed provider read
  (`last_refusal_read_failure`), the ADR 0315 evidence the `input` report then needs. The status
  line still names `input_fetch`.
- Should a guardian that advertised `input_fetch` still definitely refuse it (it answered, not
  200, not transient; nothing is recorded), the runtime reports once more as `input`. After a
  lost or unknown outcome (a transport failure, a reply of the wrong shape) the first report may
  have been recorded, so the second attempt replays `input_fetch`; `input` would be refused as a
  conflicting reason. Other reasons keep their two attempts.

### 2. The guardian answers 503 on its own failed control fetch for input (guardian)

A manifest or chunk fetch from control that fails inside the guardian (transport, control's
status or reply shape) is refused `custody_transient`, so the HTTPS listener answers 503 and the
runtime backs off (decision 4) instead of failing at once. It still counts against
`MAX_FAILED_PER_ITEM` (3) and `MAX_FAILED_PER_TICKET` (12), whose refusal stays a definite 401,
as do a decode or manifest mismatch and a deadline passed during the fetch. Without this, the
new runtime, which no longer retries a 401, would lose the in-place retry a control blip gets
today.

### 3. Control retries `input_fetch` on existing evidence or an incomplete pull (control)

`workload_failed:input_fetch` joins `REPORTED_CUSTODY_STOP_CAUSES`. `_reported_custody_failure`
keeps every ADR 0315 precondition (no workload exit code, no output on the final or receipt, zero
output bytes, no status line naming `entry`/`entry_timeout`) and classes it
`infra_salad_custody_unavailable` on any existing evidence kind (`read`, `provider_unknown`,
`late`, `input_cut_off`) **or** the new `incomplete_pull`: the guardian's `input_pull` with
`0 <= served < planned`.

- **Why not unconditional.** The failure report is authenticated per machine, not per process,
  so a stage's own code could post `input_fetch` to turn its failure into a retry. The entry
  starts only after a complete pull, so the guardian's own `served < planned` proves the stage
  code never ran. The reason itself now rules out a corrupt chunk, so no cut-off is needed.
- `workload_failed:input` is unchanged: permanent unless ADR 0315's evidence agrees; an
  incomplete pull alone is still not enough. An image that sends `input_fetch` never sends a
  corrupt input under it.
- A truly unreachable input source is retried within `retry.infra_retries` and then ends as
  `infra_salad_custody_unavailable`, the truthful class. Settlement is unchanged. An older
  guardian records no `input_pull` after the stop, so such an attempt needs ADR 0315's evidence
  other than `input_cut_off` (conservative).
- **The guardian keeps the pull record across the ticket drop.** Accepting a failure report (like
  any stop, expiry or revoke) drops the input ticket. `GuardianInputs` now keeps, per dropped
  operation, the planned range count and a verification flag next to the served count it already
  carried, and `status()` reports them (`chunks_served`, `planned_ranges`,
  `verification_failed`, with `ticket_held=False`), so the executor projects `input_pull` after
  the stop. The record is in memory only, bounded like the carried budgets
  (`MAX_CARRIED_OPERATIONS`), and never part of the budget record; a guardian restarted since, or
  a record evicted, reports only `ticket_held=False`, which gives no evidence. Before this the
  drop erased the record, so neither `incomplete_pull` nor ADR 0315's `input_cut_off` could fire
  after a workload failure report.
- **A verification failure is never retryable.** When a manifest or chunk control returned fails
  the guardian's own verification (a corrupt stored chunk, a manifest that does not match the
  approved digest), the guardian answers a definite 401, which the runtime reports as
  `input_fetch`. The guardian records `verification_failed` for the snapshot and never clears it;
  the executor projects it as the top-level final field `input_verification_failed` (top level,
  because a refused manifest records no plan and so no `input_pull`). With it, control refuses
  any retry of an `input` or `input_fetch` report, and every exit-path rule (failed provider
  reads, safety stop, late guardian, provider move, exit or identity timeout before custody)
  keeps a non-zero exit permanent, whatever other evidence exists: a bad input fails the same
  way on every attempt, so it is never retried on any of these paths. This also makes an older image's `input` report after a
  guardian-detected bad chunk permanent even with `read` evidence.

### 4. Bounded backoff on transient input and output failures (runtime)

One `_Backoff` per pull and per `upload_outputs` call, not per chunk, so the worst case adds the
budget once.

- **Budget:** from the first transient failure, `TRANSIENT_BUDGET_SECONDS` (120 s), ending no
  later than the run deadline less `MIN_CLAIM_SECONDS` (60 s) for input, or the custody deadline
  less `UPLOAD_BACKOFF_MARGIN_SECONDS` (10 s, one failure report) for output. Pauses start at 1 s
  and double to 8 s, jittered, and reset after a success.
- **Transient** is a busy reply (429/503) or a refused connect, backed off directly; other
  transport failures (timeout, reset, 502/504) keep their quick retries and spare first. A
  definite refusal (400/401/403, a bad reply) is no longer retried at all.
- **Count caps, pinned to the guardian's slacks** (a test imports them from control). The
  guardian charges a refused call too. Input: `INPUT_RETRY_BUDGET` (8) + `INPUT_BACKOFF_TRIES`
  (16) = 24 per pull, under `INPUT_REQUEST_SLACK` (32). Output: a provider-read 503 on a chunk is
  not charged to custody `chunk_calls` but is charged to the guardian's `output_requests`, so the
  429/503 backoff is capped at `UPLOAD_BACKOFF_TRIES` (6) per call; two `upload_outputs` calls of
  `UPLOAD_RETRY_BUDGET` (8) + 6 each, plus the plan read's retries, stay under
  `OUTPUT_REQUEST_SLACK` (32). Only a refused connect, which never reached the guardian, is
  bounded by time alone.
- The periodic checkpoint upload gets no backoff, so it never stalls the entry supervisor.

### 5. Identity-fetch timings on the status line (runtime, control)

- `HTTPSCustody.identity()` keeps a process-wide tally across the first fetch and every refresh.
  `main()` adds flat keys to the `retained` and `failed` lines once a fetch was tried:
  `identity_tries` and `identity_seconds` (ints, at most 9999, seconds rounded up),
  `identity_last` (the last failed try: `timeout`, `conn_refused`, `conn_reset`,
  `http_exception`, `os_error`, `value_error`, `status`, `clock`, `deadline` or `other`; absent
  when none failed) and `imds` (decision 6). Short lowercase tokens, because control's log
  sanitizer redacts long runs; no token, URL, header or exception text.
- Control keeps at most 200 characters of a line (`MAX_LINE_CHARS`). A line that fits keeps
  only as many keys as leave it at most 200 (`imds` dropped first, then `identity_last`,
  then all); a line already longer (a retained line with digests) is cut by control anyway.
- Control's `_runtime_status_line` keeps these closed keys (`RUNTIME_IDENTITY_ERRORS`,
  `RUNTIME_IMDS_STATES`) and drops anything else; an older control drops them silently. They are
  diagnostics only: appended to the `infra_salad_exit_before_custody` detail next to ADR 0315's
  guardian lead, never an input to classification (the tail is untrusted).

### 6. Identity budget 240 s, an IMDS status check, and proactive refresh (runtime)

- **Budget.** `IDENTITY_BUDGET_SECONDS` rises from 90 to 240 s, still bounded by the custody
  deadline; pauses double from 1 s to a 12 s cap, jittered by 0.75..1.25. It must end before the
  guardian's first-call deadline (`first_call_deadline_seconds`: at least
  `MIN_FIRST_CALL_SECONDS` 300, 900 by default), whose clock starts on the guardian's side when
  it first sees the machine assigned, before image pull and container start, which the runtime
  cannot see. A test pins the budget at least `IDENTITY_FIRST_CALL_MARGIN_SECONDS` (60 s) under
  the 300 s floor, for process start-up and the first custody call. On a slow pull the
  guardian's `start_silent` stop may land first; both ends are retryable start-up failures.
- **IMDS status.** Each fetch (the first and each refresh) first makes one `GET /v1/status` on
  the same service and header (2 s, inside the budget). Its result, `ok`, `bad` or `down`, is the
  `imds` key; it never ends or shortens the fetch. It tells an unreachable metadata service from
  a failing token endpoint.
- **IMDS status bound.** The status check and the short try below have an overall time limit
  (`IDENTITY_STATUS_SECONDS` 2 s, `IDENTITY_SHORT_TRY_SECONDS` 3 s), not one per socket
  operation, so a slow metadata service cannot stretch them.
- **Proactive refresh.** Salad's identity JWT lasts five minutes and may come back cached. Before
  a custody call the token is refreshed once it is 150 s old or within 90 s of its expiry. While
  the token is still valid this is one short try: no status check, at most 3 s, never past 5 s
  before the current token expires, so it takes little from the call even with the metadata
  service down. A failed try, or one that brings no later expiry, keeps the current token and
  pauses proactive refreshes for 20 s. Expiry is checked again after a failed try; only a token
  within 5 s of expiry takes the full bounded fetch, so no call goes out with an expired token.
  Every custody call refreshes this way; the ones after a possibly long entry are the output
  chunks and the failure report (`output_plan` runs right after begin-once, before the pull and
  the entry, so its token is fresh).
- **The checkpoint path never waits on identity.** The periodic checkpoint upload runs inside the
  entry supervisor's wait loop, which sends the soft and hard deadlines. It never takes the full
  fetch: with a token in its expiry margin it makes one short try and otherwise skips that
  upload (the next interval or the final upload tries again).

## Safety

- Every new retry is inside an existing bound: control's decision 3 spends
  `retry.infra_retries`; the runtime's backoff is bounded by time, by the run or custody
  deadline and by counts under the guardian's request slacks. No money cap, hold, width, frame or
  guardian stop rule changes; nothing is charged more.
- Decision 3 accepts only the guardian's own record; the runtime's reason narrows it. Status-line
  keys never select a class.
- The retained pull record and the verification flag are the guardian's own, in memory and
  bounded; the flag only removes retries. The reasons header names closed reason tokens only.
- Backoff can take up to 120 s of entry time on input and part of the 100 s upload grace on
  output. A stage near its limit may end `deadline` instead of `input_fetch`.
- Provider-disabled and synthetic paths are unchanged.

## Rollout

1. Release this change and restart the guardian, control and executor together (no migration).
2. Build the CPU image from that commit on the operator host with the
   [ADR 0076](0076-salad-cpu-stage-adapter-and-cpu-runtime.md) recipe, unchanged:
   `workloads/gpu_runtime_v1/Dockerfile.cpu` on the pinned base recorded in the deploy notes,
   `WHEELS_LOCK=requirements.lock`. Push it to the operator's registry and record the digest, base
   digest, lock sha256 and commit in the deploy notes. Rehearse one input-fed CPU stage; the
   digest is trusted only after it.
3. Add the new digest additively to each operator profile's `allowed_image_digests`,
   `image_capabilities` (the same list as the current image) and `image_pull_sizes`, in both
   copies (control's and the executor's). Keep the previous image digest listed for rollback;
   drop it only after a clean round.
4. The GPU image (`Dockerfile`) copies the same `runtime.py` but is not rebuilt in this change.
   An un-rebuilt image keeps sending `input` under ADR 0315's rule; rebuild it from the same
   commit when a GPU profile next takes input-fed stages.

## Mixed versions and rollback

- **Guardian, control and executor restart together.** A control from v0.149.0 or earlier
  refuses a guardian final carrying `input_verification_failed` (its stored-final model forbids
  unknown fields). The new executor projects it only after a guardian verification failure, but
  it must not meet an older control; control and the executor run from the same install.
- **New image, older guardian** (v0.149.0 or earlier, no reasons header): the runtime reports a
  pull failure as `input` from the start, so that guardian keeps its ADR 0315 read evidence. It
  still loses the in-place retry on the guardian's failed control fetches (a 401 there is now
  final, not retried), which is why step 1 comes first.
- **Old image, new guardian and control:** today's behaviour. The old runtime ignores the
  reasons header and never sends `input_fetch`; the retained pull record and the verification
  flag apply to its `input` reports (ADR 0315's `input_cut_off` becomes reachable; a verification
  failure becomes permanent).
- **Rollback.** A control and executor from v0.149.0 or earlier read
  `workload_failed:input_fetch` as `invalid_code`. Move the operator profiles back to the previous
  image digest first and let running attempts on the new image end, then roll control and the
  executor back (see
  [recovery](../recovery.md#salad-attempts-lost-at-start-up-or-on-the-custody-channel)). An older
  control also cannot load a stored final that carries `input_verification_failed`, so an
  attempt recorded with it can no longer be read or settled after the rollback.
