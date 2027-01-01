# Agent memory, context and tools

A hosted agent does not carry a conversation from one run to the next. This page describes what it
carries instead: memory records, context search, the start-up brief, the run summary and handoff,
and recovery when a run's context fills up. For setting up and running an agent, see
[hosted agents](hosted-agents.md). Hosted agents are tested with scripted or fake models, so
nothing here shows that a live model uses memory well.

## Overview

The control plane keeps a project's memory records in its database. Every host that works on the
project reads the same records, and control-plane [backups](recovery.md) include them.

**Memory is untrusted data.** A record, a search hit, a brief or a handoff is something an agent
or a person wrote. Whatever it says, it grants no authority, changes no
[involvement level](owner-inbox.md), raises no cap and answers no approval. It is never a verified
result. Use campaign receipts and [research records](research-human-records.md) as evidence.

Separate from the records, each host keeps its own [notes and key/value
memory](#key-and-value-memory). That store does not move with the project.

## Memory records

Records live under `/projects/{project_id}/memory-records`. A record has a `kind`, a `title` of at
most 200 characters and a `body` of at most 16,000. It can also have `tags`, `subject_refs` (such as
`campaign:<id>`), `evidence_refs`, a `confidence` (`unknown`, `low`, `medium` or `high`),
`supersedes`, `review_after` and `expires_at`.

| Kind | For | Expires after | Most active records |
|---|---|---|---|
| `working` | work in progress | 7 days | 200 |
| `run_summary` | what a run did | 90 days | 300 |
| `handoff` | what the next run should know | 90 days | 100 |
| `fact` | something established enough to reuse | never | 500 |
| `lesson` | what worked, with evidence | never | 300 |
| `anti_pattern` | what not to repeat, with evidence | never | 150 |
| `preference` | how work should be done | never | 100 |
| `hypothesis` | a claim not yet backed | never | 200 |
| `decision` | a choice that was made, with evidence | never | 150 |

The writer can give another `expires_at`. `review_after` is only a reminder.

A record's status is `active`, `superseded`, `refuted` or `archived`. A new record is `active`.
`supersedes` names an older record but does not change its status: change that record too. An
`active` record past its expiry reads as `archived` with `expired: true`, and keeps its text.

**Evidence.** A `lesson`, `anti_pattern` or `decision` without `evidence_refs` is saved as a
`hypothesis`. The answer says so in `downgraded_from` and `downgrade_reason`. The server checks that
a reference is there, not that it supports the claim.

**Revisions.** To change or archive a record, send the `expected_revision` you read. If the record
changed since, the request is refused with `memory_revision_conflict`: read it again. The answer
gives the record's present revision as `current_revision`. The change log holds who changed which fields and digests of the body. It does not hold
earlier text, so an overwritten body cannot be restored from it.

**Quota.** A project can keep 2,000 active records and 4 MiB of their titles and bodies, and each
kind has its own cap (above). From 80% of the record limit, the byte limit or a kind's cap, answers
carry `quota_warning: true`, and `quota_warning_kinds` names the kinds near their cap. A write past a limit is refused with `memory_quota_exceeded`; a change that
does not make a record larger or change its kind is still accepted. Archiving, superseding or
refuting a record frees its share at once, as does expiry.

**Automatic retirement.** When `run_summary` or `handoff` is at its cap, a new record of that kind
archives the oldest unpinned one by the same `author_agent`, in the same transaction. For a record
without an `author_agent`, that is the oldest one the same credential made. The change log of the
archived record says `reason: kind_cap` and names the new record in `replaced_by`. If the author has
no unpinned record of that kind, the oldest one of the author with the most to spare is archived
instead. Another author's newest record is never archived this way, and neither is a pinned one. If
nothing can be archived, the write is refused with `memory_quota_exceeded`.

**In the clients.** The agents view of Desktop, Remote Web and Mobile has a read-only
[**Memory & context stores** card](hosted-agents.md#the-memory--context-stores-card). It counts a
project's records by status and kind and gives the time of the latest change. It shows only counts and times,
never a title or body.

### Who can do what

The owner and the project's enrolled agents with `loop:pause` can list, read, write, change and
archive records. Any such agent can change any record of the project, including another agent's,
with two exceptions:

- **Pinned.** An agent cannot change or archive a pinned record. The request is refused with HTTP
  403 and `memory_pinned`. The agent can write a new record that names it in `supersedes`.
- **Archived by the owner.** An agent cannot change or reactivate it. The request is refused with
  HTTP 403 and `memory_owner_archived`. This also holds when an agent or automatic retirement had
  archived the record before the owner did. It ends when the owner reactivates the record.

An agent cannot create a record under the name of an agent that another principal
hosts.

| Route | Does |
|---|---|
| `GET /projects/{id}/memory-records` | list: pinned first, then newest; filters `kind`, `status`, `tag`, `subject`, `author_agent`, `pinned`, `query` (text in the title or body) |
| `POST /projects/{id}/memory-records` | create, or change the record that `memory_id` names |
| `GET /projects/{id}/memory-records/{memory_id}` | read; `include_revisions=true` adds the change log |
| `PATCH /projects/{id}/memory-records/{memory_id}` | change fields |
| `POST /projects/{id}/memory-records/{memory_id}/archive` | archive |
| `GET /projects/{id}/memory-records/{memory_id}/revisions` | the change log |
| `POST /projects/{id}/memory-records/{memory_id}/owner-edit` | owner only: correct a record, and pin or unpin it (`pinned`) |
| `DELETE /projects/{id}/memory-records/{memory_id}` | owner only: clear the title and body |

A pinned record is listed first, is offered to the start-up brief and does not expire. It still
counts toward the quota. Only the owner can change, unpin or archive it, and it is never retired
automatically.

**Deleting.** `DELETE` clears the title and body and removes the search copy. The id, digest,
change log, tags and references stay. It does not reach copies made elsewhere: memory that a host
mirrored into the event history, a host's run logs or backups made earlier.

### Key and value memory

A hosted agent's `write_memory` and `read_memory` tools set and read short values by key in the
host's own store. A value is at most 4,000 characters and a project holds at most 200 keys on a
host. The host mirrors this memory to the control plane for the owner to read
(`GET /projects/{id}/agent-memory`).

When the control database is upgraded to schema 105, memory mirrored before the upgrade is copied
once into `fact` records, one per agent and key. Values written with `write_memory` after the
upgrade are not copied into records. To keep something across hosts, use `memory_write`.

## Context search

`GET /projects/{id}/context-search?q=...` searches what the project already holds. An agent uses
the `context_search` tool.

| `source_kind` | Searches | An agent also needs | An agent finds |
|---|---|---|---|
| `memory` | memory records | | all of the project's |
| `run_summary` | campaign names, status, stop reason and stage names | `campaign:read` | its own campaigns |
| `experiment` | goal, success criterion, metric name and variant names | `results:read` | all of the project's |
| `note` | notes a host mirrored | | those its own principal recorded |
| `artifact` | output name, kind, media type, digest and stage | `artifact:read` | outputs of its own campaigns |
| `trading_evidence` | delegated data decisions: command, subject, outcome and digest | | those it made |

Despite its name, `source_kind=run_summary` means campaign outcomes. The memory records of kind
`run_summary` are found with `source_kind=memory&kind=run_summary`.

An agent needs `loop:pause` to search at all. A source it lacks the scope for is left out and named
in `withheld`; the request is not refused. The owner searches every row of the project. Access is
checked again on every search, against the source rows.

- Every word of `q` must match. Case and accents are ignored, and a word of three or more characters
  also matches longer words that start with it. Without `q`, the newest documents are listed.
- Narrow with `source_kind`, `kind`, `status`, `tag`, `subject`, `agent`, `since` and `until`.
- `limit` is 20 by default and at most 100. `q` is at most 500 characters.
- `truncated: true` means there were too many candidates to consider them all: narrow the search.

**The index.** The control plane copies the allowed fields into a search table about once a minute
and keeps a full-text (FTS5) index in `context-index.sqlite3` in the state directory. `search_mode`
is `fts5` when the index covers the search, `fts5+like_tail` when newer rows were also read
directly, `like_fallback` on a build or system where the index cannot be used, and `browse` without
`q`. You can delete the index file; it is rebuilt and is not part of a backup. The owner can index a
project again with `rebuild=true`; an agent's `rebuild` is ignored.

**Never indexed or returned:** raw tool output, measured, held-out or sealed results, file
contents, prices, licensed vendor rows, the written reasons of data decisions, and anything from
another project. This applies to the fields search copies. Text that someone typed into a memory
record, note, campaign or experiment is indexed as written, so do not put restricted values there.

## Start-up brief and context budget

A hosted run that was started by a wake opens with a brief read from the control plane, so a new
host gets the same information as the old one. The brief is at most 24 KiB in seven sections:

| Section | Budget |
|---|---|
| 1. Owner instructions and wake items | 4 KiB |
| 2. Last handoff and run outcome | 4 KiB |
| 3. Open campaigns and proposals, including other agents' | 4 KiB |
| 4. Open questions and decisions | 2 KiB |
| 5. Remaining budget, limits and effective level | 1 KiB |
| 6. Pinned memory | 4 KiB |
| 7. Search hits for what the wake is about | 5 KiB |

- What a section does not use passes to the sections after it.
- A record is included whole or not at all. A section that leaves records out says how many and
  which tool reads them.
- The brief is built without a model call. The same inputs give the same bytes, and the run log
  holds its SHA-256 digest.
- A source that the agent may not read is named as not read. If another read fails, the run starts
  without a brief, and the agent and the log are told so.
- The brief currently always shows the level `hands_on`: it reads the level through a route that refuses
  an agent credential, and an unread level is shown as the strictest. The
  [level that applies to the run](involvement-levels.md#which-level-applies) comes with the run's
  signals instead, and `describe_capabilities` shows it.
- A filter leaves out records of other projects and records marked as sealed, undisclosed or
  licensed. It cannot recognize a sealed number written in free text without saying what it is.

The brief comes with the host's own notes and memory. A subtask gets no brief.

### Run summary and handoff

When a run ends, the loop writes a `run_summary` record from the run log, without a model call:
outcome, steps, cost, stop reason, what was committed (ids, not tool output), open campaigns, notes
and, when there is no handoff, the final message.

The agent can also leave a `handoff`. The loop asks for one in the last step that the step, cost or
time limit allows. Otherwise, a final message or note with a `Next:` heading and a `Learned:` or
`Avoid:` heading becomes the handoff.

Long text is cut and marked so that both records fit the brief; the run log keeps it whole. A write
that fails (an unreachable control plane, a full quota) is logged and does not change the run's
outcome. A subtask's summary stays in the host's log.

### When the context fills up

1. Near 65% of the input limit, the agent is asked once to save its findings.
2. From 75%, older turns are shortened. A low per-call cost ceiling can bring this earlier.

If a request still does not fit, the loop cuts it in three stages:

1. **Digests.** Old tool results are replaced by a digest with an `output_id`, size and excerpt.
   The agent reads the whole output in pages with `read_run_output`, if its profile has that tool.
2. **Brief, handoff and recent turns.** Only the goal, the brief, the latest handoff, recent turns
   and the owner's answers are sent. The run log keeps everything.
3. **`context_exhausted`.** If nothing fits, the run ends `failed` with this code, the loop writes a
   handoff from the log, and the wake returns to the queue for one continuation run. This also holds
   for a run that had waited for the owner or a campaign; its continuation is given the owner's
   answers again. If the continuation is exhausted too, or none can be queued, no further run is
   started and a request to the owner appears in the [inbox](owner-inbox.md).

## Agent tools

A hosted agent gets the tools that its profile lists; see [tool access and
refusals](agent-tools/tool-access-and-refusals.md).

| Tool | Does | Scope |
|---|---|---|
| `memory_search` | list and filter memory records, with the quota | `loop:pause` |
| `memory_read` | one record, its revision and optionally its change log | `loop:pause` |
| `memory_write` | create a record, or change one at `expected_revision` | `loop:pause` |
| `memory_archive` | archive a record at `expected_revision` | `loop:pause` |
| `context_search` | search the project (see above) | `loop:pause`, and the scopes of each source |
| `request_decision` | put a question in the owner's inbox | `loop:pause` |
| `read_run_output` | page through a logged tool output | none |
| `describe_capabilities` | what this run may do | none |

The memory, search and decision tools are also MCP tools, offered to a credential with
`loop:pause`. No tool edits as the owner, pins, deletes or decides. In a hosted run, the host fills
in which run wrote a record or asked a question, and the author of a new record.

**`request_decision`** takes `subject_kind`, `subject_id`, `subject_digest`, `title`, `question` and
`risk`. It returns the inbox item, never a grant or an approval, and the run goes on. The tools do
not deliver the owner's answer to the hosted agent, and answering does not wake it. The asker's
credential can read it with `GET /projects/{id}/owner-decision-requests/{request_id}`. Use
`ask_owner` when a run needs the answer.

With a `deadline`, `on_timeout` declares what the asker will do if nobody decides: `wait`, `stop`
or `continue_without` (read only). After the deadline, the asker can ask the server to confirm it
(`POST .../owner-decision-requests/{request_id}/fallback`). The server accepts only those three,
and only the one declared. None spends, submits, approves or changes a policy. The hosted loop does
not make this request by itself. See [the owner inbox](owner-inbox.md).

**`read_run_output`** reads outputs that this project's runs logged on the same host, by
`output_id` or `sha256`. A page can be shorter than `limit`; continue at `next_offset`.

**`describe_capabilities`** lists the run's tools, limits, caps and involvement level, and for
other tools the refusal code, reason and next step. In `limits`, `budget_cents_left` includes
`handoff_reserve_cents`, the part kept for the run's
[handoff](agent-reliability.md#the-last-step-is-a-handoff). It grants nothing, and the control plane checks
every call again.
