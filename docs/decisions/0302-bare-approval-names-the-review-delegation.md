# ADR 0302: A bare approval names the review delegation, and status shows a source wait

## Status

Accepted (control part). No schema change, no migration. Spec, plan and contract digests are
unchanged; an approve body that does not set the new field keeps its recorded payload and
idempotency digest. Amends the [ADR 0150](0150-deferred-launch-delegated-preclear.md)
direct-approval binding (2026-11-25 amendment) and the audit G-11 pending-approval list.

## Context

A person can bind one of their own owner-signed delegations to a direct approval
(`--review-delegation-id`) so the platform resolves the per-run Salad reviews under its review
rule. An approval that forgets the flag is accepted, binds nothing, and the first Salad stage
then waits for a person to assess its study source. That wait happens in stage preparation,
before any attempt exists, so:

- `pending_human_approval` did not list it (it listed only attempts in `awaiting_review`);
- `tessera status` printed "nothing is running right now; the next pass decides".

The campaign looked idle while it waited on a person who did not know.

## Decision

1. A forward approval whose body names no `review_delegation_id`, no `preapprovals` and does not
   set `no_review_delegation` is refused with the closed code `review_delegation_not_named`
   when the approver holds at least one delegation that would bind here: their own, of this
   org and project, active and unexpired, with a live signer (`_creator_reasons`), terms that
   parse (`parse_terms`) and a review rule every Salad candidate of the spec sits inside
   (`_review_reasons`). The message names every such delegation id and the two body fields
   with their CLI flags (`review_delegation_id` / `--review-delegation-id`,
   `no_review_delegation` / `--no-review-delegation`). The check
   runs in the approval's transaction, so a refusal writes nothing. A spec with no Salad stage,
   a cleanup re-approval, and an approver holding no covering delegation are unchanged.
2. `ApproveCampaign` gains `no_review_delegation: bool` (strict, default false), and
   `tessera campaign approve` gains `--no-review-delegation`, for a deliberate manual review.
   False is omitted from the recorded payload. Naming both a delegation and the flag is refused
   (`review_delegation_refused`). A named delegation is validated exactly as before.
   Every direct-approve surface carries both options, sent exactly as the main CLI sends them
   (unset ones omitted): `tessera agent approve` (`--review-delegation-id`,
   `--no-review-delegation`) and the MCP `tessera_approve_campaign` tool and its client
   (`review_delegation_id`, `no_review_delegation`).
3. `pending_human_approval` adds a `source_assessment` item for each Salad stage still
   `pending` or `preparing` whose study source is `unverified`, naming the stage and the source
   id. It clears when the source is assessed (by a person or under a bound review rule).
4. `tessera status` reads the campaign view only for a running campaign with no stage in
   progress, and shows such a campaign as `waiting for source review`, naming the stage. An
   unreadable view becomes a note and the earlier wording stays.

## Consequences

- An operator who holds a review delegation must now say which way they want it on every
  direct Salad approval. Agents and scripts that approve directly need one of the two fields.
- `tessera status` makes one more `GET /campaigns/{id}` per running campaign that has nothing
  in progress.

## Deferred

- Caching the bound-delegation lookup per approval (the events scan in
  `campaign_preapproval`).
