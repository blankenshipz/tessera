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
core has `tessera_attempt_budget`. The same holds for the neutral tool families that core owns:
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
