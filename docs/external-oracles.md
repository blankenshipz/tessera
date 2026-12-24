# External oracles and calibration

An external oracle is an evaluator Tessera cannot run itself, such as a
laboratory, an instrument or a robot. This page describes the library that records
requests to an oracle, the owner's release decision, the oracle's signed receipts
and the calibration that says where its measurements may be relied on.

| Module | Contents |
| --- | --- |
| `tessera_control.external_oracles` | Requests, owner release, signer keys, receipts, settlement |
| `tessera_control.oracle_calibration` | Calibration records, validity domains, admission checks |
| `tessera_control.oracle_journal` | Canonical JSON, digests, the storage interface and its JSONL implementation |

## Synthetic-only boundary

This library is for synthetic use only today. Nothing in these modules contacts a
laboratory, robot or provider, and releasing a request sends nothing. Evidence recorded
with it must be labelled synthetic and must not be presented as a physical measurement.

`OracleRequest`, `OracleReceipt` and `OracleCalibrationRecord` each carry a
`synthetic` field that defaults to `True`. The request's label is part of the digest
the owner approves, and the receipt's label is covered by its signature. The store
refuses a receipt whose label differs from its request, and refuses to admit a
non-synthetic request with a synthetic calibration.

The label is a declaration by the caller. The API accepts `synthetic=False`, so
setting it does not prove that a physical trial took place. Non-synthetic requests have
stricter [signer rules](#synthetic-and-non-synthetic-signers).

There are no HTTP routes, desktop screens or CLI commands for this library yet.
See [what is not implemented](#what-is-not-implemented).

## The request is the wait

A physical result can take weeks. No campaign or stage waits for it, and no stage status
reflects it. The request itself is the durable wait:

1. A campaign drafts a request, names it in its result and ends.
2. The request moves through its own states. It holds no worker, grant, lease or
   campaign slot.
3. Once the request is settled, `settlement_artifact` returns a content-addressed
   [settlement artifact](#settlement-artifact).
4. A later campaign pins that artifact by digest, as it would any other input.

The library supplies the request, its states and the artifact. Drafting from a campaign
and pinning in a later one are not wired up yet. A request's `campaign_id` and `stage_id`
are provenance: they record where the draft came from. The library never reads or changes
a campaign or stage.

### Sealed protocols are released once

A sealed protocol is a holdout evaluation that may be looked at only once. Two separate
rules protect it:

- **Released once.** At most one request for the same project, sealed protocol digest and
  claim scope may ever be released. A draft canceled before release does not count. A
  request canceled or failed after release does, because the holdout may already have been
  exposed.
- **Scored once.** The later scoring campaign makes the holdout claim after settlement,
  using that request's settlement artifact as its input.

**This library does not enforce either rule yet.** It does not know which protocols are
sealed, and it will release two requests with the same protocol digest. Release-once is to
be enforced by a uniqueness constraint in the future SQLite schema. Until then, do not use
the library for a sealed protocol.

## Request lifecycle

`OracleRequestState` defines seven states:

```text
drafted ──► awaiting_owner_release ──► released ──► partially_settled ──► settled
                                           └──────────────────────────────►
```

| State | Meaning | Next states |
| --- | --- | --- |
| `drafted` | Stored; nobody has been asked to decide | `awaiting_owner_release`, `canceled` |
| `awaiting_owner_release` | In the owner's inbox | `released`, `canceled` |
| `released` | Approved by the owner; no receipts yet | `partially_settled`, `settled`, `canceled`, `failed` |
| `partially_settled` | Some items have a receipt | `settled`, `canceled`, `failed` |
| `settled` | Every item has a receipt | none |
| `canceled` | Closed by the owner | none |
| `failed` | Closed by the owner after release | none |

A request whose only item is reported goes straight from `released` to `settled`.
A settled request still accepts [corrections](#corrections), which leave its state
unchanged. Any other transition raises `InvalidRequestStateError`.

`ExternalOracleStore` moves a request with these methods:

| Method | Effect | Owner only |
| --- | --- | --- |
| `draft_request` | Create a `drafted` request | No |
| `revise_request` | Change an unreleased request, giving it a new revision and digest | No |
| `submit_for_release` | Move to `awaiting_owner_release` | No |
| `release_request` | Move to `released` | Yes |
| `record_receipt` | Add a signed receipt and update settlement | No; needs a valid signature and an allowed sender |
| `cancel_request` | Move to `canceled` | Yes |
| `fail_request` | Move to `failed` | Yes |

Owner-only methods raise `OwnerAuthorityRequiredError` unless they are given an
`OracleActor` with `role="owner"`. The library trusts that `OracleActor` and
`project_id` come from an authentication layer; it does not authenticate callers.

Settled means every item was reported, not that every item was executed or
succeeded. Canceling closes the record and does not prove that physical work
stopped. Receipts accepted before a request was canceled or failed are kept.

### Retries

The library never retries, resubmits or reorders a trial. Repeating a command is
safe in these cases:

- **Draft:** pass your own `request_id`. The same content returns the existing
  request; different content raises `IdempotencyConflictError`.
- **Submit:** repeating it while the owner is deciding returns the request.
- **Release:** `idempotency_key` is required. An exact retry returns the request as
  it stands now. Reusing the key for another request, digest or owner raises
  `IdempotencyConflictError`.
- **Cancel or fail:** repeating it returns the closed request with its first reason.
- **Receipt:** see [replay and restart](#replay-and-restart).

### Deadlines

`settlement_deadline` never changes a request's state. Passing it does not release,
cancel or fail anything, and late receipts are still accepted. Instead:

- `OracleRequest.past_deadline()` and `OracleBatchSettlement.past_deadline` report it.
- `owner_inbox` shows a `released` or `partially_settled` request that is past its
  deadline as a `physical_oracle_deadline` item, with `settled_item_count` and
  `missing_items`. The owner decides whether to wait, cancel or fail it.
- A request still awaiting release stays a `physical_oracle_release` item, with
  `past_deadline` set to true in its server facts.

The inbox is computed when it is read. Nothing sends a notification.

## Physical-request proposal

Each request carries a `PhysicalRequestProposal`, which makes the proposer explain
why a costly trial is worth doing.

| Field | Content |
| --- | --- |
| `decision_changed_by` | The decision the result would change |
| `uncertainty_before` | What is uncertain now |
| `expected_after` | What should be known afterwards |
| `cheaper_alternatives` | Cheaper options considered; at least one entry |
| `max_cost_cents` | Cost ceiling, as a non-negative integer |
| `physical_units` | Finite, non-negative quantities by unit name, such as samples; at least one entry |
| `failure_plan` | What happens if the trial fails or is inconclusive |
| `hazard_class` | `none`, `low`, `moderate` or `high` |
| `hazard_screen_required` | Require a screen even when the class is `none` |
| `hazard_screen_digest` | SHA-256 digest of the hazard screen |
| `server_rate_card_cost_cents` | Set by the store, never by the proposer |

Numbers are bounded when a request is drafted. NaN, infinity and integers too large for
a 64-bit float are refused in `physical_units` and `item_parameters`, and cents cannot
exceed 2^63 - 1.

Text must be valid Unicode: a lone surrogate such as `"\ud800"` is refused in any value or
object key. Canonical JSON allows at most 64 levels of nesting, counting the levels of the
record and journal entry around a value.

### Cost gate

The trusted caller passes the server's rate-card cost to `draft_request` or
`revise_request` as `server_rate_card_cost_cents`. If the proposal already contains
that value, the store raises `ExternalOracleError` with code
`server_fact_in_proposal`. A cost above `max_cost_cents` fails validation, so the
request is not stored. Replacing a proposal discards the old cost.

A missing cost does not block release. The inbox shows `rate_card_cost_cents` as
null and `cost_basis` as `unavailable`, so the owner can see that no server cost
backs the request. The library does not reserve or charge money.

### Hazard screen

`hazard_screen_digest` is required when `hazard_class` is anything but `none`, or
when `hazard_screen_required` is true. The library checks that the digest is present
and well formed. It does not fetch the screen or judge its content.

### Owner inbox

`owner_inbox` turns each request awaiting release into one item. Server facts and
agent claims stay in separate objects:

```json
{
  "kind": "physical_oracle_release",
  "request_id": "request-1",
  "request_digest": "<sha-256>",
  "server_facts": {
    "oracle_id": "synthetic-lab",
    "quantity": "yield",
    "item_count": 2,
    "synthetic": true,
    "past_deadline": false,
    "calibration": {"status": "valid", "reason": "calibration covers every item"},
    "usable_signer_key_count": 1,
    "proposal_digest": "<sha-256>",
    "rate_card_cost_cents": 4000,
    "cost_basis": "server_rate_card"
  },
  "agent_justification": {
    "decision_changed_by": "Choose which candidate to scale up.",
    "max_cost_cents": 5000
  }
}
```

This example is shortened. `server_facts` also holds `campaign_id`, `stage_id`,
`oracle_version`, `protocol_digest`, `item_set_digest`, `calibration_id`,
`settlement_deadline`, `state` and `revision`. `agent_justification` holds every
proposal field except the server cost.

`server_facts` means the server computed or recorded the value. Some of these values,
such as the protocol digest and deadline, were first supplied in the draft.
`usable_signer_key_count` counts unrevoked keys for the oracle that are not tied to
the proposer's run tree and, for a non-synthetic request, are not `synthetic_only`. Zero means no registered key can settle the request yet.

### Stale-digest protection

`request_digest` covers everything the owner approves: scope, oracle version,
`quantity`, protocol, items and their parameters, proposal, proposer run tree, calibration,
deadline, revision and the synthetic label. It leaves out lifecycle bookkeeping such
as state and timestamps.

`release_request` and `revise_request` need the digest the caller last saw as
`expected_digest`. If the request has changed since, they raise `StaleDigestError`
with code `item_changed`, and the caller must review the current version. A released
request can no longer be revised.

`revise_request` also needs `reviser_run_ids`, the runs that made the change. It has no
default, so a revising run cannot be left out by accident. Pass `()` when no run took
part, such as for an owner's own edit.

`reviser_run_ids`, `proposer_run_tree_ids` and `item_ids` take a list or tuple of IDs. A
plain string is refused with `TypeError` instead of being split into characters.

## Signed receipts

An `OracleReceipt` is one signed statement about one item. A signature shows which
registered key signed the receipt and that it was not altered. It does not show that
the measurement is right.

### What ran and what was found

`execution_outcome` says what happened to the item:

| Value | Rule |
| --- | --- |
| `executed_as_protocol` | `deviations` must be empty |
| `executed_with_deviation` | `deviations` must list at least one deviation |
| `not_executed` | No `scientific_result` or `result_digest` allowed |
| `aborted_for_safety` | No extra rule |

The finding goes in `scientific_result`, a JSON object, and `result_digest` is its
digest. A successful execution can carry a negative result, or none.
`OracleBatchSettlement.execution_summary` counts execution outcomes only; it does not
interpret results. `raw_data_digests` and `custody_chain` record supporting
material, which the library does not fetch or check.

### What a receipt is bound to

Every receipt must carry the `request_digest` of the released request, and the signature
covers it. The receipt is therefore tied to the exact revision, protocol, oracle version,
quantity and items the owner approved. The store refuses:

- a different digest, with code `receipt_request_mismatch`
- an `issued_at` earlier than the request's `released_at`, with code
  `receipt_predates_release`

There is no allowance for clock differences. `released_at` can include microseconds, so an
oracle that reports immediately should not round `issued_at` down. `issued_at` is the
oracle's own claim: the check catches old receipts, not a false timestamp.

### Signing

`sign_receipt(receipt, signing_key)` returns a signed copy. An oracle that does not
use this function must produce the same bytes:

1. Take every receipt field except `signature`, and add
   `"schema": "tessera.oracle-receipt.v1"`. Do not omit unset fields; use the defaults
   below.
2. If `scientific_result` is present, set `result_digest` to the SHA-256 digest of its
   canonical JSON. `OracleReceipt` does this when it is constructed.
3. Serialize with `canonical_json`: sorted keys, no extra whitespace, ASCII escapes,
   no NaN, infinity, integers too large for a 64-bit float or lone surrogates.
4. Take the lowercase hex SHA-256 digest. `canonical_digest()` returns this value.
5. Sign the 64 ASCII characters of that digest, not the 32 raw bytes, and put the
   signature in `signature` as lowercase hex.

| Field | Value when unset |
| --- | --- |
| `scientific_result`, `calibration_id`, `supersedes_receipt_id` | `null` |
| `result_digest` | `null`, unless `scientific_result` is present |
| `raw_data_digests`, `deviations`, `custody_chain` | `[]` |
| `synthetic` | `true` |

All other fields are required: `receipt_id`, `request_id`, `request_digest`, `project_id`,
`oracle_id`, `sequence`, `item_id`, `execution_outcome`, `nonce`, `signer_key_id`,
`algorithm` and `issued_at`. Timestamps are signed as the exact text given.

Number formatting follows Python's `json` module, so `1` and `1.0` produce different
digests. Implementations in other languages should be tested against
`canonical_json`.

| `algorithm` | Registered `verification_key` | Allowed for | Notes |
| --- | --- | --- | --- |
| `ed25519` | 32-byte public key, in hex | Any receipt | Needs the optional `cryptography` package |
| `hmac-sha256` | Shared secret of 32 to 128 bytes, in hex | Synthetic receipts only | Standard library only |

Without `cryptography`, Ed25519 operations raise
`SignatureAlgorithmUnavailableError`. There is no fallback to another algorithm. The
registered key decides how a receipt is verified, and the receipt's `algorithm` tag
has to agree.

With HMAC, anyone who can verify a receipt can also forge one, including the control
service. HMAC is therefore limited to synthetic receipts and tests.

#### Test vector

This receipt sets only the required fields and `scientific_result`, so every other
field shows its default. The payload is one line of ASCII with no final newline:

```json
{"algorithm":"hmac-sha256","calibration_id":null,"custody_chain":[],"deviations":[],"execution_outcome":"executed_as_protocol","issued_at":"2030-06-01T00:00:00Z","item_id":"item-a","nonce":"example-nonce-0001","oracle_id":"synthetic-lab","project_id":"project-a","raw_data_digests":[],"receipt_id":"receipt-1","request_digest":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","request_id":"request-1","result_digest":"eae548ca3c15f291fbd6a7d7ec3488a0ebf30e4a23b5811c4f54c0f8422953af","schema":"tessera.oracle-receipt.v1","scientific_result":{"yield":0.71},"sequence":1,"signer_key_id":"lab-key-1","supersedes_receipt_id":null,"synthetic":true}
```

The Ed25519 payload is the same except for `"algorithm":"ed25519"`, which changes its
digest. The signing key is a published example, so never register it:

| Value | Hex |
| --- | --- |
| Signing key | `000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f` |
| HMAC payload digest | `1896376664e30cd01d5515234b25564309a1dbe878d8dedded0bd67813a53cef` |
| HMAC signature | `44365cb9e6c831f329730561d1f60699ae3707dc325a3aa9a30c3314109d7c86` |
| Ed25519 public key | `03a107bff3ce10be1d70dd18e74bc09967e4d6309ba50d5f1ddc8664125531b8` |
| Ed25519 payload digest | `26fe9d0a2ff8b41bb44a5ef78fb7e9c22c9918f043dc8971fef441e17338edac` |
| Ed25519 signature | `1884a7f9d45fa9e3551308bd00c34676c1af83c809f322d990012beccb9e1482208fd9976328a9814c2a058f704f86558bcc8f9ff8e61275873b54d0046b9707` |

The signing key is the HMAC secret and also the Ed25519 private key.

### Signer keys

`OracleSignerRegistry` stores `OracleSignerKey` records. Each key belongs to one
oracle in one project, and to one principal. Registering and revoking keys are owner-only.

| Field | Content |
| --- | --- |
| `principal_id` | Who holds the signing key, as the authentication layer names them |
| `principal_kind` | `oracle_signer` for a laboratory or instrument, or `agent_run` |
| `run_tree_id` | The run tree of an `agent_run` principal; required for that kind and refused for the other |
| `synthetic_only` | `True` by default: the key may sign only synthetic receipts |

#### Synthetic and non-synthetic signers

A key registered with `synthetic_only=False` can also sign non-synthetic receipts, so
`register_key` holds it to stricter rules:

- It must be an Ed25519 key. An HMAC key is refused with code
  `signer_key_algorithm_not_allowed`, and its secret is not written to storage.
- It must belong to an `oracle_signer` principal. An `agent_run` key is refused with code
  `signer_key_principal_not_allowed`. The authentication layer must never give an agent
  run an `oracle_signer` principal.

A non-synthetic request refuses an HMAC receipt with code `receipt_algorithm_not_allowed`,
and a receipt from a `synthetic_only` key with code `signer_key_synthetic_only`.

A laboratory must generate its own Ed25519 key pair, keep the private key and send only
the 32-byte public key for registration. Tessera never needs the private key. It cannot
tell the two apart, since both are 32 bytes, so check which one you were sent.
`generate_key_material` is a helper for tests and synthetic oracles; do not use it to make
a laboratory's key.

#### Lookup and revocation

`get`, `revoke_key` and `list_keys` need the caller's `project_id`. For another project's
key, `get` returns `None` and `revoke_key` raises `SignerKeyError` with code
`signer_key_unknown`, exactly as for an ID that does not exist.

- Registering the same key again returns the current record. Different content under
  the same `key_id` is refused with code `signer_key_conflict`.
- Key material belongs to one `key_id` in the whole registry, across projects and oracles.
  Registering it under another ID is refused with code `signer_key_duplicate`, or
  `signer_key_revoked` if the first ID was revoked.
- HMAC secrets are compared as HMAC uses them: a secret longer than 64 bytes is hashed
  and a shorter one is padded with zero bytes. A secret with zero bytes appended, up to
  64 bytes, is therefore the same key.
- Revocation is permanent. Registering the key again does not restore it.
- A revoked key cannot settle anything new, even with a receipt signed before the
  revocation. Receipts already accepted from it stay recorded.

`repr` and `public_view()` leave out `verification_key`, because it is a secret for
HMAC. `model_dump()` includes it.

### Scope

The caller's `project_id`, the receipt, the request and the signer key must all name
the same project, and the last three must name the same oracle. A mismatch raises
`CrossScopeReceiptError`, except that a signer key from another project is reported as
`signer_key_unknown`. Looking up another project's request raises
`RequestNotFoundError`, the same error as for an unknown ID, so IDs cannot be probed.

### Sender identity

A receipt cannot say who sent it. The code that calls `record_receipt` passes a separate
`OracleSignerIdentity` as `signer`, built from the credential that the transport
authenticated:

| Field | Content |
| --- | --- |
| `principal_id`, `principal_kind` | The authenticated principal. Both must match the registered key |
| `credential_id` | A name for the credential used, never the secret itself |
| `run_tree_ids` | Every run in the tree that minted the credential; `()` if it is known that no run did; `None`, the default, if this could not be determined |

Never fill these fields from the receipt. The library trusts them, as it trusts
`project_id`. An accepted receipt's identity is recorded with it in the journal.

A non-synthetic request requires `signer`. A synthetic request may omit it, but an
identity that is given is always checked. `SignerIdentityError` reports these refusals:

| Code | Meaning |
| --- | --- |
| `signer_identity_undeterminable` | A non-synthetic receipt came without an identity, `run_tree_ids` is `None`, or an `agent_run` identity names no runs |
| `signer_principal_not_allowed` | Non-synthetic only: the sender is an agent run, or a run minted its credential, even one unrelated to the proposer |
| `signer_identity_mismatch` | The sender is not the principal that holds the signer key |

### Self-grading

An agent must not grade its own physical evidence. A request's proposer tree is
`proposer_run_id`, `proposer_run_tree_ids` and the `reviser_run_ids` passed to each
`revise_request` call. `record_receipt` raises `SelfGradingForbiddenError` when that tree
contains any of:

- the `principal_id` or one of the `run_tree_ids` of the authenticated sender
- the `principal_id` or `run_tree_id` of the registered signer key

Nothing in the receipt affects this check. There is no override, and the owner cannot
waive it. It depends on the calling layer supplying the complete proposer tree and an
honest sender identity. A synthetic request recorded without `signer` is checked against
the registered key only. The library cannot detect an agent that has obtained a
laboratory's signing key and its credential, so keep both away from agents.

### Replay and restart

- Sending an identical receipt again returns the stored one and records nothing. This
  also holds after a restart, after the key is revoked and after the request closes. The
  sender's identity and lineage are still checked first, but not matched to the key again.
- Reusing a `receipt_id` for different content raises `ReplayAttackError`. Receipt IDs
  are unique within a project.
- Reusing a `nonce` in another receipt raises `ReplayAttackError`. Nonces have at least
  16 characters and are unique per project and oracle.
- Each `sequence` number can be used once per request.

After a crash with an unknown outcome, reopen the stores and send the same signed
receipt again. Do not sign a new one.

### Corrections

Accepted receipts are never edited or removed. To correct one, the oracle signs a new
receipt with a new `receipt_id`, a new `nonce` and a later `sequence`, and sets
`supersedes_receipt_id` to the item's current receipt. A correction that is missing
that field, names an older receipt or names a receipt for another item raises
`ReceiptSupersessionError`, so a chain cannot branch.

`settlement` returns an `OracleBatchSettlement`:

- `settled_items` maps each reported item to its current receipt.
- `receipt_history` holds every receipt in recorded order.
- `correction_chains` lists the receipt IDs of each corrected item, oldest first.
- `missing_items` and `is_complete` describe coverage.

`get_receipt` still returns a superseded receipt, so an earlier score can stay tied to
the evidence it used.

### Settlement artifact

`settlement_artifact` returns an `OracleSettlementArtifact`, the final result for a later
campaign to pin. It is read-only and touches no campaign, stage or budget. It holds:

- `request_id`, `project_id`, `request_digest`, `protocol_digest` and `synthetic`
- `state`: `settled`, `canceled` or `failed`
- `receipts`: every receipt in recorded order, each with its `item_id`, `receipt_id`,
  `supersedes_receipt_id` and `receipt_digest`, the digest that the oracle signed
- `missing_items`: items without a receipt

`artifact_digest()` is the receipt-set digest: the SHA-256 digest of the canonical JSON of
those fields plus `"schema": "tessera.oracle-settlement.v1"`.

An artifact exists once a request is `settled`, or once the owner has canceled or failed
it with at least one receipt recorded. Otherwise the call raises
`InvalidRequestStateError` with code `settlement_not_final`. Check `state` and
`missing_items` before relying on an owner-closed request.

A correction after settlement produces a new artifact with a new digest. The library
returns only the current one, so a campaign that pins an artifact must keep its content.

## Calibration

An `OracleCalibrationRecord` belongs to one `project_id`. It ties one `oracle_id` and
`oracle_version` to a measured `quantity`, a `reference_set_digest`, observed `error_metrics` and a
`validity_domain`, from `issued_at` until `expires_at`.

`OracleCalibrationRegistry` stores the records. Registering the same record again
returns the current one, different content under the same ID is refused, and
revocation is permanent. `register` and `revoke` take no actor, so the calling code
must authorize them.

Every other method takes the caller's `project_id`, and revocation and admission checks
use it too. Another project's calibration is reported exactly like an unknown one, so
neither its existence nor its revocation reason is shown. Two projects can use the same
`calibration_id` for separate records.

### Validity domain

`ValidityDomain` describes the points a calibration covers:

- `numeric_bounds`: inclusive bounds by parameter, as a `(min, max)` pair. Either side
  can be `None`, but not both.
- `categorical_values`: allowed values by parameter.
- `exclusions`: known-bad regions inside those bounds, each a `DomainExclusion` with a
  `reason` and a combination of `values`, `ranges` and `labels`.

A constrained parameter that is missing from a point puts the point out of domain, and
so does one whose value is not usable: null, a list, an object or a non-finite number.
`ranges` accept only finite numbers; `values` also accept text and booleans.

An exclusion blocks a point unless one of its conditions is known not to hold. A missing
or unusable parameter shows nothing, so it does not rule the exclusion out. For `values`,
the kind of value matters too: boolean, number or text.

| Point value | Effect on the exclusion |
| --- | --- |
| Equals a listed choice of the same kind | The condition holds |
| Same kind as every listed choice, and equal to none | The exclusion is ruled out |
| Another kind than any listed choice | Unknown, so the exclusion is not ruled out |

For example, an exclusion for `True` is ruled out by `False`, but not by `1`, `0` or
`"true"`, which may be the same fact written differently. `1` and `1.0` are the same
number. If the choices mix kinds, no value can rule the exclusion out, so list choices of
one kind. In `categorical_values`, a value of another kind is simply not an allowed one.

Parameters the domain does not mention are not checked, so constrain every parameter
that matters.

The key `labels` in a point is reserved for labels. If any exclusion in the domain uses
`labels`, a point without that key is out of domain, because the exclusion cannot be
ruled out. Pass `"labels": []` to state that the point has none. The library cannot tell
whether the stated labels are complete.

### Status

`evaluate_status` returns the first status that applies:

| Order | Status | Condition |
| --- | --- | --- |
| 1 | `revoked` | The record has been revoked |
| 2 | `expired` | The time is at or after `expires_at` |
| 3 | `out_of_domain` | The time is before `issued_at`, or the point is outside the domain |
| 4 | `valid` | None of the above |

Without a query point, `evaluate_status` does not check the domain, so `valid` then says
nothing about any particular point. The admission gate below does not admit in that case.

### Admission gate

`check_admission` returns a `CalibrationAdmissionDecision` with `admitted`, a stable
`code` and a `reason`. `require_valid_calibration` takes the same arguments and
returns the record, or raises `OracleCalibrationError` with the decision attached.
Both need `project_id`, and both fail closed:

| Code | Meaning |
| --- | --- |
| `calibration_valid` | Admitted |
| `calibration_missing` | No matching record in this project, or the request names no calibration |
| `calibration_mismatch` | The record covers another oracle, version or quantity |
| `calibration_revoked`, `calibration_expired`, `calibration_out_of_domain` | See [status](#status) |
| `domain_not_checked` | No `query_point` was given; the record is otherwise usable |
| `calibration_synthetic` | Release only: synthetic calibration, non-synthetic request |

If you check by `oracle_id` instead of `calibration_id`, the newest matching record
decides. An older valid record never stands in for a newer one that is revoked or
expired.

**Release.** When `ExternalOracleStore` is given a `calibrations` registry,
`release_request` checks every item against the request's `calibration_id`, using the
request's project, oracle, version and `quantity` and that item's entry in
`item_parameters`. One failing item blocks the whole release, and the
request stays in `awaiting_owner_release`. An item without parameters is checked as an
empty point. Without a registry, no check runs and the inbox reports the calibration
status as `not_checked`.

**Promotion.** Nothing here promotes a result or candidate. Code that does must call
`require_valid_calibration` first, with the current time and the point being relied
on. Admission at release is not enough, because a calibration can expire or be revoked
before the result is used. Recording a receipt does not check calibration status; it
only refuses a receipt naming a different calibration from the one released.

## Errors

`ExternalOracleError` is the base class for request, signer and receipt refusals. Its
`code` is stable; its message text is not.

| Class | Default `code` |
| --- | --- |
| `ExternalOracleError` | `external_oracle_refused` |
| `OwnerAuthorityRequiredError` | `owner_authority_required` |
| `RequestNotFoundError` | `request_not_found` |
| `InvalidRequestStateError` | `invalid_request_state` |
| `StaleDigestError` | `item_changed` |
| `IdempotencyConflictError` | `idempotency_conflict` |
| `CrossScopeReceiptError` | `cross_scope_receipt` |
| `SelfGradingForbiddenError` | `self_grading_forbidden` |
| `SignerIdentityError` | `signer_identity_undeterminable` |
| `SignerKeyError` | `signer_key_refused` |
| `InvalidSignatureError` | `invalid_signature` |
| `SignatureAlgorithmUnavailableError` | `signature_algorithm_unavailable` |
| `ReplayAttackError` | `receipt_replayed` |
| `ReceiptSupersessionError` | `receipt_supersession_refused` |
| `ReceiptRefusedError` | `receipt_refused` |

`SignerKeyError` is raised with a more specific code: `signer_key_unknown`,
`signer_key_revoked`, `signer_key_conflict`, `signer_key_duplicate`,
`signer_key_algorithm_not_allowed`, `signer_key_principal_not_allowed` or
`signer_key_synthetic_only`. `SignerIdentityError` also uses the codes under
[sender identity](#sender-identity). `ReceiptRefusedError` uses `receipt_request_mismatch`
and `receipt_predates_release` for [those two checks](#what-a-receipt-is-bound-to), and
`receipt_algorithm_not_allowed` for HMAC on a non-synthetic request.
`InvalidRequestStateError` uses `settlement_not_final` when there is no
[settlement artifact](#settlement-artifact), and `ExternalOracleError` itself is raised with
`server_fact_in_proposal`.

These errors are not subclasses of `ExternalOracleError` and need their own handling:

| Class | Raised when |
| --- | --- |
| `OracleCalibrationError` | A calibration check or command is refused. Its `code` is one from the [admission gate](#admission-gate), or `calibration_conflict` for a conflicting registration |
| `OracleJournalError` | A journal or its head is damaged, does not match, or was written by another kind of store; or the store must be reopened after a failure. It has no `code` |
| `OSError` | The operating system refuses a read, write, lock or sync, such as when the disk is full. The outcome of a write is then unknown; see [failed writes](#failed-writes) |
| Pydantic's `ValidationError` | A record has malformed fields, including an invalid copy made with `model_copy`. It is a subclass of `ValueError` |
| `ValueError` | An argument is unusable: a blank release `idempotency_key`, a `now` that is not a UTC time with an explicit offset, an admission check that names neither a calibration nor an oracle, a signing key that is not valid hex or has the wrong length, or a value that canonical JSON does not support |
| `TypeError` | A required argument, such as `project_id` or `reviser_run_ids`, is missing, or a plain string was passed where a list of IDs is needed |

None of these refusals is recorded, except that an `OSError` can leave the entry in place.

## Storage

The request store, signer registry and calibration registry each keep their state in
memory and rebuild it from recorded entries. They reach storage only through the
`OracleJournal` protocol, which has no notion of files, paths or line formats:

| Method | Contract |
| --- | --- |
| `attach(stream=, parse=, apply=)` | Bind one store and apply every recorded entry in order |
| `transaction()` | Hold the stream exclusively with every recorded entry applied; reentrant |
| `append(kind, payload)` | Check, record and apply one entry inside a transaction, and return its sequence number |

Each constructor takes either an `OracleJournal` or a path. A path means a
`JsonlOracleJournal`, the only implementation included. Another implementation must call
`require_exact` before it records an entry. It must also refuse further use whenever the
store's memory might be ahead of what was recorded, such as after a rolled-back
transaction.

## JSONL journal

Give each store a separate path; a store refuses a journal written by another kind of
store.

- **One entry per command.** A receipt and the resulting request state are written
  together, as are a release and its idempotency key.
- **Checked before written.** Each serialized entry is read back and validated as a replay
  would, and must give the same content. An entry that fails is refused and nothing is
  written, so one bad command cannot stop the store from reopening.
- **Durable before visible.** An entry is flushed with `fsync` before it is applied.
- **Locked.** Each operation takes an exclusive file lock and reads new entries first,
  so several processes on one host can share the files.
- **Replayed.** Opening a store rebuilds its state from the file.
- **Fail closed.** An incomplete last line after the last acknowledged entry was left by
  a crash and is discarded. Any other damage raises `OracleJournalError`, and the file is
  left as it was. A file that is not a journal is refused without being changed.

### Head file

Each entry includes the digest of the one before it, and a companion file named
`<journal>.head` records the sequence number and digest of the last acknowledged entry. A
command returns only after its entry and then the new head are synced to disk. On every
operation the store compares the two:

| Journal compared with its head | Result |
| --- | --- |
| Ends at the head | Normal |
| Has valid entries after the head | A crash or failure came between the two writes. The entries are kept and the head moves forward |
| Ends before the head, or differs at it | Refused: acknowledged entries were lost |
| Has content but no head file | Refused |

This detects a truncated journal, including one cut at a line boundary, and an older copy
restored next to a newer head. It does not detect someone who can rewrite both files.

### Failed writes

After an `OSError`, or an interrupt while an entry is being written or applied, the store
refuses further use until it is reopened. The command may or
may not have been recorded. Reopen the store, then read the state or repeat the command
with the same IDs and idempotency key.

### Backup and restore

- Stop every process using the journal, then copy it and its `.head` file together. If you
  must copy while it is in use, copy `.head` first; copying it last can produce a pair that
  is refused.
- Restore both files from the same backup. **Restoring an older pair cannot be detected.**
  It drops everything recorded since: revoked keys and calibrations become active again,
  and used nonces and release keys can be reused. Reapply later revocations before allowing
  any release or receipt.
- Restore the request, signer and calibration journals from the same point in time. Nothing
  checks them against each other.
- Do not delete or recreate a `.head` file to clear an error. That discards the evidence
  that entries are missing. Find a complete copy of the journal instead.

### File access

New journal and head files are created with mode `0600`. The signer journal holds public
keys for Ed25519. For `synthetic_only` HMAC keys it holds the shared secret in clear text,
so keep it out of version control and shared backups. File
locking uses `fcntl`, which needs a POSIX system.

### Moving to a database

The journals are separate from the control plane's database, and no migration exists
yet. The format is meant to make one practical: entries are versioned, ordered and
self-contained, and each carries the full resulting record. A migration can replay the
entries in order, but it must preserve:

- the request, receipt and idempotency write in one transaction
- project checks on every read and write
- uniqueness of receipt IDs, nonces, sequence numbers and release keys
- the refusal of HMAC secrets for keys that are not `synthetic_only`
- original timestamp text and digests, because signatures depend on them

## Example

This example runs offline with a synthetic oracle. It uses HMAC so that it needs no
optional package. Fixed times are passed as `now` to keep it repeatable; omit `now` to
use the current time.

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from tessera_control.external_oracles import (
    ExternalOracleStore,
    OracleActor,
    OracleReceipt,
    OracleSignerIdentity,
    OracleSignerKey,
    OracleSignerRegistry,
    PhysicalRequestProposal,
    generate_key_material,
    sha256_digest,
    sign_receipt,
)
from tessera_control.oracle_calibration import (
    OracleCalibrationRecord,
    OracleCalibrationRegistry,
    ValidityDomain,
)

NOW = "2030-06-01T00:00:00Z"
PROJECT = "project-a"
owner = OracleActor(id="owner-1", role="owner")

with TemporaryDirectory() as directory:
    root = Path(directory)
    signers = OracleSignerRegistry(root / "signers.jsonl")
    calibrations = OracleCalibrationRegistry(root / "calibrations.jsonl")
    store = ExternalOracleStore(
        root / "requests.jsonl", signers=signers, calibrations=calibrations
    )

    # The owner registers the oracle's key and its calibration.
    material = generate_key_material("hmac-sha256")
    signers.register_key(
        OracleSignerKey(
            key_id="lab-key-1",
            project_id=PROJECT,
            oracle_id="synthetic-lab",
            algorithm=material.algorithm,
            verification_key=material.verification_key,
            principal_id="synthetic-lab-1",
            principal_kind="oracle_signer",
            synthetic_only=True,
        ),
        actor=owner,
    )
    calibrations.register(
        OracleCalibrationRecord(
            calibration_id="cal-1",
            project_id=PROJECT,
            oracle_id="synthetic-lab",
            oracle_version="v1",
            quantity="yield",
            reference_set_digest=sha256_digest({"references": ["ref-1", "ref-2"]}),
            error_metrics={"mean_absolute_error": 0.02},
            validity_domain=ValidityDomain(
                numeric_bounds={"temperature_c": (20, 80)},
                categorical_values={"solvent": ("water", "ethanol")},
            ),
            issued_at="2030-01-01T00:00:00Z",
            expires_at="2031-01-01T00:00:00Z",
        )
    )

    # An agent drafts a request and asks for a decision.
    request = store.draft_request(
        request_id="request-1",
        project_id=PROJECT,
        campaign_id="campaign-1",
        stage_id="stage-1",
        oracle_id="synthetic-lab",
        oracle_version="v1",
        quantity="yield",
        protocol_digest=sha256_digest({"protocol": "yield assay", "version": 1}),
        item_ids=["item-a", "item-b"],
        item_parameters={
            "item-a": {"temperature_c": 40, "solvent": "water"},
            "item-b": {"temperature_c": 60, "solvent": "ethanol"},
        },
        calibration_id="cal-1",
        proposal=PhysicalRequestProposal(
            decision_changed_by="Choose which candidate to scale up.",
            uncertainty_before="The simulated ranking is within its error.",
            expected_after="The two candidates are separated.",
            cheaper_alternatives=["Reran the simulation with more seeds."],
            max_cost_cents=5000,
            physical_units={"samples": 2},
            failure_plan="Report as inconclusive and stop.",
            hazard_class="low",
            hazard_screen_digest=sha256_digest({"screen": "synthetic"}),
        ),
        server_rate_card_cost_cents=4000,
        proposer_run_id="run-1",
        settlement_deadline="2030-07-01T00:00:00Z",
    )
    store.submit_for_release("request-1", project_id=PROJECT)

    # The owner reviews the inbox item and releases exactly that digest.
    (item,) = store.owner_inbox(project_id=PROJECT, now=NOW)
    assert item["kind"] == "physical_oracle_release"
    assert item["server_facts"]["calibration"]["status"] == "valid"
    released = store.release_request(
        item["request_id"],
        project_id=PROJECT,
        actor=owner,
        expected_digest=item["request_digest"],
        idempotency_key="release-request-1",
        now=NOW,
    )

    # The transport states who sent a receipt. A receipt cannot say this itself.
    sender = OracleSignerIdentity(
        principal_id="synthetic-lab-1",
        principal_kind="oracle_signer",
        credential_id="credential-1",
        run_tree_ids=(),  # No agent run minted this credential.
    )

    # The oracle signs one receipt per item.
    def report(number, item_id, result, supersedes=None):
        receipt = OracleReceipt(
            receipt_id=f"receipt-{number}",
            request_id="request-1",
            request_digest=released.request_digest,
            project_id=PROJECT,
            oracle_id="synthetic-lab",
            sequence=number,
            item_id=item_id,
            execution_outcome="executed_as_protocol",
            scientific_result=result,
            calibration_id="cal-1",
            nonce=f"example-nonce-{number:04d}",  # Use a random value in practice.
            signer_key_id="lab-key-1",
            algorithm=material.algorithm,
            supersedes_receipt_id=supersedes,
            issued_at=NOW,
        )
        return sign_receipt(receipt, material.signing_key)

    first = report(1, "item-a", {"yield": 0.71})
    store.record_receipt(first, project_id=PROJECT, signer=sender)
    assert store.get_request("request-1", project_id=PROJECT).state == "partially_settled"
    second = report(2, "item-b", {"yield": 0.64})
    store.record_receipt(second, project_id=PROJECT, signer=sender)

    # A correction appends to the history.
    correction = report(3, "item-a", {"yield": 0.69}, supersedes="receipt-1")
    store.record_receipt(correction, project_id=PROJECT, signer=sender)

    # Reopening replays the journal, and an exact resend changes nothing.
    store = ExternalOracleStore(
        root / "requests.jsonl", signers=signers, calibrations=calibrations
    )
    store.record_receipt(first, project_id=PROJECT, signer=sender)

    summary = store.settlement("request-1", project_id=PROJECT, now=NOW)
    assert summary.state == "settled"
    assert summary.synthetic
    assert len(summary.receipt_history) == 3
    assert summary.correction_chains["item-a"] == ("receipt-1", "receipt-3")
    assert summary.settled_items["item-a"].scientific_result["yield"] == 0.69

    # A later campaign pins this artifact, by digest, as an ordinary input.
    artifact = store.settlement_artifact("request-1", project_id=PROJECT)
    assert artifact.state == "settled" and not artifact.missing_items
    assert len(artifact.artifact_digest()) == 64

    # Signer keys are looked up and revoked within one project.
    assert signers.get("lab-key-1", project_id=PROJECT).revoked_at is None
    assert signers.get("lab-key-1", project_id="project-b") is None
    signers.revoke_key("lab-key-1", project_id=PROJECT, reason="Trial over.", actor=owner)

    # Check the calibration again before relying on a result.
    calibrations.require_valid_calibration(
        project_id=PROJECT,
        calibration_id="cal-1",
        oracle_id="synthetic-lab",
        oracle_version="v1",
        quantity="yield",
        query_point=request.item_parameters["item-a"],
        now=NOW,
    )
```

## What is not implemented

- Connections to laboratories, robots, instruments or providers
- Sending released requests to an oracle, or collecting its receipts
- HTTP routes, desktop screens and CLI commands, including the transport that would
  authenticate a sender and build its `OracleSignerIdentity`
- Drafting a request from a campaign, or pinning a settlement artifact in a later one
- Release-once and score-once enforcement for [sealed protocols](#sealed-protocols-are-released-once)
- Telling a retired key from a compromised one, or marking a compromised key's past receipts
- Wiring `owner_inbox` items into a user-facing inbox or notifications
- Storage in the control-plane database
- A promotion workflow that calls the calibration gate
- Budget reservation, billing and hazard-screen review

See [capabilities and limits](implemented-capabilities.md) for the rest of Tessera and
the [design](../DESIGN.md) for its authority and safety contracts.
