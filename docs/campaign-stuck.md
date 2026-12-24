# Stuck campaign detector

Contract: [ADR 0091](decisions/0091-campaign-stuck-detector.md). The control plane notices
campaigns that need attention and records why. The detector itself never acts on them: no
cancel, resume, resolve or retry. A person, or what existing policy and the standing agent loop
already allow, decides. The one exception is the optional acting step (off by default, see
[Acting on safe findings](#acting-on-safe-findings)), which runs two sanctioned reconcile commands.

For a plain-English reading of one campaign's state and the next step, see
[campaign status](campaign-status.md). `tessera campaign resume` lifts a pause only: the server
refuses it for a `blocked` campaign, whatever the action code `inspect_stop_reason_then_resume_or_cancel`
below suggests.

## What is flagged

| code | meaning | suggested next action |
|---|---|---|
| `campaign_blocked` | the campaign is `blocked` | `inspect_stop_reason_then_resume_or_cancel` |
| `blocked_past_bound` | blocked on an unknown outcome (ADR 0234 `needs_operator`) for longer than the event's `bound_seconds` | `reconcile_the_named_unknown_attempt_or_cancel_the_campaign` |
| `salad_slot_mismatch` | a fresh Salad executor report counts more routes in flight than control's executing attempts, or the guardian reports more open frames than the slot ledger holds (ADR 0241) | `reconcile_the_slot_ledger_with_executor_and_guardian` |
| `delegation_lapsed` | paused because its delegation lapsed | `renew_delegation_by_reapproval` |
| `attempt_outcome_unknown` | an attempt (or its stage) has an unknown outcome; a Salad stage held because it may not move to another profile (ADR 0169) adds `salad_profile_decision` (`outcome` `post_start_switch_refused` or `profile_not_approved`, `attempt`, `started`) to the evidence: a retry decision for a person (the stage then ends `failed` on the next pass, ADR 0218, and a `failed_stages` rerun is that decision) | `resolve_unknown_attempt` |
| `stale_execution_lease` | an execution lease past its expiry plus the grace, for a live attempt | `reconcile_or_cancel_the_grant` |
| `runner_lease_stale` | no live campaign runner while campaigns are active | `check_the_campaign_runner_service` |
| `no_progress` | nothing in the campaign changed for longer than `unchanged_seconds` | `check_provider_capacity_or_cancel` |
| `heavy_stage_on_local` | a live attempt (reserved, granted, admitted or running) has a heavy-stage warning event for the same attempt (ADR 0107) | `check_salad_credential_or_profile`; `configure_a_salad_profile` when the only reason is `no_remote_profile` (evidence `config_gap`) |
| `heavy_stage_refused_local` | a stage has waited on a `heavy_local_refused` refusal longer than `lease_grace_seconds` (ADR 0107); clears when placed | `restore_remote_capacity_or_allow_local` |

Salad slot waits (ADR 0241) are named on `campaign.stage_waiting_slot`. `executor_capacity_stale` means the executor stopped reporting its capacity. Usually it is down, or it was rolled back to a version that does not report. Restart or upgrade the executor; grants resume on its next heartbeat. `guardian_capacity_stale` means the executor's last guardian reading is old; it clears when the executor re-samples the guardian or drops the stale figures.

Evidence for the two heavy-stage codes: `heavy_stage_on_local` carries `attempt_id`, `attempt`,
`attempt_status`, `provider_id`, `reasons`, `signals`, `detail` (the recorded guard detail),
`explained` (whether the guard recorded an explicit fallback reason) and `age_seconds`; `heavy_stage_refused_local`
carries `stage_key`, `attempt`, `reasons`, `waiting_seconds` and `grace_seconds` (the project's
`lease_grace_seconds`, default 300). A schema migration widens the findings code check to accept
both codes. A `no_remote_profile`-only placement fires `heavy_stage_on_local` as a configuration gap: its
evidence carries `config_gap: "no_remote_profile"` and its suggested action is
`configure_a_salad_profile` (no new code, so no migration). The owner audit `campaign_stuck.heavy_local_audit` lists every heavy stage running on a
local provider in the project's non-terminal campaigns, with `explained`, including that case. It
is served read-only (`campaign:read`, no scan, nothing written) as
`GET /projects/{project_id}/campaign-stuck/heavy-local-audit` (`{"items": [...], "count": n}`,
ordered by campaign then attempt) and as the MCP tool `tessera_heavy_local_audit`. Its `detail`
names a remote candidate skipped for a licence label or data class with the structured `cause`
(`license_label` with the refused `labels`, or `data_class` with the class), from the placement
refusal and not from message text. It lists live attempts only, so a stage the guard refused
before any attempt (`heavy_local_unexplained`, or a refuse-mode wait that ended without one) never
appears there; its reasons are on the campaign receipt stage entry as `placement.heavy_guard`. It
is per project; `scan_all` covers all projects but only persists findings.

A finding carries a stable id, the code, the suggested action, when it was first and last seen,
how many times it has occurred, and evidence (ids, statuses, ages in seconds). The evidence is
frozen when an occurrence is detected, so its ages are as of detection; `last_seen_at` shows that
a scan still sees it, and a recurrence is a new occurrence with new evidence. It never carries
outputs, prompts or credentials.

## Failed or unknown stages and independent stages (ADR 0234)

Under `on_stage_failure: continue` (the default of a v2 spec) an independent stage no longer
needs the failing stage cancelled: a failed stage skips only its dependants, and an unknown
attempt holds only its stage and its dependants while another stage can still move. The
campaign then stays `running`, and `attempt_outcome_unknown` is still reported for the held
attempt at once. Reconcile that attempt when you can; the rest of the campaign is not waiting.

When every remaining stage is held or waiting on an unknown, the campaign blocks and
`campaign_blocked` fires. The `campaign.blocked` event then names
`needs_operator: needs_operator:unknown_holds_rest:<stage_key>`, `held_stages` and
`bound_seconds` (1800). Past that bound the detector also reports `blocked_past_bound`. To clear
it, reconcile the unknown attempt (the campaign resumes once the stage is settled), or cancel
the campaign. Stage cancel does not apply: a `blocked_unknown` stage counts as finished for it, and
a `blocked` campaign refuses it. A reservation waiting on an unknown records
`campaign.reservation_waiting` and clears when the unknown is settled. A reservation waiting on
unknown experiment exposure while no stage is held leaves the campaign `running` with no
needs-operator reason or bound; only `no_progress` reports it, after an hour.

## States

`open` (a condition holds), `acknowledged` (someone has seen it; it is still listed), `resolved`
(the condition no longer holds). If a resolved condition returns, the same finding reopens and its
occurrence count goes up.

## Receipts

Each change is a recorded event with a `receipt_sha256` of the canonical evidence:
`campaign.stuck_detected`, `campaign.stuck_acknowledged`, `campaign.stuck_resolved`,
`campaign.stuck_settings_set`.

## Settings

Per project, set by a human only: `unchanged_seconds` (default 3600) and `lease_grace_seconds`
(default 300), each from 60 seconds to 30 days. They are heuristics: tune them to how long your
stages and reviews really take.

## Seeing findings

`tessera status --project-id P --owner-header H` ([ADR 0295](decisions/0295-tessera-status-plain-view.md))
lists the open findings in plain words next to the campaigns and cloud slots they concern, with how
long each has been seen and its next step; `--watch SECONDS` prints only when something changed.
It only reads: showing a finding does not acknowledge or act on it. Each finding also shows the
operator command to run, and the acting step's last record when the step is on.

## Acting on safe findings

[ADR 0295](decisions/0295-tessera-status-plain-view.md) addendum. `tessera serve
--campaign-stuck-act off|dry-run|on` (default `off`) and `--campaign-stuck-act-limit N` (1-10,
default 2). After each scan pass, the control service looks at up to 20 `open` findings with code
`attempt_outcome_unknown` or `stale_execution_lease` whose attempt is still `unknown`. For each one
it checks whether the existing operator command would accept. It runs only one of them:

| class | command | when | what the step does |
|---|---|---|---|
| `unclaimed_zero` | `reconcile-unclaimed-attempts` | the campaign is not finished and the attempt's verdict is `reconcilable` | `on`: runs the command's own code. The request event is marked `automatic: true`, `requested_by: campaign_stuck_act` in the same transaction; the runner unwinds at 0, releases the hold, requeues the stage under its own caps and records the unwind as automatic |
| `retryable_infra` | `reconcile-retryable` | control's records pass, control's own guardian read shows the frame closed (or `absent`), no output kept | never runs it, in any mode: records `record_only` (`closed_frame_needs_a_person`) with the guardian's bound. That reconcile stays a person's (ADR 0216, as amended by ADR 0295) |

- It acts as the principal the runner already acts as (the campaign's approver), and only when
  that principal is an owner. It uses no new key and is not the on-platform agent.
- `off` is the kill switch: no reads, no writes. `dry-run` records `would_act` and changes nothing
  else. At most `N` findings per pass are acted on (or would be); the rest wait for the next pass.
- Every outcome is a `campaign.stuck_action` event: finding id and occurrence, code, mode, class,
  command, outcome (`acted`, `would_act`, `refused`, `record_only`), reason, attempt, grant and
  settlement, `automatic: true`. A refusal by the step's own checks, or a `record_only`
  outcome, is recorded once per occurrence and reason and re-checked each pass. A refusal by the
  command itself is recorded once and the command is not called again at that occurrence.
- In `on`, only an `acted` record stops a finding at that occurrence; a `would_act` from an earlier
  `dry-run` does not, so switching from `dry-run` to `on` acts on what the preview listed.
- A lapsed lease on a live attempt, an acknowledged finding and every other code are left for a
  person (`record_only` or not considered). `tessera status` shows each finding's operator
  command and the step's last record. `GET .../campaign-stuck` gives that record as `last_action`.
- Changing the mode needs a control restart. Try `dry-run` first and read its records.

## Running it

The service scans periodically: `tessera serve --campaign-stuck-scan-seconds N` (default 300;
`0` turns it off). A scan can also be requested at any time, by a human or an agent with
`campaign:read`: that is deliberate, because a scan records findings and events and nothing else.
A scan reads the database only; it does not contact providers or workers. If a project's scan
raises, a `campaign.stuck_scan_failed` event (project id, exception class, consecutive failures) is
recorded at the first failure and every tenth after.
The failure counter is held in memory by the scanner and resets on restart, so a restarting project
that is still failing records a fresh first-failure event. The event carries no receipt digest, and a
later successful scan clears the counter without recording a recovery event.

Routes, under `/projects/{project_id}/campaign-stuck`:

| route | who | what |
|---|---|---|
| `POST scan` | a human, or an agent with `campaign:read` | scan now; idempotent |
| `GET` | a human, or an agent with `campaign:read` | list findings (filter by state) |
| `POST {finding_id}/acknowledge` | a human, or an agent with `campaign:cancel` | mark seen, with a short note |
| `PUT settings` | a human | set the two thresholds |

`tessera_mcp` tools: `tessera_list_stuck_campaigns` (lists; not marked read-only, because
`scan=true` records a detection) and `tessera_acknowledge_stuck`,
registered only when the credential's live scopes allow them.

## The agent loop

`tessera_agent.stuck_work_source.StuckWorkSource` offers a project's open findings to the standing
agent loop as candidate work, with the id `<finding id>:<occurrences>`. It only reads. Whether the
loop does anything is decided by its own policy (tier, identity, budget, kill switch); acknowledged
findings are not offered.

## Offering findings to the agent loop

`tessera-stuck-loop` ([ADR 0132](decisions/0132-stuck-loop-runner.md)) runs the standing loop on
this source. It is disabled by default: the policy file must set `enabled`, the example unit needs
an admission marker and starts by hand, and a kill-switch marker pauses it. It makes no model
call and, for each open finding, appends a `stuck_offered` receipt to a 0600 journal. With
`ack_on_offer` true (default false) it also acknowledges the finding. The credential needs
`campaign:read`, plus `campaign:cancel` only for acknowledgement. It never resumes, cancels,
approves, submits or changes settings; a person still acts. See `deploy/systemd/README.md`.

## Limits

Nothing has been run against a live deployment. A scan cannot see progress inside a provider, and a
worker that cannot reach the control plane looks like a dead one. A finding says what to look at,
not why.

## Fairness, pause exemption, and human takeover (v0.157.0)

- **Acting-step fairness:** findings already settled at their current occurrence do not consume any of the 20 per-pass evaluation slots. Remaining open findings rotate via an in-memory cursor so items waiting on a person cannot starve newer findings.
- **Steering-paused campaigns:** a running or stopping campaign paused by steering does not trigger a generic `no_progress` finding; other fault codes are still reported.
- **Submitted campaigns:** a stuck `submitted` campaign receives `approve_or_cancel_the_submitted_campaign` advice, and stored advice tracks the latest scan.
- **Human pause takeover:** a human operator may pause over an existing agent pause, switching `paused_by_role` to `human` and recording `campaign.paused` with `takeover: true`. Other duplicate pauses still return `409`.
