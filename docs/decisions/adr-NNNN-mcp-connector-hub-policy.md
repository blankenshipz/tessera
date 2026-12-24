# ADR NNNN: MCP connector hub policy

## Status

Proposed. The number is a placeholder and is assigned when the change lands. No schema change
(stays 103) and no migration.

This record covers the **decision logic, the catalog and the contract only**. Credential custody,
the broker that would call external servers, storage, the API and the user interface are separate
later work. The modules described here do not implement them, and nothing in a running server
imports these modules yet.

## Context

Hosted agents can use Tessera's own tools. They cannot use a third party's, such as a Slack or
Snowflake server that speaks the Model Context Protocol (MCP). Adding that raises questions the
platform has no answer to today: whose permissions a call uses, what it may change outside
Tessera, what happens when its outcome is unknown, and what an agent may still do after reading
text written by a stranger.

Several existing parts look reusable and are not. Research-data connectors
([ADR 0199](0199-research-connectors-and-dated-rows.md)) are run by the owner, only read, and
have no per-person identity. The agent host has no third-party network access, by design. An
agent's question to its owner records an answer, not a permission.

The rules are fixed first, as pure functions over supplied records, so that they can be tested
exhaustively before any credential or network code depends on them.

## Decision

### Design rules

**R1. Naming.** "Connector" already means research-data ingestion. The new concept is always
"MCP connector": `mcp_` in Python and tables, `mcp-connectors` in routes. It does not subclass
`Connector`, does not join the `tessera.research_connectors` entry-point group, and is not listed
under `GET /data/connectors`. Ingesting Snowflake rows stays a research connector; a Snowflake
tool for an agent is an MCP connector. Both may exist, with separate credentials.

**R2. One tool registry.** External tools enter through `load_module_manifest` as module
`mcp.<slug>`, generated from a snapshot the owner approved. There is no second registry or toolset
mechanism, and a model never discovers tools at run time. The agent's profile still names exact
tools and `RunToolset.build()` still decides. The in-process entry point used by the Trading tools
is for trusted code and is not used for third-party servers.

**R3. Digests.** Both existing algorithms are reused and never forked. The canonical form of
`mcp_tool_bridge.catalog_sha256`, applied unchanged to the external server's tool list, gives
`upstream_catalog_sha256`. The generated manifest gets an ordinary `spec_sha256` per tool. Whether
`catalog_digest` covers the whole registry or only the offered tools must be checked before
wiring. If it covers the whole registry, MCP modules are digested per module and bound into the
run's toolset digest, so that admitting a connector in one project does not stop every hosted
agent with `catalog_digest_mismatch`.

**R4. `BEHAVIOUR_FIELDS` is not touched.** Adding an effect class to `ManifestEntry` would change
every `catalog_digest`. The effect class lives in the MCP tool policy, and the broker enforces it.
Promoting it later is one coordinated release that changes digests.

**R5. Secrets.** Existing custody is extended, not replaced. Enrolment stays in the
`ProtectedSecretStore` journal, where the control API sees metadata only. The broker becomes the
first caller of `TrustedServerResolver`. `credential_access_leases` belongs to worker executions,
so broker calls are not forced into it. The custody work supplies a real backend behind the lease
interface, which leaves the fake one to tests. The closed purpose lists gain one purpose,
`mcp_connection`, in both places that hold them.

**R6. Egress.** The agent host keeps refusing arbitrary destinations. The broker is the only
process with third-party reach, and only through an instance of the existing CONNECT proxy.

**R7. `ask_owner` is not an approval.** Its answer is data and grants nothing. An MCP approval is
its own record: single-use and bound to a digest of the exact call. The route that answers an
agent's question is never reused for it.

**R8. Scopes.** `ExternalAgentScope` stays a closed list and gains exactly one entry, `mcp_tools`.
Which connector an agent may use is recorded in grants, not in scopes.

**R9. Pushback on the request as phrased.** The request was for a connector page, which is the
smallest part.

- The page must not ship before the broker and grants exist, because it would show status that is
  not real.
- Connecting an account by OAuth from the mobile app is excluded from the first version: it needs
  deep links, which the app's hygiene test forbids.
- Custom servers that run as a local process (stdio) are excluded from the first version.

### Decision logic

1. **Fail closed.** A missing, unknown or malformed fact is a refusal. Parsers return nothing
   instead of a default, and an unread stop condition counts as tripped.
2. **Lowest privilege wins.** The effective involvement level is the most restrictive of project,
   campaign, agent and, for a subtask, parent. The effect ceiling is the lowest of connector, tool
   policy, grant and parent. An extra input can only narrow the result.
3. **Neither is the default.** An agent uses a service account's permissions or one person's
   permissions, and only through a grant for that exact agent, project, connection and tool
   selection. No grant means no call.
4. **A personal connection serves its person.** The run must be on that person's behalf, or be an
   unattended read the grant allows. The person's project access is checked at every call, and only
   they approve its use. Subtasks, custom connectors and `destructive_or_financial` tools never
   use one.
5. **Classify by the worst case.** A tool's effect class is the worst thing it can do. A person may
   raise it freely. Only a person may lower it, and never below the catalog floor. A generic tool,
   such as one that runs any SQL, is lowered only as far as the credential itself is limited.
   Parsing the statement does not count. A tool policy covers every connection of its connector,
   so each connection records its own limit as an effect class: the strongest its credential is
   verified to allow. Every call decision takes the worst of the policy's class, the catalog floor
   and that limit. A yes-or-no limit would not do: a credential limited to writing one schema is
   limited, but not to reading. With no limit, a generic tool is `destructive_or_financial` on
   that connection, whatever class its policy records. An unreadable limit is refused.
6. **Taint changes authority.** The control plane sets the labels. They accumulate and are never
   cleared within a run and its subtasks. An unreadable label counts as untrusted and private.

   | Rule | Effect |
   | --- | --- |
   | T1 | After untrusted external content, every MCP write needs a person's approval. Per-tool relaxations are void |
   | T2 | After untrusted and private content, every MCP call on any other connection needs approval, reads included |
   | T3 | A tainted run loses tools that use a delegated decision (`tainted_run`) |
   | T4 | A tainted run may not write memory (`memory_write_tainted`). It may write a note, whose readers inherit the labels |
   | T5 | A result is refused to a destination whose policy does not admit its data class (`data_class_refused`) |

   T2 compares connections, not connectors. Two connections of one connector may reach different
   accounts.
7. **Idempotency is honest.** The intent is recorded before a send. After an uncertain send,
   `native` sends again with the same key, `marker_reconcile` runs a read-only probe first, and
   `none` never sends again by itself. An inconclusive probe parks the call for the owner. A
   refused second send does not prove that the first one failed. Until the outcome is known, the
   model is told `tool_call_uncertain`.
8. **Some decisions stay human.** `ALWAYS_HUMAN_ADDITIONS` lists what no level, grant or delegation
   may automate: `connector_change`, `connection_credential_change`, `connector_grant_change`,
   `schema_drift_review`, `tool_policy_loosening` and `outcome_unknown_resolution`. Later work adds
   them to `unattended_authority.ALWAYS_HUMAN`.
9. **The catalog is reviewed data.** Slack, Snowflake, GitHub and Linear ship with an effect class,
   floor, idempotency mode, data class and cost class for each tool. Their hosts are reserved
   example domains. A name that the sealed-data policy refuses is held until the owner sets an
   alias.
10. **The contract is versioned.** Routes, access rules and refusal codes are data under
    `CONTRACT_VERSION`. Changing one raises the version.

[MCP connectors](../mcp-connectors.md) describes these rules for operators.

## Consequences

- Later work builds against tested rules and a fixed contract, and must supply every fact the rules
  read. A fact it cannot supply is a refusal.
- An allowed decision holds only for the facts it was given. The caller evaluates again immediately
  before sending.
- Neither a decision nor an approval is evidence that a call ran.
- Every catalog tool returns `private` data. One result therefore makes later writes, and any call
  on another connection, need approval. The rules over-block on purpose.

## Stated limits

- Pinning a server's tool list would detect a changed declaration, not changed behaviour.
- "Verified" means reviewed in this repository. It claims nothing about a vendor's server. Tool
  names are proposals until a real server's snapshot is reviewed.
- Taint does not stop a tainted run from writing a misleading report to its owner. No content
  scanner is claimed as a control.
- The egress proxy does not intercept TLS, so it cannot restrict paths or payloads. The broker must,
  and it is therefore trusted.
- A compromised agent host can act as every agent on that host.
- Tests cover the rules over synthetic records. No external server has been called.

## Not decided

- How the three named involvement levels map to numbered levels. A number does not parse.
- Whether a delegate may ever approve external writes. The first version has no such term.
- How memory records will carry taint labels. Until they do, T4 refuses the write.
