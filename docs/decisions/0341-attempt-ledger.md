# 0341 — Attempt ledger and honest scoring harness

## Status

Accepted for the slice described here (an optional attempt and error-budget
ledger, a domain-neutral scoring harness, a control API, and propose-only MCP
tools). Not yet: linking experiment definitions or the ledger into campaign
specs, receipts, approvals or delegations; a desktop view. Every part is
optional: with no program created, experiment locks, campaign admission and
receipts behave exactly as they did before.

Builds on [ADR 0194](0194-experiments.md) (plan and gate experiments; each
lock is an attempt), [ADR 0192](0192-research-modules.md) (domain-neutral
Research base), and the `tessera_stats` library (ErrorBudget, deflated Sharpe,
and related moments).

## Context

ADR 0194 counts each locked experiment version as an attempt, but it left a
TODO: counting attempts across experiments for a multiple-testing correction,
and spending a reserved error budget honestly so a confirmatory test cannot
be repeated past the budget. Scoring also needed an explicit cost model, an
evidence class that is never silently pooled, and a proof that the harness
detects a planted signal and does not invent one on a null.

Campaign receipts stay on their existing read path. This slice does not edit
the receipt schema or wire the ledger into admission or delegation terms.

## Decision

### 1. An optional, domain-neutral attempt program

`tessera_control.attempt_ledger` records a program that groups experiments
and confirmatory tests. Nothing here is required. Trading may add vocabulary
(a per-turn cost and a kill rule on net Sharpe at that cost)
but does not ship a model, a real experiment, or vendor wiring. The cost and
the kill threshold are not defaults anywhere in code: they are pre-registered
in a plan (section 2).

Tables are created with the research-module migration (schema 99, renumbered at merge from
94; they take no schema number of their own). Rows are append-only by trigger. Ledger
entries are also hash-chained.

* `research_attempt_programs`: id `rprog_*`, a frozen ErrorBudget allocation
  (always the default 10% over six tests, front-loaded 4/2/1/1/1/1; the
  caller does not choose the scheme, slices, or test index). Optional
  `module_id` and `family` labels group programs for *N*. Opening another
  program does not change the allocation of an existing one, and does not
  reset family *N*.
* `research_attempt_program_experiments`: permanent enrollment of an
  experiment (`rexp_*`) in a program. Enrollment cannot be undone, so *N*
  cannot be shrunk by dropping an experiment.
* `research_attempt_entries`: id `rattempt_*`, kinds `enroll`,
  `experiment_lock`, `confirmatory_test`, `diagnostic`, `attempt`,
  `receipt_note`, `exclusion`. Confirmatory tests spend the next reserved
  slice in front-loaded order. A confirmatory test or a generic `attempt`
  always counts toward *N*; there is no caller override. An `exclusion` is
  an owner-only, reason-required record that leaves the excluded item on
  the chain and subtracts it from *N* at read time.
* `research_attempt_enrollment_proposals`: id `renroll_*`, a pending
  enrollment that does not take effect until the instance owner approves it.
* `research_attempt_program_scores`: id `rscore_*`, computed scores. Recording
  a score does not spend a slice.

Per-experiment attempts stay sourced from locked
`experiment_definition_versions` (ADR 0194). Cross-experiment *N* is
computed over the program's family: every program that shares an enrolled
experiment, a `family` label, or a `module_id`. *N* is the locked-version
count over every experiment in that family (each lock counted once), plus
`confirmatory_test` and `attempt` entries on any family program, minus
owner exclusions. Experiment-lock ledger rows are not added a second time.
Deflated Sharpe uses this family *N* via `tessera_stats`.

An optional hook on an experiment lock appends an `experiment_lock` entry
when that experiment is enrolled; it is a no-op otherwise, so lock behaviour
is unchanged until a program enrolls the experiment. Those entries are
deduped by `version_id`, so a later lock of identical content is still
chained.

Identity and scope are checked inside the ledger functions, not only at the
HTTP layer. Creating a program, enrolling, spending, excluding, and
recording a non-budget entry require the instance owner; proposals require
`experiments:propose`.

`record_run_attempt` is a library hook for a later linkage slice
(the experiments-linkage slice). After a Trading run is admitted, that
slice should call it so the run is recorded as a counting `attempt` on
every program that enrolls the experiment or names the module. This slice
does not read or write campaign specs, receipts, approvals, or delegations.

Campaign receipts, when a ledger entry names a campaign, are read only
through `load_verified_receipt`. This module does not import or write
`campaign_receipts`.

### 2. Honest scoring harness

`tessera_control.scoring_harness` scores a provided series of period gross
returns and turnovers under an explicit basis-points-per-turn cost model.
`net_sharpe` is annualised (the per-period ratio times
`sqrt(periods_per_year)`, default 252). Results are tagged `replay` (the
default), `revised` or `live` (only for a clock-sealed forward run) and those
classes cannot be pooled. Intervals use a moving-block bootstrap. A planted-signal battery and
random-label / trivial-rule nulls show that the harness detects real edge and
does not invent it. Dated-row cuts use a plain mapping interface (`known_at`,
`event_time`, `entity`, `field`, …) and do not depend on the connectors kit.

A `gate` score (the default role) is bound to the locked plan and a verified
receipt (`score_terms`): it names a `campaign_id` whose receipt verifies; its
cost, kill threshold, evidence class, annualisation and bootstrap
(`n_resamples`, `seed`) are the `scoring` terms
of the pinned module's locked plan (a request may omit them or repeat them
exactly; a different value is refused with `score_terms_differ_from_plan`; a
campaign with no module or plan terms gets `scoring_terms_missing`); its
returns must be an output of that receipt (`score_output_unbound`: the output
file is the canonical JSON of the returns list, and its sha256 is
`periods_digest`; `score_terms.periods_bytes` gives those bytes, with both
numbers as floats so an integer `0` is written `0.0`, and a Trading stage
writes them with `tessera_trading.write_periods_output`); its series is the plan's
`scoring.series`: under `reference_adjusted` every period carries `reference_return` and
`reference_scale` (else `score_series_incomplete`), the scorer scores
`gross_return - reference_scale * reference_return` and costs only the book's turnover, and
the bound output is the five-key form of those bytes; under an absolute plan a period carrying
either field is refused (`score_series_unplanned`); each of the plan's `scoring.criteria`
needs its per-period series in `evidence_series` (else `score_evidence_missing`; a series the
plan does not declare, or any series under a plan with no criteria or on a diagnostic, is
`score_evidence_unplanned`), with exactly the returns' periods in order
(`score_evidence_misaligned`), and its `series_digest` (the name is in the bytes) must be an
output of the same attempt as the returns (`score_evidence_unbound`); the scorer bootstraps
each series with the plan's level, block length, resamples and seed, the result is `killed`
when the net-Sharpe rule or any criterion fires, and the binding names each series digest
under `evidence` (the framework sees one number per period; it does not prove how each value
was computed); and the planted-signal and null battery must pass under the
plan's own terms (`honesty_battery_failed`). The plan digest is part of the
score's `input_digest`. A `diagnostic` score may choose its own terms and is
never gate evidence. A planned diagnostic, one whose label the plan declares in
`scoring.diagnostics`, is refused with `score_plan_mismatch` unless the campaign's receipt
binds the module's current plan, the same binding a gate score requires.

Trading gate v2 adds these rules to a gate score, each failing closed with a 409 and its code:

* **Scored stage.** When the locked plan sets `scoring.gate_stage`, the returns must be an
  output of that stage's final succeeded attempt; any other gate stage is
  `score_stage_not_planned`. A plan that names no stage leaves any gate stage scoreable.
* **Unscored plan.** When the campaign's receipt binds a plan version marking
  `scoring.unscored`, or its module's current plan marks it, every gate and diagnostic score
  (compute and record) is `score_plan_unscored`; so is a campaign-less diagnostic in a program
  whose module's current plan marks it.
* **Every fold.** When the campaign's module declares a split policy, the scored stage's fold
  locks must test exactly the plan's declared test years, whether or not the plan sets
  `gate_stage`: a single fold's stage in a multi-year plan, a stage with no `gate_evidence`, a
  module that is not registered, a policy that cannot be read or a lock that cannot be verified
  is `score_stage_partial`. A module without a split policy is not checked.
* **Pinned inputs on every gate stage.** Every gate stage's final attempt must have succeeded
  and received each input the module's plan pins, not only the producing one
  (`score_pinned_input_missing`, naming the stage). This proves delivery, not use.
* **Stage declarations.** The request field `declarations` carries one declaration per (plan
  `scoring.declarations` entry, gate stage). Each must be an output of that stage's final
  succeeded attempt (`score_declaration_unbound`; the stage key is in the bytes, so one stage's
  file cannot stand for another's); a missing one is `score_declaration_missing`; a different
  kind or rule id is `score_declaration_rule_mismatch`; a `basis_digest` that is not the
  module's pinned digest of the plan's `basis` is `score_declaration_basis_mismatch`. A
  malformed or duplicate declaration, `excluded_rows` above `candidate_rows`, one the plan does
  not ask for, one for a stage that is not a gate stage, or any under a plan with none is
  `score_input_invalid`. This proves the files were output and agree with the plan, not that
  the rows were left out.

The stored gate score's `binding` keeps `plan_digest` and `experiment_id` and gains keys only
when they apply, so existing bindings and digests do not move: `evidence` (`{criterion name:
series digest}`) when the plan has criteria, `declarations` (`[{name, stage_key, digest,
rule_id, candidate_rows, excluded_rows}]`) when it has declarations, `stage_key` when the plan
names its stage or the scored stage names a lock set, and `split_locks` (`[{lock_id,
membership_digest}]` in listed order) when the scored stage names a lock set (ADR 0049), so the
score itself names every lock it rests on. Amended 2027-01-01: score answers show a private plan's
`plan_digest` and `experiment_id` to the instance owner only
([private plan references](../trading-read-surfaces.md#private-plan-references)). The stored binding and `result_digest` are unchanged.

The result gains keys only when they apply: `series` (`{kind, mean_scale, min_scale,
max_scale}`), `book_gross_returns`, `reference_returns` and `reference_scales` for a series
that is not absolute; `criteria` and `killed` when the plan has criteria; and `diagnostic`
(`{label, planned, source_bound}`) for a diagnostic with a label or a campaign.

A diagnostic never carries a binding: the store refuses a binding on any role but `gate`, and
a label on a gate score (`score_input_invalid`). Its request may add `label` (an identifier,
never `gate`) and `series` (`absolute`, `reference_adjusted` or `reference_unit_scale`); a gate
request may send neither. A label that the campaign's locked plan declares under
`scoring.diagnostics` takes its cost and series from that entry and its other terms from the
plan (`planned: true`; a differing value is `score_terms_differ_from_plan`, and `bps_per_turn`
may be omitted); any other label is ad hoc (`planned: false`). `source_bound` says whether the
returns are an output of a final succeeded attempt of any stage of the run; it is information,
never a gate. So a fold stage's output may be scored only as a diagnostic.

### 3. Control API and propose-only MCP tools

The control API is at `/attempt-programs`. It stays off `/experiments`, which
names experiment definitions (types such as `plan` and `gate`; list filters
are `?type=` in the unified naming). Enrollment refers to an experiment by
id (`rexp_*`), so it stays compatible if definition routes move under
`/experiments`.

Pydantic request models validate bodies. Refusals that carry a stable code
return HTTP 409 with `code` and `detail`. Documented codes include
`budget_exhausted`, `slice_already_spent`, `already_enrolled`,
`enrollment_already_pending`, `enrollment_not_pending`,
`experiment_not_enrolled`, `receipt_missing`, `ledger_chain_broken`,
`exclusion_not_found`, `already_excluded`, and `reason_required`.
`slice_already_spent` remains a trigger-level guard if a slice is written
twice; callers no longer pick a `test_index`.

Who may do what:

* **Read** programs, attempts, budget status and scores: a human of the
  instance, or an agent with `experiments:read`.
* **Propose** an enrollment or a score: a human of the instance, or an agent
  with `experiments:propose`. A proposal does not enroll or spend.
* **Create a program, enroll directly, approve or reject an enrollment,
  spend a reserved test, exclude a counted attempt, or record a non-budget
  ledger entry:** only the instance owner (the owner's `human_session`, or
  the root owner credential labelled `desktop-owner`). There is no
  delegation rule and no decide-delegated scope in this slice. Exclusions
  are posted at `POST /attempt-programs/{id}/exclusions`.

MCP tools reuse `experiments:read` and `experiments:propose`. They are
`tessera_attempt_programs_list`, `tessera_attempt_program_status`,
`tessera_attempt_budget`, `tessera_attempts_list`, `tessera_attempt_status`,
`tessera_attempt_scores_list`, `tessera_attempt_score_status`,
`tessera_attempt_enroll_propose`, and `tessera_attempt_score_propose`. There
is no tool that spends, enrolls, locks, or excludes.

## What this does not do

* It does not bind programs or scores on a campaign spec, receipt, approval
  or delegation. `record_run_attempt` is the hook that later slice should
  call after admission; this slice does not wire it.
* It does not add `attempt_rule` or any new credential scope.
* It does not change published JSON Schemas, or existing spec, terms or
  receipt digests.
* It does not ship a predictor, a private experiment, or a desktop page.

## Consequences

Operators can count attempts across a family of programs and refuse a
confirmatory test past the reserved ErrorBudget, with scores that state
their cost and evidence class. A new program in the same family does not
reset *N*. Agents can inspect the ledger and propose enrollments or scores;
they cannot spend the budget, exclude an attempt, or lock an experiment.
Ledger paths stay at `/attempt-programs`, next to the unified `/experiments`
surface.
