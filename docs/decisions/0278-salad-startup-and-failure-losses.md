# ADR 0278: Cut Salad startup and failure losses

## Status

Accepted. No schema change and no migration. Every new behaviour is opt-in per stage in the
campaign spec, and a spec that does not use it keeps its digest, its runtime manifest bytes and
today's behaviour. Budgets, program caps, holds, settlement, leases, fences, custody, receipts,
sealed inputs, holdout claims, pre-registration, guardian termination and the human approval of
every spec digest are unchanged.

## Context

Experiments are too slow. Stages run on small, low-priority Salad CPU nodes; each stage attempt
pays several minutes before its workload does anything; and about one Salad attempt in eight
fails for reasons on Salad's side (or ours), where one permanent failure ends the whole campaign.
The owner wants many more, faster stages within guardrails (a per-campaign cap and a monthly
program ceiling), with compute staying on Salad. Other changes cover machine size, parallel
stages in one campaign and a short preflight. This one cuts the losses of each attempt: the
startup, the Salad-side failures and the work lost when a node is lost.

## Where a stage's startup goes (from the code)

Each attempt is its own container group (`attempt-<32 hex>`), created with `autostart_policy`
off, `restart_policy` `never` and one replica, then started, watched and stopped; nothing is
reused between attempts. The time from the runner's grant to the workload's first useful step is:

1. control steps (lease, package, review, capability, route proposal and approval);
2. the live check's pre-start steps, already timed on the receipt's `prestart_timestamps`:
   create, bind, settle, input delivery, start preflight, start;
3. Salad placing the group on a node, pulling the image onto it and starting the container;
4. the runtime's own setup inside the container: its begin-once custody claim, then the input
   snapshot download, the pinned public files and wheels, and the wheel install, then the entry.

The round-2 records give whole-attempt minutes only, so the split of the ~5 minutes was not
measurable: nothing recorded when step 3 ended. **The live receipt now also stamps, once each and
only when seen, `startup_timestamps.running_seen` (the route first read `running`) and
`startup_timestamps.custody_begun` (the guardian first reported custody work begun)**, so
`start → running_seen` is placement, image pull and container start, and `running_seen →
custody_begun` plus the stage's own timings is the runtime's setup. They are diagnostic only (a
failing clock never changes the journey) and absent when not seen, so other receipts keep their
digests. No live receipt was read for this decision (the control database is not read from a
development lane); the next live round measures it.

### Image size

The platform side already exists: a Salad profile has a compressed pull ceiling
(`max_image_pull_bytes`, 4 GiB by default), an optional refusal (`strict_image_pull`) and
operator-recorded sizes (`image_pull_sizes`); each placed attempt records an
`image_pull_preflight` section (ADR 0170 family, `docs/campaign-providers.md`). The cheapest win
is operational: record each stage image's compressed size on its profile, lower the ceiling to
what the slim images need, and turn on `strict_image_pull` so a fat image is refused before it
pays a pull. A slim stage image is one generic, deps-only runtime image per kind of work (code
arrives as the content-addressed `code_input`, ADR 0095), on a small base, with no build tools,
caches or test data in its layers, and the same digest across a campaign's stages so a node that
already pulled it pulls nothing.

### Reusing a warm container group: not done

Running a later stage of the same profile and image in an already-running group was considered
and rejected under the current custody and receipt model:

* A group's command is fixed when it is created: the reviewed workload contract with that
  attempt's operation and epoch. Another stage needs another contract, so it cannot run in that
  group without a new reviewed command path that the guardian, the custody service and the
  receipt verifier do not have.
* Custody, the guardian frame, the begin-once claim, the output tickets and the sealed manifest
  are all bound to one operation, one lease and one epoch, and a claim is single use. A second
  stage in the same container would share a filesystem and a process with the first, so its
  inputs and outputs could not be shown to be its own.
* Settlement and termination rest on the provider confirming that the exact group of that attempt
  stopped. A group that outlives its attempt has no such stop, so the attempt could not settle
  and the next one would inherit an open billing frame.

Doing it safely would need a new execution model (one long-lived, reviewed multi-operation
runtime with per-operation custody inside a group), which is out of scope here.

### Pre-pull and caching knobs

The Salad client sends no image-caching, pre-pull, readiness or startup-probe settings and reads
none back (`salad_http.py` checks the probes are absent). No such knob was found in the client
code, and the Salad API was not called to look for one. Salad nodes keep pulled layers, which is
why one shared image digest across stages helps. A provider-side pre-pull, if Salad offers one,
would be a separate reviewed change to the create payload and its read-back check.

## Decision

### 1. Startup timestamps on the live receipt

As above: `startup_timestamps` with `running_seen` and `custody_begun`, stamped once each,
diagnostic only, absent until seen.

### 2. Retry a not-passed run the provider confirmed stopped with nothing kept (opt-in)

A stage may set `retry.retry_salad_stopped_no_output: true` (default false, omitted from the
spec digest when false). Then an attempt that would end `salad_not_passed` ends instead as the
infrastructure class `infra_salad_stopped_no_output` and is retried within
`retry.infra_retries` (then the class or profile fallback decides, as for any infrastructure
class), when **every** one of these holds; otherwise it stays `salad_not_passed`:

* control's verify step gave the verdict `failed` with its detail `live receipt not passed:
  <reason>`, which it writes only after the route confirmed termination, the provider's own read
  said `stopped` and a confirmed exited-worker observation exists;
* the receipt's reason is one of `custody_stop_or_reconnect_unresolved`, `stop_unresolved`,
  `execution_or_output_unresolved`, `provider_stopped_custody_unsealed` (never a workload's own
  failure, a non-zero exit, a start failure, a create refusal, a platform fault, an unrecorded
  cancel or a driver cancel of a running route);
* the executor's recorded guardian final is `stopped`, or `reconciled` by the provider's own
  confirmed stop (never an operator attestation); it is clean (no orphan, escalation, budget
  fence or unknown rate) and carries none of the records that select another class (route
  deadline, allocation timeout, start failure, container log, output retained before a move,
  safety-plane cause, never allocated);
* nothing was kept: no manifest on the attempt or its Salad record, no manifest or artifact under
  its grant, no passed receipt, no output named or hashed on the receipt, no cancel that retained
  an output;
* the receipt carries a recorded guardian stop cause, and it is a provider move
  (`allocation_changed`) or a safety-plane cause; never the stage's deadline, a cost or total
  cap, a control cancel, a retained output or the workload's failure. No recorded cause refuses:
  the receipt starts with none and keeps the last cause the run read, so "none" may be a read
  made before the stop (for example before the workload reported its own failure). The guardian
  keeps its first cause, so a recorded cause is that first cause. The driver's cancel cause, if any, is
  one of our own liveness bounds (`guardian_stop_cause`, `silence_bound`,
  `guardian_unavailable`, `control_stall`, `observe_timeout`), never completion, the deadline, a
  budget, a guardian refusal or control's own stop.

In practice the rule admits a not-passed run stopped on a provider move whose custody state the
run could not read (neither the pre-custody nor the interruption rule applies), and a safety-plane
stop on a final recorded without its cause. A provider that ended the group with no guardian
cause of its own is **not** admitted, because control's recorded guardian final keeps only the
safety-plane cause, not the guardian's first stop cause; carrying that cause in the recorded final
is the follow-up that would let such a run retry safely.

Receipt fields can only refuse; the admitting evidence is control's own verify record, the
guardian final and the custody tables. Outputs of the attempt are never accepted. **Settlement
is unchanged**: the attempt settles exactly as the `salad_not_passed` attempt it was. The retry is
a new attempt with its own grant, claim and hold, counted in `infra_retries`, which the approved
worst case (`max_attempts + infra_retries + max_class_fallbacks`) already includes, so the cap
the approver saw and the campaign and program caps still bound it. A stage that does not opt in
fails exactly as before.

### 3. Periodic in-stage checkpoints (opt-in) and resume binding

The mechanism mostly existed (ADR 0197, ADR 0198, ADR 0211): a stage that declares the reserved
`checkpoint.bin` and `runtime-diagnostic.log` outputs has its latest complete checkpoint uploaded
through custody while it runs (each upload supersedes the last, at most eight periodic uploads),
and an attempt that ends `salad_interrupted` with a complete checkpoint in custody has it
recorded by digest and bound as an input of the next attempt. Two gaps are closed:

* **Interval.** A v2 stage may set `checkpoint_every_seconds` (60 to 3600). The Salad adapter
  writes it into the reviewed runtime manifest (bound by its sha256 in the argv), the contract and
  the runtime accept it in that range, and the runtime uploads at that interval instead of every
  120 s. A Salad candidate of such a stage needs the runtime capability `checkpoint_interval`
  (declared by the operator per allowed image digest in the profile's `image_capabilities`), so
  an image that cannot take the key is skipped at placement (`runtime_image_below_floor`) rather
  than failing in a container that was already placed and paid for. The spec is refused unless the stage declares both reserved outputs and unless eight
  uploads at that interval span `max_duration_seconds` (the message names the shortest interval
  that does), so a long stage never stops checkpointing part way and a lost node loses at most
  about one interval of work. Absent, the manifest is byte-identical; an older runtime image
  would refuse a manifest that carries the key, which the capability floor prevents.
* **Binding.** A recorded checkpoint now carries the campaign's spec digest and the stage image.
  The retry resumes only when both match the current campaign and stage; otherwise it starts
  clean and records `campaign.checkpoint_resume_refused` once with a closed reason. Checkpoints
  recorded before this change carry neither field and resume as before. The attempt that resumed
  has `resumed_from_checkpoint` (digest, bytes, producing attempt) on its receipt entry, for
  checkpoints recorded after this change.

The experiment opts in by declaring the outputs, writing its checkpoint file atomically, choosing
the interval and reading the checkpoint input when present.

## Consequences

* A stage that opts in to the retry turns a class of campaign-ending Salad failures into bounded
  infrastructure retries at no change in what was approved or how money settles.
* The next live round can split startup time from receipts.
* Not done: reusing warm groups (above); salvaging checkpoints after failure classes other than
  `salad_interrupted` (their custody manifest is never imported, so there is nothing verified to
  resume from without a change to custody import); more than eight periodic uploads (the custody
  chunk budget is fixed per contract); refusing `checkpoint_every_seconds` on a stage that has no
  Salad candidate (it is ignored there).
* Default live receipts are not byte-identical: `startup_timestamps` is added to every Salad live
  receipt that reaches running, opted in or not, so their bytes and `live_receipt_digest` change.
  It is diagnostic only and decides nothing. (An earlier note said default receipts were
  unchanged; that was wrong.)

## Follow-up (2026-12-07): first stop cause, placed image, one transaction

* **The guardian's first stop cause is recorded.** The executor now records the guardian's first
  stop cause (`stop_cause`, one closed token) on the guardian final control stores. The field is
  optional: older finals still parse and keep their stored shape, a malformed cause is left out,
  and the cause is dropped rather than lose the final if the bounded stored final has no room.
  The opt-in retry of section 2 reads this recorded cause first and falls back to the receipt's
  last-read cause only for a final without one. The admitted causes are unchanged.
  `stop_only_recovery` stays out: it is the safety service's catch-all for a frame put in
  recovery by a path that named no cause, and one of those paths fences a create the provider
  rejected, which can be the stage's own fault, so it is not always a safety-plane decision.
* **The campaign receipt shows both.** Next to `guardian_start_events`, an attempt entry now
  carries `guardian_never_allocated` (the recorded final's marker) and
  `guardian_first_stop_cause` when they are present, so losses can be checked without the
  database. This changes campaign-receipt bytes for receipts built from now on; stored receipts
  are not rewritten.
* **The driver's cancel class, reporting only.** An attempt entry also carries
  `driver_cancel_class`: the live-check driver's `cancel_cause.class` from the stored live
  receipt, only when it is one of `salad_live_check.CANCEL_CAUSE_CLASSES` (omitted for no
  receipt, no cause, an unknown token or malformed JSON). It sits beside
  `guardian_first_stop_cause` so the driver's view and the guardian's recorded view can be
  compared; nothing in control reads it for settlement, classification or any decision. Same
  byte note as above; no schema change.
* **The placed image, not the spec image.** The `checkpoint_interval` placement check reads the
  capabilities the operator declared for the stage on the profile its attempt will actually run
  on (its recorded profile switches), and refuses when that cannot be read. A salvaged checkpoint
  records the image its attempt's grant pinned; a resume is refused as `image_unknown` when that
  image or the resuming attempt's image is unknown and as `image_changed` when they differ.
  Checkpoints recorded before the image was kept still resume.
* **One transaction.** The stopped-no-output refusal is read again in the transaction that
  writes the attempt; if it now refuses, the attempt keeps `salad_not_passed`.

## Follow-up (2026-12-10): wider stop-retry admission, custody and live-check retries

These changes follow the guardian HTTPS drain ([ADR 0286](0286-guardian-https-drain-between-frames.md)).
A busy single-threaded guardian answered one HTTPS request per pass, so healthy runs ended on
timeouts of our own infrastructure. No schema change.

* **Wider stop-retry admission (section 2).** Two driver cancel classes join the admitted
  liveness bounds: `control_refused` and `guardian_refusal`. Neither admits a run by itself.
  The recorded first stop cause must still be a provider move (`allocation_changed`) or a
  safety-plane cause. A deadline, budget or cost-cap stop, `workload_failed:*` or a
  control cancel still refuses. One narrower shape admits the stop cause `control_cancel`, the
  driver's own cancel, and only for a route that never started. All of these must hold:
  * the driver recorded that cancel itself (`cancel_recorded_by_driver`);
  * its class is a liveness bound of ours (`guardian_unavailable`, `silence_bound`,
    `control_stall`, `observe_timeout`);
  * the receipt names a pre-start failure of the settle wait or the input ticket, never the
    create or the start dispatch, and records no create rejection;
  * control's own latest route record, read within the campaign's organization and project,
    carries no `start` effect and no reallocation;
  * control holds no `start` proxy claim for the route. That claim is committed before any
    provider start call, so even a refused one blocks admission.

  Anything unknown or unreadable refuses (`route_start_unproven`). A receipt naming a non-zero
  container exit (`container_exited_nonzero`) now refuses before the stop cause is read: that
  is the workload's failure and keeps its own class.
* **GPU runtime custody retries.** The in-container runtime now retries a custody call that
  failed in transport: a timeout, a reset or refused connection, or 429/502/503/504. Those
  four statuses come only from a gateway or proxy in front of the guardian; the guardian
  itself refuses with 400/401. The runtime makes at most 3 attempts with short pauses, never
  past the custody deadline. Idempotent calls (the output plan read, a `report_failed`
  replay) retry on any of these failures. Calls the guardian accepts only once (`begin_once`,
  the legacy output call) retry only when the connection was refused, so the request never
  reached the guardian. Chunk and input-range retries keep their callers' own limits and only
  pause briefly after a transport failure. A definite refusal is never retried, and an
  exhausted retry still ends in `Failure("custody")`. This takes effect only after a new
  runtime image has been built and its digest pinned; routes on the current image keep the
  old behaviour.
* **Live-check guardian timeout.** A pre-start input delivery whose guardian admin exchange
  timed out (`ServiceUnavailable`, detail `timeout`) is now retried like a guardian that did
  not answer on its socket. The existing `DELIVERY_RETRY_ATTEMPTS` and
  `DELIVERY_RETRY_SECONDS` limits and the run deadline still apply, and each exchange keeps its
  own 10 s limit. A pre-start step that fails only because the guardian did not answer (its
  socket, or a timed-out exchange) now gives the driver's cancel class `guardian_unavailable`
  instead of `prestart`. `prestart_failure` still keeps the step's own closed class. A refusal,
  a pin mismatch, a non-200 answer or a malformed reply is unchanged.
* **Consequence of the reclassification.** This applies to any pre-start step whose guardian
  exchange timed out, including the create and the start dispatch. Such a step is now classed
  `guardian_unavailable` instead of `prestart`, and `guardian_unavailable` is an admitted
  cancel class, so the run becomes eligible for stop-retry when the guardian recorded a
  first stop cause of `allocation_changed` or a safety-plane cause. Before, a `prestart`
  class always refused. This is acceptable for three reasons:
  * The stop-cause gate is unchanged. The guardian's own recorded first cause must still be a
    provider move or a safety-plane stop, so a create or start that reached the provider and
    then ran into the stage's deadline, a budget or a cost cap still refuses.
  * The narrower `control_cancel` route still excludes the create and the start dispatch.
  * Settlement and the money caps are unchanged. The retry settles the earlier attempt
    exactly as `salad_not_passed`, and the new attempt is counted in `infra_retries`, inside
    the worst case the approver already saw.

  In the worst case, a run that might have started is retried once more within those caps.
