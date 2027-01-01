# ADR NNNN: Secondary research modules for materials science, world simulation and robotics

## Status

Proposed. The owner has not yet decided on this amendment, and no decision is recorded. Until one
is, [ADR 0192](0192-research-modules.md) stands as written. The text below states what would hold
once the owner accepts it. The number is a placeholder and is assigned when the change lands.

It would amend ADR 0192; every ADR 0192 rule not named here is unchanged. No schema change
(`LATEST_SCHEMA_VERSION` stays 103) and no migration.

Implemented with this proposal: the neutral plugin hooks (decisions 9 to 15), which permit no
module by themselves. No materials, world simulation or robotics package exists yet, and neither
does a hazard screen or a physical-request record. For those, this ADR sets the rules they must
meet.

## Context

ADR 0192 made Research the base module, named Trading and Robotics as secondary modules, and said
"Chemistry is not a Tessera module". That sentence kept running chemistry work as experiment
content. It also rules out a materials-science module, which needs the same things Trading did: its
own vocabulary, plan format, split policy and read surfaces. World simulation was not mentioned.

Two things need settling before such a package is written. First, work in these fields can end in a
physical act: a synthesis, or a robot moving. The limit of what Tessera does has to be stated
first. Second, only Trading can add routes, MCP tools and commands today, through entry-point
groups that carry its name.

## Decision

### Which modules are permitted

1. **Materials science.** The ADR 0192 sentence "Chemistry is not a Tessera module" is superseded
   on acceptance. Materials science may ship as an optional secondary research module,
   `tessera.materials`, under every ADR 0192 rule.
2. **World simulation and robotics.** World simulation may ship as an optional secondary research
   module, `tessera.worldsim`. Robotics (`tessera.robotics`) remains permitted, as ADR 0192
   anticipated.
3. **Nothing is renamed.** Existing chemistry experiments and stored metric names, `outcome_0` and
   `outcome_1`, are not renamed or migrated.

### The safety boundary

4. **Scope.** These modules cover research, simulation, and offline or approval-gated proposals for
   physical experiments.
5. **No action.** The Action module remains strictly out of scope. No Tessera route, tool or module
   sends an actuator, instrument or robot motion command.
6. **Owner release.** Release of a physical request is an owner decision at every involvement
   level. A delegation, an agent or an autonomy setting cannot release one.
7. **Hazard screening is mandatory, and core holds the refusal.** A generative chemistry tool can
   propose dangerous substances. Two rules apply:
   * Before any synthesis proposal, the materials module must run a versioned hazard and
     restricted-substance screen and attach its result, with the screen's version, to the
     proposal. A missing or unreadable screen blocks the proposal.
   * Core must refuse a physical request that has no `hazard_screen_digest` or no screen version,
     whichever module sent it. A package's promise alone cannot be enforced, because modules are
     trusted code. Core has no physical request today, so nothing makes this check yet. The change
     that adds one must add this refusal with it.

   Passing the screen is not a safety approval: the receiving lab's own review still applies. The
   screen's source and owner are not yet chosen, so no synthesis proposal can be made until they
   are.
8. **A signed local-practice envelope is a physical release.** The envelope lets a robot cell
   practise within signed limits. Signing or widening one releases physical work, so decision 6
   applies to it. It is not a config artifact, and approving a module's config does not approve it.

| Allowed | Allowed only with owner release | Not provided |
|---|---|---|
| Simulation, scoring, offline replay, dataset validation | A bounded wet-lab batch request to a registered lab | Unsupervised synthesis or instrument control |
| Drafting a physical protocol | A bounded robot evaluation session, run by a cell with local safety control | Live motion commands through Tessera |
| Importing signed results | A signed local-practice envelope for a robot cell, and importing its reinforcement-learning practice session | Bypassing an interlock, emergency stop or lab safety review |

### Neutral plugin hooks

9. **Three neutral groups.** `tessera.module.routers`, `tessera.module.mcp_tools` and
   `tessera.module.cli`, read by `tessera_control.module_plugins`. The Trading groups
   (`tessera.trading.routers`, `.mcp_tools`, `.cli`) stay as Trading's aliases of them, read by
   `trading_plugins` with unchanged behaviour. `tessera.trading.connectors` has no neutral
   counterpart yet.
10. **The name gives the owner.** An entry point is named `<namespace>` or `<namespace>.<plugin>`
    and belongs to the module `tessera.<namespace>`. Core keeps what it adds inside that namespace:
    routes under `/<namespace>/`, tools named `tessera_<namespace>_...`, and commands under
    `tessera <namespace>`.
11. **A namespace has one owner.** All plugins of a namespace, and the base package that registers
    the module, come from one distribution or from the `tessera-<namespace>` family, so a module
    can ship as several packages. Core reads the owners from package metadata, without importing
    anything. If anything else claims the namespace, or the base package's owner cannot be read,
    every claimant is refused, so install order never decides. A plugin whose own distribution has
    no readable name is refused alone. A refusal is reported with a reason and never stops the host.
12. **Reserved names.** Refused as `namespace_reserved` are `trading`; the route segments and
    commands core uses; the first word of every core tool (`tessera_<word>_...`), or the first two words
    of a core tool without that prefix (`memory_search`); and the neutral
    tool families core owns: `tessera_objective_*`, `tessera_cascade_*`, `tessera_oracle_*`,
    `tessera_experience_*`, `tessera_split_*`, `tessera_service_lease_*` and `tessera_lease_*`,
    singular or plural. The families are reserved before core has a tool in each. A namespace has
    no underscore, so `service` is reserved to protect `tessera_service_lease_*`.
13. **The three-level seam is unchanged, and core enforces it.**
    1. Not installed: no route, tool or command.
    2. Installed, not enabled: core loads none of the module's plugins. It refuses in their place,
       with `<namespace>_module_disabled`, every path under `/<namespace>` (409, no credential
       needed) and every `tessera <namespace>` command (exit 2), for each of the two surfaces the
       module has a plugin for. No tool is registered. Starting
       the control service or building the command line imports no package of the module. Reading
       its manifest, to list, propose or validate modules, still imports its base package, as ADR
       0192 describes. Trading's plugins are loaded and make the enabled check themselves.
    3. Enabled by the owner: available. Routers load when the control service starts. Until it is
       restarted after enabling, the paths answer `<namespace>_module_restart_required`. Core adds
       the enabled check to every route, so disabling takes effect at once. The module digest and
       config stay pinned by the ADR 0192 module state. The hooks store nothing.
14. **A surface adds only what its group is for.**
    * A router adds HTTP and WebSocket routes. One that has a startup or shutdown handler or a
      lifespan, itself or in a nested router, is refused, and only its checked routes reach the
      app.
    * A tool set adds only tools. One that adds a resource, prompt or custom route, or replaces a
      tool, is refused and undone. Each tool is declared with a route under `/<namespace>/`, or a
      `LOCAL` target in the module's own packages.
    * A tool is registered only when the credential holds its declared scope. The platform tool
      registry leaves out a module tool whose route is not served or has another permission, and
      reports it. Core's own entries do not change.
    * A command is parsed apart from core's arguments, so no argument name can redirect it. Its
      handler returns the exit code, and `None` means 0.
15. **Off switches.** `TESSERA_MODULE_PLUGINS=off` loads no neutral plugin, and
    `TESSERA_MODULE_PLUGINS_OFF` lists single modules to switch off. A switched-off module exposes
    nothing, not even a refusal. A list entry that is not a module name is logged by position,
    without its value. Trading keeps `TESSERA_TRADING_PLUGINS`, and the neutral switches do not
    affect it.

### Checks and split kinds stay core vocabulary

16. **A new check enters through core.** ADR 0192 section 6a is unchanged: a manifest may name only
    ids in `research_checks.KNOWN_CHECKS` (today `lookahead_reidentification`,
    `purged_walk_forward`, `beat_baseline_and_null` and `kill_rule`), and one naming any other id is
    not registered. A new check needs a core change that adds its id and its verifier together. A
    module must not present a check as verified by core when nothing in core verifies it. A rule
    that only the module's own plan validator applies is described as that, and is not listed in
    `required_checks`.
17. **A new split kind enters through core.** `split_policy()` must name a Research-base split kind,
    and today the only one is `purged_walk_forward`. A new kind, such as one that keeps groups
    disjoint, is added to core first, under one name that every module then uses. A module does not
    ship its own kind or its own name for a core kind.

## What this does not do

* It adds no module package, metric category, required check, split kind, scope, table or provider,
  and enables nothing.
* It does not build the hazard screen, the lab or robot-cell registration, or the release record.
  Each needs its own change, and decisions 4 to 8 bind it.
* It does not make plugins a sandbox. As in ADR 0192, installed packages are trusted in-process
  code: the namespace checks catch mistakes, not a hostile package.
* The module digest still covers only the base package. A locked plan that relies on sibling
  packages must pin their digests too.

## Consequences

A module package can add its surfaces without a change to core. A third-party distribution cannot
extend another owner's namespace: installing one beside `tessera-materials` switches off the
surfaces of both until one is removed, and the plugin report says why.
