# Adaptive series, experience batches and compute profiles

This page describes three Python contract modules in `src/tessera_control/`:

| Module | Question it answers |
| --- | --- |
| `campaign_series.py` | May this proposed search round run, and must the series stop? |
| `experience_batches.py` | May these records feed a training or recalibration attempt? |
| `compute_profiles.py` | May this workload be placed here, and what is its maximum cost? |

**Current status:** these are validation and calculation functions. The
[control API](#control-api) and the [`tessera` commands](#command-line) run them on stored project
data. No desktop screen or worker uses them yet. They do not launch work, contact a provider, hold
funds or grant approval. Code that calls the modules directly must supply trustworthy inputs, store
the results and obtain the separate approvals described in the [design](../DESIGN.md).

None of the modules defines a database table or writes to the database. Compute profiles
are operator configuration and need no table. Only `admit_experience_batch` reads the
database, to check [stored lineage and sealed digests](#admission-reads-stored-evidence).

All contract values are frozen dataclasses. Money is always an integer number of
cents. Digests are SHA-256 written as 64 lowercase hexadecimal characters with no
prefix. The one exception is `HardwareProvenance.container_digest`, which uses the
container image form `sha256:<64 hex characters>`. Malformed values raise an
error with a stable `code`. Checks that can find several problems return them all
together, and `raise_for_issues()` or `raise_for_refusal()` turns such a result into
an exception.

- [Digests](#digests)
- [Adaptive campaign series](#adaptive-campaign-series)
- [Experience batches and holdout contamination](#experience-batches-and-holdout-contamination)
- [Compute profiles and lease budgets](#compute-profiles-and-lease-budgets)
- [Control API](#control-api)
- [Command line](#command-line)
- [What callers must provide](#what-callers-must-provide)

## Digests

All three modules compute digests with the repository's one canonicalizer,
`store.canonical_digest`. `digest_values.py` prepares the values for it:

- A number that may be fractional is digested as plain decimal text, such as `0.02`, and
  never as a float. The digest therefore does not depend on how a JSON encoder prints
  floats. A raw float left in a payload is refused.
- Equal numbers have equal digests: `1` and `1.0` agree, as do `-0.0` and `0.0`.
- In free-form values (candidate parameters and outcome labels), numbers are tagged as
  `{"number": "0.5"}` and objects as `{"object": {...}}`. The number `0.5` and the text
  `"0.5"` therefore have different digests.
- Fields that are always integers, such as cents and counts, stay JSON integers.

The order in which records, candidates, inputs, parameters or allowed values are listed
does not change a digest. The checkpoints of an external job are a sequence, so their
order does count.

The `to_payload()` methods return this digested form. Use the object's own fields to read
the original numbers.

## Adaptive campaign series

An adaptive series runs several search rounds, using earlier results to choose the
next candidates. The limits and methods are fixed before the first round. An
acquisition stage (the code that chooses candidates) can only propose a round
within them.

### The locked series

`CampaignSeriesSpec` contains the series ID, the objective name and its direction
(`maximize` or `minimize`), and four parts:

| Part | Contents |
| --- | --- |
| `SearchSpaceSpec` | Parameters, candidate source and allowed oracle levels |
| `AcquisitionConfig` | Adaptive method, fallback method, code digests, objective-set digest, exploration setting and minimum calibration coverage |
| `SeriesLimits` | Maximum rounds, candidates per round, spend per round, total spend and wall-clock time |
| `StoppingPolicy` | Patience, minimum improvement, optional target and calibration-failure behavior |

An oracle is whatever scores a candidate, such as a simulation or a measurement;
an oracle level names one of the scoring options the series allows.

`canonical_digest()` identifies the whole specification. Reordering the parameters
or oracle levels does not change it.

Each `ParameterBound` has one of three kinds:

- `continuous`: a finite number within an inclusive range.
- `integer`: an integer within an inclusive range.
- `categorical`: one of the listed string, integer or boolean values. Types must
  match, so `True` does not satisfy an allowed value of `1`.

### Checking a proposal

An `AcquisitionProposal` names its series, round, method, code digest, input digests
and candidates. Each `CandidateProposal` includes parameter values, an oracle level
and an estimated cost.

`validate_acquisition_proposal` returns a `ValidationResult` listing every issue.
`require_valid_proposal` performs the same check and raises if there are any.

| Area | Refusal codes |
| --- | --- |
| Series and round | `series_mismatch`, `series_stopped`, `external_request_outstanding`, `round_index_out_of_range`, `round_index_mismatch` |
| Method and code | `acquisition_method_mismatch`, `fallback_acquisition_required`, `acquisition_code_digest_mismatch` |
| Inputs | `duplicate_input_digest`, `input_not_visible`, `adaptive_inputs_required` |
| Candidate list | `no_candidates`, `too_many_candidates`, `duplicate_candidate_id` |
| Search space | `unknown_parameter`, `missing_required_parameter`, `non_string_parameter_name`, `invalid_parameter_type`, `non_finite_parameter`, `parameter_out_of_range`, `invalid_categorical_value`, `oracle_level_not_allowed` |
| Budget | `estimated_cost_below_floor`, `round_budget_exceeded`, `total_budget_exceeded` |

**Required facts.** Both functions require these arguments. Omitting one raises
`TypeError`, because assuming a value would disable a check:

| Argument | Meaning |
| --- | --- |
| `settled_rounds` | Every settled round; empty for a new series |
| `elapsed_wall_clock_seconds` | True age of the series, including time an external request was open |
| `outstanding_request_digests` | Digests of the series' external requests that are not closed |
| `oracle_level_min_cost_cents` | Minimum price for each oracle level, or an explicit `None` |

Issues about candidates are ordered by candidate ID, so the result does not depend on the
order in which the proposal lists them.

**Inputs.** The caller supplies `visible_result_digests`, the results the acquisition
stage was allowed to read. That list is empty by default, so a declared input that the
caller has not listed is refused. After round zero, an adaptive proposal must declare
at least one input; otherwise it is refused with `adaptive_inputs_required`. A fallback
round may declare none.

The validator compares *declared* inputs with the caller's list. It cannot observe an
undeclared read inside the acquisition container. Preventing those reads is the job of
the container's mounts and network rules.

**Cost.** Candidate costs are the proposer's own estimates, so a proposer could report
low costs to fit the budget. To prevent this, pass `oracle_level_min_cost_cents`, the
control plane's minimum price for each oracle level. A candidate priced below its level's
minimum is refused with `estimated_cost_below_floor`. The mapping must cover every
allowed oracle level (`cost_floor_missing`). With an explicit `None`, no floor is enforced
and `cost_floor_digest` in the result is `None`.

**Result.** A valid result has a proposal digest. It means that the proposal fits the
series, not that anyone approved it or that the candidates are scientifically sound.
Every result, valid or not, has the `plan_digest` of the specification it was checked
against.

### What can be digested

`proposal_digest()` checks parameter values at every level of nesting:

- NaN and infinity are refused with `non_finite_parameter`.
- Parameter names and nested keys must be strings. JSON would otherwise write both `1`
  and `"1"` as the same key. Other keys are refused with `non_string_parameter_name`.
- Values JSON cannot represent, including integers too long for Python to write as
  text, are refused with `invalid_parameter_type`.

### Running a round as a campaign wave

`proposal_wave_request` turns a validated proposal into the request that
`campaign_wave.expand_wave` takes. Each candidate becomes one arm: the candidate ID is the
arm name and its parameters fill the template's placeholders. The wave's budget ceiling is
the proposal's estimated cost.

The function checks the request by expanding it, and submits nothing. Submitting the wave
is a separate step, and each of its campaigns still needs its own approval.

| Refusal code | Reason |
| --- | --- |
| `proposal_not_validated` | The validation result is a refusal, or is for another proposal or plan. |
| `wave_mixes_oracle_levels` | The candidates ask for different oracle levels. A wave cannot record a level, so use a template for one level. |
| `wave_invalid` | The wave cannot be expanded. The error's issues carry the wave's own codes. |

A wave holds at most 64 arm-and-seed combinations, and arm names have a narrower format
than candidate IDs. A series may allow more candidates per round than one wave can run.

### Calibration and fallback

An adaptive method relies on its uncertainty estimates. Calibration coverage, a
value from zero to one, measures how well those estimates hold on data the
acquisition model was **not** fitted to. If coverage is unproven, the next round
must use the fallback method named in the specification:

| Situation | Next method | Fallback reason |
| --- | --- | --- |
| First round, with calibration accepted when the series was locked | Adaptive | None |
| First round, without accepted calibration | Fallback | `calibration_not_established` |
| Latest round has no coverage measurement | Fallback | `calibration_not_measured` |
| Latest round is below the minimum | Fallback | `calibration_below_minimum` |
| Latest round meets the minimum | Adaptive | None |

Only the latest settled round counts, because an older measurement does not
describe the current model. A fallback round that measures adequate coverage allows
the next round to be adaptive again.

The choice is deterministic: the same specification and settled rounds always
require the same method and code digest. The module does not inspect the fallback's
algorithm. Whoever locks the series must choose a suitable non-adaptive method, such
as a fixed design or seeded random sampling. If no separate fallback digest is given,
the adaptive code digest must cover both methods.

### Settled rounds and attempt counts

`SeriesRound` records a finished round: its proposal digest, attempt counts, spend,
duration, best metric, calibration coverage and whether it used the fallback. A
missing metric means the round produced no usable measurement. Set `wave_label` to the
campaign wave the round ran as.

A best metric needs `best_metric_level`, the oracle level that measured it
(`metric_level_mismatch`). All best metrics in a series must come from the same allowed
level, because a cheap simulation and a measurement are not comparable.

A history that contradicts itself raises an error:

| Code | Reason |
| --- | --- |
| `round_sequence_invalid` | Rounds do not start at zero, are not contiguous, or have settlement times that go backwards. |
| `round_proposal_reused`, `round_wave_reused` | Two rounds name the same proposal or wave label. |
| `external_request_reused`, `settlement_artifact_reused`, `round_campaign_reused` | Two rounds use the same external request, artifact or linked campaign. |
| `oracle_level_not_allowed`, `fidelity_mixed` | A best metric comes from a level the series does not allow, or from a different level than another round's. |

Set `series_plan_digest` to the digest of the plan the round ran under. A round that
names a different plan raises `round_plan_mismatch`.

Settled rounds are also rechecked against the locked plan. Any departure appears in
`history_flags`, on both `StoppingDecision` and `ValidationResult`, with a code, round
index and message:

| History flag | Meaning |
| --- | --- |
| `round_spend_exceeded_cap` | The round spent more than the per-round cap. |
| `round_candidates_exceeded_cap` | The round considered more candidates than the per-round limit. |
| `history_acquisition_method_violation` | The round used the adaptive method when the fallback was required, or the reverse. |
| `round_not_bound_to_plan` | The round has no `series_plan_digest`, so its plan cannot be confirmed. |
| `round_settlement_incomplete` | The owner closed the round's external request with items missing. |

A flag is an audit fact, not a refusal. The spend and attempt counts are kept in full,
and a flag alone neither stops the series nor invalidates the next proposal. The caller
must decide how to act on it.

`AttemptAccounting` totals the experiments locked, campaigns run and candidates
considered. Report these totals with any best result, because the best of 500
candidates is weaker evidence than the best of five.

### Rounds that use an external oracle

An [external oracle](external-oracles.md), such as a laboratory, can take weeks to answer.
No campaign, stage or round waits for it. The request is the wait:

1. The first campaign drafts a request and ends. Its receipt names the request.
2. The owner releases the request, which then waits on its own. It holds no worker, grant,
   lease or campaign slot.
3. When the request closes, its receipts form a content-addressed settlement artifact.
4. A second campaign pins that artifact as an ordinary input and scores it.
5. The round settles, with an `ExternalOracleLink` that connects both campaigns, the
   request and the artifact.

`ExternalOracleLink.from_settlement` builds the link from an `OracleSettlementArtifact`
and recomputes the artifact's digest. The link is refused in these cases:

| Code | Reason |
| --- | --- |
| `settlement_not_final` | The request is not `settled`, `canceled` or `failed`, so it has no artifact. |
| `settlement_items_mismatch` | A settled request has missing items, or one the owner closed does not list them. |
| `scoring_campaign_not_separate` | One campaign is named as both the drafting and the scoring campaign. |
| `settlement_not_pinned` | The scoring campaign's inputs do not include the settlement artifact. |

A round with a link must count at least two campaigns, and its spend must include the
request's settled cost (`external_round_accounting`).

There is no waiting round. While a request is open, its round does not exist yet, and
every proposal is refused with `external_request_outstanding`. The series' wall-clock
cap keeps running, so set it with the oracle's delay in mind.

The released request must reserve its own maximum cost against the program budget until it
is settled or confirmed canceled. These functions do not make that reservation, and the
remaining budget they report does not subtract it. They also cannot tell whether a
protocol is sealed. Releasing a sealed protocol once and scoring it once belong to the
request store and the [holdout claim](decisions/0068-sealed-holdout-evaluation-stages.md).

### Stopping rules

`evaluate_series_stopping` checks six rules and returns every one that applies. If
any applies, further proposals are refused with `series_stopped`.

| Stop reason | Applies when |
| --- | --- |
| `max_rounds_reached` | The number of settled rounds reaches the limit. |
| `total_budget_exhausted` | Recorded spend reaches the total cap. |
| `wall_clock_cap_reached` | Elapsed time reaches the cap. Elapsed time is never taken as less than the sum of the round durations. |
| `target_reached` | The best metric meets the target, if one is set. |
| `calibration_failure` | Any adaptive round measured coverage below the minimum. This rule is on by default and can be disabled when the series is locked. |
| `diminishing_returns_patience` | The configured number of consecutive rounds passes without sufficient improvement. |

Low coverage during a fallback round does not trigger `calibration_failure`; it only
keeps the series on the fallback method. If the rule is disabled, low coverage in an
adaptive round also leads to fallback instead of stopping.

For the patience rule, the first measurement sets the reference. The reference then
moves only after a sufficient improvement, so several small gains can add up to one.
A round without a measurement counts as no improvement.

Stopping is final. Once a rule applies to the settled rounds, no later round can clear it.
For patience, the longest run without improvement counts, not only the latest one.

Remaining amounts in the `StoppingDecision` never go below zero, but
`total_spend_cents` keeps the actual spend even when it exceeds the cap.

## Experience batches and holdout contamination

An experience batch lists the records offered to one training or recalibration
attempt. The checks keep sealed evaluation data out of that attempt and keep failed
records visible.

### Batch contents

| Type | Purpose |
| --- | --- |
| `ExperienceBatch` | Records, admissions, failure clusters, the consuming attempt and the batch's replay level |
| `ExperienceRecord` | One episode or candidate outcome, with its artifact, source, generator or policy, origin, labels and replay level |
| `AdmissionEntry` | Whether one record is admitted and, if not, an optional reason code |
| `FailureCluster` | Related failures, the digest of the grouping method and a reviewer status of `pending`, `confirmed` or `dismissed` |

Record origins are `demonstration`, `correction`, `autonomous`, `simulated`,
`computed`, `synthesized`, `literature` and `physical_trial`.

Two functions check a batch and return an `ExperienceAdmissionResult`:

| Function | Evidence | `authoritative` |
| --- | --- | --- |
| `admit_experience_batch` | Reads lineage and sealed digests from the control database | `True` |
| `evaluate_experience_batch` | Uses the graph and holdout list the caller supplies | `False` |

Only `admit_experience_batch` decides whether a batch may be used. The other is for tests
and previews, because a caller could supply an empty graph.

One refusal refuses the whole batch; neither function quietly drops a record to make a
batch pass.

### Sealed and quarantined records

Each record declares two facts. Neither has a default, and leaving one out is a refusal:

| Field | Values |
| --- | --- |
| `data_class` | `public`, `private_derived`, `sealed` |
| `evidence_status` | `valid`, `quarantined` |

Results of a holdout or a sealed request are `sealed` until its claim closes. A receipt is
`quarantined` when it is no longer trusted, for example because the signing key was
compromised.

| Refusal code | Reason |
| --- | --- |
| `sealed_record` | The batch contains a sealed record, even an excluded one. The record itself carries its outcome. This also covers an excluded record that declares another class but whose artifact or archived log is sealed. |
| `data_class_undeclared` | A record, admitted or not, has no data class. |
| `quarantined_record` | A quarantined record is admitted. It may be listed as excluded. |
| `evidence_status_undeclared` | An admitted record has no evidence status. |
| `quarantined_ancestor` | An admitted record matches or descends from a quarantined record in the same batch. |

`evidence_status` is the caller's declaration. The control database has no table of oracle
receipts yet, so it cannot be checked there. Do not confuse it with the `quarantined`
custody status that every stored artifact has. That status says nothing about trust in a
receipt.

### Failures stay visible

- Every record needs exactly one admission entry.
- An excluded failure needs a reason code. Without one, the batch is refused with
  `failure_exclusion_reason_required`.
- Reason codes are lowercase identifiers chosen by the caller, such as
  `sensor_dropout`. An admitted record cannot have one.
- Records and failure clusters must agree on membership, and only failed records can
  join a cluster.
- Every result reports total, admitted and excluded failures, plus a count for each
  exclusion reason, whether or not the batch was accepted.

### Lineage and sealed holdouts

A `LineageEdge` links a child artifact to a parent by digest. The relation must be
one of four values:

| Relation | The child artifact |
| --- | --- |
| `derived_from` | Was produced from the parent |
| `trained_from` | Was trained using the parent |
| `labels_from` | Took its labels from the parent |
| `evaluated_on` | Was evaluated on the parent |

All four count as contamination. `evaluated_on` is included because a policy scored
on a holdout may have been selected for that score.

For each admitted record, `check_holdout_contamination` starts from the artifact
digest, the generator or policy digest and any archived-log digest. It follows
`LineageGraph` through any number of parents and handles cycles and shared ancestors.
A direct match with a sealed holdout is a path of zero hops.

The check also runs in the opposite direction. If a sealed holdout descends from an
admitted record, the attempt would learn from data that the holdout was built from. Both
directions refuse the batch:

| Refusal code | Leak | Record digests checked |
| --- | --- | --- |
| `holdout_contamination` | The record matches or descends from a holdout | Artifact, generator or policy, archived log |
| `holdout_descends_from_admitted` | A holdout descends from the record | Artifact, archived log |

The second check omits the generator or policy because the batch does not contain it. A
record and a holdout that only share a simulator or an earlier parent are therefore not
a leak.

For example, this chain contaminates the record in three hops:

```text
record artifact --derived_from--> policy --trained_from--> dataset --labels_from--> sealed holdout
```

Each `ContaminationViolation` names the record, the role of its digest, the holdout, the
`direction` of the leak and one shortest witness path. The path runs from descendant to
ancestor and lists each digest and relation, so a reviewer can see why the batch was
refused.

For an excluded record, only its artifact, its archived log and the files they list are
checked. A match is refused with `sealed_record`. Its lineage is not followed. The report and
the admission result include `lineage_graph_digest` and `sealed_holdout_digests_digest`, which identify exactly
which edges and holdouts were checked. For stored evidence, the edges include those from each
snapshot or manifest to its files. Neither digest depends on order.

### Admission reads stored evidence

`admit_experience_batch(connection, batch, org_id=..., project_id=...)` takes a control
database connection, and the organization and project of the authenticated caller. It
accepts no lineage or holdout list. In one consistent read, it collects:

- the project's whole [artifact lineage](artifact-lineage.md);
- every digest from `campaign_holdout.sealed_digests`: claimed partitions, partitions that
  approved campaigns declare, and snapshots that locked plans seal;
- the non-empty files of those sealed snapshots, because a record usually names one file;
- the files of every stored snapshot and stage manifest among the records, the sealed digests
  and their ancestors;
- which of those digests a holdout stage produced, in any project of the organization. This
  covers every non-empty file in the stage's manifests, not only its declared outputs.

A snapshot or manifest counts as a descendant of each non-empty file it lists. A copy of a
sealed file is therefore found under another digest, and so is a leak through the lineage of
one file. In reverse, a holdout that descends from one of a record's files descends from the
record. A quarantined record's files are quarantined with it.

A declaration cannot override this evidence. A record declared `public` is still refused if
its artifact is a sealed file.

| Refusal code | Reason |
| --- | --- |
| `project_not_found` | The project does not exist in that organization. |
| `unknown_provenance` | An admitted record's artifact, generator or policy, or archived log has no lineage node. |
| `sealed_stage_output` | An admitted record matches or descends from a holdout stage's output. A stage whose specification cannot be read counts as one. |
| `lineage_over_limit` | The project's lineage exceeds the export limit. A partial graph could hide a leak. |
| `lineage_unreadable`, `sealed_digests_unreadable`, `snapshot_inventory_unreadable`, `stage_outputs_unreadable`, `stored_evidence_unreadable` | That evidence could not be read. |

If evidence cannot be read, `contamination` is `None` and the batch is refused. Problems
within the batch itself are still reported. `lineage_export_digest` identifies the exact
lineage rows that were read.

The function never writes. The answer can change when new lineage or seals are recorded, so
call it inside the write transaction that records the admission.

**What this cannot show.** Stored lineage is attributed bookkeeping: people enter it, and
Tessera does not check it against the bytes. The function refuses an artifact nobody
registered, but it cannot find an edge nobody recorded. A registered artifact with no
parents may be original data, or its parents may simply be missing. Accepted means that no
leak was found in the records, not that there is none.

The check is deliberately stricter than some other rules. Files in a sealed snapshot stay
refused here even after the plan's own window for them was released, and holdout-stage
outputs stay refused after their claim closes. A file that a sealed snapshot or a holdout stage
shares with ordinary data, such as a common configuration file, is refused as well.

### Outcome labels

Labels are single JSON values. Numbers must be finite, and integers can have at most
4,300 digits; anything else is refused with `invalid_outcome_labels`.

### Replay levels

A replay level states what repeating a record can establish. From strongest to
weakest, the levels are `bytes_verified`, `deterministic`, `statistical` and
`not_replayable`.

- Only `simulated` and `computed` records can claim `deterministic` replay. A
  physical trial cannot be repeated exactly.
- Records of any other origin, including physical trials, can claim `bytes_verified`
  only with an archived-log digest. The claim then covers the log's bytes, not the
  physical event.
- A batch cannot claim a stronger level than any record it admits. A `deterministic`
  batch cannot admit records from non-digital origins at all.

### Recalibration creates a new oracle version

Recalibration does not rewrite earlier scores. Each record keeps the
`oracle_version` that scored it, and a recalibration batch must name a new version in
`oracle_version_produced`. Without one it is refused with `oracle_version_required`.

A training batch cannot produce an oracle version (`oracle_version_not_applicable`).
A new version also cannot reuse one already present on a record in the batch
(`oracle_version_reused`). This check sees only the current batch, so the caller's
storage must enforce uniqueness across all history.

## Compute profiles and lease budgets

A `ComputeProfile` declares what a workload needs: required capabilities, allowed GPU
classes and counts, latency needs, maximum lifetime and hourly rate. The rate covers
the whole lease, including all GPUs.

`operator_approved` is `False` unless it is set explicitly. An unapproved profile can
exist as a draft, but placement, reservation and receipt validation all refuse it.

### Topologies and profile kinds

| `ExecutionTopology` | Meaning | Allowed `ProfileKind` values |
| --- | --- | --- |
| `colocated_simulation` | The policy and simulator run together | `batch_gpu`, `xla_batch`, `sim_gpu`, `inference_service`, `multi_gpu_train` |
| `private_service_lease` | A private service is leased for a limited time | Same as above |
| `external_multinode_job` | An outside scheduler runs the job; Tessera only records a receipt | `cpu_hpc`, `cluster_train` |

Only `cpu_hpc` can declare zero GPUs.

### What each kind must declare

A profile cannot be created without the minimum declarations for its kind:

| Kind | Required in `required_capabilities` | Other required fields |
| --- | --- | --- |
| `batch_gpu` | `gpu-memory:<value>`, `checkpointing` | GPU classes |
| `xla_batch` | `precision:<value>`, `compile-cache:<value>`, `memory-preallocation:<value>` | GPU classes |
| `sim_gpu` | `driver:<value>`, `headless-rendering`, `simulator-digest:<value>`, `parallel-environments:<value>` | GPU classes |
| `cpu_hpc` | `cpu-cores:<value>`, `memory:<value>`, `scratch:<value>`, `license:<value>`, `scheduler:<value>` | None |
| `inference_service` | `latency-target:<value>`, `warm-up:<value>`, `concurrency:<value>` | GPU classes, `max_lifetime_seconds` |
| `multi_gpu_train` | `interconnect:<value>` | GPU classes and counts, `checkpoint_interval_seconds` |
| `cluster_train` | `nodes:<value>`, `rank-contract:<value>`, `rendezvous:<value>`, `all-or-nothing-start` | GPU classes, `checkpoint_interval_seconds` |

An entry with `<value>` needs text after the colon, such as `gpu-memory:24gb`. The
validator checks that a value is present, not whether it is sensible. Profiles may
declare further capabilities.

A missing capability is refused with `capability_declaration_missing`, and a missing
checkpoint interval with `checkpoint_interval_required`. If both apply, the error's
`reason_codes` lists both.

Placement compares each whole string exactly. A provider that reports `gpu-memory:48gb`
does not satisfy `gpu-memory:24gb`; it must report every value it supports.

### Placement: unknown means refused

`ProviderCapabilities` contains only what a provider explicitly reports.
`validate_profile_placement` treats anything unreported as unsupported and returns
every reason for refusal:

| Refusal code | Reason |
| --- | --- |
| `profile_not_approved` | The profile has no operator approval. |
| `external_job_not_placeable` | An outside scheduler places this kind of job. |
| `capability_not_reported` | A required capability is not reported. |
| `gpu_class_not_allowed` | The profile does not allow the requested GPU class. |
| `gpu_class_not_reported` | The provider does not report the requested GPU class. |
| `gpu_count_not_allowed` | The count is outside the profile's range. |
| `gpu_count_not_supported` | The provider has too few GPUs on one host. |
| `interruptible_not_supported` | The provider has no interruptible capacity. |
| `interruptible_not_accepted` | A low-latency profile has not accepted lost episodes. |
| `dedicated_not_supported` | The provider has no dedicated capacity. |

Interruptible capacity can disappear during an episode. A profile counts as
low-latency if it sets `requires_low_latency` or uses `private_service_lease`. Such a
profile is refused interruptible capacity unless it sets `allow_interruptible=True`.

### Reserving the full cost before start

A leased service costs money while idle. `reserve_lease_budget` therefore calculates the
cost of the entire maximum lifetime, not the expected time in use:

```text
reserved_cents = ceil(max_lifetime_seconds × rate_cents_per_hour / 3600)
```

The calculation uses integers throughout and rounds up to a whole cent. If the available
budget is too small, it refuses with `insufficient_budget`. The resulting
`LeaseBudgetReservation` includes the profile digest, which ties it to the exact terms.
The settlement keeps the same digest. The caller must hold the funds atomically.

### Settling a completed or interrupted lease

`settle_lease_partial_loss` handles both complete and interrupted leases. Its
`billable_lease_seconds` is the wall-clock time from lease start to **confirmed
termination**, including warm-up and idle time. It is not the time spent running
episodes. Round a partial second up.

The function limits billing to the reserved lifetime, applies the same rounding and
releases the rest:

```text
billed_seconds  = min(billable_lease_seconds, max_lifetime_seconds)
overrun_seconds = billable_lease_seconds - billed_seconds
billed_cents    = ceil(billed_seconds × rate_cents_per_hour / 3600)
refund_cents    = reserved_cents - billed_cents
```

`LeaseSettlement` checks these rules even when it is constructed directly:

| Refusal code | Rule that was broken |
| --- | --- |
| `invalid_integer` | Times, amounts and counts are non-negative integers. A negative lease time is refused, not treated as zero. |
| `settlement_not_conserved` | Billed and refunded cents add up to the reservation. |
| `reservation_mismatch` | The reservation equals the cost of the full lifetime. |
| `billing_mismatch` | Billed time, overrun and billed cents follow the formulas above. |
| `episode_count_mismatch` | Completed and incomplete episodes add up to the planned total. Lost episodes are part of the incomplete count. |
| `completed_without_lease_time` | No episode can complete in a zero-second lease. |
| `lost_episodes_without_service_loss` | A lost episode was cut off by a service loss, so `service_lost` must be true. |
| `settlement_status_mismatch` | The status matches the episode counts. |

For example, a two-hour lease at 250 cents per hour reserves 500 cents. If the service
is lost and confirmed terminated after 1,000 seconds, with 3 of 10 episodes complete and
1 lost, the settlement is:

| Field | Value |
| --- | --- |
| `status` | `partial_loss` |
| `billed_cents` | 70 |
| `refund_cents` | 430 |
| `completed_episodes` | 3 |
| `incomplete_episodes` | 7 |
| `lost_episodes` | 1 |

The status depends only on completed episodes: all is `completed`, some is
`partial_loss` and none is `aborted_no_progress`. `service_lost` is recorded
separately, so a service lost after its last episode is still `completed`.

Lease time beyond the reserved lifetime appears in `overrun_seconds` and is **not**
included in `billed_cents`. Callers must investigate and account for any overrun.
These figures are calculations from the declared rate, not a provider invoice.

### Hardware provenance

`HardwareProvenance` records facts that can change a numerical result: GPU class and
count, driver version, numeric precision and container digest. It can also record the
compile-cache policy, simulator digest and host ID. Work without an accelerator uses
a count of zero and the GPU class `none`.

Contradictory combinations are refused with `inconsistent_hardware`:

| Hardware | Allowed precisions |
| --- | --- |
| No accelerator | `cpu_fp64`, `fp64`, `fp32` |
| One or more accelerators | `fp64`, `fp32`, `tf32`, `bf16`, `fp16`, `fp8` |

`container_digest` needs the `sha256:` prefix. `simulator_digest` and every other digest
on this page are plain hexadecimal.

### External job receipts

`ExternalJobReceipt` describes a finished job that an outside scheduler placed and ran. It
includes the profile digest, approved input digest, spend limit, external job ID,
checkpoint digests, final receipt digest, actual spend and hardware provenance.

It is evidence for an external request, not a separate kind of record.
`external_request_digest` names that request, which holds the wait, the owner's release and
the budget reservation. A job with no final receipt cannot be described by this type. Its
request stays open and keeps its reservation.

Spending over the limit does not invalidate a receipt, because rejecting it would
hide a real cost. Instead, `spend_limit_exceeded` is true and the caller must act on
it.

`validate_external_job_receipt` checks the operator approval, profile ID, profile kind,
profile digest, GPU class and GPU count. A receipt made under different terms for the
same profile ID is refused with `profile_digest_mismatch`. Approval is part of the
digest, so use the digest of the approved profile, not of its draft. The function does
not contact the scheduler or prove that the job ran.

## Control API

Four routes run these checks on stored project data:

| Method and path | Question it answers |
| --- | --- |
| `POST /projects/{project_id}/campaign-series/status` | Must the series stop? |
| `POST /projects/{project_id}/campaign-series/plan-round` | May this proposed round run? |
| `POST /projects/{project_id}/experience-batches/admit` | May this attempt use these records? |
| `POST /projects/{project_id}/compute-profiles/validate` | May this workload be placed here, and is the full lease affordable? |

Every route needs a bearer credential; an enrolled agent needs `campaign:read`. The credential
decides the organization, and a project or campaign the caller may not see is `not_found`. An agent
can name only campaigns it submitted.

These are checks. They store, submit, reserve and approve nothing, and need no `Idempotency-Key`.
Ask again before acting, because the answer can change with the stored state.

A readable request is answered with 200. `accepted` says yes or no, `refusals` lists each problem
with its `code` and `message`, and `reason_codes` lists the codes alone. The codes are those in the
sections above, plus the ones below. A body with an unknown, missing or wrongly typed field is
refused with 422 `invalid_request`. Other statuses follow the
[research API errors](research-api-errors.md).

### Series status and round planning

Both routes take `series`, the locked specification, and `rounds`, every settled round in order.
A round names its campaigns with either `wave_label` or `campaign_ids`. It also states
`round_index`, `proposal_digest`, `candidates_considered`, `used_fallback_acquisition` and,
optionally, `series_plan_digest`, `metric_level`, `metric_stage_key`, `calibration_coverage` and
`external_oracle`.

The server reads the rest from the stored campaigns: spend, times, campaign and experiment counts,
the best metric, and the receipts and pinned inputs of external rounds. A request that tries to
state one of these is refused as an unknown field. A metric is never read from a holdout stage.

`status` returns `plan_digest`, a summary of each round and `decision`, the
[stopping decision](#stopping-rules). `accepted` means that the history is consistent. A series that
must stop is still `accepted`, so read `decision.should_stop`.

`plan-round` takes these fields as well:

| Field | Meaning |
| --- | --- |
| `proposal` | The proposed round |
| `outstanding_request_digests` | Required; the open external requests, or an empty list |
| `oracle_level_min_cost_cents` | Required; the price floors, or null for none |
| `candidate_set` | Optional; a set that every proposed candidate must come from |
| `wave` | Optional; `template`, `wave_label` and `seeds` for a campaign wave |

The results a proposal may read come from the recorded outputs of the listed rounds, without
holdout stages and sealed files. An accepted answer has a `round_plan` and, if you gave a `wave`,
the `wave_request` to submit as a separate step.

| Code | Reason |
| --- | --- |
| `round_campaigns_required` | A round names neither a wave nor campaigns, or both. |
| `round_campaign_reused` | A campaign is listed twice. |
| `round_not_settled` | A campaign is unfinished, still holds money, or lacks a receipt that an external round needs. |
| `candidates_underreported` | The round's campaigns ran more candidates than it reports. |
| `metric_not_recorded`, `metrics_truncated` | The objective cannot be read from the round's stages. |
| `holdout_metric_not_allowed` | `metric_stage_key` names a stage that scores a sealed holdout. |
| `settlement_project_mismatch` | The external settlement belongs to another project. |
| `candidate_not_in_set` | A candidate is not in the given `candidate_set`. |

The database does not hold everything. The caller is still trusted for listing every round and open
external request, and for calibration, external costs and price floors.

The caller is also trusted to describe each round completely. The server does not detect these
omissions, and the answer can still be `accepted`:

- **A campaign missing from `campaign_ids`.** Its spend and results are left out, so the series can
  appear to be under budget or short of its target. Prefer `wave_label`, which finds every campaign
  with that label that the caller may read.
- **No `metric_level`.** The round then has no best metric, even if its campaigns recorded one, so
  rules that depend on the metric, such as reaching the target, cannot stop the series.

### Experience batch admission

The body is one batch: `batch_id`, `consumer_attempt_id`, `consumer_kind`, `records`, `admissions`,
`replay_level` and, optionally, `failure_clusters` and `oracle_version_produced`.

The route calls `admit_experience_batch`, so
[lineage and sealed digests come from the database](#admission-reads-stored-evidence). Fields that
would supply lineage, holdouts or an organization are refused. The answer has `authoritative`, the
failure counts and the digests of the lineage and seals that were checked. `violations` names each
leaking record. Only a person also sees the sealed digest and the path to it.

`recorded` is always false: the admission is not stored, and holds only for the state it names.

### Compute profile validation

The body has four parts:

| Field | Contents |
| --- | --- |
| `profile` | The [compute profile](#compute-profiles-and-lease-budgets) |
| `provider` | `provider_id`, `reported_capabilities`, `supports_interruptible`, `supports_dedicated`, `gpu_classes` and `max_gpus_per_host` |
| `placement` | `interruptible`, `gpu_class` and `gpu_count` |
| `budget` | `campaign_id`, `available_budget_cents`, or both |

With a `campaign_id`, the budget is what the campaign's cap has left after settled and held money. A
stated amount can only lower it. The answer has `placement`, `reservation`, `profile_digest`,
`available_budget_cents` and `budget_source`. `budget_held` is always false: no money is held. The
provider's capabilities are the caller's claim; the route contacts no provider.

| Code | Reason |
| --- | --- |
| `budget_required` | The request names neither a campaign nor an amount. |
| `insufficient_budget` | The budget does not cover the whole lifetime. |
| `operator_approval_not_accepted` | An agent set `operator_approved`; only a person may. |

## Command line

Each route has a command. The request is a JSON file with the fields above, or `-` for stdin:

```sh
tessera adaptive-series status --request series.json \
    --project-id PROJECT --owner-header .tessera/owner.header
tessera adaptive-series plan-round --request round.json \
    --project-id PROJECT --owner-header .tessera/owner.header
tessera experience-batch admit --request batch.json \
    --project-id PROJECT --owner-header .tessera/owner.header
tessera compute-profile validate --request profile.json \
    --project-id PROJECT --owner-header .tessera/owner.header
```

The answer is JSON on stdout, and each refusal is also a `refused: CODE: detail` line on stderr. The
exit code is 0 only if `accepted` is true, 1 for a refusal or a failed connection, and 2 for
unusable arguments. `tessera adaptive-series status` therefore exits 0 for a series that must stop.

`--control-url` defaults to `TESSERA_CONTROL_URL`, then to `http://127.0.0.1:8765`, and must be a
loopback address. The commands are for the owner's header file. Enrolled agents call the routes
directly.

## What callers must provide

The modules check the consistency of the facts they receive. The control API authenticates the
caller, and reads elapsed time, spend, lineage and seals from the database. It does not check the
other facts, and it records nothing. Any other integration is responsible for all of these:

- authenticating users, checking tenant access and obtaining approvals;
- confirming that calibration was really measured on out-of-sample data;
- supplying the full round history and every open external request of the series;
- supplying `oracle_level_min_cost_cents` from its own price schedule, never from the
  proposal, so that a proposer cannot pass the budget checks by under-reporting costs;
- supplying the true elapsed time of the series and acting on any `history_flags`;
- isolating the acquisition container so that it cannot read undeclared inputs;
- calling `admit_experience_batch`, not `evaluate_experience_batch`, to admit a batch, with
  an organization and project taken from the authenticated caller;
- recording complete lineage, and declaring each record's data class and evidence status
  honestly;
- obtaining provider capabilities, spend and lease time, up to confirmed termination,
  from trustworthy sources;
- storing state, events and idempotency records in one transaction; and
- enforcing budgets, lease expiry and termination while work runs.

The default tests for these contracts use synthetic values and temporary databases, and
make no provider calls:

```bash
.venv/bin/python -m pytest tests/test_campaign_series.py \
  tests/test_experience_batches.py tests/test_compute_profiles.py
```
