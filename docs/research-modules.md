# Research modules

A research module adds the vocabulary, plan format and policies of one field to Tessera. Every
module is optional. Research is the base and works with none installed.

| Module | Id | State |
|---|---|---|
| Trading | `tessera.trading` | Available: see [Trading module v1](trading-module-v1.md) |
| Materials science | `tessera.materials` | Optional packages; see [Materials module](materials-module.md) |
| World simulation | `tessera.worldsim` | Optional packages; see [World Simulation module](worldsim-module.md) |
| Robotics | `tessera.robotics` | Optional packages; see [Robotics module](robotics-module.md) |

The rules are in [ADR 0192](decisions/0192-research-modules.md). A proposed amendment,
[ADR NNNN](decisions/adr-NNNN-secondary-research-modules-materials-robotics-worldsim.md), would
permit the materials science and world simulation modules and set the safety limits below. The
owner has not decided on it yet. The plugin groups and switches on this page already work.

## Installed is not enabled

| Level | Routes and commands | MCP tools |
|---|---|---|
| Not installed (default) | None | None |
| Installed, not enabled | Core refuses with `<namespace>_module_disabled` | Not registered |
| Enabled by the owner | Available | Registered when the credential holds the tool's scope |

The code names the module: `materials_module_disabled`, `worldsim_module_disabled`,
`robotics_module_disabled`. Every path under `/<namespace>` answers 409 with the code in `code`,
with or without a credential. Every `tessera <namespace>` command prints the code and exits 2.

While a module is not enabled, core gives these answers itself and loads none of the module's
plugins. A module with no router plugin has no paths to refuse, and one with no command plugin has
no command. Starting the control service does not import its packages. Listing, proposing or
validating modules does import the base package, to read its manifest. Trading is different: its
plugins are loaded and refuse by themselves.

After installing a package, restart the control service and any MCP server. Then propose the module
and approve it as the owner, on the desktop Modules page or with `tessera modules approve`.
Enabling pins the module's digest and config, so an upgrade that changes the package needs a new
approval.

Restart the control service after enabling a module, because routes load at start. Until then its
paths answer 409 with `<namespace>_module_restart_required`. Disabling a module takes effect on
the next request, command or tool call. Core also checks before each call of a `LOCAL` tool, which
has no route to refuse it. A separate MCP server asks the control service each time, and refuses
with `<namespace>_module_disabled` when the module is not enabled or control does not answer.

Restart MCP servers after enabling or disabling a module, because each decides once, at start,
which tools it lists. The credential needs `modules:read`; without it no module tool is registered
and the server says so on stderr. The server also prints there how many tool sets it skipped, with
the reason codes listed at the end of this page.

## Choose modules for a project

Two things decide whether a project's campaigns may use a module, and both must hold:

| Layer | Who decides | What it does |
|---|---|---|
| Server | The owner approves a proposal, or a delegation covers it | Enables and configures the module for the whole server |
| Project | The owner, directly | Shows the module on the project and lets its campaigns pin it |

A new project has no modules unless you name them. Activating a module on a project does not enable
it on the server, and enabling it on the server does not activate it on any project.

| Route | Who | Use |
|---|---|---|
| `GET /projects/{project_id}/modules` | Anyone with access to the project | List the project's modules, and whether the server has each one `installed` and `enabled` |
| `POST /projects/{project_id}/modules/{module_id}/activate` | Owner | Activate an installed module: 201, or 200 when it is already active |
| `DELETE /projects/{project_id}/modules/{module_id}` | Owner | Remove the module from the project |

Both writes need an `Idempotency-Key` header. The body of the activation is optional:
`{"config": {...}}` is checked against the module's config schema and recorded for the project.
Nothing applies it yet; the module runs with the server's config.

The config of the Trading module is for the instance owner only. In the list and in the answer to an
activation, anyone else gets a reduced `config_json` with `config_withheld: true`. The `/modules` routes and
the inbox do the same. See [owner-only module config](trading-api-and-mcp.md#owner-only-module-config).
Other modules' configs are shown to everyone who can read them.

You can also choose modules when you create the project. Both options may be left out:

```
POST /projects   {"name": "Momentum", "modules": ["tessera.trading"], "involvement_level": "hands_on"}
```

`involvement_level` is `hands_on`, `escalation` or `autonomous`
([involvement level](owner-inbox.md#involvement-level)). If any option is refused, no project is
created. Project replies list the active ids in `modules`.

| Status | `code` | Meaning | What to do |
|---|---|---|---|
| 409 | `module_not_activated_on_project` | A campaign pins a module that its project has not activated. Submit, validation and approval all check this | Activate the module on the project, then try again |
| 409 | `module_disabled_on_server` | A campaign pins a module that is installed but not enabled on this server. Submit, validation and approval all check this. A module that is not installed (`module_unavailable`) or a pin of another version (`module_digest_mismatch`) is not reported as disabled | The owner enables the module on the Modules page, then try again |
| 409 | `module_in_use_by_active_campaigns` | Unfinished campaigns of the project pin the module, so it cannot be removed. `detail` names up to five | Finish or cancel them first |
| 400 | `module_not_installed` | The server does not have this module | Install its package, then restart the control service |
| 400 | `module_config_invalid` | The config does not match the module's schema, or holds a raw secret | Correct the config |

When both layers refuse a campaign, `module_disabled_on_server` comes first; submit and validation list
both under `problems`. An approval through a delegation gives the code in `reasons`, and submitting
under an approved submission gives it in `reason`; that approval stays usable. A campaign that is
already running when its module is disabled still fails with the stop reason `module_unavailable`.

Removing a module keeps the project's campaigns, studies and results.

### In the desktop, web and mobile clients

**New project** asks for three things:

- **Project name.**
- **Domain modules:** the modules installed on the server, all unchecked at first. Leave them unchecked
  for a general research project. A module marked **Not enabled on this server** cannot be chosen. If no
  module is installed, a note says so. If the list could not be read, a different note says that. In both
  cases you can still create the project and add modules later.
- **Involvement level:** **Hands-on** (the default), **Escalation** or **Autonomous**. A level above
  hands-on only takes effect while the project has a usable delegation.

To change the modules later, open the project and choose **Domain modules**: the button under the project
title on Desktop and Remote Web, or the tile in the project's workspace on Mobile. Each module shows
whether it is active on this project, with **Add to project** or **Remove from project**. The buttons
appear only for a signed-in person, and the server accepts the change only from the owner. A module that
is not enabled on the server can be removed but not added.

Each module also says what its state means and what to do next:

| State | Meaning |
|---|---|
| Not installed on this server | New campaigns cannot use it until an operator installs its packages |
| Not enabled on this server | New campaigns cannot use it until the owner enables it on the Modules page |
| Not active on this project | The project's campaigns cannot use it until the owner adds it |
| Active, Trading | Open **Trading** in the project's workspace |
| Active, any other module | The clients have no separate screen for it. Submit a campaign that names it, with the API, `tessera campaign submit` or an agent. The campaign then appears under **Campaigns** |

The screen reads two lists: the modules of the project and the modules on the server. If one cannot be
read again, for example during a short outage, its last answer stays with a note that it may be out of
date. The newer of the two answers says whether a module in use is installed and enabled.

- **The project's list could not be read:** no module can be added or removed until it has been read.
- **Only the server's list could not be read:** a module in use can still be removed, but none can be
  added until the list has been read.

To read both lists again, choose **Try again**. On Mobile, pull the screen down when only the server's
list failed. When the control plane refuses to show the project's list (401, 403 or 404), the modules
are removed from the screen. On Desktop and Remote Web, if a failed read of either list shows that the
connection has ended, the project is cleared until you connect again.

A project that uses Trading also lists [Trading in its own workspace](trading-clients.md#open-it).

#### Module readiness and recent activity

A project that uses Materials science, Robotics or World simulation shows the card **Module readiness &
recent activity**. The card only reads: it changes nothing and starts nothing.

- **Desktop and Remote Web:** at the top of **Experiments**, the view that opens with a project.
- **Mobile:** in the project's workspace, below the inbox card and above the tiles.

The states and counts mean the same on all three clients. How the card is read again differs, see
[Desktop and Remote Web](#reading-the-card-again-on-desktop-and-remote-web) and
[Mobile](#reading-the-card-again-on-mobile).

For each of these modules the card shows since when it is active on the project, the checks it requires
of a campaign, and one of these states:

| State | Meaning |
|---|---|
| Ready | The module is installed and enabled on this server, and the server's module list reports it as active |
| Enabled; activation not confirmed on this server | The module is installed and enabled, but the server's module list did not confirm that it is active: the list is still being read, could not be read, was refused, or does not report it. Also shown when the project's modules could not be read again |
| Enabled but not active on this server | The owner enabled it, but the control service could not activate it. The card shows the reported problem, and campaigns cannot use the module until it is solved |
| Not enabled on this server | The owner has not enabled it on the Modules page |
| Not installed on this server | An operator has not installed its packages |
| Readiness not reported | The server did not say whether the module is installed and enabled |

**Recent activity** counts the project's newest campaigns, at most 50, by status. If there may be more, it
says "at least" and that these are not all-time totals. It also shows the status of the newest campaign and
when it was submitted. These counts cover all campaigns of the project, not one module, because the campaign
list does not name the module.

Each module also shows its own recent campaigns. For the project's 10 newest campaigns the card reads which
module the spec of each names, one after the other and once for each spec. It never guesses the module from
a name or from the modules of the project. If there are older campaigns or some could not be checked, the
card says so, and the count is then not an all-time total.

Both parts contain these two lines:

- **Overview** puts the campaigns counted there into groups:

  | Group | Statuses |
  |---|---|
  | active | `running`, `stopping`, `cancel_requested` |
  | waiting for approval | `submitted`, `paused_delegation_lapsed` |
  | completed | `succeeded` |
  | failed or blocked | `failed`, `blocked` |
  | stopped or cancelled | `stopped`, `cancelled` |
  | in another state | A status that this version of the client does not know |

- **Latest activity** is the last change that the control plane recorded for one of these campaigns, and how
  long before the card was read that was.

Two buttons lead from a module to its campaigns:

- **Open latest … campaign** opens the module's campaign that changed last. It is there only if one of the
  checked campaigns uses the module.
- **Open project campaigns** opens **Campaigns & approvals**, on Mobile **Campaigns**. That list shows all
  campaigns of the project; it cannot show one module only.

If something could not be read, for example during an outage, the card says so. What it showed before
stays, with a note that it may be out of date. A module is then no longer called ready if the project's
modules or the server's module list could not be read again. If only the campaigns could not be read
again, the readiness does not change. If the project's modules could not be read even once, there is no
card.

The server's module list and the campaigns are read at the same time, and each answer shows as soon as it
arrives. A slow read of the campaigns therefore does not keep a module called ready after the server's
list said otherwise, failed or was refused.

What the control plane refuses to show (401, 403 or 404) does not stay:

- If it refuses the project's modules, the card is removed.
- If it refuses the server's module list, the details from that list are removed.
- If it refuses the campaigns, the earlier counts are removed.
- If it refuses one of the campaigns whose module is read, what was known about the modules of all campaigns
  is removed, and no more of them are read until the card is read again. The project's counts stay.

If reading the module of a campaign fails in another way, what was known stays. After a second failure, no
more are read until the card is read again. None of this changes the readiness of a module.

If a refusal of any of these reads also ends the connection, the card and the project are cleared until
you connect again.

##### Reading the card again on Desktop and Remote Web

Choose **Refresh** to read the card again, for example after the owner enabled a module. The card says
that it is reading until the server's module list and the campaigns have both answered. If **Refresh**
fails before it reads the project again, a module is no longer called ready either.

If **Refresh** fails in this way while the card is still being read, the card says both: that what it
shows may be out of date, and that it is still reading. **Recent activity** then shows the campaigns when
they answer, and is called unreadable only if that read fails. The time of the last complete read does not
change until the project's modules have been read again as well.

The card also follows every other view that reads the server's module list: the server's **Modules**
page, **Domain modules**, the dialog for a new project and **Refresh**. The card takes over the answer
as soon as it arrives, even if the view was closed: a module that was disabled on the server is no
longer called ready, and one that was enabled there and is active is. The same holds for a module that
was installed or uninstalled since the project's modules were read. If the view cannot read the list or
is refused, the card treats this like its own failed or refused read of that list.

The newest read decides. If the server's module list was asked for before the project's modules were
read but answers after them, it can only take **Ready** away: when it does not report the module as
active, failed or was refused. It cannot make a module ready, and it does not change whether the card
calls the module installed and enabled. The card's own read, which starts after that, decides. If that
read fails before the card has shown any details from the server's list, the card says that they could not
be read, not that they may be out of date.

##### Reading the card again on Mobile

The card is read when the project's workspace opens, when you pull the screen down, and at the app's
**Refresh interval**, unless that is **Off**. While the workspace stays open, the notes of the last read
stay until a new one has answered.

A read that is cancelled because the app goes to the background is not a failure: the card keeps what it
showed, without a new note. If that was the first read, there is no card until a later read has answered.
If only the modules of some campaigns were still to be read, the card keeps those already read and says how
many have not been read yet. The next read of the card goes on with them.

The card does not follow other screens while they are open. When you come back to the workspace, the
last content shows again, but no module is called ready until the server's module list confirms it again.
A module that you removed under **Domain modules** is no longer shown, even if the project's modules
cannot be read again. If the control plane refuses the project's modules (401, 403 or 404) on any screen,
such as **Domain modules**, the card is removed at once and stays away until they can be read again.

On Mobile, a 409 for the server's module list, the campaigns or one of the campaigns whose module is read
also removes what that read showed before.

**Upgrading.** The migration to schema 107 activates every module that a project's stored campaigns,
standing approvals or submission approvals already name. Those rows have no `activated_by`. For any
other project, activate the module before its first campaign that pins one.

## Switch modules off

Set these for the control service, the MCP server and the command line, then restart:

| Variable | Effect |
|---|---|
| `TESSERA_MODULE_PLUGINS=off` | No module plugin is loaded. `0`, `false`, `no` and `disabled` also work |
| `TESSERA_MODULE_PLUGINS_OFF=materials,robotics` | Only the named modules are switched off |
| `TESSERA_TRADING_PLUGINS=off` | Trading only. The two switches above do not affect Trading |

A switched-off module has no route, tool or command, even when it is enabled. Its paths answer 404.

Separate the names with commas or spaces; `tessera.materials` also works. An entry that is not a
module name, such as `materials;robotics` or `tessera-materials`, switches nothing off. The log
gives its position in the list, not its value.

## What a module may not do

These are the limits in the proposed amendment.

- **No action.** No Tessera route, tool or module sends an actuator, instrument or robot motion
  command. Modules cover research, simulation, and proposals for physical experiments.
- **The owner releases physical work.** A request to a lab or a robot cell needs the owner's
  release, whatever the involvement level. A delegation or an agent cannot give it. The lab or cell
  keeps its own safety controls and may refuse.
- **A signed local-practice envelope is a physical release.** It lets a robot cell practise within
  signed limits, so it needs the owner's release too. It is not a config artifact, and approving a
  module's config does not approve it.
- **Synthesis proposals need a hazard screen.** The materials module must attach the result of a
  versioned hazard and restricted-substance screen. A missing or unreadable screen blocks the
  proposal, and the receiving lab's own review still applies. No screen has been chosen yet, so
  synthesis proposals are not available.
- **Core refuses an unscreened physical request.** A physical request without a
  `hazard_screen_digest` and the screen's version must be refused by core, whichever module sent
  it. Core has no physical requests yet; this refusal must be added together with them.

The proposed ADR has the full table of what is allowed, what needs owner release and what is not provided.

## Write a module package

The base package registers the module itself under `tessera.research_modules`. It, or a sibling
package, adds surfaces under three more groups:

```toml
[project.entry-points."tessera.research_modules"]
materials = "tessera_materials"

[project.entry-points."tessera.module.routers"]
materials = "tessera_materials_surfaces.api:build_router"

[project.entry-points."tessera.module.mcp_tools"]
materials = "tessera_materials_surfaces.mcp_tools:register"

[project.entry-points."tessera.module.cli"]
materials = "tessera_materials_surfaces.cli:add_parser"
```

| Group | The entry point is | It may add |
|---|---|---|
| `tessera.module.routers` | A callable with no arguments that returns an `APIRouter` | Routes under `/<namespace>/` |
| `tessera.module.mcp_tools` | `register(server, client, actions)`, returning the names it registered | Tools named `tessera_<namespace>_...` |
| `tessera.module.cli` | `add_parser(subcommands)` | Commands under `tessera <namespace>` |

**Names.** Name an entry point `<namespace>` or `<namespace>.<plugin>`. The namespace is lowercase
letters and digits, starting with a letter, and the owning module is `tessera.<namespace>`.

Name the base entry point `<namespace>` or `tessera.<namespace>`, or put it in the package
`tessera_<namespace>`. Core imports no other entry point when it enables the module, so a base
package registered under an unrelated name and package counts as not installed.

**Reserved names.** A module cannot use `trading`, or a route segment or top-level command that
core uses. It cannot use the first word of a core MCP tool either: `attempt` is reserved because
core has `tessera_attempt_budget`. For a core tool without the `tessera_` prefix, both of its first
two words are reserved: `memory` and `search` for `memory_search`. The same holds for the neutral tool families that core owns:
`objective`, `cascade`, `oracle`, `experience`, `split`, `lease` and their plurals, and `service`
(for `tessera_service_lease_...`).

**Checks and split kinds.** A manifest may name only required checks and split kinds that core
already has. An unknown one stops the module from registering. A new check or split kind is added
to core first; a check is added together with the code that verifies it.

**Routes.** Core adds the enabled check to every route. Authentication is still the route's job, as
in core. Classify each route with `route_access.declare_routes`; an unclassified route is for the
owner only. Mounted sub-applications and plain Starlette routes are refused, because the enabled
check would not cover them. A router with an `on_startup` or `on_shutdown` handler or a `lifespan`
is refused too, also when a nested router has it. Do setup work on first use instead. Use only the
methods GET, POST, PUT, PATCH and DELETE, and a plain function as the endpoint: a
`functools.partial` or an object without a `__name__` is refused.

**Models.** Model class names are free to choose. The tool registry lists a module's schemas as
`<namespace>.<name>`, apart from core's.

**Tools.** Give the register function an `mcp_tool_declarations` attribute that maps each tool name
to a `McpToolDecl`. The whole tool set is skipped, and what it added is removed, when:

- a tool is undeclared, or the returned list differs from the tools it registered;
- a tool name does not match `[a-z][a-z0-9_.]{2,127}`, for example because it has a capital letter
  or a hyphen;
- it replaces a tool, or adds a resource, prompt or custom route;
- a declared path is not under `/<namespace>/`;
- a `LOCAL` declaration's path is not `local:<name>`, or `local:` followed by a function in
  `tessera_<namespace>`, a `tessera_<namespace>_...` package or `tessera.<namespace>`.

A single tool is left out when the credential does not hold its declared scope. Declare `None` as
the scope if the tool needs none. The platform tool registry also leaves out a tool whose declared
route is not served, or whose declared permission differs from the route's. It leaves out any other
module tool or route that does not make a valid registry entry, such as a route whose function name
is too long. Core's own entries never change.

**Commands.** Set a `handler` default on each parser. Core calls `handler(arguments)`, and its
return value is the exit code. Return an integer; `None` means 0. Core adds `--state-dir` directly
after `tessera <namespace>`, checks that the module is enabled there, and passes the directory on as
`arguments.state_dir`. If your command has its own `--state-dir` and it names another directory,
core refuses with exit 2. Your arguments are parsed apart from core's, so any other name is safe
to use.

**Imports.** A package under `packages/` imports core only through its public modules;
`tests/test_plugin_public_surface.py` finds every package there and checks each one, so a new
package is covered from its first commit. A surface that must decide for itself whether its module
is enabled, for example a command or a separate MCP process, uses `research_modules`:

| Name | Answer |
|---|---|
| `module_enabled(module_id)` | Whether the module is enabled, as the plugin loader sees it. In a separate MCP process this is the control API's answer; that process's own registry is empty |
| `module_ids()` | The modules registered in this process |
| `enabled_module_problem(connection, module_id)` | `None` when the instance behind an open control database has the module enabled and the installed module still matches what was approved. Otherwise `NOT_ENABLED`, or the reason it cannot activate, such as `digest_mismatch` |
| `CONTROL_DATABASE_NAME` | The control database's file name in a state directory |

All of them only read: none registers or unregisters a module or writes to the database. Open the
database read-only yourself, and treat an error or any answer you cannot read as not enabled.

## One owner per namespace

The base package and all plugins of a namespace must come from one distribution, or from the
`tessera-<namespace>` family (`tessera-materials`, `tessera-materials-structures`). If another
distribution claims the same namespace, all its plugins are refused until one is removed. Core reads
the owners from package metadata, without importing the packages.

A plugin that is refused or broken is skipped, and the rest of Tessera starts normally. The control
log names it, and `tessera_control.module_plugins.module_plugin_report()` lists each plugin with a
reason, without paths or exception text:

| Reason | Meaning |
|---|---|
| `not_enabled` | Not a fault: the module is not enabled, so the plugin was not loaded |
| `switched_off` | An off switch covers the module |
| `name_invalid` | The entry-point name does not follow the naming rule |
| `namespace_reserved` | The namespace is `trading`, a name core uses, or the first word of a core tool or reserved tool family, such as `attempt` or `oracle` |
| `namespace_conflict` | Another distribution claims the same namespace |
| `name_duplicate` | Two entry points in one group have the same name |
| `distribution_unknown` | The package's metadata does not give its name, for example after a partial uninstall. Reinstall or remove it |
| `entry_unreadable` | The entry point could not be read |
| `mount:...`, `register:...`, `add:...` | It loaded, but its router, tool set or command was refused |
| `registry:...` | One of its tools or routes was left out of the platform tool registry. `registry:entry_invalid` means that it does not make a valid entry |
| An error class, such as `ImportError` | It could not be loaded |

Trading keeps its own groups, `tessera.trading.*`, and they work as before.
