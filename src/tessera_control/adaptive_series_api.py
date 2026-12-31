"""Read-only checks for adaptive series, experience batches and compute profiles.

``.../campaign-series/status`` and ``.../campaign-series/plan-round`` take the locked series and
name each settled round's campaigns. Spend, times, campaign counts, metrics, receipts and the
results a proposal may read come from the project's stored campaigns, never from the request.
``.../experience-batches/admit`` decides from stored lineage and seals.
``.../compute-profiles/validate`` checks a placement and the lease cost against a budget.

Every route needs ``campaign:read`` for an enrolled agent, and stores, submits, reserves and
approves nothing. A readable request is answered with 200: ``accepted`` (or ``valid``) is false and
``refusals`` lists stable codes. Some facts are not in the control database, and each answer says
so: whether every round was listed, open external requests, calibration, external costs, price
floors and what a provider reports.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
)

from . import campaign_holdout
from .campaign_models import TERMINAL_CAMPAIGN
from .campaign_read_scope import own_clause
from .campaign_receipt_read import ReceiptDigestMismatch, load_verified_receipt
from .campaign_results_digest import campaign_digest
from .campaign_series import (
    AcquisitionConfig,
    AcquisitionProposal,
    CampaignSeriesSpec,
    CampaignSeriesValidationError,
    CandidateProposal,
    ExternalOracleLink,
    ObjectiveDirection,
    ParameterBound,
    SearchSpaceSpec,
    SeriesLimits,
    SeriesRound,
    StoppingPolicy,
    evaluate_series_stopping,
    proposal_wave_request,
    validate_acquisition_proposal,
)
from .campaign_store import CampaignStore
from .candidate_sets import (
    CandidateSet,
    CandidateSetVerificationError,
    FidelityMixingError,
    verify_candidate_set,
)
from .compute_profiles import (
    ComputeProfile,
    ComputeProfileError,
    ProviderCapabilities,
    reserve_lease_budget,
    validate_profile_placement,
)
from .experience_batches import (
    AdmissionEntry,
    ExperienceAdmissionResult,
    ExperienceBatch,
    ExperienceBatchError,
    ExperienceRecord,
    FailureCluster,
    _EvidenceRefused,
    _stored_sealed_digests,
    admit_experience_batch,
)
from .external_agent_api import Actor
from .external_oracles import OracleSettlementArtifact
from .research_api_errors import CodedErrorRoute
from .route_access import declare_routes
from .store import NotFound, _connect, _parse_utc, _read_snapshot

router = APIRouter(route_class=CodedErrorRoute)

Text = Annotated[StrictStr, Field(max_length=4000)]
Number = StrictInt | StrictFloat
MAX_ROUNDS = 256
MAX_ITEMS = 1000
MAX_RECORDS = 10_000


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Series request models -------------------------------------------------------------------
# Types only: the engine checks every value and names what is wrong with a stable code.


class ParameterIn(_Body):
    name: Text
    kind: Text
    minimum: Number | None = None
    maximum: Number | None = None
    allowed_values: Annotated[
        list[StrictBool | StrictInt | StrictStr], Field(max_length=MAX_ITEMS)
    ] = Field(default_factory=list)
    required: StrictBool = True


class SearchSpaceIn(_Body):
    parameters: Annotated[list[ParameterIn], Field(max_length=MAX_ITEMS)]
    candidate_source: Text
    allowed_oracle_levels: Annotated[list[Text], Field(max_length=MAX_ITEMS)]


class AcquisitionIn(_Body):
    method_id: Text
    code_digest: Text
    objective_set_digest: Text
    exploration_setting: Number
    uncertainty_calibrated: StrictBool
    min_calibration_coverage: Number
    fallback_method_id: Text
    fallback_code_digest: Text | None = None


class LimitsIn(_Body):
    max_rounds: StrictInt
    max_candidates_per_round: StrictInt
    max_spend_cents_per_round: StrictInt
    max_total_spend_cents: StrictInt
    max_wall_clock_seconds: StrictInt


class StoppingIn(_Body):
    patience_rounds: StrictInt
    min_improvement_delta: Number
    target_metric_value: Number | None = None
    stop_on_calibration_failure: StrictBool = True


class SeriesIn(_Body):
    """The locked series. ``objective_name`` is the stage metric read from each round."""

    series_id: Text
    objective_name: Text
    objective_direction: Text
    search_space: SearchSpaceIn
    acquisition: AcquisitionIn
    limits: LimitsIn
    stopping: StoppingIn

    def build(self) -> CampaignSeriesSpec:
        space = self.search_space
        return CampaignSeriesSpec(
            series_id=self.series_id,
            objective_name=self.objective_name,
            objective_direction=self.objective_direction,  # type: ignore[arg-type]
            search_space=SearchSpaceSpec(
                parameters=tuple(
                    ParameterBound(
                        **{**item.model_dump(), "allowed_values": tuple(item.allowed_values)}
                    )
                    for item in space.parameters
                ),
                candidate_source=space.candidate_source,
                allowed_oracle_levels=tuple(space.allowed_oracle_levels),
            ),
            acquisition=AcquisitionConfig(**self.acquisition.model_dump()),
            limits=SeriesLimits(**self.limits.model_dump()),
            stopping=StoppingPolicy(**self.stopping.model_dump()),
        )


class ExternalOracleIn(_Body):
    """A closed external request. Receipts and pinned inputs are read from the campaigns."""

    settlement: OracleSettlementArtifact
    drafting_campaign_id: Text
    scoring_campaign_id: Text
    settled_cost_cents: StrictInt


class RoundIn(_Body):
    """One settled round, named by its campaign wave or its campaigns.

    ``metric_level`` is the oracle level that measured the objective; leave it out when the round
    has no usable measurement. ``metric_stage_key`` limits which stage the metric is read from.
    """

    round_index: StrictInt
    proposal_digest: Text
    series_plan_digest: Text | None = None
    wave_label: Text | None = None
    campaign_ids: Annotated[list[Text], Field(max_length=MAX_ITEMS)] = Field(default_factory=list)
    candidates_considered: StrictInt
    metric_level: Text | None = None
    metric_stage_key: Text | None = None
    calibration_coverage: Number | None = None
    used_fallback_acquisition: StrictBool
    external_oracle: ExternalOracleIn | None = None


class SeriesStatusIn(_Body):
    series: SeriesIn
    rounds: Annotated[list[RoundIn], Field(max_length=MAX_ROUNDS)]


class CandidateIn(_Body):
    candidate_id: Text
    parameters: dict[str, Any]
    requested_oracle_level: Text
    estimated_cost_cents: StrictInt


class ProposalIn(_Body):
    proposal_id: Text
    series_id: Text
    round_index: StrictInt
    acquisition_method_id: Text
    acquisition_code_digest: Text
    input_visible_digests: Annotated[list[Text], Field(max_length=MAX_RECORDS)]
    candidates: Annotated[list[CandidateIn], Field(max_length=MAX_ITEMS)]
    proposed_at_epoch_s: StrictInt

    def build(self) -> AcquisitionProposal:
        return AcquisitionProposal(
            **{
                **self.model_dump(exclude={"candidates"}),
                "input_visible_digests": tuple(self.input_visible_digests),
                "candidates": tuple(
                    CandidateProposal(
                        candidate_id=item.candidate_id,
                        parameters=item.parameters,
                        requested_oracle_level=item.requested_oracle_level,
                        estimated_cost_cents=item.estimated_cost_cents,
                    )
                    for item in self.candidates
                ),
            }
        )


class WaveIn(_Body):
    template: dict[str, Any]
    wave_label: Text
    seeds: Annotated[list[StrictInt], Field(max_length=256)]


class PlanRoundIn(SeriesStatusIn):
    """A proposed round.

    ``outstanding_request_digests`` and ``oracle_level_min_cost_cents`` have no default, because
    an assumed value would disable a check. Null floors state that there are none.
    ``candidate_set`` is the optional pool that every proposed candidate must come from.
    """

    proposal: ProposalIn
    outstanding_request_digests: Annotated[list[Text], Field(max_length=MAX_ITEMS)]
    oracle_level_min_cost_cents: dict[str, StrictInt] | None
    candidate_set: CandidateSet | None = None
    wave: WaveIn | None = None


# --- Experience request models ---------------------------------------------------------------


class ExperienceRecordIn(_Body):
    record_id: Text
    artifact_digest: Text
    source_id: Text
    generator_or_policy_digest: Text
    origin: Text
    outcome_labels: dict[str, Any]
    is_failure: StrictBool
    replay_level: Text
    failure_cluster_id: Text | None = None
    oracle_version: Text | None = None
    archived_log_digest: Text | None = None
    data_class: Text | None = None
    evidence_status: Text | None = None


class AdmissionEntryIn(_Body):
    record_id: Text
    admitted: StrictBool
    exclusion_reason_code: Text | None = None


class FailureClusterIn(_Body):
    cluster_id: Text
    method_digest: Text
    summary: Text
    member_record_ids: Annotated[list[Text], Field(max_length=MAX_RECORDS)]
    reviewer_status: Text
    failure_category: Text


class ExperienceBatchIn(_Body):
    batch_id: Text
    consumer_attempt_id: Text
    consumer_kind: Text
    records: Annotated[list[ExperienceRecordIn], Field(max_length=MAX_RECORDS)]
    admissions: Annotated[list[AdmissionEntryIn], Field(max_length=MAX_RECORDS)]
    failure_clusters: Annotated[list[FailureClusterIn], Field(max_length=MAX_ITEMS)] = Field(
        default_factory=list
    )
    replay_level: Text
    oracle_version_produced: Text | None = None

    def build(self) -> ExperienceBatch:
        return ExperienceBatch(
            batch_id=self.batch_id,
            consumer_attempt_id=self.consumer_attempt_id,
            consumer_kind=self.consumer_kind,  # type: ignore[arg-type]
            records=tuple(ExperienceRecord(**item.model_dump()) for item in self.records),
            admissions=tuple(AdmissionEntry(**item.model_dump()) for item in self.admissions),
            failure_clusters=tuple(
                FailureCluster(
                    **{**item.model_dump(), "member_record_ids": tuple(item.member_record_ids)}
                )
                for item in self.failure_clusters
            ),
            replay_level=self.replay_level,  # type: ignore[arg-type]
            oracle_version_produced=self.oracle_version_produced,
        )


# --- Compute request models ------------------------------------------------------------------

Names = Annotated[list[Text], Field(max_length=MAX_ITEMS)]


class ComputeProfileIn(_Body):
    profile_id: Text
    kind: Text
    topology: Text
    required_capabilities: Names
    allowed_gpu_classes: Names
    min_gpu_count: StrictInt
    max_gpu_count: StrictInt
    requires_low_latency: StrictBool
    max_lifetime_seconds: StrictInt
    rate_cents_per_hour: StrictInt
    allow_interruptible: StrictBool = False
    checkpoint_interval_seconds: StrictInt | None = None
    operator_approved: StrictBool = False


class ProviderCapabilitiesIn(_Body):
    provider_id: Text
    reported_capabilities: Names
    supports_interruptible: StrictBool
    supports_dedicated: StrictBool
    gpu_classes: Names
    max_gpus_per_host: StrictInt


class PlacementRequestIn(_Body):
    interruptible: StrictBool
    gpu_class: Text
    gpu_count: StrictInt


class LeaseBudgetIn(_Body):
    """``campaign_id`` uses what the campaign's cap has left; a stated amount can only lower it."""

    campaign_id: Text | None = None
    available_budget_cents: StrictInt | None = None


class ValidateComputeProfile(_Body):
    profile: ComputeProfileIn
    provider: ProviderCapabilitiesIn
    placement: PlacementRequestIn
    budget: LeaseBudgetIn


def _refusal(code: str, message: str, **where: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **where}


def _codes(refusals: list[dict[str, Any]]) -> list[str]:
    return list(dict.fromkeys(item["code"] for item in refusals))


def _series_refusals(error: CampaignSeriesValidationError) -> list[dict[str, Any]]:
    return [asdict(issue) for issue in error.issues]


def _epoch(value: str) -> int:
    return int(_parse_utc(value).timestamp())


class AdaptiveSeriesStore(CampaignStore):
    """Reads of one project's campaigns, lineage and seals. No method writes."""

    # -- settled rounds from stored campaigns -----------------------------------------

    def _round_campaigns(self, connection, actor, project_id: str, item: RoundIn) -> list[Any]:
        if (item.wave_label is None) == (not item.campaign_ids):
            raise CampaignSeriesValidationError(
                "round_campaigns_required",
                f"Round {item.round_index} must name either a wave label or its campaigns.",
            )
        if item.wave_label is not None:
            clause, args = own_clause(actor, "c.id")
            rows = connection.execute(
                f"""SELECT c.* FROM campaigns c WHERE c.project_id=? AND c.org_id=?
                AND json_extract(c.spec_json,'$.metadata.wave_label')=?{clause}
                ORDER BY c.created_at, c.id""",
                (project_id, actor["org_id"], item.wave_label, *args),
            ).fetchall()
            if not rows:
                raise NotFound("Campaign wave was not found.")
            return rows
        if len(set(item.campaign_ids)) != len(item.campaign_ids):
            raise CampaignSeriesValidationError(
                "round_campaign_reused", f"Round {item.round_index} lists a campaign twice."
            )
        rows = [self._readable_campaign(connection, actor, ident) for ident in item.campaign_ids]
        if any(row["project_id"] != project_id for row in rows):
            raise NotFound("Campaign was not found.")
        return rows

    @staticmethod
    def _best_metric(
        connection, project_id: str, spec: CampaignSeriesSpec, item: RoundIn, rows: list[Any]
    ) -> float | None:
        """The round's best recorded objective, never read from a holdout stage."""
        if item.metric_level is None:
            return None
        values = []
        for row in rows:
            for stage in campaign_digest(connection, row)["stages"]:
                key = stage["stage_key"]
                if item.metric_stage_key not in (None, key):
                    continue
                if campaign_holdout._holdout_stage(connection, project_id, row["id"], key):
                    if item.metric_stage_key == key:
                        raise CampaignSeriesValidationError(
                            "holdout_metric_not_allowed",
                            f"Stage {key!r} scores a sealed holdout, which may not steer a search.",
                        )
                    continue
                if spec.objective_name in stage["final_metrics"]:
                    values.append(stage["final_metrics"][spec.objective_name])
                elif stage.get("metrics_truncated"):
                    raise CampaignSeriesValidationError(
                        "metrics_truncated", f"Stage {key!r} has too many metrics to read."
                    )
        if not values:
            raise CampaignSeriesValidationError(
                "metric_not_recorded",
                f"Round {item.round_index} has no recorded {spec.objective_name!r} metric.",
            )
        maximize = spec.objective_direction is ObjectiveDirection.MAXIMIZE
        return max(values) if maximize else min(values)

    @staticmethod
    def _pinned_inputs(connection, project_id: str, campaign_id: str) -> tuple[str, ...]:
        """Every digest a campaign's stages took as input, with the files of its snapshots."""
        digests: set[str] = set()
        for row in connection.execute(
            """SELECT io.sha256, s.manifest_json FROM campaign_stage_io io
            LEFT JOIN source_snapshots s ON s.id=io.snapshot_id AND s.project_id=io.project_id
            WHERE io.project_id=? AND io.campaign_id=? AND io.direction='input'""",
            (project_id, campaign_id),
        ):
            digests.add(row["sha256"])
            entries = campaign_holdout._inventory_entries(row["manifest_json"]) or ()
            digests.update(sha for sha, _size, _path in entries)
        return tuple(sorted(digests))

    def _external_link(
        self, connection, project_id: str, item: RoundIn, campaign_ids: set[str]
    ) -> ExternalOracleLink | None:
        external = item.external_oracle
        if external is None:
            return None
        if external.settlement.project_id != project_id:
            raise CampaignSeriesValidationError(
                "settlement_project_mismatch", "The settlement belongs to another project."
            )
        receipts = []
        for ident in (external.drafting_campaign_id, external.scoring_campaign_id):
            if ident not in campaign_ids:
                raise CampaignSeriesValidationError(
                    "external_round_accounting",
                    "The drafting and scoring campaigns must be campaigns of the round.",
                )
            receipt = load_verified_receipt(connection, ident)
            if receipt is None:
                raise CampaignSeriesValidationError(
                    "round_not_settled", f"Campaign {ident} has no terminal receipt."
                )
            receipts.append(receipt.digest)
        return ExternalOracleLink.from_settlement(
            external.settlement,
            drafting_campaign_id=external.drafting_campaign_id,
            drafting_receipt_digest=receipts[0],
            scoring_campaign_id=external.scoring_campaign_id,
            scoring_receipt_digest=receipts[1],
            scoring_input_digests=self._pinned_inputs(
                connection, project_id, external.scoring_campaign_id
            ),
            settled_cost_cents=external.settled_cost_cents,
        )

    def _settled_round(
        self, connection, project_id: str, spec: CampaignSeriesSpec, item: RoundIn, rows: list[Any]
    ) -> SeriesRound:
        ids = {row["id"] for row in rows}
        for row in rows:
            if row["status"] not in TERMINAL_CAMPAIGN or row["held_cents"]:
                raise CampaignSeriesValidationError(
                    "round_not_settled",
                    f"Campaign {row['id']} of round {item.round_index} is not settled.",
                )
        marks = ",".join("?" * len(rows))
        (experiments,) = connection.execute(
            f"""SELECT count(DISTINCT experiment_id) FROM campaign_stages
            WHERE campaign_id IN ({marks})""",
            tuple(ids),
        ).fetchone()
        labels = [json.loads(row["spec_json"]).get("metadata") or {} for row in rows]
        arms = {label["arm"] for label in labels if "arm" in label}
        if item.candidates_considered < len(arms):
            raise CampaignSeriesValidationError(
                "candidates_underreported",
                f"Round {item.round_index} ran {len(arms)} candidates, more than it reports.",
            )
        link = self._external_link(connection, project_id, item, ids)
        started = min(_epoch(row["created_at"]) for row in rows)
        settled = max(_epoch(row["updated_at"]) for row in rows)
        best = self._best_metric(connection, project_id, spec, item, rows)
        return SeriesRound(
            round_index=item.round_index,
            proposal_digest=item.proposal_digest,
            experiments_locked=experiments,
            campaigns_run=len(rows),
            candidates_considered=item.candidates_considered,
            spend_cents=sum(row["settled_cents"] for row in rows)
            + (0 if link is None else link.settled_cost_cents),
            wall_clock_seconds=max(0, settled - started),
            best_metric_value=best,
            best_metric_level=item.metric_level,
            calibration_coverage=item.calibration_coverage,
            used_fallback_acquisition=item.used_fallback_acquisition,
            settled_at_epoch_s=settled,
            series_plan_digest=item.series_plan_digest,
            wave_label=item.wave_label,
            external_oracle=link,
        )

    def _history(
        self, connection, actor, project_id: str, spec: CampaignSeriesSpec, items: list[RoundIn]
    ) -> tuple[list[SeriesRound], int, frozenset[str], list[dict[str, Any]]]:
        """Return the rounds, elapsed seconds, visible result digests and a readable summary."""
        rounds: list[SeriesRound] = []
        views: list[dict[str, Any]] = []
        used: set[str] = set()
        starts: list[int] = []
        visible: set[str] = set()
        for item in items:
            rows = self._round_campaigns(connection, actor, project_id, item)
            ids = [row["id"] for row in rows]
            if used & set(ids):
                raise CampaignSeriesValidationError(
                    "round_campaign_reused", "Two settled rounds name the same campaign."
                )
            used.update(ids)
            settled = self._settled_round(connection, project_id, spec, item, rows)
            rounds.append(settled)
            starts += [_epoch(row["created_at"]) for row in rows]
            visible |= self._visible_results(connection, project_id, ids)
            if settled.external_oracle is not None:
                visible.add(settled.external_oracle.settlement_artifact_digest)
            views.append(
                {
                    **{
                        name: getattr(settled, name)
                        for name in (
                            "round_index",
                            "wave_label",
                            "experiments_locked",
                            "campaigns_run",
                            "candidates_considered",
                            "spend_cents",
                            "wall_clock_seconds",
                            "best_metric_value",
                            "best_metric_level",
                            "settled_at_epoch_s",
                        )
                    },
                    "campaign_ids": ids,
                    "external_oracle": None
                    if settled.external_oracle is None
                    else asdict(settled.external_oracle),
                }
            )
        now = int(datetime.now(UTC).timestamp())
        elapsed = max(0, now - min(starts)) if starts else 0
        return rounds, elapsed, frozenset(visible), views

    @staticmethod
    def _visible_results(connection, project_id: str, campaign_ids: list[str]) -> set[str]:
        """Recorded outputs of the rounds' campaigns, without holdout stages or sealed files."""
        found: set[str] = set()
        for campaign_id in campaign_ids:
            for row in connection.execute(
                """SELECT DISTINCT stage_key, sha256 FROM campaign_stage_io
                WHERE project_id=? AND campaign_id=? AND direction='output'""",
                (project_id, campaign_id),
            ).fetchall():
                if not campaign_holdout._holdout_stage(
                    connection, project_id, campaign_id, row["stage_key"]
                ):
                    found.add(row["sha256"])
        try:
            return found - _stored_sealed_digests(connection, project_id)
        except _EvidenceRefused as error:
            raise CampaignSeriesValidationError(
                error.refusal.code, error.refusal.message
            ) from error

    # -- answers ----------------------------------------------------------------------

    def series(self, principal, project_id: str, body: SeriesStatusIn) -> dict[str, Any]:
        """The series status and, for a ``PlanRoundIn``, the verdict on the proposed round."""
        answer: dict[str, Any] = {
            "project_id": project_id,
            "accepted": False,
            "plan_digest": None,
            "decision": None,
            "rounds": [],
        }
        with closing(_connect(self.database_path)) as connection, _read_snapshot(connection):
            actor = self._read_actor(connection, principal)
            self._project(connection, actor, project_id)
            try:
                spec = body.series.build()
                answer["plan_digest"] = spec.plan_digest
                rounds, elapsed, visible, answer["rounds"] = self._history(
                    connection, actor, project_id, spec, body.rounds
                )
            except CampaignSeriesValidationError as error:
                return _refused(answer, _series_refusals(error))
            except ReceiptDigestMismatch as error:
                return _refused(answer, [_refusal(error.code, str(error))])
        try:
            decision = evaluate_series_stopping(spec, rounds, elapsed_wall_clock_seconds=elapsed)
            answer["decision"] = {**asdict(decision), "elapsed_wall_clock_seconds": elapsed}
            if isinstance(body, PlanRoundIn):
                return self._plan(answer, spec, rounds, elapsed, visible, body)
        except CampaignSeriesValidationError as error:
            return _refused(answer, _series_refusals(error))
        return {**answer, "accepted": True, "refusals": [], "reason_codes": []}

    @staticmethod
    def _plan(
        answer: dict[str, Any],
        spec: CampaignSeriesSpec,
        rounds: list[SeriesRound],
        elapsed: int,
        visible: frozenset[str],
        body: PlanRoundIn,
    ) -> dict[str, Any]:
        proposal = body.proposal.build()
        result = validate_acquisition_proposal(
            spec,
            proposal,
            settled_rounds=rounds,
            visible_result_digests=visible,
            elapsed_wall_clock_seconds=elapsed,
            outstanding_request_digests=body.outstanding_request_digests,
            oracle_level_min_cost_cents=body.oracle_level_min_cost_cents,
        )
        refusals = [asdict(issue) for issue in result.issues]
        pool = body.candidate_set
        if pool is not None:
            refusals += _pool_refusals(pool, proposal)
        answer["validation"] = {
            "proposal_digest": result.proposal_digest,
            "cost_floor_digest": result.cost_floor_digest,
            "estimated_cost_cents": result.estimated_cost_cents,
            "uses_fallback_acquisition": result.uses_fallback_acquisition,
            "fallback_reason": result.fallback_reason,
        }
        if refusals:
            return _refused(answer, refusals)
        wave = None
        if body.wave is not None:
            request = proposal_wave_request(
                spec,
                proposal,
                result,
                template=body.wave.template,
                wave_label=body.wave.wave_label,
                seeds=body.wave.seeds,
            )
            wave = request.model_dump(mode="json")
        return {
            **answer,
            "accepted": True,
            "refusals": [],
            "reason_codes": [],
            "round_plan": {
                "round_index": proposal.round_index,
                "proposal_digest": result.proposal_digest,
                "oracle_levels": sorted(
                    {item.requested_oracle_level for item in proposal.candidates}
                ),
                "candidate_ids": sorted(item.candidate_id for item in proposal.candidates),
                "candidate_set_digest": None if pool is None else pool.content_digest,
                "estimated_cost_cents": result.estimated_cost_cents,
                "submitted": False,
            },
            "wave_request": wave,
        }

    def admit_batch(self, principal, project_id: str, body: ExperienceBatchIn) -> dict[str, Any]:
        with closing(_connect(self.database_path)) as connection, _read_snapshot(connection):
            actor = self._read_actor(connection, principal)
            self._project(connection, actor, project_id)
            try:
                result = admit_experience_batch(
                    connection, body.build(), org_id=actor["org_id"], project_id=project_id
                )
            except ExperienceBatchError as error:
                refusals = [_refusal(code, str(error)) for code in error.reason_codes]
                return _refused(
                    {"project_id": project_id, "batch_id": body.batch_id, "authoritative": False},
                    refusals,
                )
        return _batch_answer(project_id, result, witnesses=actor.get("role") == "human")

    def validate_compute(
        self, principal, project_id: str, body: ValidateComputeProfile
    ) -> dict[str, Any]:
        with closing(_connect(self.database_path)) as connection, _read_snapshot(connection):
            actor = self._read_actor(connection, principal)
            self._project(connection, actor, project_id)
            available, source = self._available_budget(connection, actor, project_id, body.budget)
        answer: dict[str, Any] = {
            "project_id": project_id,
            "profile_digest": None,
            "placement": None,
            "reservation": None,
            "available_budget_cents": available,
            "budget_source": source,
            "budget_held": False,
        }
        if body.profile.operator_approved and actor.get("role") != "human":
            # Approval is an operator's fact; an agent cannot assert it for its own profile.
            return _refused(
                answer,
                [
                    _refusal(
                        "operator_approval_not_accepted", "Only a person may state an approval."
                    )
                ],
            )
        try:
            fields = body.profile.model_dump()
            for name in ("required_capabilities", "allowed_gpu_classes"):
                fields[name] = frozenset(fields[name])
            profile = ComputeProfile(**fields)
            answer["profile_digest"] = profile.profile_digest()
            facts = body.provider.model_dump()
            for name in ("reported_capabilities", "gpu_classes"):
                facts[name] = frozenset(facts[name])
            placement = validate_profile_placement(
                profile,
                ProviderCapabilities(**facts),
                requested_interruptible=body.placement.interruptible,
                requested_gpu_class=body.placement.gpu_class,
                requested_gpu_count=body.placement.gpu_count,
            )
        except ComputeProfileError as error:
            return _refused(answer, [_refusal(code, str(error)) for code in error.reason_codes])
        answer["placement"] = {**asdict(placement), "accepted": placement.accepted}
        refusals = [asdict(item) for item in placement.refusals]
        if available is None:
            refusals.append(
                _refusal("budget_required", "Name a campaign or an available budget to reserve.")
            )
        else:
            try:
                reservation = reserve_lease_budget(profile, available_budget_cents=available)
                answer["reservation"] = asdict(reservation)
            except ComputeProfileError as error:
                if error.code not in _codes(refusals):
                    refusals.append(_refusal(error.code, str(error)))
        if refusals:
            return _refused(answer, refusals)
        return {**answer, "accepted": True, "refusals": [], "reason_codes": []}

    def _available_budget(
        self, connection, actor, project_id: str, budget: LeaseBudgetIn
    ) -> tuple[int | None, Literal["campaign", "request"] | None]:
        stated = budget.available_budget_cents
        if budget.campaign_id is None:
            return stated, None if stated is None else "request"
        row = self._readable_campaign(connection, actor, budget.campaign_id)
        if row["project_id"] != project_id:
            raise NotFound("Campaign was not found.")
        left = 0
        if row["status"] not in TERMINAL_CAMPAIGN:
            left = max(0, row["budget_cap_cents"] - row["settled_cents"] - row["held_cents"])
        if stated is not None and stated < left:
            return stated, "request"
        return left, "campaign"


def _refused(answer: Mapping[str, Any], refusals: list[dict[str, Any]]) -> dict[str, Any]:
    return {**answer, "accepted": False, "refusals": refusals, "reason_codes": _codes(refusals)}


def _pool_refusals(pool: CandidateSet, proposal: AcquisitionProposal) -> list[dict[str, Any]]:
    """Refuse candidates from outside the named pool, and a pool that fails its own digest."""
    try:
        verify_candidate_set(pool)
    except (CandidateSetVerificationError, FidelityMixingError) as error:
        return [_refusal(getattr(error, "code", "candidate_set_invalid"), str(error))]
    known = {row.candidate_id for row in pool.rows}
    return [
        _refusal(
            "candidate_not_in_set",
            "The candidate is not in the candidate set.",
            candidate_id=item.candidate_id,
        )
        for item in proposal.candidates
        if item.candidate_id not in known
    ]


def _batch_answer(
    project_id: str, result: ExperienceAdmissionResult, *, witnesses: bool
) -> dict[str, Any]:
    """The decision. An agent learns that a record leaks, not which digests are sealed."""
    contamination = result.contamination
    violations = [] if contamination is None else contamination.violations
    return {
        "project_id": project_id,
        "accepted": result.accepted,
        "authoritative": result.authoritative,
        "recorded": False,
        "batch_id": result.batch_id,
        "batch_digest": result.batch_digest,
        "refusals": [asdict(item) for item in result.refusals],
        "reason_codes": list(result.reason_codes),
        "total_records": result.total_records,
        "admitted_records": result.admitted_records,
        "total_failures": result.total_failures,
        "admitted_failures": result.admitted_failures,
        "excluded_failures": result.excluded_failures,
        "excluded_failure_reasons": dict(result.excluded_failure_reasons),
        "lineage_export_digest": result.lineage_export_digest,
        "lineage_graph_digest": result.lineage_graph_digest,
        "sealed_holdout_digests_digest": result.sealed_holdout_digests_digest,
        "violations": [
            {
                "record_id": item.record_id,
                "subject": item.subject,
                "direction": item.direction,
                "hop_count": item.hop_count,
                **(
                    {"holdout_digest": item.holdout_digest, "path": asdict(item.path)}
                    if witnesses
                    else {}
                ),
            }
            for item in violations
        ],
    }


def adaptive_store(request: Request) -> AdaptiveSeriesStore:
    return AdaptiveSeriesStore(request.app.state.store.database_path.parent)


Reads = Annotated[AdaptiveSeriesStore, Depends(adaptive_store)]


@router.post("/projects/{project_id}/campaign-series/status")
def campaign_series_status(
    project_id: str, body: SeriesStatusIn, actor: Actor, store: Reads
) -> dict[str, Any]:
    """Whether the series must stop, computed from its rounds' stored campaigns."""
    return store.series(actor, project_id, body)


@router.post("/projects/{project_id}/campaign-series/plan-round")
def plan_campaign_series_round(
    project_id: str, body: PlanRoundIn, actor: Actor, store: Reads
) -> dict[str, Any]:
    """Check a proposed round and optionally build its wave request. Submits nothing."""
    return store.series(actor, project_id, body)


@router.post("/projects/{project_id}/experience-batches/admit")
def admit_batch(
    project_id: str, body: ExperienceBatchIn, actor: Actor, store: Reads
) -> dict[str, Any]:
    """Decide from stored lineage and seals. The decision holds for the state it names."""
    return store.admit_batch(actor, project_id, body)


@router.post("/projects/{project_id}/compute-profiles/validate")
def validate_compute_profile(
    project_id: str, body: ValidateComputeProfile, actor: Actor, store: Reads
) -> dict[str, Any]:
    """Check a placement and the full lease cost. Reserves and starts nothing."""
    return store.validate_compute(actor, project_id, body)


declare_routes(
    router,
    {
        "POST /projects/{project_id}/campaign-series/status": "read",
        "POST /projects/{project_id}/campaign-series/plan-round": "read",
        "POST /projects/{project_id}/experience-batches/admit": "read",
        "POST /projects/{project_id}/compute-profiles/validate": "read",
    },
)
