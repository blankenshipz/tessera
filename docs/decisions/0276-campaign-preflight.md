# ADR 0276: Campaign preflight, a stage entrypoint test helper and a failure table

## Status

Accepted. No schema change and no migration. Opt-in: a spec without `preflight` keeps its
digest and is admitted exactly as before. Budgets, program caps, leases, fences, custody,
receipts, sealed inputs, holdout claims, pre-registration and the human approval of every spec
digest are unchanged; the preflight adds one more admission refusal, never a grant.

## Context

Experiments are slow and fail late. A stage that never ran on real inputs in its real image can
fail after paying several minutes of Salad provisioning, sometimes hours into a campaign, and a
permanent failure can end the whole campaign. The owner asked for a cheap check that every kind
of stage starts, reads its inputs, writes its outputs in the expected shape and exits 0 before
the real run is admitted, plus a local way to test stage entrypoints and a baseline failure rate
from existing records.

## Decision

### 1. Preflight (`preflight` on a version 2 spec)

A v2 spec may say:

```json
"preflight": {"seconds": 120, "budget_cap_cents": 50, "append_argv": ["--preflight"],
              "split_by_argv": false}
```

All four fields have these defaults (`seconds` 60 to 900; `budget_cap_cents` at most the
campaign's own cap). A spec asking for a preflight is refused when it is parsed if no stage of it
can be derived into a valid preflight, so it is never stranded at admission. Such a campaign is **admitted only after a preflight campaign derived from
its exact stored spec has succeeded in the same project**. The rule is checked inside the
admission transaction of every path that starts a campaign: a person's first (or forward)
approval, an owner-delegated approval, a standing-approval start and an approved submission. A
refusal writes nothing (`Admission refused: preflight_not_passed: ...`; a standing start keeps
retrying). Because the preflight is derived from a submitted campaign, a standing approval or an
approved submission whose spec asks for a preflight is refused when it is created, with a message
saying to submit the campaign instead (there is no way yet to bind a preflight to them).

**Derivation** (`campaign_preflight.derive_preflight`, deterministic, from the stored spec):

* Stages on the same candidates (provider, runtime, config and alternates), with the same image,
  code input digest, declared outputs and placement tags, and argv and env that differ at most
  in their numbers (seeds, sizes, indices), are one *stage type*; with `split_by_argv` the argv
  and env must match exactly. Another module, flag or path in the argv is another type. The first stage of a type in run order
  represents it, and the preflight runs that one.
* The representative keeps its image, inputs, candidates, outputs, metric declarations and retry
  policy. It gets `append_argv` after its argv, `max_duration_seconds = seconds`, a per-run cap of
  at most `budget_cap_cents`, and no stop rules, completion checks or expected duration (they
  describe the real run). An input from another stage reads that stage type's representative.
  Submit-time lineage records (`resolved_from` on an artifact input, `image_resolved_from`) are
  dropped, because a submitted spec may not carry them; the pinned sha256 and image digest stay.
* The signal is argv, not env, because a Salad-adapted stage refuses env. An entrypoint is
  expected to accept `--preflight` (or the configured arguments) and do a tiny bounded run that
  still reads its inputs and writes every declared output.
* A Salad adapter candidate is folded back to its adapter request so submit re-derives it (and
  its estimate) for the short run; a hand-written Salad contract gets the same argv tail and a
  `workload_seconds` of at most `seconds`.
* The spec is named `preflight: <name>`, has cap `budget_cap_cents`, and carries
  `preflight_of: {source_spec_digest, seconds, stages: [{stage, covers}], excluded}`.

**Never scored, never sealed.** A stage that is scored (`evaluation`, `gate_evidence`), declares
`roles` or mounts sealed data is not preflighted, nor is a stage that builds and pushes an image
(`build`), nor anything downstream of one; such stages are listed in `preflight_of.excluded` with
the reason. A spec with `preflight_of` may not declare seals,
evaluation, gate evidence, roles or its own `preflight` (parse refuses it). Its admission is
refused if any pinned input digest is a partition named by a holdout claim of the project
(`preflight_reads_holdout`). A submit naming a preflight campaign as a predecessor
(`receipt_output`, `image_from`) is refused, and so is any `artifact` or `artifact_folder`
input naming a preflight campaign, at submit and again at every admission path
(`preflight_output_input`), so its outputs never feed another campaign.

**Binding.** Submit may rewrite parts of a spec before its digest: a Salad adapter request is
expanded for the operator's profile, an operator heavy remote candidate is recomputed, and the
Salad infra-retry default is written in. The admission check therefore re-derives the preflight
from the real campaign's stored spec and compares a projection of it with the same projection of
each succeeded campaign whose `preflight_of.source_spec_digest` equals the real spec digest. The
projection folds back only those three submit-computed parts. Every image digest, argv, input
pin, output, profile name, provider and cap stays in the comparison, so a preflight passes only
for the exact spec digest and images it ran. The candidate must be `succeeded` with every stage
`succeeded`.

**Spend.** A preflight is an ordinary campaign: it is approved by a person or a delegation like
any other, its cap is checked against the program budget at admission and its spend is settled
against the same caps.

**Reads.** `GET /campaigns/{id}/preflight` (campaign:read) returns the derived spec, what each
preflight stage covers, the excluded stages, whether the campaign requires a preflight and the
id of a succeeded preflight that binds, if any. `tessera campaign preflight-spec --campaign-id
ID [--out FILE]` prints it or writes the spec ready for `tessera campaign submit`.

Flow: submit the real spec (it waits as `submitted`), derive and submit the preflight, approve
and run it, then approve the real campaign.

### 2. Stage entrypoint test helper

`tessera_control.stage_entrypoint_harness` runs a stage's argv on a tiny fixture input, either in
the stage's image (`docker run`, no network, read-only `/inputs`, writable `/outputs`) or as a
local stand-in process, and reports plain-words problems: non-zero exit, timeout, a missing or
oversized declared output, a JSON output that does not parse, an undeclared file. It builds a run
from a v2 stage dict and can append the preflight argv. `docs/stage-entrypoint-tests.md` shows an
experiment repo how to use it. It is test tooling only; nothing in the control path imports it.

### 3. Failure table

`tessera campaign failure-table (--campaign-id ID ... | --project-id P [--since --until])` reads
campaigns over the control API (no database reads) and prints, per failure class and stage, the
failed attempts, the minutes lost (`updated_at - created_at` of each failed attempt; unknown
times are counted apart) and settled cents, plus totals and the failure rate. Text or JSON.

## Consequences

* The real campaign's spec digest changes only when the author adds `preflight`. A re-run of a
  campaign that asks for a preflight has its own digest and needs its own preflight.
* Version 1 specs cannot ask for a preflight.
* A preflight may be placed on a different candidate of the same stage than the real run later
  is (placement is decided per attempt); it proves every listed candidate's image and argv, not
  one machine.
* Minutes lost in the failure table include queue time before an attempt started, because the
  attempt read exposes no separate start time.
* Bytes copied by hand out of a preflight campaign into a new snapshot are not recognised as a
  preflight output; references to the preflight campaign itself are refused.
* An owner re-measure (ADR 0253) that turns a preflight stage into `succeeded` counts as a pass:
  the re-measure reads the stage's own stored outputs, so the run did complete and write them.
* The lookup of a passed preflight reads the project's succeeded campaigns whose stored spec
  names the source digest (`json_extract`), once per admission attempt.
