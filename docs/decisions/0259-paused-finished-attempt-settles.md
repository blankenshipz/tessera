# ADR 0259: A finished attempt measures and settles while its campaign is paused; a derive refusal a replay cannot change is not held

## Status

Accepted. Amends ADR 0237 (post-verification bookkeeping holds) and ADR 0253 (derive hold).
No schema change and no migration. Weakens no fail-closed budget, authority, trust or
evidence rule: a late or ineligible output is still never evidence (DESIGN 6.1), and a pause
still blocks only new reservations (ADR 0061, ADR 0167). A late output is always held, never
recorded as not recorded (amended by ADR 0260).

## Context

Three verified Salad segment-1 runs (`salad_verdict=ok`, output manifest recorded) finished
on campaigns that had been paused after their leases. The runner continued past exit as the
pause contract says: `resolve_attempt` and `link_artifacts` completed. Every
`derive_measurement` then refused with `Conflict`; the ADR 0237 rebuild abandoned the first
intent and the rebuilt one (ordinal 1 000 000) reached `held:5:Conflict`. For about two hours
the attempts stayed `resolved`, the stages `running`, the holds open and the measurements
empty, and stage status showed no `waiting_reason`. The only exit was the owner's
`replay-bookkeeping`, which would have refused the same way.

The pause was not the cause. The same shape reproduces unpaused with real stores and a
test-driven Salad executor. `ExperimentStore._read_retained_output` raised one message,
"Output has no eligible active retained placement.", for every ineligible case: no committed
placement, a `late` artifact, a quarantine status or classification change, retention not
active, a backend, hash or size mismatch, or a file over 1 MiB. ADR 0253 holds every derive
`Conflict` except a missing pointer value, so a durable ineligibility was replayed as if it
could clear. The production trigger is `late=1` on every file of every normally completing
Salad run: the live check's own completion stop fences the grant before the executor uploads
the sealed outputs. [ADR 0260](0260-completion-outputs-not-late-and-rejudge.md) records that
cause and fixes it; this ADR only classifies the derive refusals and must ship together with
it (see Consequences).

Every `Conflict` that can reach this derive, and how each is treated now:

| Refusal | Can a replay clear it? | Treatment |
|---|---|---|
| attempt revision is no longer current (either text) | yes, a fresh revision | held; rebuilt once at once, then bounded replays (ADR 0237) |
| output has no committed retained placement yet | yes, the custody commit is a separate call | held |
| output custody read failed its integrity check | no, but it may be corrupt custody | held, then needs operator (ADR 0253) |
| retention metadata unavailable | possibly | held |
| any other or new `Conflict` text | unknown | held (fail safe toward ADR 0253) |
| retained output has no finite numeric value at pointer | no | not recorded, `value_missing` (ADR 0253) |
| output is late, after the derive applied the ADR 0260 completion-output rule and it did not hold | not by a replay; only the owner's re-judge (ADR 0260) or a person's decision | held, then needs operator; never recorded as not recorded, never `metrics_incomplete` |
| output has no eligible active retained placement (status or classification not quarantined/unclassified, retention tombstoned, delete intent or deleted, size over 1 MiB) | no | not recorded, `output_ineligible` |
| output custody integrity mismatch (artifact hash or size differs from its placement) | no, but it may be corrupt custody | held, then needs operator (ADR 0253) |
| output retention degraded (an open storage incident; its own message from the evidence-reference check), or placed on a backend other than the configured one | an incident or operator configuration can be repaired | held |
| output not linked to this attempt's provenance | no | not recorded, `output_not_linked` |
| evidence artifact not in this project | no | not recorded, `output_not_in_project` |
| artifact reserved for deletion | no | not recorded, `output_reserved_for_deletion` |

## Decision

1. `_read_retained_output` refuses with closed messages: `RETAINED_OUTPUT_NOT_PLACED` (no
   committed placement or retention row), `RETAINED_OUTPUT_LATE`, and
   `RETAINED_OUTPUT_INELIGIBLE` (every other eligibility check, the message it used before).
   All are still `Conflict`; nothing an output must satisfy to be evidence changed.
2. `campaign_bookkeeping_hold.derive_refusal_code` maps a derive refusal that a replay cannot
   change to a closed code. `RETAINED_OUTPUT_LATE` never gets one: a late output stays a
   bookkeeping hold, so a paid run's late required metric is never settled as a permanent
   failure by a replay or an automatic retry.
   `is_holdable_refusal("derive_measurement", Conflict)` holds only when there is no such
   code. Other bookkeeping steps keep ADR 0237's rule unchanged.
3. A refusal with a code fails the derive intent at once (no rebuild, no held count). The
   runner records the measurement as not recorded with `derive_error_class` and the closed
   `derive_refusal` code (never the message), and the attempt moves to `measured` and on to
   settlement in the same pass. ADR 0239 then decides the stage as it would for any
   not-recorded metric: a required metric fails the stage as `metrics_incomplete`, which is
   honest for an output that is not evidence; an optional one lets it succeed.
4. Stage status (`agent_stage_status.stage_status`) names held bookkeeping on the latest
   attempt: `bookkeeping_held` lists step, slot, lower-case class, tries and
   `needs_operator`; when the attempt has no other waiting reason, `waiting_reason` is
   `bookkeeping_held:<step>` or, past the automatic bound, `bookkeeping_needs_operator:<step>`.
   Codes and counts only.
5. The pause is unchanged: the finished attempt measures and settles while paused, and a
   later stage stays `pending` with no attempt until the owner resumes.

## Consequences

- A paid, verified run whose metrics file is ineligible for a reason no replay can change
  (not linked, not in the project, reserved for deletion, a value missing at its pointer, or
  ineligible retention) no longer waits at `held:5:Conflict`. It settles, and the receipt
  shows why the value is missing.
- A **late** output is never recorded as not recorded. The derive first applies the ADR 0260
  rule, so a verified run's own outputs, late only because its own completion stop fenced the
  grant, are re-judged on time and measured. Any late output the rule refuses stays held. Past
  the automatic bound it shows as `bookkeeping_needs_operator:derive_measurement` in stage
  status, the attempt stays `resolved`, the hold stays held, and nothing is settled
  `metrics_incomplete`.
- This classification ships together with ADR 0260 in one change; neither is deployed alone.
- A remaining held class that is not a late output (a placement never committed, a custody
  integrity failure, degraded retention, a backend mismatch, or an unknown `Conflict`) still
  needs an operator after five tries, as in ADR 0237; it is now visible in stage status
  instead of an empty `waiting_reason`.
- This ADR gives no operator instruction for the existing late rows. ADR 0260 defines the
  owner's audited re-judge of them.

## Not done here (follow-up)

- Not deployed. Deploy only in a drain window with no live campaign and no held lease.
