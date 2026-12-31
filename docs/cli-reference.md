# CLI reference and troubleshooting

`tessera` runs and inspects a control service. This page covers the everyday command groups, what
every command has in common, and how to recover from the common errors. `tessera COMMAND --help` is
the complete list of options for the version you have installed.

From a source checkout, put `uv run --locked` in front of each command, as in the
[quickstart](quickstart.md). In the examples `.tessera` is the state directory, and uppercase words
such as `PROJECT` are placeholders.

## Everyday commands

### Start and check a service

```sh
tessera init --state-dir .tessera                          # once, in a new directory
tessera serve --state-dir .tessera --port 8765 --check-config   # validate, start nothing
tessera serve --state-dir .tessera --port 8765             # stop it with Ctrl-C
tessera deploy-check --state-dir .tessera                  # what a deploy still needs
```

`init` prints the paths of the database and of `owner.header`, the private credential file that
commands talking to the service take as `--owner-header`. Pass its path; never paste its contents.

`deploy-check` is read-only unless `--apply` names a fix. With no arguments it says that nothing was
checked. See [Deploy check](deploy-check.md).

### Ask the running service

These commands need `--owner-header`. They call `http://127.0.0.1:8765` unless you pass
`--control-url`, which must be a loopback `http://HOST:PORT` address. A few groups, such as
`fidelity-cascade`, also read `TESSERA_CONTROL_URL`.

Most need a project id. The service lists your projects; `curl` reads the credential from the file,
so it does not appear in the command:

```sh
curl -s -H @.tessera/owner.header http://127.0.0.1:8765/projects
```

| Group | Use it to | More |
| --- | --- | --- |
| `status` | read campaigns, cloud slots, spend and stuck items in plain words | [Stuck campaigns](campaign-stuck.md) |
| `campaign` | submit, approve, read, report on or cancel campaigns | [Campaigns](campaigns.md), [plain-English status](campaign-status.md) |
| `agent` | read, message, pause or stop live agents | [Hosted agents](hosted-agents.md) |
| `data` | manage research data connectors, ingests and cuts | [Research data](research-data.md) |
| `mcp-connectors` | register, review and test third-party MCP servers; manage grants and approvals | [MCP connectors](mcp-connectors.md) |
| `authority` | issue a reasoning-only grant to an agent (a person's decision) | [Model spend](model-spend.md) |

```sh
tessera status --project-id PROJECT --owner-header .tessera/owner.header
tessera status --project-id PROJECT --owner-header .tessera/owner.header --watch 60

tessera campaign list --project-id PROJECT --owner-header .tessera/owner.header
tessera campaign submit --project-id PROJECT --spec spec.json \
    --idempotency-key submit-1 --owner-header .tessera/owner.header
tessera campaign get --campaign-id CAMPAIGN --owner-header .tessera/owner.header
tessera campaign approve --campaign-id CAMPAIGN --expected-spec-digest DIGEST \
    --owner-header .tessera/owner.header
tessera campaign report --campaign-id CAMPAIGN --owner-header .tessera/owner.header

tessera agent list --project-id PROJECT --owner-header .tessera/owner.header
tessera agent log AGENT --follow --project-id PROJECT --owner-header .tessera/owner.header

tessera data connectors --owner-header .tessera/owner.header
tessera data requests --status proposed --owner-header .tessera/owner.header

tessera authority issue-reasoning --project PROJECT --subject-credential-id CREDENTIAL \
    --destination AGENT --provider anthropic --model MODEL --budget-cents 500 \
    --expires-in 3600 --owner-header .tessera/owner.header
```

Submitting a campaign grants nothing. `campaign approve` and `authority issue-reasoning` can allow
spending, so check the digest or budget first.

### Work on local state

These read the state directory or local files directly and need no owner header.

```sh
tessera workspace inventory --root "$PWD/inputs"           # --root must be absolute
tessera workspace adopt --root "$PWD/inputs" --state-dir .tessera --project-id PROJECT \
    --expected-digest DIGEST --idempotency-key adopt-1
tessera workspace verify --state-dir .tessera --snapshot-id SNAPSHOT

tessera storage backends --state-dir .tessera
tessera storage verify-refs --state-dir .tessera --level head

tessera db table-sizes --state-dir .tessera --top 10       # stop the service first
tessera db checkpoint --state-dir .tessera --dry-run

tessera mcp manifest --out manifest.json --agent-view      # the agent tool list, as a file
```

More: [workspace adoption](workspace-adoption.md), [platform storage](platform-storage.md),
[recovery](recovery.md) and the [MCP client contract](mcp-client-contract.md).

### Compute vendors

The compute vendor commands are a separate opt-in module, not a `tessera` subcommand:

```sh
python -m tessera_control.compute_vendor_cli list --config /etc/tessera/compute-vendors.json
python -m tessera_control.compute_vendor_cli catalog --config /etc/tessera/compute-vendors.json \
    --vendor runpod --tier vram_24
```

`list` reads no credential; `check`, `catalog` and `quote` only read from the vendor. `live-check`
is a dry run unless you add `--execute`, which rents a machine and costs money. See
[Compute vendors](compute-vendors.md).

## All command groups

`tessera --help` lists every group. Those not covered above:

| Group | Use it to | More |
| --- | --- | --- |
| `experiments`, `ledger`, `modules`, `owner` | read and record the owner's research decisions | [Capabilities](implemented-capabilities.md) |
| `delegations` | create, read or revoke owner-signed approval delegations | [Delegated approver](delegated-approver.md) |
| `fidelity-cascade` | admit a multi-fidelity cascade, promote candidates and verify the record | [Multi-fidelity cascades](multi-fidelity-cascades.md#command-line) |
| `adaptive-series`, `experience-batch`, `compute-profile` | check a search round, training records or a lease; these change nothing | [Adaptive series](adaptive-series-and-compute-profiles.md#command-line) |
| `agent-run` | run the agent loop locally with a scripted fake provider | [Agent commands](agent-cli.md) |
| `agent-proposal`, `agent-sandbox` | review agent research proposals; operate the direct Sandbox | [Agent Sandbox](agent-sandbox.md) |
| `providers`, `credentials`, `salad-trueup` | manage compute providers, their credentials and the Salad billed total | [Campaign providers](campaign-providers.md), [credential health](credential-health.md) |
| `admin` | administer a deployment over the control API, including provider trust | [Administrator setup](admin-setup.md) |
| `migrate`, `backup`, `restore`, `retention` | look after control state | [Recovery](recovery.md) |
| `deploy-check`, `deploy-upgrade`, `deploy-request`, `deploy-rollback` | check, upgrade and roll back a deployment | [Deploy upgrade](deploy-upgrade.md) |
| `mcp`, `api` | export the agent tool list; check the MCP server and control API | [API and MCP quickstart](api-mcp-quickstart.md) |
| `reasoning` | install the standalone reasoning service | [Reasoning runtime](remote-reasoning-runtime.md) |
| `connection-tunnel`, `minikube-provision`, `astra-*` | lab setup | [Lab and frozen planes](README.md#lab-and-frozen-planes) |
| `dev` | run developer commands from a checkout | [Contributing](../CONTRIBUTING.md) |

`tessera trading` appears only when a Trading plugin package that adds commands is installed. See the
[Trading module](trading-module-v1.md).

## Other console scripts

The package also installs these programs. Installing them starts nothing.

| Program | What it is | More |
| --- | --- | --- |
| `tessera-worker`, `tessera-worker-daemon` | worker commands and the supervised daemon | [Worker deployment](worker-deployment.md) |
| `tessera-mcp` | MCP server for agent clients | [MCP client contract](mcp-client-contract.md) |
| `tessera-review` | requests an advisory code review job | [Review jobs](mcp-review-jobs.md) |
| `tessera-submit-runner` | turns submissions a person approved into campaigns | [Campaigns](campaigns.md#running-the-submit-runner) |
| `tessera-stuck-loop` | offers stuck-campaign findings to a standing loop | [Stuck campaigns](campaign-stuck.md) |
| `tessera-reasoning`, `tessera-reasoning-readiness` | one-shot reasoning runtime and its read-only readiness check | [Reasoning runtime](remote-reasoning-runtime.md), [first-call readiness](first-call-readiness.md) |
| `tessera-service-credential` | installs a service credential from standard input | [Service credentials](service-credentials.md) |
| `tessera-salad-executor`, `tessera-salad-guardian` | Salad campaign executor and independent spend guardian | [Guardian](salad-safety-service.md) |
| `tessera-salad-operator`, `tessera-salad-cleanup` | human-only Salad setup and cleanup | [Salad operator setup](salad-operator-setup.md) |
| `tessera-garage-operator` | fixed-target operator for one self-hosted control host; `TESSERA_GARAGE_HOST` and `TESSERA_GARAGE_USER` name the host and user | [Self-hosted control profile](https://github.com/blankenshipz/tessera/blob/main/deploy/garage-control/README.md) |
| `tessera-k8s-operator` | fixed-target operator for a local Kubernetes control namespace; some tools write | [Local Kubernetes operator](local-kubernetes-operator.md) |
| `tessera-a2a-peer` | A2A peer (frozen; needs the `a2a` extra) | [A2A peer](a2a-peer.md) |

## What every command has in common

### Help and typos

- `--help` works at every level, for example `tessera campaign submit --help`. Command groups show
  examples.
- A group without a command, such as `tessera campaign`, lists its commands and exits 2.
- A mistyped command, such as `statsu`, gets a suggestion: ``did you mean `status`?``.

### Text and JSON output

There is no global `--json` option. Many commands always print JSON; those that print text by
default have a switch:

| Command | Default | For JSON |
| --- | --- | --- |
| `status` | text | `--json` |
| `agent log` | text | `--json` (one object per line) |
| `campaign report`, `deploy-check`, `agent list`, `agent status` | text | `--format json` |
| compute vendor `catalog` | text | `--json` |
| most other `campaign`, `data` and `agent` reads, `authority`, `storage`, `db`, `workspace` | JSON | always |

### Terminals, pipes and scripts

- Results go to stdout and `hint:` lines go to stderr, so `2>/dev/null` hides hints without changing
  the result.
- After a success, such as an empty list, the hint normally appears only when stdout is a terminal.
- The exception is a command that succeeded but probably did not do what you meant. `storage` and
  `retention plan` with a `--state-dir` that holds no control database, and `status` when it could
  not read the campaign list, exit 0 and still print a `hint:` line on stderr, even in a pipe or
  script. Stdout is unchanged.
- After a failure the hint always appears. Commands that report an error as one JSON object on
  stderr put it in a `hint` field instead. Read the last line of stderr: some writes first print the
  idempotency key that a retry must reuse.
- When the service refuses a request, `campaign`, `data` and `authority` print the refusal as JSON on
  **stdout** and exit 1. `agent` prints it on stderr. Check the exit code before using the output.

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | The command finished. |
| 1 | It failed or was refused: missing state, unreachable service, unknown id, or a failed check. |
| 2 | The arguments or configuration were not accepted. For `serve`, fix the configuration before restarting. |
| 78 | `serve`: the runtime owner could not start or shut down cleanly. `campaign launch`: a credential it must not use, such as the owner's. |
| 130 | Interrupted with Ctrl-C. |

Exceptions to know when scripting:

- **`status` exits 0 even when it could not read the service.** It shows what it could read. With
  `--json`, check that `campaign_list.complete` is `true`. An unusable `--owner-header` exits 2 here,
  and 1 in the other commands.
- `fidelity-cascade`, `adaptive-series`, `experience-batch` and `compute-profile` exit 1 when a check
  says no, even though the service answered normally.
- `mcp manifest` exits 2 for every failure, including a missing state directory.
- `serve` exits 3 when it cannot listen on the port, for example because the port is in use.
- The compute vendor module uses 64 for bad arguments and 3 when a rented machine may still be
  running and must be removed by hand.

### Full tracebacks

Expected errors are short. If one reads `tessera COMMAND failed: ...` and is not enough, run the
command again with `TESSERA_DEBUG=1` to get the Python traceback:

```sh
TESSERA_DEBUG=1 tessera campaign list --project-id PROJECT --owner-header .tessera/owner.header
```

`1`, `true`, `yes` and `on` turn it on; any other value, such as `0`, leaves it off. Errors that a
command already explains, such as a missing state directory, look the same with it.

The short form covers every file, database, HTTP and invalid-value error that a command did not
handle itself, so a defect in Tessera of one of those kinds is shortened too: use `TESSERA_DEBUG=1`
to see its traceback. Unexpected errors of other kinds, and unexpected failures of `serve`, always
show a traceback. Read a traceback before sharing it: it can contain local paths and values.

## Troubleshooting

| You see | Cause | What to do |
| --- | --- | --- |
| `no control database (tessera.sqlite3) in --state-dir` | The path is wrong, or the directory was never initialized. | Correct `--state-dir`. For a new service only: `tessera init --state-dir .tessera` |
| `init failed: State directory already exists or is not safe to initialize.` | The directory exists. | Use it: `tessera serve --state-dir .tessera --port 8765`. Do not delete it to make `init` work; it holds your records. |
| `Control service not running or refusing connections` | Nothing is listening at `--control-url`. | `tessera serve --state-dir .tessera --port 8765`, or pass the right `--control-url` |
| `Control service slow (timed out after ...)` | The service is busy. | Retry; repeat a write with the same `--idempotency-key`. To wait longer, set `TESSERA_CLI_TIMEOUT_SECONDS` (5-300). |
| `Control URL must be a loopback http://HOST:PORT origin` | `--control-url` is remote, uses `https`, or has no port. | `--control-url http://127.0.0.1:8765` |
| `the following arguments are required: --owner-header` | The option is missing. | Add `--owner-header .tessera/owner.header` |
| `Owner header file is unreadable` | The path is wrong, is a symlink, or is not yours to read. | Pass the real file: `--owner-header .tessera/owner.header` |
| `Owner header must be a private regular file owned by you` | Other users can read the file, or you do not own it. | `chmod 600 .tessera/owner.header` |
| `Owner header file is malformed` | It is not the file `init` wrote. | Pass the original; it holds one line, `Authorization: Bearer TOKEN`. |
| `"status": 401` | The header belongs to another service. | Pass the `owner.header` from the state directory that service was started with. |
| `argument --port: must be a port number from 1 to 65535` | The port is not valid. | `tessera serve --state-dir .tessera --port 8765` |
| `address already in use` | Another process has the port. | Use a free port, and the same one in `--control-url`: `tessera serve --state-dir .tessera --port 8766` |
| `invalid choice` or `unrecognized arguments` | A command or option is mistyped. | Follow the hint, or run the command with `--help`. |
| `"status": 404`, or `could not read campaigns (404)` | No such id in this service. | List the ids: `tessera campaign list --project-id PROJECT --owner-header .tessera/owner.header` |
| `"status": 409` | The record changed, or its state does not allow this. | Read it again and retry with its current revision or digest. |
| `"status": 422` | The service rejected a field, or an id has the wrong form. | Check the fields named in the response body, and the id. |
| `Snapshot was not found.` | `--snapshot-id` is not in this state directory. | Use the id `tessera workspace adopt` printed. |
| `storage_profile_unknown` | No bucket profile has that name. | `tessera storage backends --state-dir .tessera` |
| `The control service (or another maintenance run) is using this state directory` | `db` commands need the service stopped. | Stop your `tessera serve` with Ctrl-C, then retry. |

Still stuck? See [Support](support.md) for what to include in a report. Never include `owner.header`
or its contents.
