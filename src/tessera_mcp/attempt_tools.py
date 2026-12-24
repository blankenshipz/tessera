"""MCP tools for attempt programs, enrollments, attempts, budgets and scores (ADR 0341).

Agents can list and read programs, attempts, budgets, scores, recorded gate computes and
enrollment proposals, compute a score without recording it as a score (a gate compute
appends one compute record, ADR 0344), propose an enrollment, and record a score. Reads
take ``as_of_cursor`` and echo ``cursor``: the same cursor gives
the same answer, or ``cursor_moved`` once the ledger has changed. Creating a program,
approving an enrollment, spending a reserved test, and locking an experiment go through
the owner; there
is no tool that spends or enrolls. Tools reuse ``experiments:read`` and
``experiments:propose`` so they stay compatible with experiment definitions
served at ``/experiments`` (list filters ``?type=``).
"""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from tessera_mcp.client import ControlClient

# Reuse the experiment definition scopes; no new scope is added in this slice.
ATTEMPT_TOOL_SCOPES = {
    "tessera_attempt_programs_list": "experiments:read",
    "tessera_attempt_program_status": "experiments:read",
    "tessera_attempt_budget": "experiments:read",
    "tessera_attempts_list": "experiments:read",
    "tessera_attempt_status": "experiments:read",
    "tessera_attempt_scores_list": "experiments:read",
    "tessera_attempt_score_status": "experiments:read",
    "tessera_attempt_score_computes_list": "experiments:read",
    "tessera_attempt_enrollment_proposals_list": "experiments:read",
    "tessera_attempt_enrollment_proposal_get": "experiments:read",
    "tessera_attempt_score_compute": "experiments:read",
    "tessera_attempt_enroll_propose": "experiments:propose",
    "tessera_attempt_score_propose": "experiments:propose",
}


def register_attempt_tools(
    server: FastMCP, client: ControlClient, actions: frozenset[str] | None = None
) -> None:
    """Register attempt-ledger tools whose enrolled scope is present in ``actions``."""
    held = actions if actions is not None else frozenset(ATTEMPT_TOOL_SCOPES.values())
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)

    # A gate compute appends one compute record on every call (ADR 0344): not read-only, and a
    # repeat is not the same as one call.
    recording = ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False
    )

    if ATTEMPT_TOOL_SCOPES["tessera_attempt_programs_list"] in held:

        @server.tool(annotations=read)
        async def tessera_attempt_programs_list(as_of_cursor: str | None = None) -> dict[str, Any]:
            """List attempt programs, enrolled experiment ids, and budget status.

            An attempt program groups experiments so attempts can be counted across
            them. This tool changes nothing; there is no tool that spends budget.
            """
            return await client.list_attempt_programs(as_of_cursor=as_of_cursor)

    if ATTEMPT_TOOL_SCOPES["tessera_attempt_program_status"] in held:

        @server.tool(annotations=read)
        async def tessera_attempt_program_status(
            program_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Read one attempt program: enrolled experiment ids and budget status."""
            return await client.attempt_program_status(program_id, as_of_cursor=as_of_cursor)

    if ATTEMPT_TOOL_SCOPES["tessera_attempt_budget"] in held:

        @server.tool(annotations=read)
        async def tessera_attempt_budget(
            program_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Show spent and remaining ErrorBudget slices and the attempt count *N*."""
            return await client.attempt_budget(program_id, as_of_cursor=as_of_cursor)

    if ATTEMPT_TOOL_SCOPES["tessera_attempts_list"] in held:

        @server.tool(annotations=read)
        async def tessera_attempts_list(
            program_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """List append-only attempt-ledger entries for a program."""
            return await client.list_attempts(program_id, as_of_cursor=as_of_cursor)

    if ATTEMPT_TOOL_SCOPES["tessera_attempt_status"] in held:

        @server.tool(annotations=read)
        async def tessera_attempt_status(
            program_id: str, entry_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Read one attempt-ledger entry."""
            return await client.attempt_status(program_id, entry_id, as_of_cursor=as_of_cursor)

    if ATTEMPT_TOOL_SCOPES["tessera_attempt_scores_list"] in held:

        @server.tool(annotations=read)
        async def tessera_attempt_scores_list(
            program_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """List recorded scores for a program (live, replay, or revised)."""
            return await client.list_attempt_scores(program_id, as_of_cursor=as_of_cursor)

    if ATTEMPT_TOOL_SCOPES["tessera_attempt_score_status"] in held:

        @server.tool(annotations=read)
        async def tessera_attempt_score_status(
            program_id: str, score_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Read one recorded score, including net Sharpe, costs, and the CI."""
            return await client.attempt_score_status(
                program_id, score_id, as_of_cursor=as_of_cursor
            )

    if ATTEMPT_TOOL_SCOPES["tessera_attempt_score_computes_list"] in held:

        @server.tool(annotations=read)
        async def tessera_attempt_score_computes_list(
            program_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """List a program's recorded gate computes, oldest first.

            Each item shows the plan digest, outcome (computed or refused, with its code),
            result digest and its ordinal among computed gate results under that plan in any
            program; never the result or the periods. Computes before the record existed were
            never recorded (see ``note``). This tool changes nothing.
            """
            return await client.list_attempt_score_computes(program_id, as_of_cursor=as_of_cursor)

    if ATTEMPT_TOOL_SCOPES["tessera_attempt_enrollment_proposals_list"] in held:

        @server.tool(annotations=read)
        async def tessera_attempt_enrollment_proposals_list(
            program_id: str,
            status: Literal["proposed", "approved", "rejected"] | None = None,
            as_of_cursor: str | None = None,
        ) -> dict[str, Any]:
            """List a program's enrollment proposals (pending, approved or rejected).

            Use it to follow an enrollment proposed with tessera_attempt_enroll_propose;
            only the owner decides one. This tool changes nothing.
            """
            return await client.list_attempt_enrollment_proposals(
                program_id, status=status, as_of_cursor=as_of_cursor
            )

    if ATTEMPT_TOOL_SCOPES["tessera_attempt_enrollment_proposal_get"] in held:

        @server.tool(annotations=read)
        async def tessera_attempt_enrollment_proposal_get(
            program_id: str, proposal_id: str, as_of_cursor: str | None = None
        ) -> dict[str, Any]:
            """Read one enrollment proposal and its decision, if any."""
            return await client.attempt_enrollment_proposal(
                program_id, proposal_id, as_of_cursor=as_of_cursor
            )

    if ATTEMPT_TOOL_SCOPES["tessera_attempt_score_compute"] in held:

        @server.tool(annotations=recording)
        async def tessera_attempt_score_compute(
            program_id: str,
            periods: list[dict[str, Any]],
            role: str = "gate",
            campaign_id: str | None = None,
            evidence_class: str | None = None,
            bps_per_turn: float | None = None,
            kill_threshold: float | None = None,
            periods_per_year: int | None = None,
            n_resamples: int | None = None,
            seed: int | None = None,
            evidence_series: dict[str, list[dict[str, Any]]] | None = None,
            declarations: list[dict[str, Any]] | None = None,
            label: str | None = None,
            series: Literal["absolute", "reference_adjusted", "reference_unit_scale"] | None = None,
        ) -> dict[str, Any]:
            """Compute a score without recording it as a score; the same inputs give the same
            result.

            A gate compute changes no research state but appends one compute record (refused
            ones too, once the plan resolved): a retry counts as a second look, also after a
            timeout. If the answer is lost, read tessera_attempt_score_computes_list before
            repeating the call. Computed ones count in
            plan_compute_ordinal and in a later score's plan_computes_before. A diagnostic
            compute writes nothing. When the plan declares scoring.prerequisites, record those
            planned diagnostics first (score_prerequisite_missing, score_prerequisite_failed).

            A gate score (the default role) names its campaign_id and takes cost, kill
            threshold, evidence class and annualisation from the campaign's locked plan; omit
            them, or repeat them exactly (a different value is refused). Its periods must be an
            output of the campaign's verified receipt. A diagnostic score names its own
            bps_per_turn and is never gate evidence. When the plan declares criteria or stage
            declarations, pass evidence_series (criterion name to period/value rows) and
            declarations (each gate stage's declaration file); both must be campaign outputs.

            label and series are for a diagnostic only. A label the locked plan declares under
            scoring.diagnostics makes it that planned diagnostic (with campaign_id, its cost and
            series come from the plan); that is how a scoring.prerequisites entry is recorded.

            Returns the score and ``result_digest``. To record it, call
            tessera_attempt_score_propose with the same inputs and
            expected_result_digest set to that digest; a different result (for example
            after the attempt count N moved) is refused with score_result_changed.
            """
            return await client.compute_attempt_score(
                program_id,
                periods,
                evidence_class,
                bps_per_turn,
                role,
                campaign_id,
                n_resamples,
                seed,
                kill_threshold,
                periods_per_year,
                evidence_series=evidence_series,
                declarations=declarations,
                label=label,
                series=series,
            )

    if ATTEMPT_TOOL_SCOPES["tessera_attempt_enroll_propose"] in held:

        @server.tool(annotations=write)
        async def tessera_attempt_enroll_propose(
            program_id: str,
            experiment_id: str,
            idempotency_key: str,
            reason: str | None = None,
        ) -> dict[str, Any]:
            """Propose enrolling an experiment in an attempt program.

            Enrollment is permanent once the instance owner approves it. This tool
            does not enroll and does not spend budget. Persist idempotency_key and
            reuse identical arguments on reconnect. ``experiment_id`` is the
            experiment definition id (the object listed at /experiments).
            """
            return await client.propose_attempt_enrollment(
                program_id, experiment_id, reason, idempotency_key
            )

    if ATTEMPT_TOOL_SCOPES["tessera_attempt_score_propose"] in held:

        @server.tool(annotations=write)
        async def tessera_attempt_score_propose(
            program_id: str,
            periods: list[dict[str, Any]],
            idempotency_key: str,
            role: str = "gate",
            campaign_id: str | None = None,
            evidence_class: str | None = None,
            bps_per_turn: float | None = None,
            kill_threshold: float | None = None,
            periods_per_year: int | None = None,
            n_resamples: int | None = None,
            seed: int | None = None,
            evidence_series: dict[str, list[dict[str, Any]]] | None = None,
            declarations: list[dict[str, Any]] | None = None,
            expected_result_digest: str | None = None,
            label: str | None = None,
            series: Literal["absolute", "reference_adjusted", "reference_unit_scale"] | None = None,
        ) -> dict[str, Any]:
            """Record a score for a run under an explicit turn-cost model.

            ``periods`` are objects with period, gross_return and turnover. A gate score
            (the default role) names its campaign_id and takes cost, kill threshold, evidence
            class and annualisation from the campaign's locked plan; a diagnostic score names
            its own and is never gate evidence. evidence_series, declarations, label and
            series are as for
            tessera_attempt_score_compute. Evidence classes (live, replay, revised) are
            never pooled. The score is recomputed; pass expected_result_digest from
            tessera_attempt_score_compute to refuse a different result
            (score_result_changed). This tool does not spend an ErrorBudget slice.
            Persist idempotency_key and reuse identical arguments on reconnect.
            """
            return await client.propose_attempt_score(
                program_id,
                periods,
                evidence_class,
                bps_per_turn,
                role,
                campaign_id,
                n_resamples,
                seed,
                kill_threshold,
                idempotency_key,
                expected_result_digest=expected_result_digest,
                periods_per_year=periods_per_year,
                evidence_series=evidence_series,
                declarations=declarations,
                label=label,
                series=series,
            )
