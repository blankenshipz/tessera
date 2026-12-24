# tessera-trading

The Trading secondary research module for Tessera (ADR 0192). It is a separate
distribution: a default `tessera-control` install does not include or list it.

Install it next to `tessera-control` on a research instance:

```
pip install ./packages/tessera-trading
```

Installing only makes the module discoverable (restart the control plane and MCP server after installing). `TESSERA_TRADING_PLUGINS=off` stops core loading any Trading plugin, installed or not. See `docs/trading-module-v1.md`. It becomes active on an instance
only after an enable proposal is approved by the instance owner (or under an
owner-signed delegation with a `module_rule`).

Contents:

* a manifest: the namespaced `trading.*` metric vocabulary and the required checks;
* the day-keyed purged walk-forward split policy, read from the experiment;
* the plan experiment **format**, `experiment.schema.json`;
* `example_experiment.json`, an **EXAMPLE** experiment with illustrative
  placeholder values. It is not a real or recommended pre-registration.
* `tessera_trading.scoring` writers that produce exactly the bytes a gate score
  binds to and return their sha256: `write_periods_output` (returns),
  `write_series_output` (a named per-period evidence series) and
  `write_declaration_output` (a stage declaration such as a row exclusion);
* the core plan-seal hook `plan_sealed_inputs(extension)`, which reports the
  plan's `sealed_holdout.snapshot` pin so core seals that snapshot.

A plan may name its one scored stage with `scoring.gate_stage`; a gate score
from any other stage's output is then refused (`score_stage_not_planned`).
See `docs/trading-module-v1.md`, "Scored stage".

A price-only delisting policy file comes in two formats. v1 has one `disappearance_return`. v2
(`tessera-trading-price-only-delisting-v2`) has a harsh and an optimistic one. A plan that pins a
v2 file sets `delisting_policy_ref.bounds: "dual"` and must then name the harsh returns as
`scoring.gate_output`, declare a `delist_optimistic` diagnostic at the same `bps_per_turn` and
series (a diagnostic without `series` is scored as `absolute`, whatever the gate's is), and list
it in `scoring.prerequisites` with `detects_edge: true`; otherwise it is refused
(`delisting_bounds_not_planned`). Stage code reads the file with
`tessera_trading.delisting.load_pinned_delisting_policy(plan, content)`, which gives the same
refusal when the file's version is not the one the plan declares. Core checks only the digest.

A plan that sets `scoring.unscored: true` takes no score: its strict campaign has
no gate stage, its run is counted on the ledger, and every later gate or
diagnostic score against it is refused (`score_plan_unscored`). See
`docs/trading-module-v1.md`, "Unscored plan".

## The instance's experiment

An instance's real experiment is its own and is not part of this package. It
is a governed plan experiment (ADR 0194): propose it with the experiment JSON
as the plan's `trading` extension, and the instance owner locks it. Then
point the module at that locked version with the module config, proposed and
approved like any other module change:

```json
{"experiment_ref": "rexp_<id>@<content digest of the locked version>"}
```

The ref is required. Without it the module cannot be enabled, configured or
activated, and it never falls back to the EXAMPLE. The ref must be the
experiment's current locked version: locking an amendment deactivates the
module until a configure names the new version. A private file can be
checked first with `tessera_trading.read_experiment_file(path, sha256)`.

Every campaign that pins Trading must pass all four required checks. An instance that cannot
verify one refuses the campaign (`required_check_unverifiable`).

## Plan terms core does not enforce yet

A locked plan that sets `scoring.cost`, `stress`, `capacity`, `min_dsr_probability`,
`effective_trials` or `concentration` is refused with `scoring_terms_not_enforced`. One that sets
`data_contract`, `error_budget_allocation`, `sealed_holdout.gate_card` or `objective_set` is refused
with `plan_terms_not_enforced`. See `docs/trading-module-v1.md`, "Format-only plan terms".

## Reading the evidence

Read-only REST routes (`/trading/*`), MCP tools (`tessera_trading_*`) and CLI commands
(`tessera trading summary`, `book`, `inspect`, `preview`, and related subcommands) expose
the Trading module's summary, security master, research views, and dry-run previews.
See `docs/trading-read-surfaces.md` and `docs/trading-module-v1.md`.

Nothing here fetches data, purchases, connects to a vendor or broker, or places
orders.
