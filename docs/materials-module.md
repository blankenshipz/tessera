# Materials module

The Materials module is an optional set of packages for computational materials research. It adds
metrics, a plan format, structure and claim records, a gas-adsorption cascade, wet-lab records and
read-only views of the evidence.

- **Off by default.** Tessera does not include it. Installing the packages makes the module
  discoverable and decides nothing. It is active on an instance only after an enable proposal is
  approved there ([ADR 0192](decisions/0192-research-modules.md)).
- **No simulators.** The packages have no simulator, DFT or instrument dependency and run no
  calculation.
- **No instrument control.** Nothing here controls an instrument, robot or actuator. A laboratory
  request is a document for people to review.

In the desktop, web and mobile clients, this module has no separate screen. **Domain modules** in a project shows
whether the module is active there and what to do next. See
[choose modules for a project](research-modules.md#in-the-desktop-web-and-mobile-clients).

A project that uses the module also shows a read-only card: at the top of **Experiments** on Desktop and
Remote Web, and in the project's workspace on Mobile. It says whether the module is ready on this server,
shows which of the project's 10 newest campaigns use it, with their status and latest activity, and opens the
one that changed last. See
[module readiness and recent activity](research-modules.md#module-readiness-and-recent-activity).

## Packages

| Package | Contents |
|---|---|
| `tessera-materials` | Manifest, metrics, plan format, holdout rule, objective templates and hazard gate |
| `tessera-materials-structures` | Structure records, CIF import, grouping, and thermodynamic and novelty claims |
| `tessera-materials-cascades` | Five-level gas-adsorption cascade, stage contracts and promotion rules |
| `tessera-materials-lab` | Protocols, batch requests, reconciliation, XRD interpretations and property assays |
| `tessera-materials-surfaces` | Read-only routes, MCP tools and commands |

Install them from the source tree:

```
pip install ./packages/tessera-materials ./packages/tessera-materials-structures \
    ./packages/tessera-materials-cascades ./packages/tessera-materials-lab \
    ./packages/tessera-materials-surfaces
```

Simulators stay in the stage images that a cascade spec pins by digest. This keeps large,
fast-changing dependencies out of the control service, and records which image, tool version and
settings each result should come from.

## Structures and CIF import

A `Structure` is one full unit cell with lengths in angstrom and angles in degrees.

- **Occupancy:** occupancies on a site may not sum above 1 (`occupancy_exceeds_one`).
- **Vacancies:** a partly filled site always carries a vacancy, marked `declared` or `computed`. A
  declared one that does not add up is refused (`vacancy_mismatch`).
- **Ordered approximations:** one must name its parent structure and enumeration method
  (`ordered_approximation_unlinked`) and have no partial occupancy left. `check_derivation` refuses
  a child that drops its parent's disorder without saying so (`partial_occupancy_dropped`).
- **Symmetry:** the package recomputes the lattice system from the cell, with its tolerances and
  tool version. A space group claimed by a file or generator is stored apart and stays
  `unverified`. The package does not determine space groups.

`import_cif` keeps the original bytes and their sha256, and expands atom rows with the symmetry
operations in the file. It refuses:

- a space group other than P1 with no listed operations (`cif_symmetry_operations_missing`),
  unless the caller passes `sites_are_full_cell=True`;
- an occupancy written as `?` (`cif_occupancy_unknown`);
- a file with more than one data block (`cif_multiple_blocks`).

## Thermodynamic and novelty claims

- **No bare "stable" label.** A stability claim needs its energy above hull, uncertainty, method,
  reference phases, reference-set version, corrections and threshold (`stability_label_bare`). The
  label must agree with the threshold (`stability_label_inconsistent`).
- **No mixed energies.** A different code, version, functional or setting is a different method.
  Reference phases from another method need a declared correction onto the claim's method
  (`hull_methods_mixed`).
- **Dated novelty.** A novelty claim says only whether a candidate was found in one dated,
  versioned reference set (`novelty_reference_missing`).

These checks cover whether a claim is complete and consistent, not whether the material is stable.

## Holdouts and required checks

Train, validation and sealed holdout may not share a chemical system, polymorph group or parent
framework. `verify_split` refuses a shared group (`materials_split_leakage`), a missing group key
(`materials_split_group_key_missing`) and an empty partition (`materials_split_partition_empty`). A
material with no parent framework names itself as the parent.

The manifest names only required checks that core knows: `beat_baseline_and_null` and `kill_rule`.
Core has no group-disjoint split kind, so the manifest does not declare one. The package covers
the holdout in two steps:

1. Plan validation accepts only the `group_disjoint_holdout` policy with all three group keys and
   all three partitions. The instance config must name the same policy as the locked plan.
2. `verify_split` checks the actual candidates. Campaign admission does not run it, so a stage or
   reviewer must. The `holdout-splits` surface shows its result for published splits.

A locked plan also pins the cascade spec, hazard policy and reference set by digest. It pins a
sealed holdout snapshot or states why there is none.

## Hazard screen gate

`require_passing_hazard_screen` blocks a synthesis proposal unless a current, passing screen is
attached. The screen must cover the same candidate, elements and identifiers, be made under the
policy the plan pins, and give the same result when recomputed.

| Problem | Code |
|---|---|
| No screen | `materials_hazard_screen_missing` |
| Expired screen or policy | `materials_hazard_screen_expired` |
| Another policy | `materials_hazard_screen_policy_mismatch` |
| Another candidate or composition | `materials_hazard_screen_subject_mismatch` |
| Failed or inconclusive | `materials_hazard_screen_failed` |
| Restricted substance | `materials_hazard_restricted_substance` |
| Recomputed result differs | `materials_hazard_screen_not_reproduced` |

The package ships no substance list; the instance supplies the policy. A pass means that no rule
in that policy matched. It is not a safety assessment, and the laboratory's own review still
applies. As with the holdout, campaign admission does not run this gate. The level 4 promotion
check and `require_released_batch` do.

## Gas-adsorption cascade

| Level | Evaluator | Decision | Main risk recorded |
|---|---|---|---|
| 0 | Validity, duplicate and hazard checks | Reject malformed, duplicate or hazardous candidates | Over-strict filters can remove valid disordered structures |
| 1 | Relaxation with a machine-learned potential | Reject unstable or diverged structures | Use outside the potential's training domain |
| 2 | kUPS sampling and Widom insertion | Rank uptake and selectivity | Rigid framework or potential error changes the ranking |
| 3 | DFT | Check selected energies | Systematic error of the functional |
| 4 | Synthesis and characterization in a laboratory | Test the claim physically | Wrong phase, impurity or differences between laboratories |

The caller supplies every image digest, checkpoint, method, condition and bound. There are no
default thresholds, and placeholder digests are refused.

**Promotion.** `evaluate_promotion` applies the locked rule to one candidate:

- A candidate that misses a threshold gets a decision with `advance` false and the reasons.
- A spec or rule other than the locked one is refused (`materials_cascade_unlocked_promotion`).
- Each promotion goes up one level and needs an output from every earlier level
  (`materials_cascade_level_skipped`). Each earlier level must meet its own rule
  (`materials_cascade_level_not_passed`).
- Level 4 also needs a passing hazard screen (`materials_cascade_hazard_unscreened`) and a current
  owner release of that exact evidence (`materials_cascade_owner_release_required`). A release
  cannot replace the rule.

`rank_candidates` orders results and promotes nothing.

## Wet-lab reconciliation

Call `require_released_batch` before a request leaves the instance. It needs a passing hazard
screen for every item and an owner release of exactly that batch
(`materials_lab_owner_release_required`). Fields that look like instrument commands are refused
(`materials_lab_instrument_command_refused`); free text is not inspected.

Each planned item ends in exactly one state, which is then final:

| State | Identified phases |
|---|---|
| `not_attempted` | None |
| `synthesis_failed` | None |
| `inconclusive` | None |
| `wrong_phase` | One or more, none of them the target |
| `mixed_phase` | Two or more |
| `target_phase` | The target only |

A state that identifies a phase needs an XRD interpretation or another characterization file.

**XRD.** An interpretation records the pattern digest, instrument settings, fit metrics (`r_wp`,
`r_exp`, `gof`), identified phases and the interpreter's version. Setting `disagreement_flag`
requires notes and a reviewer, and competing phases or notes require the flag
(`materials_lab_xrd_disagreement_incomplete`). The package stores fits; it does not make or judge
them.

**Assays.** `bind_assay` accepts a property value only for a phase that was identified:

- With no identified phase, the assay is refused (`materials_lab_assay_phase_unidentified`).
- For `wrong_phase`, it cannot be reported for the target
  (`materials_lab_assay_target_attribution_refused`).
- When several phases were identified, it must name one and declare the whole mixture
  (`materials_lab_assay_mixture_undeclared`).

Owner releases and laboratory receipts are records, not authentication. The instance must check who
made them.

## Read-only surfaces

| Surface | Route | MCP tool |
|---|---|---|
| Structures | `GET /materials/surfaces/structures` | `tessera_materials_structures` |
| Hull, stability and novelty claims | `GET /materials/surfaces/hull-claims` | `tessera_materials_hull_claims` |
| Hazard screens | `GET /materials/surfaces/hazard-screens` | `tessera_materials_hazard_screens` |
| Holdout splits | `GET /materials/surfaces/holdout-splits` | `tessera_materials_holdout_splits` |
| Cascade runs | `GET /materials/surfaces/cascade-runs` | `tessera_materials_cascade_runs` |
| Lab reconciliations | `GET /materials/surfaces/lab-reconciliations` | `tessera_materials_lab_reconciliations` |
| Installed packages | `GET /materials/surfaces/plugins` | `tessera_materials_plugins` |

The command line has the same seven names, as `materials <surface>` under `tessera`. The same
command also runs alone, against a running control service:

```
python -m tessera_materials_surfaces.cli materials hull-claims --owner-header STATE_DIR/owner.header
```

The operator publishes records as JSON files in `<data_root>/materials-records/<kind>/`. Each read
validates them again and recomputes the verdicts. A record that fails is listed as `invalid` with a
code and without its content.

### Entry points

| Group | Target |
|---|---|
| `tessera.research_modules` | `tessera_materials` |
| `tessera.module.routers` | `tessera_materials_surfaces.api:build_router` |
| `tessera.module.mcp_tools` | `tessera_materials_surfaces.mcp_tools:register` |
| `tessera.module.cli` | `tessera_materials_surfaces.cli:add_parser` |

The three `tessera.module.*` groups need a Tessera version that loads them. On one that does not,
the module can still be enabled, but its routes, MCP tools and `tessera` commands are absent.

### Refusals of a whole read

| Code | Meaning |
|---|---|
| `materials_module_disabled` | The owner has not enabled the module on this instance |
| `data_not_configured` | Research data is not configured |
| `data_config_invalid` | The research data configuration is unsafe or invalid |
| `materials_evidence_unreadable` | A folder of published records cannot be listed |
| `plan_unreadable` | The module's locked plan cannot be read |

A route answers 409 with the code. An MCP tool returns it under `error`; for a code its control
client does not relay, it returns `control_refused` with the HTTP status. The command prints the
code and exits 2. It can also refuse with `control_url_invalid`, `owner_header_invalid`,
`control_unreachable` or `control_bad_response`.

Each package's README under `packages/` in the source tree has the full details and limits.
