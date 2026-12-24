"""Pure view builders over an immutable evidence snapshot.

Each builder checks that the module is enabled, reads the snapshot, and returns JSON-ready data.
None of them writes a file, mutates its input or opens a connection. ``evidence_supplied`` in
every view tells evidence that was never given apart from evidence that is empty.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Hashable, Iterable
from typing import Annotated, Any

from pydantic import Field, model_validator
from tessera_robotics import PACKAGE_CHECKS, PLACEHOLDER_DIGEST, RoboticsExperiment, manifest
from tessera_robotics.models import Identifier, StrictModel
from tessera_robotics_datasets import (
    EpisodeEvent,
    EpisodeManifest,
    HumanVideoManifest,
    StreamDescriptor,
    check_episode_sync,
    extract_group_keys,
)
from tessera_robotics_eval import (
    EVALUATION_LEVEL_NAMES,
    EpisodeEvalRecord,
    PairedABProtocol,
    PairedTrialResult,
    compute_latency_metrics,
    compute_outcome_metrics,
    compute_recovery_metrics,
    evaluate_paired_ab,
    supported_claim_scope,
)
from tessera_robotics_rl import (
    AdvantageLabelArtifact,
    ExperienceCampaignSpec,
    PracticeSessionImport,
    ValueFunctionArtifact,
    check_reward_change_versioning,
    validate_artifact_lineage,
    validate_practice_session_import,
)

from tessera_robotics_surfaces import (
    EnabledFn,
    RoboticsSurfaceRefused,
    require_enabled,
)

View = dict[str, Any]
EVIDENCE_NOT_COMPUTABLE = "evidence_not_computable"


class PairedResultSet(StrictModel):
    """The trials run under one protocol. A trial does not name its protocol, so this does."""

    protocol_id: Identifier
    pairs: Annotated[tuple[PairedTrialResult, ...], Field(strict=False)]


def _unique(keys: Iterable[Hashable], what: str) -> None:
    repeated = [key for key, count in Counter(keys).items() if count > 1]
    if repeated:
        raise ValueError(f"{what} must be unique")


class RoboticsEvidenceStore(StrictModel):
    """An immutable snapshot of evidence. ``None`` means that kind of evidence was not supplied.

    ``rl_campaigns`` may hold several versions of one campaign, oldest first.
    """

    plan: RoboticsExperiment | None = None
    episodes: Annotated[tuple[EpisodeManifest, ...], Field(strict=False)] | None = None
    human_videos: Annotated[tuple[HumanVideoManifest, ...], Field(strict=False)] | None = None
    eval_records: Annotated[tuple[EpisodeEvalRecord, ...], Field(strict=False)] | None = None
    paired_protocols: Annotated[tuple[PairedABProtocol, ...], Field(strict=False)] | None = None
    paired_results: Annotated[tuple[PairedResultSet, ...], Field(strict=False)] | None = None
    rl_campaigns: Annotated[tuple[ExperienceCampaignSpec, ...], Field(strict=False)] | None = None
    value_artifacts: Annotated[tuple[ValueFunctionArtifact, ...], Field(strict=False)] | None = None
    advantage_artifacts: (
        Annotated[tuple[AdvantageLabelArtifact, ...], Field(strict=False)] | None
    ) = None
    practice_sessions: Annotated[tuple[PracticeSessionImport, ...], Field(strict=False)] | None = (
        None
    )

    @model_validator(mode="after")
    def _identified(self) -> RoboticsEvidenceStore:
        _unique((item.episode_id for item in self.episodes or ()), "episodes episode_id")
        _unique((item.video_id for item in self.human_videos or ()), "human_videos video_id")
        # One logged episode may be replayed under several policies, but counted once for each.
        _unique(
            ((r.policy_digest, r.level, r.episode_id) for r in self.eval_records or ()),
            "eval_records episode_id within one policy and level",
        )
        protocols = [item.protocol_id for item in self.paired_protocols or ()]
        results = [item.protocol_id for item in self.paired_results or ()]
        _unique(protocols, "paired_protocols protocol_id")
        _unique(results, "paired_results protocol_id")
        if not set(results) <= set(protocols):
            raise ValueError("paired_results must name a protocol in paired_protocols")
        _unique((a.artifact_id for a in self.value_artifacts or ()), "value_artifacts artifact_id")
        _unique(
            (a.artifact_id for a in self.advantage_artifacts or ()),
            "advantage_artifacts artifact_id",
        )
        _unique((s.session_id for s in self.practice_sessions or ()), "practice_sessions id")
        return self


_EVIDENCE = tuple(RoboticsEvidenceStore.model_fields)


def _require_enabled(enabled_fn: EnabledFn | None) -> None:
    require_enabled(enabled_fn)


def _supplied(store: RoboticsEvidenceStore, *names: str) -> dict[str, bool]:
    return {name: getattr(store, name) is not None for name in names}


def _matches(wanted: Any, actual: Any) -> bool:
    return wanted is None or wanted == actual


# Module status


def build_module_status_view(
    enabled_fn: EnabledFn | None = None, *, store: RoboticsEvidenceStore | None = None
) -> View:
    _require_enabled(enabled_fn)
    store = store or RoboticsEvidenceStore()
    declared = manifest()
    plan = store.plan
    return {
        "enabled": True,
        "module_id": declared.module_id,
        "module_version": declared.module_version,
        "manifest": declared.model_dump(mode="json"),
        "metric_vocabulary": [
            {"name": entry.name, "display_name": entry.display_name, "unit": entry.unit}
            for entry in declared.metric_vocabulary
        ],
        # The checks core admission must verify: none. It knows none of the package checks below.
        "required_checks": list(declared.required_checks),
        # What the packages check themselves. This is not a record that any check ran.
        "package_checks": [
            {"name": name, "covers": covers, "verified_by_core": False}
            for name, covers in PACKAGE_CHECKS.items()
        ],
        "plan": None
        if plan is None
        else {
            "status": plan.status,
            "title": plan.title,
            "task_ids": [task.task_id for task in plan.task_definitions],
            "disjoint_axes": list(plan.split_policy.disjoint_axes),
            "evaluation_stages": [stage.stage_id for stage in plan.evaluation_ladder],
            # The all-zero placeholder pins nothing.
            "holdout_sealed": plan.sealed_holdout.protocol_sha256 not in (None, PLACEHOLDER_DIGEST),
        },
        "evidence_supplied": _supplied(store, *_EVIDENCE),
    }


# Episode review


def _stream_view(stream: StreamDescriptor) -> View:
    """The descriptor with its timestamps counted instead of listed: there may be millions."""
    listed = stream.timestamps_ns
    return {
        **stream.model_dump(mode="json", exclude={"timestamps_ns"}),
        "listed_timestamp_count": None if listed is None else len(listed),
    }


def _group_view(item: EpisodeManifest | HumanVideoManifest) -> View:
    keys = extract_group_keys(item)
    return {
        **keys.model_dump(mode="json"),
        "effective_capture_session": keys.effective_capture_session,
    }


def build_episode_review_view(
    store: RoboticsEvidenceStore,
    *,
    episode_id: str | None = None,
    task_id: str | None = None,
    enabled_fn: EnabledFn | None = None,
) -> View:
    """Human videos are not episodes, so they are listed apart and only without ``episode_id``.

    Episodes are checked against the plan's sync limits, or the defaults without a plan.
    ``sync_limits_source`` says which.
    """
    _require_enabled(enabled_fn)
    limits = {} if store.plan is None else store.plan.timestamp_sync.model_dump()
    episodes = [
        {
            "manifest": {
                **item.model_dump(mode="json", exclude={"streams"}),
                "streams": [_stream_view(stream) for stream in item.streams],
            },
            "manifest_digest": item.canonical_digest(),
            "event_counts": dict(Counter(event.event_type for event in item.events)),
            "sync_report": check_episode_sync(item, **limits).model_dump(mode="json"),
            "group_keys": _group_view(item),
        }
        for item in store.episodes or ()
        if _matches(episode_id, item.episode_id) and _matches(task_id, item.task_id)
    ]
    videos = [
        {
            "manifest": {
                **item.model_dump(mode="json", exclude={"camera_streams"}),
                "camera_streams": [_stream_view(stream) for stream in item.camera_streams],
            },
            "manifest_digest": item.canonical_digest(),
            "group_keys": _group_view(item),
        }
        for item in store.human_videos or ()
        if episode_id is None and _matches(task_id, item.task_id)
    ]
    return {
        "filters": {"episode_id": episode_id, "task_id": task_id},
        "episode_count": len(episodes),
        "sync_limits_source": "default" if store.plan is None else "plan",
        "sync_failed_count": sum(not item["sync_report"]["passed"] for item in episodes),
        # Order and jitter were not checked for at least one stream of these episodes.
        "sync_timestamps_unchecked_count": sum(
            not item["sync_report"]["timestamps_checked"] for item in episodes
        ),
        # At least one stream of these episodes lists only some of its timestamps, or none.
        "sync_timestamps_incomplete_count": sum(
            not item["sync_report"]["timestamps_complete"] for item in episodes
        ),
        "episodes": episodes,
        "human_video_count": len(videos),
        "human_videos": videos,
        "evidence_supplied": _supplied(store, "episodes", "human_videos"),
    }


# Evaluation


def _eval_group(records: list[EpisodeEvalRecord]) -> View:
    level = records[0].level
    autonomous = sum(item.autonomous_success for item in records)
    assisted = sum(item.assisted_completion for item in records)
    return {
        "policy_digest": records[0].policy_digest,
        "level": level,
        "level_name": EVALUATION_LEVEL_NAMES[level],
        "claim_scope": supported_claim_scope(level).model_dump(mode="json"),
        "task_ids": sorted({item.task_id for item in records}),
        "site_ids": sorted({item.site_id for item in records}),
        "counts": {
            "episodes": len(records),
            # Offline replay runs no task, so a zero here would read as a failure.
            "autonomous_successes": autonomous if level else None,
            "assisted_completions": assisted if level else None,
            "not_completed": len(records) - autonomous - assisted if level else None,
            "interventions": sum(len(item.interventions) for item in records) if level else None,
            "safety_stops": sum(len(item.safety_stops) for item in records) if level else None,
        },
        "outcome": compute_outcome_metrics(records).model_dump(mode="json") if level else None,
        "latency": compute_latency_metrics(records).model_dump(mode="json"),
        "recovery": compute_recovery_metrics(records).model_dump(mode="json") if level else None,
    }


def build_eval_summary_view(
    store: RoboticsEvidenceStore,
    *,
    policy_digest: str | None = None,
    level: int | None = None,
    enabled_fn: EnabledFn | None = None,
) -> View:
    """One summary per policy and level. They are never pooled: the mix would describe neither."""
    _require_enabled(enabled_fn)
    if level is not None and (type(level) is not int or level not in EVALUATION_LEVEL_NAMES):
        raise RoboticsSurfaceRefused("evaluation_level_unknown", "level must be 0, 1, 2, 3 or 4")
    groups: dict[tuple[str, int], list[EpisodeEvalRecord]] = {}
    for record in store.eval_records or ():
        if _matches(policy_digest, record.policy_digest) and _matches(level, record.level):
            groups.setdefault((record.policy_digest, record.level), []).append(record)
    summaries = [_eval_group(groups[key]) for key in sorted(groups)]
    return {
        "filters": {"policy_digest": policy_digest, "level": level},
        "episode_count": sum(item["counts"]["episodes"] for item in summaries),
        "total_interventions": sum(item["counts"]["interventions"] or 0 for item in summaries),
        "total_safety_stops": sum(item["counts"]["safety_stops"] or 0 for item in summaries),
        "summaries": summaries,
        "evidence_supplied": _supplied(store, "eval_records"),
    }


# Paired comparisons


def _comparison(protocol: PairedABProtocol, pairs: tuple[PairedTrialResult, ...]) -> View:
    scheduled = {pair_id for pair_id, _ in protocol.interleaved_schedule}
    reported = {pair.pair_id for pair in pairs}
    issues = []
    if unscheduled := sorted(reported - scheduled):
        issues.append({"code": "pair_not_scheduled", "pair_ids": unscheduled})
    wrong = sorted(
        pair.pair_id
        for pair in pairs
        if (pair.record_a.policy_digest, pair.record_b.policy_digest)
        != (protocol.policy_a_digest, protocol.policy_b_digest)
    )
    if wrong:
        issues.append({"code": "policy_mismatch", "pair_ids": wrong})
    report = None
    if pairs and not issues:
        try:
            report = evaluate_paired_ab(list(pairs), cluster_axes=protocol.cluster_axes).model_dump(
                mode="json"
            )
        except ValueError as error:  # for example repeated pairs, or two evaluation levels
            issues.append({"code": "not_comparable", "message": str(error)})
    missing = sorted(scheduled - reported)
    return {
        "protocol_id": protocol.protocol_id,
        "policy_a_digest": protocol.policy_a_digest,
        "policy_b_digest": protocol.policy_b_digest,
        "cluster_axes": list(protocol.cluster_axes),
        "blind_operator": protocol.blind_operator,
        "sealed_protocol_sha256": protocol.sealed_protocol_sha256,
        "scheduled_pair_count": len(scheduled),
        "reported_pair_count": len(pairs),
        "missing_pair_ids": missing,
        "schedule_complete": not missing,
        "issues": issues,
        "report": report,
    }


def build_paired_comparisons_view(
    store: RoboticsEvidenceStore,
    *,
    protocol_id: str | None = None,
    enabled_fn: EnabledFn | None = None,
) -> View:
    """``report`` is None when there are no trials, or when they do not fit their protocol."""
    _require_enabled(enabled_fn)
    results = {item.protocol_id: item.pairs for item in store.paired_results or ()}
    comparisons = [
        _comparison(protocol, results.get(protocol.protocol_id, ()))
        for protocol in store.paired_protocols or ()
        if _matches(protocol_id, protocol.protocol_id)
    ]
    return {
        "filters": {"protocol_id": protocol_id},
        "difference_direction": "policy_b_minus_policy_a",
        "comparison_count": len(comparisons),
        "comparisons": comparisons,
        "evidence_supplied": _supplied(store, "paired_protocols", "paired_results"),
    }


# RL campaigns


def _lineage(label: AdvantageLabelArtifact, values: dict[str, ValueFunctionArtifact]) -> View:
    """``passed`` is None when the value function is missing. The snapshot holds no admission or
    holdout lists, so those two checks are reported as not made."""
    value = values.get(label.value_function_artifact_id)
    view: View = {
        "value_function_found": value is not None,
        "passed": None,
        "admission_checked": False,
        "holdout_checked": False,
        "issues": [],
    }
    if value is not None:
        report = validate_artifact_lineage(value, label, frozenset(label.episode_ids))
        view |= report.model_dump(mode="json")
    return view


def build_rl_campaigns_view(
    store: RoboticsEvidenceStore,
    *,
    campaign_id: str | None = None,
    enabled_fn: EnabledFn | None = None,
) -> View:
    """Artifacts and practice sessions do not name a campaign, so ``campaign_id`` filters only
    ``campaigns`` and the view does not guess which campaign the others belong to."""
    _require_enabled(enabled_fn)
    campaigns = []
    previous: dict[str, ExperienceCampaignSpec] = {}
    for spec in store.rl_campaigns or ():
        before = previous.get(spec.campaign_id)
        previous[spec.campaign_id] = spec
        if _matches(campaign_id, spec.campaign_id):
            check = None if before is None else check_reward_change_versioning(before, spec)
            campaigns.append(
                {
                    "spec": spec.model_dump(mode="json"),
                    "round_count": len(spec.rounds),
                    "reward_version_check": check and check.model_dump(mode="json"),
                }
            )
    values = {item.artifact_id: item for item in store.value_artifacts or ()}
    sessions = [
        {
            "session": item.model_dump(mode="json"),
            "import_report": validate_practice_session_import(item).model_dump(mode="json"),
            # Only the digest of the owner's signature is recorded.
            "owner_signature_verified": False,
        }
        for item in store.practice_sessions or ()
    ]
    return {
        "filters": {"campaign_id": campaign_id},
        "filter_applies_to": ["campaigns"],
        "campaign_count": len(campaigns),
        "campaigns": campaigns,
        "value_artifacts": [item.model_dump(mode="json") for item in values.values()],
        "advantage_artifacts": [
            {"artifact": item.model_dump(mode="json"), "lineage": _lineage(item, values)}
            for item in store.advantage_artifacts or ()
        ],
        "practice_sessions": sessions,
        "practice_import_failed_count": sum(
            not item["import_report"]["passed"] for item in sessions
        ),
        "evidence_supplied": _supplied(
            store, "rl_campaigns", "value_artifacts", "advantage_artifacts", "practice_sessions"
        ),
    }


# Safety incidents


def _event_incident(kind: str, start: EpisodeEvent | None, end: EpisodeEvent | None) -> View:
    first = start or end
    return {
        "kind": kind,
        "timestamp_ns": first.timestamp_ns,
        "end_timestamp_ns": end.timestamp_ns if end else None,
        "actor": first.actor,
        "reason": first.reason,
        # False when an intervention lacks its start or its end.
        "paired": None if kind == "safety_stop" else start is not None and end is not None,
    }


def _manifest_incidents(episode: EpisodeManifest) -> list[View]:
    found = []
    open_start: EpisodeEvent | None = None
    for event in sorted(episode.events, key=lambda item: item.timestamp_ns):
        if event.event_type == "safety_stop":
            found.append(_event_incident("safety_stop", event, None))
        elif event.event_type == "intervention_start":
            if open_start is not None:
                found.append(_event_incident("intervention", open_start, None))
            open_start = event
        elif event.event_type == "intervention_end":
            found.append(_event_incident("intervention", open_start, event))
            open_start = None
    if open_start is not None:
        found.append(_event_incident("intervention", open_start, None))
    return found


def _record_incidents(record: EpisodeEvalRecord) -> list[View]:
    return [
        {
            "kind": "intervention",
            "incident_id": item.intervention_id,
            "timestamp_ns": item.start_timestamp_ns,
            "end_timestamp_ns": item.end_timestamp_ns,
            "actor": item.operator_id,
            "reason": item.reason,
            "recovery_outcome": item.recovery_outcome,
        }
        for item in record.interventions
    ] + [
        {
            "kind": "safety_stop",
            "incident_id": item.stop_id,
            "timestamp_ns": item.timestamp_ns,
            "trigger_source": item.trigger_source,
            "severity": item.severity,
            "cleared": item.cleared_by is not None,
            "cleared_by": item.cleared_by,
            "cleared_at_ns": item.cleared_at_ns,
        }
        for item in record.safety_stops
    ]


def _all_eval_records(store: RoboticsEvidenceStore) -> list[EpisodeEvalRecord]:
    """Evaluation records, plus those that only a paired trial holds. A copy counts once; two
    records that disagree about one episode are both kept."""
    paired = (
        record
        for result in store.paired_results or ()
        for pair in result.pairs
        for record in (pair.record_a, pair.record_b)
    )
    return list(dict.fromkeys([*(store.eval_records or ()), *paired]))


def build_safety_incidents_view(
    store: RoboticsEvidenceStore,
    *,
    site_id: str | None = None,
    cell_id: str | None = None,
    enabled_fn: EnabledFn | None = None,
) -> View:
    """Incidents in order of their declared timestamps, which are not converted between clocks.

    An episode manifest and an evaluation record may both report one physical event. They share
    no incident id, so both entries are kept, and counts are given per source and never added.
    An evaluation record names no cell: it is taken from the manifest of the same episode, and
    ``unknown_cell_excluded_count`` says how many entries a cell filter left out without one.
    """
    _require_enabled(enabled_fn)
    cells = {item.episode_id: item.cell_id for item in store.episodes or ()}
    entries: list[View] = []
    for episode in store.episodes or ():
        where = {
            "source": "episode_manifest",
            "episode_id": episode.episode_id,
            "site_id": episode.site_id,
            "cell_id": episode.cell_id,
        }
        entries += [{**where, **item} for item in _manifest_incidents(episode)]
    for record in _all_eval_records(store):
        where = {
            "source": "eval_record",
            "episode_id": record.episode_id,
            "site_id": record.site_id,
            "cell_id": cells.get(record.episode_id),
            "policy_digest": record.policy_digest,
            "level": record.level,
        }
        entries += [{**where, **item} for item in _record_incidents(record)]
    at_site = [item for item in entries if _matches(site_id, item["site_id"])]
    incidents = sorted(
        (item for item in at_site if _matches(cell_id, item["cell_id"])),
        key=lambda item: (item["timestamp_ns"], item["episode_id"], item["source"], item["kind"]),
    )
    tally = Counter((item["source"], item["kind"]) for item in incidents)
    return {
        "filters": {"site_id": site_id, "cell_id": cell_id},
        "timestamp_basis": "as_declared",
        "counts_by_source": {
            source: {
                "interventions": tally[source, "intervention"],
                "safety_stops": tally[source, "safety_stop"],
            }
            for source in ("episode_manifest", "eval_record")
        },
        "unknown_cell_excluded_count": 0
        if cell_id is None
        else sum(item["cell_id"] is None for item in at_site),
        "incidents": incidents,
        # Sessions report counts without times, so they cannot take a place in the log.
        "practice_session_counts": [
            {
                "session_id": item.session_id,
                "site_id": item.envelope.site_id,
                "cell_id": item.envelope.cell_id,
                "interventions": item.intervention_count,
                "safety_stops": item.safety_stop_count,
            }
            for item in store.practice_sessions or ()
            if _matches(site_id, item.envelope.site_id) and _matches(cell_id, item.envelope.cell_id)
        ],
        "evidence_supplied": _supplied(
            store, "episodes", "eval_records", "paired_results", "practice_sessions"
        ),
    }


def build_view(
    name: str,
    store: RoboticsEvidenceStore,
    query: dict[str, Any] | None = None,
    enabled_fn: EnabledFn | None = None,
) -> View:
    """The view of the surface called ``name``, for ``api`` and ``cli``. Evidence that validates
    but cannot be computed, or sent as JSON, is a coded refusal, never an unhandled error."""
    try:
        if name == "module-status":
            view = build_module_status_view(enabled_fn, store=store)
        else:
            view = _BUILDERS[name](store, **(query or {}), enabled_fn=enabled_fn)
        # A response is rendered outside this function, too late for a coded refusal. So check
        # here that it can be: strict JSON in UTF-8, as the routes send it.
        json.dumps(view, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return view
    except RoboticsSurfaceRefused:
        raise
    except (ArithmeticError, ValueError) as error:
        raise RoboticsSurfaceRefused(
            EVIDENCE_NOT_COMPUTABLE, f"{name} could not be computed ({type(error).__name__})"
        ) from error


_BUILDERS = {
    "episode-review": build_episode_review_view,
    "eval-summary": build_eval_summary_view,
    "paired-comparisons": build_paired_comparisons_view,
    "rl-campaigns": build_rl_campaigns_view,
    "safety-incidents": build_safety_incidents_view,
}

__all__ = [
    "PairedResultSet",
    "RoboticsEvidenceStore",
    "build_episode_review_view",
    "build_eval_summary_view",
    "build_module_status_view",
    "build_paired_comparisons_view",
    "build_rl_campaigns_view",
    "build_safety_incidents_view",
    "build_view",
]
