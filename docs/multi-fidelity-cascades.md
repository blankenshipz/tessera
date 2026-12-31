# Multi-fidelity cascades

A multi-fidelity cascade screens many candidates with a cheap method and sends only
some of them to more expensive ones. Tessera fixes the levels, spending caps and
selection rules before any result exists, then applies them as a pure function of
stored data, so anyone holding the same inputs can repeat a promotion exactly.

**Current scope:** `candidate_sets.py` and `fidelity_cascade.py` in `src/tessera_control/` are a
Python library that performs no I/O. The [control API](#control-api) and the
[`tessera fidelity-cascade` commands](#command-line) use it, and keep the state that the library
cannot: commitments, the one submission per rule, disputes and promotions. There is no desktop
screen. Nothing here starts a job. A promotion record shows how candidates were selected; it is
not proof that an experiment ran, an approval, or permission to spend.

Several controls below depend on the caller drawing a secret, storing a digest or refusing a
returned set at the right time. The API does this. Code that uses the library directly must meet
the [persistence requirements](#persistence-requirements) itself.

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
`diverse_top_k`, or hide which candidates came from an audit. The control API runs
it on every returned set. `execute_promotion` runs it again on the input set and the
recomputed set, so it requires `server_sent_set`.

The sent set is the previous promotion's `promoted_set`. For the first level, the control
plane builds one with every candidate as `not_evaluated`. Promotion refuses a sent set in
which any row has another outcome or an estimate, since that is not a set that was sent.
Never take it from the stage; the control API compares it with the digest it stored. The check does not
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

## Control API

These routes store cascades and enforce the rules that need state.

| Method and path | Purpose | Agent scope | Success |
| --- | --- | --- | --- |
| `POST /projects/{project_id}/fidelity-cascades/validate` | Dry run of admission | `campaign:read` | 200 |
| `POST /projects/{project_id}/fidelity-cascades` | Admit a cascade for a campaign | `campaign:submit` | 201 |
| `GET /projects/{project_id}/fidelity-cascades/{admission_id}` | Cascade and state of each rule | `campaign:read` | 200 |
| `POST /projects/{project_id}/fidelity-cascades/{admission_id}/recomputation-sample` | Fix a rule's submission and draw its sample | `campaign:submit` | 200 |
| `POST /projects/{project_id}/fidelity-cascades/{admission_id}/promotions` | Record the promotion or the dispute | `campaign:submit` | 201 |
| `POST /projects/{project_id}/fidelity-cascades/{admission_id}/promotions/verify` | Check a promotion record | `campaign:read` | 200 |

Every route needs a bearer credential, which decides the organization and what the caller may see.
A campaign or admission in another project is `not_found`. An agent reaches only campaigns it
submitted. The three writes need an `Idempotency-Key` header; repeating the same request with the
same key repeats the answer. Unknown body fields are refused with 422 `invalid_request`, so a
caller cannot send a nonce, a commitment or, after admission, a rule or limit.

None of these routes starts a stage, approves spending or proves that an experiment ran.

### Order of work

A campaign's inputs are pinned when it is submitted, and a stage must name the digest of the set it
was sent. Each set is therefore pinned as an input file before the campaign that reads it is
submitted. The first level runs in the cascade's own campaign, and each later level in a campaign of
its own.

1. **Get the first set.** Call `validate` without a `campaign_id`. `server_sent_set_artifact` holds
   the set's exact `text`, `sha256` and `size_bytes`. The set depends only on the cascade and the
   candidates, so admission builds the same one.
2. **Submit the campaign.** Write that text to a file, without a trailing newline, and pin it as an
   input of the first level's stage. The campaign must also define the stage of every later level,
   because later runs are compared with those stages.
3. **Admit** the cascade before any of its stages has an attempt, and so before approving the
   campaign. A campaign takes one cascade, once. `server_sent_set_inputs` names the pinned inputs of
   the first stage that hold the set. An empty list is allowed, but such a stage has to get the
   digest in some other way.
4. **Run** the first level. The stage records its returned set as an output, using the exact
   [canonical bytes](#artifact-serialization), with `parent_set_digest` set to the sent set's
   `content_digest`. [Hold the later stages](#running-a-later-level) of this campaign.
5. **Request the sample.** This fixes the one submission for that rule.
6. **Evaluate the sample again** in a separate attempt, which records its output in the same way. A
   stage that has succeeded is not run again, so submit another campaign in the same project, after
   step 5. Its stage needs the same key and the [same pinned method](#matching-the-recomputation).
7. **Promote.** The answer's `promoted_set` is the sent set of the next level, and
   `promoted_set_artifact` holds its exact bytes.
8. **Run the next level** in a [new campaign](#running-a-later-level) that pins those bytes, then
   repeat from step 5.

Keep the sent and promoted sets. The server stores only their digests and checks what you send
against them. It can rebuild the first set from the same request, but it cannot return a promoted set
later.

One layout that works at every step is a candidate input with two files under fixed names: the sent
set, and a list of the candidate IDs to evaluate, or `null` for all of them. A recomputation then
pins the same sent set with the sampled IDs, and its command stays the same.

### Running a later level

Submit a campaign in the same project after the promotion. When you request the next sample, name
its attempt as `promoting_attempt_id`. The server then checks that:

- the campaign was submitted after the promotion into the level;
- the attempt ran the level's `stage_key`;
- a pinned input of that stage holds a file with the exact bytes of the promoted set. An input taken
  from another stage's output does not count;
- the stage has the method of the same stage in the cascade's campaign, compared as for a
  [recomputation](#matching-the-recomputation). Only the input that holds the promoted set may
  differ, so both stages need a `code_input` and the same input names;
- the campaign belongs to no other cascade.

The submission stores the campaign as `promoting_campaign_id`. From then on that campaign cannot
serve another cascade, and the level's recomputation is compared with its stage. The checks run when
you request the sample, after the level has run, so compare the two specs before you approve the
campaign. A refusal here does not spend the commitment.

The cascade's own campaign still contains the later stages, and nothing in the cascade stops them
from running there. Give each one the previous stage's output as its candidate input, so that it
cannot start first. Pause the campaign with `tessera campaign pause` while the first level is
running, which leaves the running attempt alone, and cancel it once that attempt has succeeded. A
later stage that does run there wastes money, but its output cannot answer for the promoted set.

Each campaign needs its own approval and has its own budget. The cascade's caps limit how many
candidates are promoted and their declared cost, not what a later campaign may spend.

### Matching the recomputation

The server compares the stage of the recomputation attempt with the stage of the promoting attempt,
as pinned in their two campaigns. A [later level](#running-a-later-level) is compared with the
cascade's own campaign in the same way:

- **Must be equal:** image, command, environment, network access, outputs, metrics, stop rules,
  completion checks, evaluation and gate settings, roles, code input, any build, and the campaign's
  research-module and config pins. The parts of a provider config that decide what runs, such as a
  workload's environment, must be equal too.
- **May differ:** provider and hardware, cost and time limits, memory and scratch space, retries,
  placement, and the rest of the provider config.
- **Inputs** must have the same names and pinned content, with one exception for the input that holds
  the candidates, since only the sample is evaluated again. One input may differ if the stage names
  its code with `code_input`. The code itself and public files, such as model weights, may never
  differ. An input taken from another stage's output is not pinned, so it always counts as the one
  that differs.

Plan for this before you submit the first campaign. Without a `code_input`, the server cannot tell
code from candidates, so every input must be equal.

`code_input` is only the author's label. The one input that may differ could itself contain code that
the stage runs. The server records the name of that input but does not inspect it, so check its files
before you rely on a promotion.

Hand-written Salad stages with the `gpu_runtime_v1` contract and a staged input cannot meet these
rules. Their command contains the input's snapshot digest and size limit, so another candidate input
is also another command, and the comparison always fails. Their time limits and GPU setting are
compared too, where they are part of the command or the workload. Use a stage whose command does not
name the input's digest, such as one that Tessera adapts to Salad itself.

A mismatch is refused with `recomputation_method_mismatch`. The answer lists what differs in its
`differing_fields` field. An attempt created before the sample was drawn is refused with
`recomputation_before_sample`. Neither refusal spends the commitment, so a correct recomputation can
follow.

### Requests and responses

| Route | Request fields | Main response fields |
| --- | --- | --- |
| validate | `cascade`, `candidates`, optional `campaign_id` | `valid`, `refusals`, `campaign_checked`, `cascade_digest`, `rules`, `budget`, `server_sent_set`, `server_sent_set_digest`, `server_sent_set_artifact`, `server_sent_set_inputs` |
| admit | `campaign_id`, `cascade`, `candidates` | `admission_id`, `cascade_digest`, `audit_nonce_commitments`, `rules`, `budget` and the same four `server_sent_set` fields |
| show | None | `campaign_id`, `cascade`, and `rules` with `state`, `audit_nonce_commitment`, `promotion_id`, `promoting_campaign_id` and `record` |
| recomputation-sample | `to_level`, `server_sent_set`, `input_set`, `promoting_attempt_id`, optional `external_proposed_ids` | `promotion_id`, `promoting_campaign_id`, `sample`, `candidate_ids`, `recomputation_required` |
| promotions | `to_level`, `server_sent_set`, `input_set`, optional `external_proposed_ids`; `recomputed_set` and `recomputation_attempt_id` if anything was sampled | `record`, `promoted_set`, `promoted_set_artifact`, `primary_candidate_ids`, `audit_candidate_ids`, `requeued_candidate_ids` and costs |
| verify | `record`, optional `replay` with `server_sent_set`, `input_set`, `recomputed_set` and `external_proposed_ids` | `verified`, `replayed`, `refusals`, `record_digest` |

Without a `campaign_id`, `validate` checks only the cascade and its candidates: `campaign_checked` is
false, and `valid` says nothing about stages, budgets or timing. Validate again with the campaign
before you admit.

Each item of `candidates` has a `candidate_id` and `content_digest`, and optionally `group_keys` and
`parent_id`. A request holds at most 20,000 candidates, and its body must also fit the service's
request limit (24 MiB by default). A rule's `state` is `committed`, `submitted`, `disputed` or
`promoted`.

### What the server guarantees

- **The server commits the nonces.** It derives one per rule from a private key and a random
  admission ID, so no two are alike, and stores only the commitments. A nonce first appears in the
  promotion record.
- **The rules are locked.** Every later step uses the stored cascade, including
  `max_unevaluated_fraction`. An agent cannot admit a fraction above the default of 0.05; a person
  can.
- **The campaign sets the limits.** Stages, exposure caps and the budget come from the stored
  campaign, not from the request.
- **Digests bind the evidence.** The sent set must have the digest the server recorded. Input and
  recomputed sets must match an output recorded by a succeeded attempt of that stage in the
  project. The promoting attempt must belong to the cascade's campaign or, after the first level, to
  a campaign that [pins the promoted set](#running-a-later-level). Results from before the admission
  are therefore no evidence, even though the first set can be known earlier.
- **A campaign serves one cascade.** A campaign that ran a level for one admission cannot be used by
  another. The server does not count how many campaigns were run for a level before one was
  submitted, so review the project's campaigns if that matters.
- **A recomputation repeats the method.** If it comes from another campaign, its stage must
  [match](#matching-the-recomputation), and its attempt must have been created after the sample was
  drawn. The stored event names that campaign and any input that differed. The server does not check
  that the differing input holds only candidates, so review it.
- **One submission per commitment.** The submission is stored before the nonce is used. It stays
  used even if the promotion is then refused, for example because too many inputs are unevaluated.
- **A dispute is final.** It is stored, and that rule can no longer be promoted. A new attempt needs
  a new campaign and admission.
- **Verification uses stored values.** `verify` compares a record with the stored commitment and
  record digest. With `replay` it also repeats the promotion.

The key is `cascade-audit.key` in the state directory, created with mode 0600 at the first admission.
Never share it: it reveals every nonce that is still secret. [Backups](recovery.md) do not include
it. Without the original key, a restored service still shows cascades and verifies records, but
refuses to sample or promote for the old admissions (`audit_nonce_unavailable`).

### API refusals

A refused write answers 409 with `detail` and a stable `code`, sometimes with extra fields.
`validate` and `verify` answer 200 instead, with `valid` or `verified` false and the same objects
in `refusals`.

| Code | Reason |
| --- | --- |
| `cascade_admission_refused` | The cascade breaks an [admission rule](#admission-and-budgets). |
| `unevaluated_fraction_not_allowed` | An agent asked for more than the default `max_unevaluated_fraction`. |
| `cascade_already_admitted` | The campaign already has a cascade. |
| `campaign_finished`, `stage_already_started` | It is too late to commit to anything before the results. |
| `campaign_spec_unreadable` | The stored campaign cannot be checked. |
| `level_cap_exceeded` | More candidates than a level's candidate or spending cap allows. |
| `unknown_level` | No rule promotes to that level. |
| `server_sent_set_unavailable` | Nothing has been promoted into the source level yet. |
| `server_sent_set_mismatch` | This is not the set the server built. |
| `candidate_set_invalid`, `candidate_identity_changed`, `fidelity_mixed` | A set fails its own checks, or changes what was sent. |
| `stage_attempt_mismatch`, `stage_attempt_not_succeeded`, `stage_output_not_recorded` | The named attempt is not evidence for this set. |
| `level_campaign_before_promotion`, `level_input_not_pinned` | A later level's campaign was submitted too early, or its stage does not pin the promoted set. |
| `level_method_mismatch` | A later level's stage has [another method](#running-a-later-level) than the cascade's campaign defines. The answer lists what differs. |
| `level_campaign_already_used` | The campaign already belongs to another cascade. |
| `external_proposal_refused` | The proposed IDs are missing or not allowed. |
| `unevaluated_fraction_exceeded` | Too many inputs are unevaluated. `requeued_candidate_ids` lists them. |
| `nonce_commitment_spent` | Another submission or a dispute already used the commitment. |
| `submission_required` | Promotion was requested before the sample. |
| `recomputation_required` | Something was sampled, but no recomputed set was sent. |
| `recomputation_method_mismatch` | The recomputation's stage has [another method](#matching-the-recomputation). The answer lists what differs. |
| `recomputation_before_sample` | The recomputation attempt was created before the sample was drawn. |
| `candidate_set_disputed` | The recomputation disagrees. `disputed_candidate_ids` lists every candidate. |
| `promotion_already_recorded` | The rule already has its one promotion. |
| `cascade_promotion_refused` | Another promotion rule was broken; `detail` says which. |
| `audit_nonce_unavailable`, `audit_nonce_refused` | The audit key is missing, damaged or not the original, or the nonce does not match. |
| `cascade_digest_mismatch` | The stored cascade no longer matches its digest. |
| `promotion_not_recorded`, `promotion_record_invalid`, `promotion_replay_mismatch` | Verification only: nothing was promoted, the record is not the stored one, or a replay gave another record. |

Other statuses follow the [research API errors](research-api-errors.md).

## Command line

`tessera fidelity-cascade` has one command per route. In these examples uppercase words are
placeholders:

```sh
# plan.json holds cascade and candidates; jq -j adds no newline
tessera fidelity-cascade validate --request plan.json \
    --project-id PROJECT --owner-header .tessera/owner.header |
    jq -j .server_sent_set_artifact.text > inputs/sent.json

# after submitting a campaign whose first stage pins inputs/sent.json
tessera fidelity-cascade validate --request plan.json --campaign-id CAMPAIGN \
    --project-id PROJECT --owner-header .tessera/owner.header
tessera fidelity-cascade admit --request plan.json --campaign-id CAMPAIGN \
    --idempotency-key admit-1 \
    --project-id PROJECT --owner-header .tessera/owner.header > admission.json
jq .server_sent_set admission.json > sent.json

# after the screening attempt has succeeded
tessera fidelity-cascade recomputation-sample ADMISSION --to-level simulation \
    --server-sent-set sent.json --input-set screened.json --promoting-attempt-id ATTEMPT \
    --project-id PROJECT --owner-header .tessera/owner.header

# after a matching stage of another campaign has evaluated the sample
tessera fidelity-cascade promote ADMISSION --to-level simulation \
    --server-sent-set sent.json --input-set screened.json \
    --recomputed-set recomputed.json --recomputation-attempt-id ATTEMPT \
    --idempotency-key promote-1 \
    --project-id PROJECT --owner-header .tessera/owner.header > promotion.json
jq -j .promoted_set_artifact.text promotion.json > next-inputs/sent.json
# now submit the next level's campaign, whose stage pins next-inputs/sent.json

tessera fidelity-cascade show ADMISSION \
    --project-id PROJECT --owner-header .tessera/owner.header
jq .record promotion.json | tessera fidelity-cascade verify-promotion ADMISSION --record - \
    --project-id PROJECT --owner-header .tessera/owner.header
```

- `--request FILE` gives the whole body, and `-` reads stdin. Each body field also has its own
  option, such as `--cascade`, `--candidates` or `--external-proposed-ids`, which replaces that
  field. Fields that hold JSON take a file.
- The answer is JSON on stdout. Each refusal is also a `refused: CODE: detail` line on stderr.
- The exit code is 0 only for a yes. It is 1 for an HTTP refusal, for `valid` or `verified` false,
  and for a failed connection, and 2 for unusable arguments, when nothing is sent.
- A write without `--idempotency-key` uses a random key and prints it on stderr. Reuse it to retry.
- `--control-url` defaults to `TESSERA_CONTROL_URL`, then to `http://127.0.0.1:8765`. It must be a
  loopback address.

The commands are for the owner's header file. Enrolled agents call the routes directly.

## Persistence requirements

These rules need stored state, so the library cannot enforce them. The [control API](#control-api)
enforces the first four. It checks sent sets by digest, so its callers must keep the sets, and it
limits unevaluated candidates instead of queuing them. Code that uses the library without the API
must:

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
