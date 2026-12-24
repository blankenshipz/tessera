# ADR 0342: Public fold-cut builder, event floor and the winter-bar decision

## Status

Accepted. No schema change (stays 100) and no migration. Narrows
[ADR 0199](0199-research-connectors-and-dated-rows.md) (dated-rows cuts and the governed data
API) and [0348-event-bounded-cuts-and-test-input-tail.md](0348-event-bounded-cuts-and-test-input-tail.md)
(the unnumbered event-bounded cut and test-input tail ADR). Implemented in
`tessera_control.fold_cut_builder` (pure derivation), `tessera_control.dated_rows`,
`tessera_control.research_data_commands` and `tessera_control.research_data_api`.

## Upgrade, mixed versions and rollback

- **Upgrade.** No schema change. Regenerate the agent-view manifest
  (`tessera mcp manifest --agent-view --out docs/agent-tools/platform-agent-manifest.json`) and
  redeploy it to the agent host with the control plane: the host's copy must match the control
  plane's catalog (`catalog_digest_mismatch` otherwise). `tool_manifest.MODULE_VERSION` moves
  from `0.3.0` to `0.4.0` for the added tools.
- **Version skew.** A control plane older than this ADR ignores an `event_floor` key in a cut
  manifest when it checks availability. It loses one check and gains no rows, which is safe for
  admission. Any later check that relies on the floor (the sealed-window export rule, now
  [ADR 0345](0345-sealed-window-by-date.md)) must run on code that reads it.
- **Rollback.** No stored shape depends on new code. A rollback leaves `fold_cut` and
  `event_floor` keys in stored `research_data_requests.request_json`; older code ignores them
  when it executes a request. **Not verified against an older release:** that older code would
  execute a stored floored request without applying the floor, producing a cut that holds rows
  before the floor and a manifest without the key. Before rolling back, reject every proposed
  (not yet executed) request that carries `event_floor`. Executed cuts are unaffected.

## Context

A walk-forward plan has many folds, and each fold needs a training cut and a test cut, plus a
pre-test cut and a cut of the sealed window. Before this ADR each cut was proposed by hand with
an `as_of` and an `event_bound` typed by the caller. The values are mechanical consequences of
the locked split policy, the fold locks, the session calendar and the test-input tail, so typing
them invites drift and is hard to audit. The sealed cut also needs a lower bound on row dates,
which `event_bound` cannot express.

## Decision

### 1. The builder and its routes

Three routes in the governed data API, all with the existing `research_data_requests` table:

| Route | Access | Effect |
|---|---|---|
| `POST /data/fold-cuts` | `data:propose`, plus `experiments:read` for an agent; `Idempotency-Key` required | Derives the set and inserts one ordinary `as_of_cut` proposal per cut, all or nothing. Answers 201 with the set. |
| `POST /data/fold-cuts/plan` | `data:read`, plus `experiments:read` for an agent | Dry run: the same derivation; stores nothing (no row, no idempotency record, no audit). |
| `GET /data/fold-cuts/{plan_digest}` | `data:read`; takes `as_of_cursor` | Reads the set back from the stored requests and their results, with per-cut checks. Reads no lock and no plan. |

The agent's second scope is required because the answer discloses fold boundaries and the sealed
window, which are lock and plan content. `ResearchDataStore.authorize_fold_cuts` checks both; the
command repeats the check inside its transaction, which remains the authority at data access.

The builder reads the module's locked plan through module hooks only (core imports no trading
package). For each fold lock it derives a `train` and a `test` cut, and once per set a `pre_test`
and a `sealed` cut, in the requested `roles` (default `train`, `test`, `sealed`):

- `train`: `as_of` is the fold's training end (the midnight UTC after the last train key),
  `event_bound` the last train key.
- `test`: without a plan tail, `as_of` is the fold's test end and `event_bound` the last test
  key. With a tail of `T` days, `as_of` is test end + `T` days and `event_bound` the fold's
  label limit (the same call admission makes), clamped to the last session before the sealed
  window.
- `pre_test`: `as_of` is 00:00 UTC of the plan's first test day, `event_bound` the caller's
  `pre_test_last`, which must be before that day and before the sealed start
  (`fold_cut_reaches_sealed_window` otherwise).
- `sealed`: `as_of` is the caller's `sealed_as_of`, which must not be before the window ends;
  `event_floor` is the sealed start and `event_bound` the sealed end.

No request field sets an `as_of` or an `event_bound` directly. Executing each proposal remains
an owner decision per request (no batch execute route).

Refusal codes (409, listed in `DATA_CONFLICT_CODES` and the routes' documented responses):
`plan_unresolvable`, `fold_cut_lock_not_policy_fold`, `fold_cut_sessions_mismatch`,
`fold_cut_sessions_unpinned`, `fold_cut_reaches_sealed_window`, `fold_cut_sealed_incomplete`,
`fold_cut_pre_test_reaches_test`, plus `connector_unknown` and `connector_broken`. With the
module disabled or its plugins off, or a declared sealed window or first test day that is not
a real `YYYY-MM-DD` day, the builder answers `plan_unresolvable`. Each lock is checked on its
own against the plan's split policy (`fold_cut_lock_not_policy_fold`); the builder does not
reconcile the set of locks against the plan's test years, so a lock for a year the plan does
not test is accepted. Every cut is still bounded by its own lock and the sealed start.
`sealed_as_of` and `recorded_by` must be real UTC instants, and every `last_key_fields` name
must be in each requested role's `fields` (422 otherwise). A named split lock
that is unknown or belongs to another tenant is 404. `fold_cut_last_key_missing`,
`fold_cut_manifest_mismatch` and `fold_cut_availability_mismatch` are check names in the read,
not HTTP codes.

**Later addition (2026-12-22).** `POST /data/fold-cuts` and `POST /data/fold-cuts/plan` also refuse
with `scoring_terms_not_enforced` or `plan_terms_not_enforced` (409) when the locked plan sets a
term that core records but does not enforce yet
([format-only plan terms](../trading-module-v1.md)). The check runs after the plan resolves and
before the sessions and locks are checked. Both MCP tools pass the two codes on.

### 2. `event_floor`

- An optional `event_floor` on an `as_of_cut` (`POST /data/cuts`, `tessera_data_propose_cut`,
  `tessera data propose-cut --event-floor`): a UTC day keeps rows whose event date is on or after
  it; a `...Z` instant keeps rows at or after it.
- It requires an `event_bound`, and the floor's first instant must not be after the bound's last
  instant. A log export refuses it.
- The executed manifest gains the key `event_floor` only when it is set, and
  `cut_available_at` re-checks every row against it (`dated-rows cut contains rows dated before
  its event_floor`). `cut_event_coverage` keeps its 2-tuple; `cut_event_floor(manifest_bytes)`
  returns the verified floor or `None`.
- **Byte identity.** Every change is guarded by "the value is not `None`" or "the key is
  present". A request without `event_floor` and `fold_cut` produces the same rows file, the same
  manifest, the same stored request, request digest and idempotency digest, and the same result
  as before (`test_cut_without_floor_is_byte_identical`).
- A cut request carrying `fold_cut` is accepted only from the builder; `POST /data/cuts` refuses
  it. For such a request the run result also records `field_last_dates` (the latest event date
  per field); the manifest is untouched.

### 3. The winter-bar decision

A December fold's last daily bar becomes known after the test end (see
[trading fold inputs](../trading-fold-inputs.md)). The test-input tail closes that gap only for
declared test inputs, which no fold stage may feed forward. **A training input stays capped at
the fold's training end.** A cut with a later `as_of` would hold later releases of rows dated
inside the bound, putting revisions into the model that were not knowable at the training end;
the event bound does not remove them. The gap for `train` and `pre_test` is reported, not
closed: each cut carries `last_key` and the read reports `last_key_covered`. With
`last_key_fields` (1 to 16 field names) coverage is judged per field from `field_last_dates`, so
a sparse field cannot hide a missing dense bar; otherwise from the UTC date of
`row_date_coverage.last`. With `require_last_key` an uncovered cut fails the read check
`fold_cut_last_key_missing`.

### 4. Canonical sessions bytes

The session calendar is sent as a list of days. Its canonical bytes are the JSON array with
separators `,` and `:`, no spaces, ASCII, followed by one `\n`, for example
`["2031-01-02","2031-01-03"]\n`. `sessions_sha256` is the sha256 of those bytes and must equal
the plan's pinned input named by `sessions_pin` (`fold_cut_sessions_unpinned` otherwise). The
delivered sessions file must be exactly these bytes, because gate scoring enforces a pin as the
digest of an input every gate stage received; a calendar pinned in any other encoding cannot
be used with the builder.

### 5. What `plan_digest` covers

`plan_digest` is the canonical digest of: the builder version, connector and module ids,
`sessions_sha256` and `sessions_pin`, the policy facts the cuts derive from (sealed window,
label horizon, first test day, test-input tail), each lock's id and membership digest, the
request options that shape the cuts, and the derived cuts (`name`, `role`, `lock_id`, `as_of`,
`event_bound`, `event_floor`, `last_key`). **It does not include the plan's content digest.** A
re-lock that changes only the snapshot pin (section 6) therefore keeps the same `plan_digest`,
and an executed set still verifies after it.

### 6. The sealed-cut sequence

The builder reads the module's locked plan, and the sealed snapshot must itself be pinned by a
locked plan (or waived). Once a version that names the sealed connector locks, the window is
sealed. The only working order is:

1. lock version 1 with a seal waiver, without connectors;
2. propose fold cuts including `sealed`; the owner executes them; export and adopt the sealed
   cut as a snapshot;
3. lock version 2 with the snapshot pin (and claim scope and connectors).

The sealed-window rule is now enforced by [ADR 0345](0345-sealed-window-by-date.md): a builder
request that includes `sealed` after step 3 (a version naming `connectors`) is refused whole
with `sealed_window_refused`, and the sealed cut can no longer be exported, so the owner must
follow the order above. Train, test and `pre_test` cuts remain buildable. The sealed cut holds only window rows; look-back
history for a holdout stage is a separate ordinary cut whose `event_bound` is the last session
before the sealed start.

### 7. Refusal order

The new routes refuse in the order **401 → 403 → 400 (missing or bad `Idempotency-Key`) →
422 → 404 → 409**. The scope check is a FastAPI dependency declared before the key and the
body, so a reader with an invalid body gets 403, not 422. A lock named in the body cannot be
looked up before the body validates without parsing it by hand, so 422 precedes 404. As on
every existing JSON route, a body that is not JSON at all is answered 422 by the framework
before any dependency that needs the body; that behaviour is pre-existing and unchanged.

## Consequences

- MCP: `tessera_data_propose_fold_cuts` (write, idempotent), `tessera_data_plan_fold_cuts` and
  `tessera_data_fold_cuts` (read; the MCP tool and route accept and echo `as_of_cursor`). None
  is loop-callable, so the agent manifest lists `as_of_cursor: none` for all three, like every
  other pinned data read outside the loop catalogue.
  Owner CLI: `tessera data propose-fold-cuts`, `plan-fold-cuts`, `fold-cuts`.
- A sessions list can reach a few hundred KB; it is inside the request limit, but the CLI is the
  expected caller. Naming sessions by snapshot reference is a follow-up.
- File-level re-verification of an executed cut stays on
  `GET /data/cuts/{request_id}/availability`.
