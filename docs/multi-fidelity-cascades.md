# Multi-fidelity cascades

A multi-fidelity cascade screens many candidates with a cheap method and sends only
some of them to more expensive ones. Tessera fixes the levels, spending caps and
selection rules before any result exists, then applies them as a pure function of
stored data, so anyone holding the same inputs can repeat a promotion exactly.

**Current scope:** `candidate_sets.py` and `fidelity_cascade.py` in
`src/tessera_control/` are a Python library. They perform no I/O, store nothing and
start no jobs. No API route, database table, CLI command or desktop screen uses them
yet. A promotion record shows how candidates were selected; it is not proof that an
experiment ran, an approval, or permission to spend.

Several controls below depend on the control plane drawing a secret, storing a digest
or refusing a returned set at the right time. The library checks what it is given;
connecting those steps to stored state is not implemented.
[Persistence requirements](#persistence-requirements) lists what that work must enforce.

## Candidate sets

A `CandidateSet` holds the results of one stage at one fidelity level. Each
`CandidateRow` has a unique `candidate_id`, the SHA-256 digest of the candidate's
content, optional `group_keys` and `parent_id`, exactly one outcome, and its
estimates. Each `CandidateEstimate` names its quantity, unit and level, with a finite
value and an optional uncertainty and confidence interval. Negative zero is stored as
zero, so equal values always have equal digests. Names in `group_keys` must not be
blank or have surrounding whitespace.

### Outcomes

The outcome vocabulary is closed:

| Outcome | Meaning | Scientific rejection |
| --- | --- | --- |
| `evaluated` | The method produced a usable result | No |
| `infeasible` | The candidate violates a feasibility requirement | Yes |
| `out_of_domain` | The method does not apply to the candidate | Yes |
| `diverged` | The calculation diverged | Yes |
| `not_converged` | The calculation did not converge | Yes |
| `infrastructure_failed` | The evaluation failed for operational reasons | No |
| `not_evaluated` | No evaluation has taken place | No |

An infrastructure failure says nothing about the candidate. `summarize_outcomes`
counts it separately, and promotion never selects it, even for the audit arm.

### Artifact serialization

`serialize_candidate_set` writes canonical JSON: UTF-8 with ASCII escapes, sorted
keys, no extra whitespace, rows sorted by `candidate_id`, and no NaN or infinity.
Row order therefore never changes a digest. `is_audit_arm` is written only when true.
`content_digest` covers every field except itself.

Digests use the repository's canonical digest, `store.canonical_digest`, on that same
payload with one change: every non-integer field is first written as a decimal string,
such as `"0.02"`, so a digest does not depend on how a JSON encoder prints floats. The
string is the shortest decimal that reads back as the same number, in plain notation
with no exponent, trailing zeros or negative zero (`1.0` becomes `"1"`). The artifact
itself keeps JSON numbers. `compute_digest` applies this rule to every digest described
here.

`deserialize_candidate_set` verifies what it reads by default. It also refuses
repeated JSON keys and any bytes that `serialize_candidate_set` would not have
written, such as extra whitespace. `verify=False` skips all of these checks.
`verify_candidate_set` checks the digest, unique IDs and fidelity labels, plus two
optional facts that a set cannot prove about itself:

- `expected_digest` confirms that this is the intended set. A digest stored inside an
  artifact detects damage, but not replacement by another valid artifact.
- `expected_input_candidate_ids` confirms that every input has a row and that there
  are no extra rows. The expected IDs must themselves be unique.

### Identity of returned sets

A stage returns results for candidates that the control plane sent it. It may add
outcomes and estimates, but must not change what each candidate is.
`verify_candidate_identity(server_sent_set, returned_set)` raises
`CandidateIdentityError` (code `candidate_identity_changed`) unless:

- the returned set has the sent set's `level_id` and `stage_key`;
- its `parent_set_digest` is the sent set's `content_digest`; and
- every returned row has an ID that was sent, with the same `content_digest`,
  `group_keys`, `parent_id` and `is_audit_arm`.

Without this check a stage could swap content under a stable ID, edit groups to defeat
`diverse_top_k`, or hide which candidates came from an audit. The control plane should run
it on every returned set. `execute_promotion` runs it again on the input set and the
recomputed set, so it requires `server_sent_set`.

The sent set is the previous promotion's `promoted_set`. For the first level, the control
plane builds one with every candidate as `not_evaluated`. Promotion refuses a sent set in
which any row has another outcome or an estimate, since that is not a set that was sent.
Always take it from the server's own storage, never from the stage. The check does not
report sent candidates that have no returned row; promotion handles those as described under
[Unevaluated candidates](#unevaluated-candidates).

### No fidelity mixing

Estimates from different levels are not interchangeable. Verification raises
`FidelityMixingError` (code `fidelity_mixed`) if an estimate's level differs from its
set's level. Code that combines levels on purpose must name its method through
`validate_no_fidelity_mixing(..., correction_method="...")`. This records intent
only; Tessera does not apply or validate the correction.

## Cascades

A `CascadeSpec` contains at least two `FidelityLevel` entries and at least one
`PromotionRule`. A level declares:

- its `level_id`, `rank` and the plan stage (`stage_key`) that runs it;
- the quantities it estimates, with units, preferred directions and a
  `replay_tolerance` (see [Recomputation](#recomputation));
- `oracle_ref`, a reference to the evaluation method;
- `unit_cost_cents`, `max_candidates` and `max_cents`.

`attach_cascade_to_plan_payload` adds a cascade to a plan payload as `cascade_spec`.
Without a cascade the key is absent rather than null, so existing plan digests do not
change. Fractions, thresholds, bands and tolerances are written there as decimal
strings, which `CascadeSpec` reads back.

### Promotion methods

Every method considers only `evaluated` rows that satisfy all of the rule's
constraints (`ge`, `gt`, `le` or `lt`), and selects at most `quota` candidates.

| Method | Selection | Requires |
| --- | --- | --- |
| `threshold` | Candidates that satisfy the constraints; the tie-break decides if there are too many | At least one constraint and no objectives |
| `top_k` | Best values of one objective | One objective |
| `pareto_rank` | Non-dominated fronts in order, then the least crowded points within a front | At least one objective |
| `diverse_top_k` | The best remaining candidate from each group in turn | One objective and `diversity_group_key` |
| `external_proposal` | Candidates chosen by an outside person or tool | A proposed ID list at promotion |

Candidates without the diversity key share one group, separate from every named group.
Ties are settled by `candidate_id_asc`, `content_digest_asc` or `seeded_random`. The
seeded order depends on the rule, the input set and the secret audit nonce as well as
the rule's `seed`, which must be a signed 64-bit integer.

`pareto_rank` stays fast on large sets with up to three objectives. With four or more,
time grows with the square of the number of distinct points. In one development run
with four objectives, 8,000 points took about 0.3 seconds and 53,000 about 15 seconds.
There is no built-in limit, so time larger screens first or use fewer objectives.

An external proposal is checked, not trusted. It must be an ordered list of IDs. An
unknown, repeated, non-evaluated or constraint-violating candidate, one that lacks an
estimate for any constraint or objective in the rule, or too many candidates, raises
`ExternalProposalError` and refuses the whole proposal.

`on_missing` decides what happens when a sent candidate has no row, or an evaluated row
lacks an estimate the rule needs. `block` (the default) refuses the promotion. `exclude`
leaves the candidate out of selection and counts it as unevaluated. Coverage is always
checked against `server_sent_set`, under either policy. For external proposals, a missing
estimate refuses the promotion only on a proposed candidate; other such rows are counted
as unevaluated, even under `block`.

Units are checked more widely. Under every method, including `external_proposal`, each
estimate that the rule needs must use the level's declared unit on every `evaluated`
row that reports it. One wrong unit refuses the promotion, even on a candidate that
was not proposed.

### Unevaluated candidates

Some inputs reach promotion without a usable evaluation:

- `infrastructure_failed` and `not_evaluated` rows;
- sent candidates that have no row, counted in the record's `missing_input_count`. They are
  handled exactly like `not_evaluated` rows, with their identity taken from the sent set, so
  leaving a row out is no safer than labelling it;
- `evaluated` rows without an estimate the rule needs, counted in
  `incomplete_estimates_count`.

None of these can be selected, and the audit arm does not sample them. A stage could
therefore hide rejections among them. The rule's `max_unevaluated_fraction` limits all of
them together as a share of the candidates sent. The default is 0.05. A larger share raises
`UnevaluatedFractionExceededError` (code `unevaluated_fraction_exceeded`); the comparison is
exact. The record keeps the total as `unevaluated_count`.

The allowance is for candidates that repeatedly cannot be evaluated. At least one input of
each kind above is recomputed, and one that then succeeds disputes the whole set. A
transient failure therefore does not fit the allowance: evaluate it again first.

`requeued_candidate_ids` lists exactly the unevaluated inputs, on both the
`PromotionResult` and the error. They were not rejected, but they must be evaluated again
**before** promotion. Each level pair has one promotion, and its record makes the nonce
public, so a candidate evaluated afterwards can no longer be promoted. Count unevaluated
rows, queue them again and complete the set before submitting it. If a promotion succeeds
within the allowance, the listed candidates are left behind at that level. The library has
no queue.

### Audit nonce

The producing stage knows the rule and its own results. If those alone seeded the audit
sample, a stage could change an unimportant field until the sample missed a bad
candidate. The seed therefore includes a secret:

1. At cascade admission, before any stage result exists, the control plane draws one
   nonce per rule, for example with `secrets.token_hex(32)`. It stores the nonce
   privately and fixes `commit_audit_nonce(nonce, cascade_digest=..., from_level=...,
   to_level=...)`, a SHA-256 commitment. Admission checks every nonce against its
   commitment and refuses a nonce shared by two rules.
2. At promotion it reveals the nonce and passes the stored commitment as
   `expected_audit_nonce_commitment`. A nonce that does not match for this cascade and
   level pair raises `AuditNonceError`.
3. The record keeps both, so anyone who knows the stored commitment can check the nonce
   and replay the draw.

A nonce is 32 to 64 bytes in lowercase hex. Short, malformed and visibly repetitive
values are refused, but no check can prove that a value is random. The library also
cannot tell when a commitment was made; the control plane must record that. The nonce also
seeds `seeded_random` ties and the recomputation sample, each with a separate seed.

**Use each nonce once.** A record reveals its nonce, so a second promotion with the same
one would be predictable. The commitment covers the cascade digest and both levels, so it
is refused for any other rule or cascade. It does not cover the campaign, which the library
does not know. The same nonce can also be committed again for another cascade, and the two
commitments differ, so comparing commitments does not reveal the reuse. The persistence
layer must check that nonces are unique across campaigns.

**Make one submission per commitment.** A submission is the sent set, the input set and the
ordered external proposal together, which is what `promotion_id` binds. A commitment is valid
for exactly one: the first passed to `select_recomputation_sample` or `execute_promotion`.
Changing any part changes which rows are sampled. An altered input set gives new draws. An
altered proposal does so even with the same input set, because it decides which rows are
promoted and so which can be drawn. A stage or proposer that could resubmit under the same
nonce could retry until a bad candidate was missed. Never retry a disputed or refused
promotion with an altered submission under the same nonce. A new attempt needs a fresh
nonce, committed before that attempt runs. Repeating a call with identical inputs is safe,
because it gives the same result.

The library keeps no state, so it cannot detect a resubmission by itself.
`compute_promotion_id` returns a submission's ID without using the nonce. Store that ID with the
commitment before the first call that uses the nonce, then pass the stored value to every call
as `expected_promotion_id`. Any other submission is refused before anything is sampled.

### Audit arm

A cheap level can wrongly reject good candidates, and promoting only its favorites
would hide that. The audit arm promotes a random sample of the candidates that the
rule passed over, including scientific rejections, so the next level can measure how
often the cheap level is wrong.

The sample size is the larger of `audit_min_candidates` and `audit_fraction` of the
passed-over candidates, rounded up from the exact decimal fraction. The default
fraction is 2%, with a minimum of one; a fraction of zero disables the arm. Sampling
is seeded with the audit nonce, and sampled rows carry `is_audit_arm=true`. Analyze them
separately from the primary selection.

`is_audit_arm` describes only the promotion that sent the candidate to its level. The
stage must return it unchanged. If a sampled candidate later wins primary selection, its
row in the next set says `false`. To find its earlier audit origin, follow
`parent_set_digest` back through the stored sets.

Admission reserves room above `quota` for at least one audit candidate, or
`audit_min_candidates` if that is larger. The arm uses only the candidate and spending
capacity left after primary selection, so a larger fraction can still be cut short.
The record gives both `requested_audit_count` and `audit_promoted_count`; a difference
means that the caps, or the supply of passed-over candidates, fell short. Tessera
selects the sample but does not compute error rates.

### Recomputation

The audit arm estimates how often a cheap level is wrong. It does not show whether a
stage reported its results correctly. For that, part of the input is evaluated again
at the same level by a separate attempt, ideally on a different provider.
`select_recomputation_sample` chooses the rows with the audit nonce:

| Stratum | Rows evaluated again |
| --- | --- |
| `tie_band` | Every evaluated row near the promotion cut |
| `promoted` | 1% of the rows to be promoted, including the audit arm |
| `scientifically_rejected` | 1% of scientific rejections |
| `infrastructure_failed` | 5% of these rows |
| `not_evaluated` | 5% of these rows and the sent candidates without a row, taken together |
| `incomplete_estimates` | 5% of `evaluated` rows without an estimate the rule needs |

Shares round up, so any stratum with rows contributes at least one. These shares are
fixed in the library, not in the rule.

The rule's `recomputation_tie_band` maps a quantity to a distance in that quantity's
unit; an unlisted quantity has a band of zero. A row is near the cut if one of its values is
within the band of a constraint threshold, on either side. If the quota left eligible rows
out, an eligible row is also near the cut when:

- all its objective values are within their bands of the last row selected or the first row
  left out;
- for `diverse_top_k`, the same holds for the last row selected or the first row left out of
  its own group, when the group has both; or
- for `pareto_rank`, moving that row alone, by at most the band on each objective, could change
  whether it is selected.

The `pareto_rank` case does not need another row to be close. A candidate can win because it
beats a rival by a hair on one objective, while the two are far apart on the others. The check
covers changes of front and of crowding distance. It uses bounds instead of ranking the set
again for each row, so it never misses such a row but can include some that could not change.
It does not consider several rows moving at once. Its time grows with the number of eligible
rows times the size of the front at the cut and its neighbors, whatever the band. In one
development run, 20,000 rows took at most 2.4 seconds with two or three objectives, including
fronts of 10,000 rows.

These cases do not apply to `threshold` or `external_proposal`, which do not rank by reported
values. Near-ties that decide only the order in which `diverse_top_k` visits groups are not
detected.

Even a zero band includes exact ties, so a coarse objective can make this stratum large. With
`diverse_top_k` it holds at least two rows for each group that the quota splits.

Pass the results to `execute_promotion` as `recomputed_set`, with a
`recomputation_attempt_id` that differs from the promoting attempt. If the sample is empty,
both must be omitted; otherwise both are required, and without them the promotion is refused
with `recomputation_required`. The second attempt answers the same sent set, so its set must
name that set in `parent_set_digest`. It must contain only sampled candidates, with unchanged
identities. `verify_recomputation` then compares each pair of rows:

- Two `evaluated` rows must report the same declared quantities in the same units. Each
  value may differ by at most the `replay_tolerance` in that quantity's `QuantitySpec`,
  an absolute distance in its unit. The default of zero means that the level repeats
  exactly. Uncertainties and intervals are not compared.
- A scientific rejection must repeat with the same outcome.
- `infrastructure_failed` and `not_evaluated` agree with each other, since both mean that
  there is no evaluation.
- Any other change of outcome is a contradiction, including an unevaluated row that can
  be evaluated after all. A sent candidate without a row is compared as `not_evaluated`.

A contradiction, or a sampled candidate with no recomputed row, raises
`CandidateSetDisputedError` (code `candidate_set_disputed`), which lists every disputed
candidate. The two runs are never averaged, and neither is preferred. The nonce commitment
is then spent: a new attempt needs a [fresh nonce](#audit-nonce).

Attempt IDs are the caller's claim: the library cannot tell whether a second run really
happened. The sample also cannot find a good candidate that was reported as poor, unless
it falls in a stratum above; that is what the audit arm estimates.

Recomputation costs money at the source level. Neither admission nor promotion counts
that cost against the level's caps, so the caller must budget for it.

## Admission and budgets

`validate_cascade_admission` raises `CascadeAdmissionError` unless:

- level IDs and stage keys are unique, and ranks strictly increase;
- every stage exists in the plan, including those named in `final_stage_keys` and
  `stage_exposure_caps`, and no final stage feeds another level;
- the campaign budget and exposure caps are non-negative integers;
- each level's `max_cents` fits its stage's exposure cap, where one is given;
- all levels' `max_cents` together fit the campaign budget;
- every rule promotes to a higher rank and meets its method's requirements;
- each quota, plus the audit reserve when the arm is enabled, fits the destination's
  candidate cap and, at its unit cost, its spending cap;
- exactly one rule promotes to each level after the first;
- `audit_nonces` and `audit_nonce_commitments` each have one entry for each rule, keyed by
  `to_level`; every commitment matches its nonce, cascade and levels, and all nonces differ.
  Error messages never contain a nonce.

`final_stage_keys` has no default. Pass an empty collection if the plan has no final
stage.

Limits are exact: one cent over is refused. `execute_promotion` checks the destination
caps again, counting the audit arm. It also enforces both source level caps:

- `max_candidates` limits the number of candidates sent to the level;
- `max_cents` limits the number of input rows whose outcome is not `not_evaluated`, times the
  source level's `unit_cost_cents`. Failed evaluations count, including infrastructure
  failures.

It does not repeat the other admission checks, so validate a cascade first.

If fewer candidates survive than the quota allows, the rest of the money is reported
as unspent. It never moves to another level; `allow_budget_rollover` only records
intent. Costs are the promoted count times the declared unit cost, not provider
charges.

## Promotion and replay

This example selects the best two of three synthetic candidates. It copies the original
rows in place of a real second evaluation:

```python
import hashlib
import secrets

from tessera_control.candidate_sets import (
    CandidateEstimate,
    CandidateRow,
    build_candidate_set,
    serialize_candidate_set,
)
from tessera_control.fidelity_cascade import (
    CascadeSpec,
    FidelityLevel,
    PromotionRule,
    QuantitySpec,
    cascade_digest,
    commit_audit_nonce,
    execute_promotion,
    replay_promotion_from_bytes,
    select_recomputation_sample,
    validate_cascade_admission,
    verify_promotion_record,
)

score = QuantitySpec(quantity="score", unit="1")
rule = PromotionRule(
    from_level="surrogate",
    to_level="simulation",
    method="top_k",
    quota=2,
    objective_quantities=["score"],
)
cascade = CascadeSpec(
    cascade_id="example",
    levels=[
        FidelityLevel(
            level_id="surrogate",
            rank=0,
            estimates=[score],
            oracle_ref="example surrogate",
            stage_key="screen",
            unit_cost_cents=1,
            max_candidates=100,
            max_cents=100,
        ),
        FidelityLevel(
            level_id="simulation",
            rank=1,
            estimates=[score],
            oracle_ref="example simulation",
            stage_key="simulate",
            unit_cost_cents=50,
            max_candidates=3,
            max_cents=150,
        ),
    ],
    rules=[rule],
)
audit_nonce = secrets.token_hex(32)  # Secret until the promotion is recorded.
commitment = commit_audit_nonce(
    audit_nonce,
    cascade_digest=cascade_digest(cascade),
    from_level="surrogate",
    to_level="simulation",
)
validate_cascade_admission(
    cascade,
    valid_stage_keys={"screen", "simulate"},
    final_stage_keys={"simulate"},
    campaign_budget_cents=250,
    audit_nonces={"simulation": audit_nonce},
    audit_nonce_commitments={"simulation": commitment},
)

sent = build_candidate_set(
    set_id="sent",
    level_id="surrogate",
    stage_key="screen",
    rows=[
        CandidateRow(
            candidate_id=name,
            content_digest=hashlib.sha256(name.encode()).hexdigest(),
            outcome="not_evaluated",
        )
        for name in ("a", "b", "c")
    ],
)
screened = build_candidate_set(
    set_id="screened",
    level_id="surrogate",
    stage_key="screen",
    rows=[
        CandidateRow(
            candidate_id=name,
            content_digest=hashlib.sha256(name.encode()).hexdigest(),
            outcome="evaluated",
            estimates={
                "score": CandidateEstimate(
                    quantity="score", unit="1", level_id="surrogate", value=value
                )
            },
        )
        for name, value in {"a": 0.2, "b": 0.9, "c": 0.5}.items()
    ],
    parent_set_digest=sent.content_digest,
)
inputs = {
    "audit_nonce": audit_nonce,
    "expected_audit_nonce_commitment": commitment,
    "expected_input_set_digest": screened.content_digest,
}
sample = select_recomputation_sample(
    cascade, rule, screened, server_sent_set=sent, **inputs
)
recomputed = build_candidate_set(
    set_id="recomputed",
    level_id="surrogate",
    stage_key="screen",
    rows=[row for row in screened.rows if row.candidate_id in sample.candidate_ids],
    parent_set_digest=sent.content_digest,
)
context = inputs | {
    "promoting_stage_key": "screen",
    "promoting_attempt_id": "attempt-1",
    "promoting_stage_output_digest": screened.content_digest,
    "recomputation_attempt_id": "attempt-2",
}
result = execute_promotion(
    cascade, rule, screened, server_sent_set=sent, recomputed_set=recomputed, **context
)
assert result.primary_candidate_ids == ("b", "c")
assert result.audit_candidate_ids == ("a",)
assert result.requeued_candidate_ids == ()
verify_promotion_record(result.record, expected_audit_nonce_commitment=commitment)

replay = replay_promotion_from_bytes(
    cascade,
    rule,
    serialize_candidate_set(screened),
    raw_server_sent_set_bytes=serialize_candidate_set(sent),
    raw_recomputed_set_bytes=serialize_candidate_set(recomputed),
    **context,
)
assert replay == result
```

The input set's `stage_key` and `promoting_stage_key` must both equal the source
level's `stage_key`; a separate promoting stage is not supported. The rule must have
the same digest as one of the cascade's rules. In real use, take
`expected_input_set_digest` and `promoting_stage_output_digest` from trusted records made
when the attempt finished, not from the set being checked.

`promoting_stage_output_digest` ties the promotion to what the attempt actually produced.
It must equal the input set's `content_digest` or the SHA-256 of its artifact bytes. If
the attempt's output is a larger bundle, check that the bundle contains the set, then pass
`stage_output_is_candidate_set=False`. The record keeps that flag, showing that the caller
made the check.

The promoted set belongs to the destination level. Its rows keep their identity and
groups, but start as `not_evaluated` with no estimates, and its `parent_set_digest`
is the input set's digest.

The `PromotionRecord` binds the cascade, sent set, input set, rule, output set, stage output
and any external proposal by digest. It also holds the nonce and its commitment, the
recomputation sample digest and size, the recomputed set's digest and attempt ID, outcome
counts, requested and promoted counts, and costs. `record_digest` covers all other
fields.

`verify_promotion_record` requires `expected_audit_nonce_commitment`. Pass the value stored at
admission, never the one in the record: a forger can replace the nonce and its commitment
together, and the result would still agree with itself. The function checks that:

- the record's digest and promotion ID match its contents;
- the commitment is the expected one, and the nonce matches it for the record's cascade and
  levels;
- the levels differ, and no more candidates were promoted than were eligible;
- at least as many candidates were recomputed as the shares of the promoted, rejected and
  unevaluated candidates require;
- the recomputed set's digest and attempt ID are present exactly when something was sampled,
  and the attempt is not the promoting one;
- the cost is a whole number of cents per promoted candidate.

Pass `expected_record_digest` to confirm that it is the intended record.

`promotion_id` depends only on the cascade, rule, sent set, input set, nonce commitment and
ordered external proposal, so a retry of the same inputs under a new attempt ID keeps its
promotion ID while its record digest changes. The default output `set_id` is derived the same
way. A custom `output_set_id` changes the output digest but not the promotion ID.

`external_proposal_digest` identifies the proposed IDs and their order, but the record
does not contain the list itself, so keep that list if you need to replay the
promotion. The digest is null for other methods.

To replay, keep the cascade, rule, the bytes of all three sets (sent, input and recomputed),
the nonce commitment stored at admission, any external proposal and any custom
`output_set_id`. The record supplies the nonce, stage output digest, and stage and attempt
IDs. As with verification, do not take the commitment from the record. The same inputs give
the same output and record digests, whatever the original row order. Golden-vector tests pin
these digests for `diverse_top_k` and `pareto_rank`.

## Persistence requirements

These rules need stored state, so the library cannot enforce them. Code that connects
cascades to the control plane must:

- store each commitment at admission, before any stage result exists, and pass that stored
  value to promotion, replay and record verification;
- keep each nonce secret until its promotion is recorded, and refuse a nonce that any
  campaign has used before. Compare the nonces themselves, not their commitments;
- allow one promotion per `(campaign_id, cascade_digest, from_level, to_level)`;
- keep the first `promotion_id` submitted under each commitment, stored before the nonce is
  used, and refuse any other. That ID covers the sent set, the input set and the ordered
  external proposal, so recording only the input set is not enough. After a dispute or
  refusal, require a fresh nonce committed before the new attempt runs;
- finish evaluating re-queued candidates before submitting the set for promotion;
- keep every sent set, and take `server_sent_set` from that storage.
