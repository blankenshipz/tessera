# Physical AI, materials and simulation

How to use Tessera for materials science, robot learning and world simulation: which parts run through
the control service today, which are Python libraries, and how to combine them without overstating the
evidence.

> **Status.** Developer alpha. The domain packages are optional and off by default. They run no simulator,
> train no model and control no robot or instrument. Several parts on this page are libraries or
> validation contracts that **no API route, command or service calls yet**. The next table says which.

## Who this is for

- Materials teams that screen many candidates cheaply and check a few expensively.
- Robot-learning teams that need a fair comparison of two policies, with interventions counted.
- Simulation teams that generate scenes and need to keep visual quality apart from physical accuracy.
- Platform engineers who want to connect such work to a shared research ledger.

## What is connected in v0.167.0

| Part | Form | Control API | CLI | MCP |
|---|---|---|---|---|
| [Campaigns](../campaigns.md) | Core service | Yes | Yes | Yes; an agent can submit, not approve its own |
| [Module enable and approval](../research-modules.md) | Core service | Yes | List, show, approve and reject | Read and propose; a decision needs an owner-signed delegation |
| [Materials](../materials-module.md) records and checks | Python packages | Read-only views, once enabled | Read-only | Read-only |
| [Robotics](../robotics-module.md) records and checks | Python packages | Read-only views, once enabled; core supplies no evidence to them yet | Read-only | Read-only |
| [World simulation](../worldsim-module.md) scoring and views | Python packages | Not mounted; a host application can include the router | Own command, `tessera-worldsim-view` | Not registered; a host can add the tools |
| [Multi-fidelity cascades](../multi-fidelity-cascades.md) | Python library | No | No | No |
| [Adaptive series, experience batches and compute profiles](../adaptive-series-and-compute-profiles.md) | Validation contracts in Python | No | No | No |
| [External oracles](../external-oracles.md) | Python library, synthetic use only | No | No | No |

In short, **campaigns run your stages; the libraries check your reasoning about them.** Where a library
is not connected, you call it from your own code or from a stage. Nobody enforces its answer for you.

## The scenario

You have a large pool of candidates: crystal structures, policy checkpoints or simulated scenes. A cheap
method scores all of them, a better one scores a few, and a physical test is the last word. You want to:

1. fix the selection rules before you see any score;
2. find out how often the cheap method is wrong;
3. keep a crashed job from being read as a bad candidate;
4. never spend past a limit, and never let software start a physical action.

## Prerequisites

- A source checkout and a running control service: [quickstart](../quickstart.md).
- A [worker](../worker-deployment.md) for local container stages. GPU stages on
  [your own machine](../operations/gpu-host-setup.md) are opt-in and have no recorded live run.
- Your own simulators, checkpoints and data, in container images you pin by digest. The packages ship
  none of these, and no default thresholds.
- For physical work: a laboratory or robot cell with its own safety controls and operator.

## Set up a domain module

1. Install the packages you need from the checkout. The [materials](../materials-module.md#packages) and
   [world simulation](../worldsim-module.md#packages) pages give the command; the
   [robotics page](../robotics-module.md#packages) lists its five packages.
2. Restart the control service, then propose the module and approve it as the owner, on the desktop
   Modules page or over the API:

   ```sh
   tessera modules list --owner-header FILE
   tessera modules proposal PROPOSAL --owner-header FILE
   tessera modules approve PROPOSAL --expected-proposal-digest DIGEST --owner-header FILE
   ```

3. Restart the control service and any MCP server, so that routes and tools load.

Installed is not enabled. Until the proposal is approved, a module's mounted routes and commands refuse with a
code such as `materials_module_disabled` or `robotics_module_disabled`. See
[research modules](../research-modules.md#installed-is-not-enabled).

## Workflow A: screen materials candidates

**Question:** which candidates in a pool are worth a laboratory's time for a gas-adsorption target?

1. **Record the structures.** `import_cif` keeps the original bytes and their digest, and refuses files it
   would have to guess about, such as an unknown occupancy (`cif_occupancy_unknown`).
2. **Split by family.** `verify_split` refuses a holdout that shares a chemical system, polymorph group or
   parent framework with the training data (`materials_split_leakage`). Campaign admission does not run
   this check: call it in a stage or in review.
3. **Lock the cascade.** The [five-level reference cascade](../materials-module.md#gas-adsorption-cascade)
   goes from validity checks, through a machine-learned potential, sampling and DFT, to synthesis. You
   supply every image, checkpoint, condition and bound.
4. **Run levels 0 to 3 as campaign stages** in your pinned images, with a budget cap and required metrics.
5. **Promote by the locked rule.** `evaluate_promotion` decides one candidate at a time, with coded
   reasons. It refuses a skipped level and any rule but the locked one.
6. **Stop before the laboratory.** Level 4 needs a passing hazard screen and the owner's release of that
   exact evidence. The package ships no substance list, and a pass is not a safety assessment. The
   laboratory's own review still applies.
7. **Reconcile what came back.** Every planned item ends in one state, such as `target_phase`,
   `wrong_phase` or `synthesis_failed`. A property measured on the wrong phase cannot be reported for the
   target.

A claim that a material is stable needs its method, reference set, uncertainty and threshold. The packages
check that a claim is complete, not that it is true.

## Workflow B: compare two robot policies

**Question:** does policy B complete the task more often than policy A, without more human help?

1. **Describe the episodes.** An `EpisodeManifest` refers to recordings by digest. `check_episode_sync`
   reports clock and frame problems. Read `timestamps_checked` together with `passed`.
2. **Split by group.** Episodes of one capture session never appear in two splits. A generated scene
   belongs to the session it came from.
3. **Climb the ladder.** Each [level](../robotics-module.md#the-ladder) supports one kind of claim: replay on
   logged data says nothing about task success, and success in a simulator is success in that simulator.
4. **Run the comparison in pairs**, back to back, in an order fixed in advance. Trials that share a site,
   object or session are not independent, and the interval accounts for that.
5. **Count help honestly.** A completion with an intervention or a safety stop is an assisted completion,
   never an autonomous success.

Tessera **never moves a robot**. The local cell, its interlocks and its operator are the only safety
enforcement; limits recorded here are declarations. Campaign admission runs none of the robotics evidence
checks, and a pinned robotics holdout cannot be claimed by a campaign yet. See
[current status](../robotics-module.md#current-status).

## Workflow C: judge simulated worlds

**Question:** are these generated scenes good enough to train or stress-test a policy?

1. **Validate each scene.** `validate_scene` checks import, units, geometry, collisions and solvability.
   Every physical parameter says whether it was `measured`, `assumed` or `randomized`.
2. **Discard broken scenes without blame.** An invalid scene is never counted as a policy failure.
3. **Score separate things separately.** `evaluate_worldsim_suite` reports visual consistency, physical
   accuracy against a real recording, and downstream value on sealed tasks. There is no overall score.
4. **Compare reports** that were scored alike:

   ```sh
   tessera-worldsim-view compare baseline.json candidate.json --state-dir <state>
   ```

A sharp video can show wrong contacts and masses. **Visual quality supports no physical claim.** The
packages generate, render and simulate nothing.

## Add multi-fidelity selection

The materials cascade above decides one candidate at a time. For a whole pool in any domain, the core
[cascade library](../multi-fidelity-cascades.md) selects from a *set* under a quota: by threshold, top-k,
Pareto rank, best of each group, or an outside proposal. The two are separate, and neither calls the other.

It keeps a failed job apart from a rejected candidate:

```python
from hashlib import sha256

from tessera_control.candidate_sets import (
    CandidateEstimate,
    CandidateRow,
    build_candidate_set,
    summarize_outcomes,
)


def digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()


uptake = CandidateEstimate(quantity="uptake", unit="mmol/g", level_id="cheap", value=2.5)
rows = [
    CandidateRow(
        candidate_id="a",
        content_digest=digest("a"),
        outcome="evaluated",
        estimates={"uptake": uptake},
    ),
    CandidateRow(candidate_id="b", content_digest=digest("b"), outcome="diverged"),
    CandidateRow(candidate_id="c", content_digest=digest("c"), outcome="infrastructure_failed"),
]
screened = build_candidate_set(set_id="screen-1", level_id="cheap", stage_key="screen", rows=rows)
summary = summarize_outcomes(screened)
print(summary.scientific_rejections_count, summary.infrastructure_failed_count)  # 1 1
```

- **Audit arm.** A random sample of the candidates the rule passed over is promoted too, so the next level
  can show how often the cheap one is wrong. Analyze that sample apart from the winners. Tessera selects
  it but computes no error rate.
- **Recomputation.** A sample is evaluated again by a separate attempt. A contradiction disputes the whole
  set (`candidate_set_disputed`).
- **Replay.** The same stored inputs give the same promotion, digest for digest.

**Not connected.** The library stores nothing and starts nothing. If you use it now, your code must keep
the secret nonces and store commitments before any result exists. Read the
[persistence requirements](../multi-fidelity-cascades.md#persistence-requirements) first.

## Add adaptive rounds

An [adaptive series](../adaptive-series-and-compute-profiles.md#adaptive-campaign-series) lets earlier
results choose the next candidates, within limits fixed before round one: search space, rounds, spend and
stopping rules. The contract can tell you that:

- a proposal is outside the search space or the budget;
- calibration is unproven, so the next round must use the non-adaptive fallback;
- the series must stop, for example on `target_reached` or `diminishing_returns_patience`.

`proposal_wave_request` turns a validated proposal into a [campaign wave](../campaigns.md#results-digest-and-waves)
request. It submits nothing. You submit the wave yourself, and each campaign still needs its own approval.

[Experience batches](../adaptive-series-and-compute-profiles.md#experience-batches-and-holdout-contamination)
answer a related question for robot learning: may these records feed a training attempt? A sealed record
refuses the whole batch, and failures stay listed.

## Declare what a workload needs

A [compute profile](../adaptive-series-and-compute-profiles.md#compute-profiles-and-lease-budgets) names the
capabilities, GPU classes, maximum lifetime and hourly rate of a workload. Anything a provider does not
report counts as unsupported, and the reservation covers the whole lifetime, idle time included. At 100
cents an hour, a 90-minute lease reserves 150 cents, even if the work takes ten minutes.

**This calculates and refuses; it does not rent.** The module contacts no provider and holds no funds. The
providers that campaigns can use are in [campaign providers](../campaign-providers.md), with their own
budget holds.

## What gets recorded

| Where | What |
|---|---|
| Campaign receipt (stored by the control service) | Images, inputs and outputs by digest, attempts, measurements, costs and approvals |
| Module enable proposal (stored) | The exact module digest and config that the owner approved |
| Materials record files (published by the operator) | Structures, claims, hazard screens, splits, cascade runs and lab reconciliations, validated again on each read |
| Robotics and world-simulation evidence (files you supply) | Episodes, evaluations, paired comparisons, reports and rollouts |
| Promotion records, series rounds, lease settlements (**not stored**) | Values the libraries return. To keep them, declare them as outputs of a campaign stage |

## What you decide

- The question, the thresholds and the budget, before any score exists.
- Whether to enable a module, and again after an upgrade that changes it.
- Each campaign, or the [signed rule](../delegated-approver.md) that approves it.
- **Every physical release.** A record in Tessera is not authentication and starts nothing; your laboratory
  or cell may still refuse.
- What a result supports. A ladder level, a fidelity level or a visual score limits the claim you may make.

## Limits

- The safety limits for these modules are in a proposed amendment that is
  [not decided yet](../research-modules.md#what-a-module-may-not-do). Synthesis proposals are not available
  through Tessera, because no hazard screen has been chosen.
- Core has no group-disjoint split kind, so campaign admission does not check materials or robotics splits.
- Digests, licences, capture ids and signatures are recorded as declared. The packages check that they agree
  with each other, not that they are true.
- The cascade, series and profile contracts are tested with synthetic values and make no provider call.

## Next step

1. Start with one domain: [materials](../materials-module.md), [robotics](../robotics-module.md) or
   [world simulation](../worldsim-module.md).
2. Run the Python example above from a checkout: save it as a file and start it with
   `uv run --locked python FILE`.
3. Working in another field? [Write a module package](../research-modules.md#write-a-module-package) shows
   the entry points, and [Contributing](../../CONTRIBUTING.md) explains how to propose it.

Connecting a cascade or an adaptive series to the control service is open work. If you need it, open an
issue at <https://github.com/blankenshipz/tessera> and describe your use case. Other guides:
[autonomous research agents](autonomous-research-agents.md) and
[quantitative trading research](quantitative-trading-research.md).
