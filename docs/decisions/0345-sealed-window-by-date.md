# ADR 0345: Sealed window by date

## Status

Accepted. No schema change (stays 100) and no migration: the locked plan versions are the
record, as for plan seals, and the windows are recomputed per call. Extends
[ADR 0068](0068-sealed-holdout-evaluation-stages.md) section 8 (plan seals) and
[ADR 0199](0199-research-connectors-and-dated-rows.md) (the governed data API and cuts).
Consumes the `event_floor` contract of [ADR 0342](0342-public-fold-cut-builder.md).
Implemented in `tessera_control.plan_seals` (the reader), `tessera_control.sealed_windows`
(the rule), `tessera_control.research_data_commands`, `tessera_control.research_data_api`,
and the Trading module (`sealed_holdout.connectors`, `plan_sealed_windows`).

## Context

The plan seal (ADR 0068 section 8) covers bytes: the pinned snapshot's id, digest and file
hashes. The connector's log still holds the sealed window, so a second cut, a `log_export` or
a cut export could hand out the same rows under other bytes. Until now the plan author vouched
that this did not happen; nothing checked it. Event-bounded cuts (and ADR 0342's
`event_floor`) let a cut prove its row dates, so a date seal can now be enforced at the data
API, beside the byte seal.

## Decision

### 1. The plan field and the hook

- Trading's `sealed_holdout.connectors` is optional: 1 to 16 distinct connector ids, each the
  data API's connector id (`^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$`, at most 128 characters).
  The JSON Schema example is `["example.connector"]` (a placeholder, dotted to satisfy the
  connector-id pattern). It is left out of the dump when unset by extending the existing
  `SealedHoldout._omit_absent_claim`. `TradingExperiment._omit_absent_optionals` is untouched
  and no second serializer is added, so a plan without `connectors` keeps its exact dump and
  digest and declares no window.
- A module may expose `plan_sealed_windows(extension) -> [{"name", "connector_id", "start",
  "end"}]`, pure over one plan extension, beside `plan_sealed_inputs`. `start` and `end` are
  inclusive UTC days (`YYYY-MM-DD`). Trading returns one `sealed_holdout` window per named
  connector over `sealed_holdout.start`..`end`, and `[]` without `connectors`.
- Core reads the hook in `plan_seals.plan_sealed_windows(connection)` over **every LOCKED
  version**, current or superseded, exactly as `plan_seals` does. Core never imports a module.
- With `connectors` set, Trading's model requires `start` and `end` to be calendar days
  (`date.fromisoformat`) with `start` on or before `end`. The shared `Day` type stays a
  pattern only: tightening it would make an already-locked plan with an impossible day fail
  `plan_sealed_inputs`, and so make every seal unreadable.
- **The lock refuses unreadable windows, for every module.** When a version is decided
  `locked` (direct, delegated or `lock-commit`), core runs its canonical content through each
  owning module's `plan_sealed_windows` hook and the same window-item checks
  (`plan_seals.candidate_sealed_windows`). If that fails, the lock is refused with 409
  `experiment_content_invalid` ("Experiment content declares sealed windows that could not be
  read once locked"), the existing code for content that does not hold up at lock, and
  `lock-preview` lists `experiment_content_invalid` among its blockers. Nothing is written.
  Locked versions are permanent, so without this check one impossible day (`2031-06-31`) would
  make every cut and export of every connector answer `plan_seal_unreadable` for good.

### 2. The rule (event dates, not knowledge time)

For a connector some window seals, a cut is allowed only when its event range cannot meet any
of that connector's windows:

- an `as_of_cut` whose `event_bound`'s last instant is before the window's first day (midnight
  UTC of `start`). This is the comparison of the sealed branch of
  `fold_input_tail.tail_refusal`: a day bound covers its whole day, an instant bound itself;
- or an `as_of_cut` whose `event_floor` is after the window's last day: a day floor clears
  when it is after `end`, an instant floor when it is at or after the midnight following
  `end`.

Anything else is refused with `sealed_window_refused`: an unbounded `as_of_cut`, a bound inside
or after the window with no clearing floor, and every `log_export`. `as_of` plays no part, so a
last-fold test cut whose `as_of` is after the sealed start (inside the plan's test-input tail)
and whose `event_bound` is before it stays allowed; admission's tail rules are unchanged.
Connectors no window names are unaffected.

### 3. Enforcement points

| Method | Route | Refused when |
|---|---|---|
| `propose_cut` | `POST /data/cuts` | the request's range meets a window |
| `execute_cut` | `POST /data/cuts/{request_id}/execute` | re-checked inside the command transaction; the request stays `proposed` |
| `cut_files` | `GET /data/cuts/{request_id}/export` | the manifest's verified `event_bound` (`dated_rows.cut_event_coverage`) and `event_floor` (`dated_rows.cut_event_floor`), read after `cut_available_at` re-checked the rows, do not clear the window; or the cut is unbounded, a log export, or its claim cannot be verified |
| `cut_availability` | `GET /data/cuts/{request_id}/availability` | the same, since it reads through `cut_files` |
| `propose_fold_cuts`, `plan_fold_cuts` | `POST /data/fold-cuts`, `POST /data/fold-cuts/plan` | any derived cut meets a window: the set is refused whole |

- A cut made before the lock, the sealed cut included, can no longer be exported after it.
- `journal`, `verify_log`, `get_request`, `list_requests` and `GET /data/fold-cuts/{digest}`
  return no rows and are unchanged. Cut manifests and request digests do not change; the check
  reads them and writes nothing.
- Refusing `GET /data/cuts/{request_id}/availability` hides nothing those reads do not
  already show: a request's stored `result` (its `available_at`, manifest, row date coverage
  and field last dates) stays readable there. The availability route is refused only because
  it reads the cut's rows through `cut_files`; the seal protects rows, not cut metadata.
- Each route keeps its auth order: 401, then 403 (`forbidden` from the scope check, or
  `owner_route_denied` on an owner route), then 404 for an unknown request, then 409.

### 4. Refusal codes (HTTP 409)

- `sealed_window_refused` (new). The detail names the connector and the window days only,
  never a plan, project, module or experiment.
- `plan_seal_unreadable` (existing code). The windows cannot be read: every cut and export of
  every connector is refused, with the fixed detail "the plan seals could not be read".

Both are in `DATA_CONFLICT_CODES` and each affected route's documented conflicts. The export
routes now also document their existing `cut_not_ready`, `cut_too_large` and
`dated_rows_invalid`.

### 5. The read

`GET /data/sealed-windows` (class `read`, `data:read`) answers `SealedWindowListOut`:
`windows: [{connector_id, start, end, installed}]` (deduplicated), `state` (`ok` or
`unreadable`), a `refusal` when unreadable, and `cursor`; it takes `as_of_cursor` like every
`GET /data/*` read. `installed` is false when no available connector (built-in, installed,
or provided by an enabled module; `available_connectors`) has that id: such a window seals
nothing until a connector with that id exists, so a typo such as `vendor.eqiuty` shows here.
The lock does not refuse an unknown id, since the connector may be installed later. Only the
instance owner (`research_module_commands.owner_reader`, the read-side predicate experiment
reads use) also sees each window's `module_id` and `experiment_id`; any other reader gets
neither, and gets the fixed unreadable detail. MCP: `tessera_data_sealed_windows` (read, not
loop-callable). CLI: `tessera data sealed-windows`.

Visibility is instance-wide by design: any `data:read` principal, an agent of any project
included, sees every sealed connector and its days, here and in the `sealed_window_refused`
detail. A reader must be able to tell which cuts will be refused before proposing one, and
the windows carry no plan, project, module or experiment. The fold-cut builder routes need
`experiments:read` because they disclose the plan's fold boundaries, not because of the
window.

`ResearchDataStore.read_revision` computes the window set once per call and mixes it into the
revision's `extra`, so a pinned data read taken before a lock answers `cursor_moved`. When the
windows are unreadable a fixed marker is mixed in instead and the read itself refuses.

### 6. Answers to the open questions

1. **A module without the hook declares nothing, behind a tripwire.** Requiring the new hook
   would refuse every data route on an instance whose module predates it.
   `plan_sealed_windows(connection)` first calls `plan_seals(connection)`: if the byte seals
   are unreadable, so are the windows. A module rolled back past `connectors` cannot parse a
   locked version that names them (`_Card` forbids extra keys), so `plan_sealed_inputs` raises
   and every cut still refuses.
2. **`plan_seal_unreadable` blocks every connector.** An unreadable plan may name any
   connector; narrowing to connectors readable plans name would unseal exactly the plan that
   broke. A hook that raises or returns another shape (not a list; an item without exactly the
   four keys; an empty name; a malformed connector id; a start or end that is not a real UTC
   day; `start` after `end`) fails closed. The lock runs the same checks on the candidate
   version first (section 1), so only a module change after the lock can reach this state.
3. **The seal is permanent**, like the byte seal: a re-lock without `connectors` or a `scored`
   or `spent` claim never releases rows. Later plans may reuse the window.
4. **No admission check on uploaded snapshots.** A snapshot's manifest `sources` is written by
   the uploader; a check on it would look like enforcement and prove nothing. This is a stated
   limit (section 8).
5. **No owner exception.** The seal binds every principal, the owner included. The holdout
   stage's look-back data is dated before the window, so a bounded cut already provides it;
   an exception path would be the first way to take sealed-window rows out after lock.

### 7. The two-lock sealed-cut sequence

The builder reads the module's locked plan, the sealed snapshot must be pinned by a locked plan
(or waived), and the window is sealed the moment a version naming the connector locks. The
only working order, as recorded in ADR 0342 section 6, is:

1. lock version 1 with `seal_waiver`, without `connectors`;
2. propose fold cuts including `sealed`; the owner executes them; export and adopt the sealed
   cut as a snapshot;
3. lock version 2 with `snapshot` (and `claim_scope` and `connectors`).

After step 3 a builder request that includes `sealed` is refused whole with
`sealed_window_refused`, and the sealed cut can no longer be exported. Train, test and
`pre_test` cuts remain buildable, and the executed set still verifies: `plan_digest` does not
contain the plan's content digest.

### 8. Limits and non-goals

- **Plugin reads enforce the seal themselves.** Core enforces it on the routes in section 3. A
  plugin that opens a connector log directly must ask the public `sealed_windows.read_ceiling`
  and serve only facts dated before the earliest window over the logs it draws on. The
  security-master routes (`/trading/data/secmaster/*`) and its CLI do so for every principal
  when a window names `trading.secmaster.*` or a HistoricalData connector: `/universe` and
  `/resolve` dated on or after the first sealed day are refused with `sealed_window_refused`,
  and every other read is clamped and says so (`clamped_by_sealed_window`). Core cannot enforce
  this for a plugin that does not ask. Attributes with no date of their own (a name, a type, a
  FIGI, a vendor CIK) are still the last known ones, as in an event-bounded cut.
- **An unknown connector id seals nothing.** A window on an id no available connector has is
  accepted and listed with `installed: false` (section 5); it takes effect only once such a
  connector exists.
- **Uploaded snapshots are not checked.** Admission does not refuse a dated-rows snapshot whose
  declared `sources` name a sealed connector; the uploader writes that manifest. Rows the
  operator already holds on disk, and storage replicas, are outside the data API.
- **The off switch and an uninstall drop windows**, exactly as they drop byte seals: a
  namespace no installed module owns is skipped. A broken installed module that may own it
  still refuses.
- **Rollback hazard.** Do not roll the module back past the release that introduced
  `connectors` once a plan using it is locked: the older module refuses that version and
  `plan_seal_unreadable` then blocks every cut, export and campaign submit instance-wide.
- Not refused: ingests (sealed rows are not removed from the log), and rows dated before the
  window but revised inside it, which admission's ceilings still govern.
- Read cost: every data read's revision runs the hooks over every locked version once.

## Consequences

- Agents propose and read; only the owner executes; nobody, the owner included, takes sealed
  rows out through the data API's cuts and exports. Plugin reads of a connector log are not
  covered (section 8).
- Regenerate the agent-view manifest
  (`tessera mcp manifest --agent-view --out docs/agent-tools/platform-agent-manifest.json`)
  and redeploy it with the control plane (`catalog_digest_mismatch` otherwise).
- A plan without `connectors`, and an instance whose modules lack the hook, see no change.
