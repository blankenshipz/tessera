"""Experience admission, failure visibility, replay claims and holdout lineage contracts."""

import copy
import hashlib
import itertools
import json
import random
import shutil
import sqlite3
import sys
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace

import pytest
from campaign_fixture import Env
from synthetic_module_fixture import insert_locked_synthetic_plan, synthetic
from test_campaign_holdout import _labels, _spec

from tessera_control import artifact_lineage, campaign_holdout
from tessera_control import campaign_provider_worker as worker
from tessera_control import campaign_providers as providers
from tessera_control.artifact_lineage import ArtifactLineageStore
from tessera_control.campaign_store import CampaignStore
from tessera_control.experience_batches import (
    DIGITAL_ORIGINS,
    AdmissionEntry,
    ConsumerKind,
    ContaminationDirection,
    EvidenceStatus,
    ExperienceBatch,
    ExperienceBatchError,
    ExperienceOrigin,
    ExperienceRecord,
    FailureCluster,
    LineageEdge,
    LineageGraph,
    LineagePath,
    LineageRelation,
    LineageSubject,
    RecordDataClass,
    ReplayLevel,
    ReviewerStatus,
    admit_experience_batch,
    check_holdout_contamination,
    evaluate_experience_batch,
)
from tessera_control.plan_seals import PlanSealRefused
from tessera_control.research_modules import register_module, reset_modules
from tessera_control.store import _connect

NON_DIGITAL_ORIGINS = sorted(set(ExperienceOrigin) - DIGITAL_ORIGINS)


def digest(name):
    return hashlib.sha256(name.encode()).hexdigest()


HOLDOUT = digest("holdout")
POLICY = digest("policy")
LOG = digest("log")


def make_record(record_id="r1", **changes):
    values = {
        "record_id": record_id,
        "artifact_digest": digest(f"artifact-{record_id}"),
        "source_id": "source-1",
        "generator_or_policy_digest": POLICY,
        "origin": ExperienceOrigin.SIMULATED,
        "outcome_labels": {"success": True},
        "is_failure": False,
        "replay_level": ReplayLevel.DETERMINISTIC,
        "data_class": RecordDataClass.PRIVATE_DERIVED,
        "evidence_status": EvidenceStatus.VALID,
    }
    return ExperienceRecord(**{**values, **changes})


def make_batch(*records, admissions=None, **changes):
    values = {
        "batch_id": "batch-1",
        "consumer_attempt_id": "attempt-1",
        "consumer_kind": ConsumerKind.TRAINING,
        "records": records,
        "admissions": tuple(AdmissionEntry(record.record_id, True) for record in records)
        if admissions is None
        else admissions,
        "failure_clusters": (),
        "replay_level": ReplayLevel.NOT_REPLAYABLE,
    }
    return ExperienceBatch(**{**values, **changes})


def make_cluster(*members, **changes):
    values = {
        "cluster_id": "cluster-1",
        "method_digest": digest("clustering"),
        "summary": "Gripper slipped before contact.",
        "member_record_ids": members,
        "reviewer_status": ReviewerStatus.PENDING,
        "failure_category": "grasp",
    }
    return FailureCluster(**{**values, **changes})


def edge(child, parent, relation=LineageRelation.DERIVED_FROM):
    return LineageEdge(child, parent, relation)


def chain(start, hops, end=HOLDOUT, relations=(LineageRelation.DERIVED_FROM,)):
    """Connect start to end through exactly ``hops`` edges, cycling the relations."""
    nodes = [start, *(digest(f"hop-{i}") for i in range(1, hops)), end]
    return tuple(
        edge(child, parent, relations[i % len(relations)])
        for i, (child, parent) in enumerate(zip(nodes, nodes[1:], strict=False))
    )


def admit(batch, edges=(), holdouts=(HOLDOUT,)):
    """Evaluate supplied evidence; the stored-evidence tests are at the end of the file."""
    return evaluate_experience_batch(batch, LineageGraph(tuple(edges)), holdouts)


# --- Holdout contamination -----------------------------------------------------------


@pytest.mark.parametrize("subject", list(LineageSubject))
def test_direct_match_is_zero_hop_contamination(subject):
    field = {
        LineageSubject.ARTIFACT: "artifact_digest",
        LineageSubject.GENERATOR_OR_POLICY: "generator_or_policy_digest",
        LineageSubject.ARCHIVED_LOG: "archived_log_digest",
    }[subject]
    result = admit(make_batch(make_record(**{field: HOLDOUT})))
    assert not result.accepted
    assert result.reason_codes == ("holdout_contamination",)
    (violation,) = result.contamination.violations
    assert (violation.record_id, violation.subject) == ("r1", subject)
    assert (violation.holdout_digest, violation.hop_count) == (HOLDOUT, 0)


@pytest.mark.parametrize("relation", list(LineageRelation))
@pytest.mark.parametrize("hops", [1, 2, 5, 10])
def test_ancestor_chain_is_found_through_every_relation(hops, relation):
    record = make_record()
    edges = chain(record.artifact_digest, hops, relations=(relation,))
    result = admit(make_batch(record), edges)
    assert not result.accepted
    (violation,) = result.contamination.violations
    assert violation.subject is LineageSubject.ARTIFACT
    assert violation.hop_count == hops
    assert violation.path.digests[0] == record.artifact_digest
    assert violation.path.digests[-1] == HOLDOUT
    assert violation.path.relations == (relation,) * hops


def test_mixed_relation_chain_is_found_regardless_of_edge_order():
    record = make_record()
    relations = tuple(LineageRelation)
    edges = list(chain(record.artifact_digest, 10, relations=relations))
    random.Random(3).shuffle(edges)
    (violation,) = admit(make_batch(record), edges).contamination.violations
    assert violation.path.relations == tuple(relations[i % 4] for i in range(10))


@pytest.mark.parametrize(
    ("subject", "start"),
    [(LineageSubject.GENERATOR_OR_POLICY, POLICY), (LineageSubject.ARCHIVED_LOG, LOG)],
)
@pytest.mark.parametrize("hops", [1, 3])
def test_ancestry_is_checked_from_policy_and_log_digests(subject, start, hops):
    record = make_record(archived_log_digest=LOG)
    (violation,) = admit(make_batch(record), chain(start, hops)).contamination.violations
    assert violation.subject is subject
    assert violation.hop_count == hops


def test_very_long_chain_does_not_depend_on_recursion():
    record = make_record()
    (violation,) = admit(
        make_batch(record), chain(record.artifact_digest, 5000)
    ).contamination.violations
    assert violation.hop_count == 5000


def test_diamond_reports_one_shortest_witness_independent_of_order():
    record = make_record()
    start = record.artifact_digest
    left, right, detour = digest("left"), digest("right"), digest("detour")
    edges = [
        edge(start, left),
        edge(start, right),
        edge(left, HOLDOUT),
        edge(right, detour),
        edge(detour, HOLDOUT),
        edge(right, HOLDOUT),
    ]
    witnesses = set()
    for seed in range(10):
        random.Random(seed).shuffle(edges)
        (violation,) = admit(make_batch(record), edges).contamination.violations
        assert violation.hop_count == 2
        witnesses.add(violation.path)
    assert len(witnesses) == 1


def test_stacked_diamonds_do_not_multiply_the_walk():
    record = make_record()
    current, edges = record.artifact_digest, []
    for level in range(60):  # 2**60 distinct paths, but only 180 nodes.
        left, right, joined = (digest(f"{side}-{level}") for side in ("left", "right", "join"))
        edges += [edge(current, left), edge(current, right)]
        edges += [edge(left, joined), edge(right, joined)]
        current = joined
    edges.append(edge(current, HOLDOUT))
    (violation,) = admit(make_batch(record), edges).contamination.violations
    assert violation.hop_count == 121


@pytest.mark.parametrize("contaminated", [False, True])
def test_cycles_terminate_with_the_correct_verdict(contaminated):
    record = make_record()
    start, middle = record.artifact_digest, digest("middle")
    edges = [edge(start, start), edge(start, middle), edge(middle, start), edge(middle, middle)]
    if contaminated:
        edges.append(edge(middle, HOLDOUT))
    result = admit(make_batch(record), edges)
    assert result.accepted is not contaminated
    assert [v.hop_count for v in result.contamination.violations] == [2] * contaminated


def test_holdout_inside_a_cycle_is_reported_once_per_direction():
    record = make_record()
    edges = [edge(record.artifact_digest, HOLDOUT), edge(HOLDOUT, record.artifact_digest)]
    violations = admit(make_batch(record), edges).contamination.violations
    assert [violation.direction for violation in violations] == list(ContaminationDirection)


def test_random_cyclic_graphs_match_reachability_by_transitive_closure():
    rng = random.Random(11)
    nodes = [digest(f"node-{i}") for i in range(8)]
    verdicts = set()
    for _ in range(200):
        pairs = {(rng.choice(nodes), rng.choice(nodes)) for _ in range(rng.randrange(14))}
        reachable = {(node, node) for node in nodes} | pairs
        for via in nodes:
            for child in nodes:
                for parent in nodes:
                    if (child, via) in reachable and (via, parent) in reachable:
                        reachable.add((child, parent))
        relations = list(LineageRelation)
        graph = LineageGraph(tuple(edge(c, p, rng.choice(relations)) for c, p in pairs))
        targets = set(nodes[5:])
        found = {path.digests[-1] for path in graph.paths_to(nodes[0], targets)}
        assert found == {target for target in targets if (nodes[0], target) in reachable}
        verdicts.add(bool(found))
    assert verdicts == {True, False}


def test_siblings_with_a_shared_parent_or_generator_are_clean():
    record = make_record()
    shared = digest("shared-parent")
    edges = [
        edge(record.artifact_digest, shared),
        edge(HOLDOUT, shared),
        edge(HOLDOUT, POLICY),
    ]
    assert admit(make_batch(record), edges).accepted


@pytest.mark.parametrize("relation", list(LineageRelation))
@pytest.mark.parametrize("hops", [1, 3])
@pytest.mark.parametrize("subject", [LineageSubject.ARTIFACT, LineageSubject.ARCHIVED_LOG])
@pytest.mark.parametrize(
    "consumer",
    [{}, {"consumer_kind": "recalibration", "oracle_version_produced": "oracle-2"}],
    ids=["training", "recalibration"],
)
def test_holdout_descended_from_an_admitted_record_is_refused(consumer, subject, hops, relation):
    record = make_record(archived_log_digest=LOG)
    ancestor = LOG if subject is LineageSubject.ARCHIVED_LOG else record.artifact_digest
    edges = chain(HOLDOUT, hops, end=ancestor, relations=(relation,))
    result = admit(make_batch(record, **consumer), edges)
    assert result.reason_codes == ("holdout_descends_from_admitted",)
    (violation,) = result.contamination.violations
    assert violation.direction is ContaminationDirection.HOLDOUT_DESCENDS_FROM_RECORD
    assert (violation.record_id, violation.subject) == ("r1", subject)
    assert (violation.holdout_digest, violation.hop_count) == (HOLDOUT, hops)
    assert (violation.path.digests[0], violation.path.digests[-1]) == (HOLDOUT, ancestor)


def test_reverse_leak_names_every_admitted_record_and_ignores_excluded_ones():
    records = tuple(make_record(name, artifact_digest=digest("same")) for name in ("a", "b", "c"))
    entries = (AdmissionEntry("a", True), AdmissionEntry("b", True), AdmissionEntry("c", False))
    result = admit(make_batch(*records, admissions=entries), [edge(HOLDOUT, digest("same"))])
    assert [refusal.subject_id for refusal in result.refusals] == ["a", "b"]


def test_admission_names_the_exact_lineage_and_holdouts_checked():
    batch, other = make_batch(make_record()), digest("other-holdout")
    edges = (edge(POLICY, digest("p1")), edge(POLICY, digest("p2")))
    result = admit(batch, edges, holdouts=[HOLDOUT, other])
    report = result.contamination
    assert result.lineage_graph_digest == report.lineage_graph_digest
    assert result.lineage_graph_digest == LineageGraph(edges).graph_digest()
    assert result.sealed_holdout_digests_digest == report.sealed_holdout_digests_digest

    def inputs(result):
        return result.lineage_graph_digest, result.sealed_holdout_digests_digest

    same = admit(batch, (*edges[::-1], edges[0]), holdouts=[other, HOLDOUT, other])
    assert inputs(same) == inputs(result)
    fewer_edges = admit(batch, edges[:1], holdouts=[HOLDOUT, other])
    assert fewer_edges.lineage_graph_digest != result.lineage_graph_digest
    relabeled = (edge(POLICY, digest("p1"), "labels_from"), edges[1])
    assert LineageGraph(relabeled).graph_digest() != result.lineage_graph_digest
    fewer_holdouts = admit(batch, edges, holdouts=[HOLDOUT])
    assert fewer_holdouts.sealed_holdout_digests_digest != result.sealed_holdout_digests_digest


def test_every_holdout_record_and_subject_is_reported():
    other = digest("other-holdout")
    first, second = make_record("r1"), make_record("r2")
    edges = [
        edge(first.artifact_digest, HOLDOUT),
        edge(HOLDOUT, other),
        edge(POLICY, other),
    ]
    report = check_holdout_contamination(
        make_batch(first, second), LineageGraph(tuple(edges)), [HOLDOUT, other]
    )
    artifact, policy = LineageSubject.ARTIFACT, LineageSubject.GENERATOR_OR_POLICY
    assert {(v.record_id, v.subject, v.holdout_digest, v.hop_count) for v in report.violations} == {
        ("r1", artifact, HOLDOUT, 1),
        ("r1", artifact, other, 2),
        ("r1", policy, other, 1),
        ("r2", policy, other, 1),
    }
    assert (report.admitted_records_checked, report.sealed_holdouts_checked) == (2, 2)


def test_excluded_contaminated_record_does_not_taint_the_batch():
    clean, tainted = make_record("clean"), make_record("tainted")
    entries = (AdmissionEntry("clean", True), AdmissionEntry("tainted", False, "holdout_overlap"))
    batch = make_batch(clean, tainted, admissions=entries)
    result = admit(batch, [edge(tainted.artifact_digest, HOLDOUT)])
    assert result.accepted
    assert result.contamination.admitted_records_checked == 1


@pytest.mark.parametrize("field", ["artifact_digest", "archived_log_digest"])
def test_a_record_that_is_the_holdout_cannot_appear_even_when_excluded(field):
    records = (make_record("clean"), make_record("bad", data_class="public", **{field: HOLDOUT}))
    entries = (AdmissionEntry("clean", True), AdmissionEntry("bad", False, "holdout_overlap"))
    result = admit(make_batch(*records, admissions=entries))
    assert [(r.code, r.subject_id) for r in result.refusals] == [("sealed_record", "bad")]


@pytest.mark.parametrize("relation", ["copied_from", "", None, "DERIVED_FROM"])
def test_unknown_lineage_relation_is_rejected(relation):
    with pytest.raises(ExperienceBatchError) as error:
        LineageEdge(POLICY, HOLDOUT, relation)
    assert error.value.code == "invalid_choice"


@pytest.mark.parametrize("bad", ["F" * 64, "f" * 63, "sha256:" + "f" * 64, None, "f" * 64 + "\n"])
def test_alternate_digest_spellings_cannot_hide_a_match(bad):
    for build in (
        lambda: edge(bad, HOLDOUT),
        lambda: edge(POLICY, bad),
        lambda: make_record(artifact_digest=bad),
        lambda: make_record(generator_or_policy_digest=bad),
        lambda: admit(make_batch(make_record()), holdouts=[bad]),
    ):
        with pytest.raises(ExperienceBatchError) as error:
            build()
        assert error.value.code == "invalid_digest"


def test_lineage_path_needs_one_relation_per_step():
    with pytest.raises(ExperienceBatchError) as error:
        LineagePath((POLICY, HOLDOUT))
    assert error.value.code == "invalid_lineage_path"


# --- Failure accounting --------------------------------------------------------------


def test_clean_batch_is_admitted_with_accurate_failure_counts():
    records = (
        make_record("ok"),
        make_record("ok-excluded"),
        make_record("fail-kept", is_failure=True),
        make_record("fail-corrupt-1", is_failure=True),
        make_record("fail-corrupt-2", is_failure=True),
        make_record("fail-duplicate", is_failure=True),
    )
    entries = (
        AdmissionEntry("ok", True),
        AdmissionEntry("ok-excluded", False),
        AdmissionEntry("fail-kept", True),
        AdmissionEntry("fail-corrupt-1", False, "sensor_corrupt"),
        AdmissionEntry("fail-corrupt-2", False, "sensor_corrupt"),
        AdmissionEntry("fail-duplicate", False, "duplicate"),
    )
    batch = make_batch(*records, admissions=entries)
    result = admit(batch, [edge(POLICY, digest("clean-parent"))])
    result.raise_for_refusal()
    assert result.accepted and not result.contamination.contaminated
    assert (result.total_records, result.admitted_records) == (6, 2)
    assert (result.total_failures, result.admitted_failures, result.excluded_failures) == (4, 1, 3)
    assert result.excluded_failure_reasons == (("duplicate", 1), ("sensor_corrupt", 2))
    assert result.batch_digest == batch.batch_digest()


def test_excluding_a_failure_without_a_reason_is_refused_but_still_counted():
    records = (make_record("ok"), make_record("failed", is_failure=True))
    entries = (AdmissionEntry("ok", True), AdmissionEntry("failed", False))
    result = admit(make_batch(*records, admissions=entries))
    assert result.reason_codes == ("failure_exclusion_reason_required",)
    assert result.refusals[0].subject_id == "failed"
    assert (result.total_failures, result.excluded_failures) == (1, 1)
    with pytest.raises(ExperienceBatchError) as error:
        result.raise_for_refusal()
    assert error.value.reason_codes == ("failure_exclusion_reason_required",)

    explained = (entries[0], AdmissionEntry("failed", False, "sensor_corrupt"))
    assert admit(make_batch(*records, admissions=explained)).accepted


def test_omitting_a_failures_admission_is_refused_and_counted_as_excluded():
    records = (make_record("ok"), make_record("failed", is_failure=True))
    result = admit(make_batch(*records, admissions=(AdmissionEntry("ok", True),)))
    assert result.reason_codes == ("missing_admission",)
    assert (result.admitted_failures, result.excluded_failures) == (0, 1)


def test_failure_counts_are_conserved_for_random_decisions():
    rng = random.Random(5)
    for _ in range(100):
        records = [make_record("anchor")] + [
            make_record(f"r{i}", is_failure=rng.random() < 0.5) for i in range(12)
        ]
        entries = [AdmissionEntry("anchor", True)]
        for record in records[1:]:
            admitted = rng.random() < 0.5
            reason = None if admitted else rng.choice(["corrupt", "duplicate"])
            entries.append(AdmissionEntry(record.record_id, admitted, reason))
        result = admit(make_batch(*records, admissions=tuple(entries)))
        assert result.accepted
        assert result.total_failures == sum(record.is_failure for record in records)
        assert result.total_failures == result.admitted_failures + result.excluded_failures
        assert result.excluded_failures == sum(n for _, n in result.excluded_failure_reasons)


@pytest.mark.parametrize("reason", ["", "Bad Reason", "UPPER", "1st", "x" * 101, 5])
def test_exclusion_reason_must_be_a_code(reason):
    with pytest.raises(ExperienceBatchError) as error:
        AdmissionEntry("r1", False, reason)
    assert error.value.code == "invalid_exclusion_reason"


def test_admitted_record_cannot_have_an_exclusion_reason():
    with pytest.raises(ExperienceBatchError) as error:
        AdmissionEntry("r1", True, "duplicate")
    assert error.value.code == "invalid_exclusion_reason"


@pytest.mark.parametrize(
    ("records", "entries", "code"),
    [
        (("r1", "r1"), (("r1", True),), "duplicate_record_id"),
        (("r1",), (("r1", True), ("r1", False)), "duplicate_admission"),
        (("r1",), (("r1", True), ("ghost", True)), "unknown_admission_record"),
        (("r1",), (("r1", False),), "no_admitted_records"),
        ((), (), "no_admitted_records"),
    ],
)
def test_records_need_exactly_one_known_decision(records, entries, code):
    batch = make_batch(
        *(make_record(name) for name in records),
        admissions=tuple(AdmissionEntry(*entry) for entry in entries),
    )
    assert admit(batch).reason_codes == (code,)


def test_batch_digest_ignores_order_and_tracks_contents():
    records = (make_record("r1"), make_record("r2"))
    batch = make_batch(*records)
    reordered = replace(batch, records=records[::-1], admissions=tuple(reversed(batch.admissions)))
    assert reordered.batch_digest() == batch.batch_digest()
    for changes in (
        {"batch_id": "batch-2"},
        {"consumer_attempt_id": "attempt-2"},
        {"consumer_kind": "recalibration"},
        {"replay_level": "statistical"},
        {"oracle_version_produced": "oracle-2"},
        {"records": (records[0], make_record("r2", outcome_labels={"success": False}))},
        {"admissions": (batch.admissions[0], AdmissionEntry("r2", False))},
    ):
        assert replace(batch, **changes).batch_digest() != batch.batch_digest()


# --- Replay claims -------------------------------------------------------------------


def test_only_simulated_and_computed_origins_are_digital():
    assert DIGITAL_ORIGINS == {ExperienceOrigin.SIMULATED, ExperienceOrigin.COMPUTED}


@pytest.mark.parametrize("origin", NON_DIGITAL_ORIGINS)
def test_non_digital_record_cannot_claim_deterministic_replay(origin):
    with pytest.raises(ExperienceBatchError) as error:
        make_record(origin=origin, archived_log_digest=LOG)
    assert error.value.code == "physical_record_labeled_deterministic"


@pytest.mark.parametrize("origin", NON_DIGITAL_ORIGINS)
def test_non_digital_verified_bytes_require_an_archived_log(origin):
    with pytest.raises(ExperienceBatchError) as error:
        make_record(origin=origin, replay_level="bytes_verified")
    assert error.value.code == "archived_log_required"
    logged = make_record(origin=origin, replay_level="bytes_verified", archived_log_digest=LOG)
    assert admit(make_batch(logged, replay_level="bytes_verified")).accepted
    for level in ("statistical", "not_replayable"):
        assert make_record(origin=origin, replay_level=level).replay_level == level


@pytest.mark.parametrize("origin", sorted(DIGITAL_ORIGINS))
@pytest.mark.parametrize("level", list(ReplayLevel))
def test_digital_records_may_claim_any_level(origin, level):
    assert make_record(origin=origin, replay_level=level).replay_level is level


def test_deterministic_batch_cannot_admit_archived_physical_records():
    trial = make_record(
        "trial", origin="physical_trial", replay_level="bytes_verified", archived_log_digest=LOG
    )
    result = admit(make_batch(trial, make_record("sim"), replay_level="deterministic"))
    assert result.reason_codes == ("physical_record_labeled_deterministic",)
    assert [refusal.subject_id for refusal in result.refusals] == ["trial"]


def test_batch_cannot_claim_more_than_its_weakest_admitted_record():
    strongest_first = ["bytes_verified", "deterministic", "statistical", "not_replayable"]
    for claimed_rank, claimed in enumerate(strongest_first):
        for actual_rank, actual in enumerate(strongest_first):
            batch = make_batch(make_record(replay_level=actual), replay_level=claimed)
            overstated = claimed_rank < actual_rank
            assert admit(batch).reason_codes == ("replay_level_overstated",) * overstated


def test_excluded_record_does_not_limit_the_batch_replay_level():
    records = (make_record("sim"), make_record("weak", replay_level="not_replayable"))
    entries = (AdmissionEntry("sim", True), AdmissionEntry("weak", False))
    assert admit(make_batch(*records, admissions=entries, replay_level="deterministic")).accepted


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"origin": "imagined"}, "invalid_choice"),
        ({"replay_level": "exact"}, "invalid_choice"),
        ({"is_failure": 1}, "invalid_boolean"),
        ({"outcome_labels": {"score": float("nan")}}, "invalid_outcome_labels"),
        ({"outcome_labels": {"score": [1]}}, "invalid_outcome_labels"),
        ({"outcome_labels": {"score": 10**4300}}, "invalid_outcome_labels"),
        ({"outcome_labels": {"score": -(10**4300)}}, "invalid_outcome_labels"),
        ({"outcome_labels": [("score", 1)]}, "invalid_outcome_labels"),
        ({"data_class": "secret"}, "invalid_choice"),
        ({"evidence_status": "revoked"}, "invalid_choice"),
    ],
    ids=[
        "origin",
        "replay",
        "failure",
        "nan",
        "list",
        "huge",
        "negative-huge",
        "not-mapping",
        "data-class",
        "evidence",
    ],
)
def test_malformed_record_is_rejected(changes, code):
    with pytest.raises(ExperienceBatchError) as error:
        make_record(**changes)
    assert error.value.code == code


def test_largest_integer_label_can_be_digested():
    assert make_batch(make_record(outcome_labels={"n": 10**4300 - 1})).batch_digest()


def test_digest_failure_is_typed_when_python_has_a_lower_digit_limit():
    batch = make_batch(make_record(outcome_labels={"n": 10**1000}))
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(640)
    try:
        with pytest.raises(ExperienceBatchError) as error:
            batch.batch_digest()
    finally:
        sys.set_int_max_str_digits(previous)
    assert error.value.code == "invalid_canonical_value"


def test_negative_zero_label_has_the_same_digest_as_zero():
    negative, positive = (
        make_batch(make_record(outcome_labels={"score": zero})) for zero in (-0.0, 0.0)
    )
    assert negative.batch_digest() == positive.batch_digest()


# --- Failure clusters ----------------------------------------------------------------


def test_consistent_failure_cluster_is_admitted():
    records = tuple(
        make_record(name, is_failure=True, failure_cluster_id="cluster-1") for name in ("r1", "r2")
    )
    batch = make_batch(*records, failure_clusters=(make_cluster("r1", "r2"),))
    assert admit(batch).accepted


@pytest.mark.parametrize(
    ("members", "changes", "code"),
    [
        ((), {}, "invalid_cluster_members"),
        (("r1", "r1"), {}, "invalid_cluster_members"),
        (("r1",), {"member_record_ids": ["r1"]}, "invalid_type"),
        (("r1",), {"method_digest": "unpinned"}, "invalid_digest"),
        (("r1",), {"reviewer_status": "approved"}, "invalid_choice"),
        (("r1",), {"summary": ""}, "invalid_text"),
        (("r1",), {"failure_category": " "}, "invalid_text"),
    ],
)
def test_malformed_cluster_is_rejected(members, changes, code):
    with pytest.raises(ExperienceBatchError) as error:
        make_cluster(*members, **changes)
    assert error.value.code == code


def test_successful_record_cannot_join_a_failure_cluster():
    with pytest.raises(ExperienceBatchError) as error:
        make_record(failure_cluster_id="cluster-1")
    assert error.value.code == "cluster_member_not_failure"


@pytest.mark.parametrize(
    ("record_cluster", "clusters", "code"),
    [
        ("cluster-1", (), "unknown_failure_cluster"),
        ("cluster-1", (make_cluster("r1", "ghost"),), "cluster_member_missing"),
        (None, (make_cluster("r1"),), "cluster_membership_mismatch"),
        ("cluster-1", (make_cluster("r1"), make_cluster("r1")), "duplicate_cluster_id"),
    ],
)
def test_cluster_and_record_membership_must_agree(record_cluster, clusters, code):
    record = make_record(is_failure=True, failure_cluster_id=record_cluster)
    assert admit(make_batch(record, failure_clusters=clusters)).reason_codes == (code,)


def test_record_missing_from_the_cluster_it_names_is_refused():
    records = tuple(
        make_record(name, is_failure=True, failure_cluster_id="cluster-1") for name in ("r1", "r2")
    )
    result = admit(make_batch(*records, failure_clusters=(make_cluster("r1"),)))
    assert [(r.code, r.subject_id) for r in result.refusals] == [
        ("cluster_membership_mismatch", "r2")
    ]


# --- Recalibration -------------------------------------------------------------------


def test_recalibration_adds_a_version_without_changing_earlier_scores():
    record = make_record(oracle_version="oracle-1")
    before = record.to_payload()
    batch = make_batch(record, consumer_kind="recalibration", oracle_version_produced="oracle-2")
    assert admit(batch).accepted
    assert record.to_payload() == before
    assert batch.records[0].oracle_version == "oracle-1"
    with pytest.raises(FrozenInstanceError):
        record.oracle_version = "oracle-2"
    with pytest.raises(FrozenInstanceError):
        batch.oracle_version_produced = "oracle-3"
    with pytest.raises(TypeError):
        record.outcome_labels["success"] = False


def test_recalibration_cannot_reuse_a_version_even_from_an_excluded_record():
    records = (
        make_record("new", oracle_version="oracle-2"),
        make_record("old", oracle_version="oracle-1"),
    )
    entries = (AdmissionEntry("new", True), AdmissionEntry("old", False))
    batch = make_batch(
        *records,
        admissions=entries,
        consumer_kind="recalibration",
        oracle_version_produced="oracle-1",
    )
    assert admit(batch).reason_codes == ("oracle_version_reused",)


def test_recalibration_must_name_the_version_it_produces():
    unnamed = make_batch(make_record(), consumer_kind="recalibration")
    result = admit(unnamed)
    assert result.reason_codes == ("oracle_version_required",)
    with pytest.raises(ExperienceBatchError, match="oracle_version_required"):
        result.raise_for_refusal()
    with pytest.raises(ExperienceBatchError) as error:
        replace(unnamed, oracle_version_produced="")
    assert error.value.code == "invalid_text"
    assert admit(make_batch(make_record())).accepted


def test_training_cannot_produce_an_oracle_version():
    batch = make_batch(make_record(), oracle_version_produced="oracle-2")
    assert admit(batch).reason_codes == ("oracle_version_not_applicable",)


def test_source_labels_are_copied_into_the_record():
    labels = {"success": True}
    record = make_record(outcome_labels=labels)
    labels["success"] = False
    assert record.outcome_labels["success"] is True


# --- Canonical form ------------------------------------------------------------------


def test_golden_digests():
    """Pinned values: a change here changes the identity of every batch."""
    batch = make_batch(
        make_record("r2", outcome_labels={"score": 1e-07, "steps": 3, "note": "0.5"}),
        make_record("r1", is_failure=True, failure_cluster_id="cluster-1"),
        failure_clusters=(make_cluster("r1"),),
    )
    assert batch.batch_digest() == (
        "600a9fb97d8ac890d75ac672db5c637320ef5b7e8df6e9d29aa2b6ae8293bf01"
    )
    graph = LineageGraph((edge(POLICY, HOLDOUT),))
    assert graph.graph_digest() == (
        "2ee5627efcab71a0c31b0eb93322d58d41d4bc3b93359349368d6e7cc4b4062c"
    )


def test_equal_numeric_labels_share_a_digest_and_other_types_do_not():
    def labelled(value):
        return make_batch(make_record(outcome_labels={"score": value})).batch_digest()

    assert labelled(1) == labelled(1.0)
    assert len({labelled(value) for value in (1, "1", True, None, 1.5, "1.5")}) == 6


def test_results_do_not_depend_on_listing_order():
    records = [
        make_record("a", artifact_digest=HOLDOUT),
        make_record("b", data_class="sealed"),
        make_record("c", is_failure=True, failure_cluster_id="ghost"),
        make_record("a", evidence_status="quarantined"),
    ]
    entries = [AdmissionEntry(name, True) for name in ("a", "b", "ghost")]
    results = set()
    for order in itertools.permutations(records):
        for admissions in itertools.permutations(entries):
            result = admit(make_batch(*order, admissions=admissions))
            results.add((result.batch_digest, result.refusals, result.contamination))
    assert len(results) == 1


# --- Sealed and quarantined records ---------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"data_class": "sealed"}, "sealed_record"),
        ({"data_class": None}, "data_class_undeclared"),
        ({"evidence_status": "quarantined"}, "quarantined_record"),
        ({"evidence_status": None}, "evidence_status_undeclared"),
    ],
)
def test_untrusted_records_are_refused_and_silence_is_not_trust(changes, code):
    result = admit(make_batch(make_record("ok"), make_record("bad", **changes)))
    assert [(refusal.code, refusal.subject_id) for refusal in result.refusals] == [(code, "bad")]


def test_a_quarantined_record_may_be_excluded_but_a_sealed_one_may_not_appear():
    entries = (AdmissionEntry("ok", True), AdmissionEntry("bad", False, "untrusted_receipt"))

    def with_bad(**changes):
        records = (make_record("ok"), make_record("bad", is_failure=True, **changes))
        return admit(make_batch(*records, admissions=entries))

    excluded = with_bad(evidence_status="quarantined")
    assert excluded.accepted
    assert excluded.excluded_failure_reasons == (("untrusted_receipt", 1),)
    assert with_bad(data_class="sealed").reason_codes == ("sealed_record",)
    assert with_bad(data_class=None).reason_codes == ("data_class_undeclared",)


@pytest.mark.parametrize("hops", [0, 2])
def test_an_admitted_record_cannot_carry_quarantined_evidence_under_another_id(hops):
    bad = make_record("bad", evidence_status="quarantined")
    start = digest("artifact-ok") if hops else bad.artifact_digest
    ok = make_record("ok", artifact_digest=start)
    entries = (AdmissionEntry("ok", True), AdmissionEntry("bad", False, "untrusted_receipt"))
    edges = chain(start, hops, end=bad.artifact_digest) if hops else ()
    result = admit(make_batch(ok, bad, admissions=entries), edges)
    assert [(r.code, r.subject_id) for r in result.refusals] == [("quarantined_ancestor", "ok")]


# --- Admission from stored evidence ----------------------------------------------------


class Stored:
    """A real temporary control database, its lineage and its locked plans."""

    def __init__(self, env):
        self.env = env
        self.lineage = ArtifactLineageStore(self.env.state)
        self.org, self.project = self.env.project["org_id"], self.env.project["id"]
        self.nodes = {}

    def node(self, sha256):
        if sha256 not in self.nodes:
            body = {
                "kind": "other",
                "sha256": sha256,
                "label": "synthetic",
                "origin": "external_import",
            }
            _, row = self.lineage.register_node(
                self.env.owner, self.project, f"node-{sha256}", body
            )
            self.nodes[sha256] = row["id"]
        return self.nodes[sha256]

    def edge(self, child, parent):
        body = {
            "child_node_id": self.node(child),
            "parent_node_id": self.node(parent),
            "relation": "derived_from",
            "rationale": "synthetic",
        }
        self.lineage.record_edge(self.env.owner, self.project, f"edge-{child}-{parent}", body)

    def register(self, batch):
        for record in batch.records:
            for _, sha256 in record.lineage_roots():
                self.node(sha256)
        return batch

    def admit(self, batch, *, org=None, project=None, prepare=None):
        connection = _connect(self.env.state / "tessera.sqlite3")
        try:
            if prepare is not None:
                prepare(connection)
            before = connection.total_changes
            result = admit_experience_batch(
                connection, batch, org_id=org or self.org, project_id=project or self.project
            )
            assert connection.total_changes == before
            assert not connection.in_transaction
        finally:
            connection.close()
        assert result.authoritative
        return result

    def seal(self, sha256, snapshot_id="snap_example"):
        """Lock a synthetic plan that pins ``sha256`` as its sealed holdout."""
        holdout = dict(synthetic().example_experiment()["sealed_holdout"])
        holdout["snapshot"] = {"snapshot_id": snapshot_id, "digest": sha256}
        insert_locked_synthetic_plan(self.env.state / "tessera.sqlite3", sealed_holdout=holdout)


@pytest.fixture(scope="module")
def built_env(tmp_path_factory):
    """Build the database once; every test then works on its own copy."""
    return Env(tmp_path_factory.mktemp("control"))


@pytest.fixture
def stored(tmp_path, built_env):
    env = copy.copy(built_env)
    env.state = tmp_path / "state"
    shutil.copytree(built_env.state, env.state)
    env.store = CampaignStore(env.state)
    env._actors = {}
    reset_modules()
    register_module(synthetic())
    env.trust()  # provider trust is process state, so it is set for each test
    yield Stored(env)
    reset_modules()
    worker.register_from_config(None)


def assert_unreadable(result, code):
    assert result.reason_codes == (code,)
    assert not result.accepted
    assert result.contamination is None
    assert result.lineage_graph_digest is result.sealed_holdout_digests_digest is None
    with pytest.raises(ExperienceBatchError, match=code):
        result.raise_for_refusal()


def test_a_clean_batch_with_known_provenance_is_admitted(stored):
    stored.seal(HOLDOUT)
    batch = stored.register(make_batch(make_record()))
    result = stored.admit(batch)
    assert result.accepted, result.refusals
    assert result.contamination.sealed_holdouts_checked == 1
    export = stored.lineage.export_lineage(stored.env.owner, stored.project)
    assert result.lineage_export_digest == export["digest"]


@pytest.mark.parametrize("reverse", [False, True])
def test_a_leak_in_stored_lineage_cannot_be_hidden_by_the_caller(stored, reverse):
    stored.seal(HOLDOUT)
    record = make_record()
    batch = stored.register(make_batch(record))
    ends = (record.artifact_digest, HOLDOUT)
    child, parent = reversed(ends) if reverse else ends
    stored.edge(child, digest("middle"))
    stored.edge(digest("middle"), parent)
    # The same batch looks clean when the caller supplies an empty graph and no holdouts.
    supplied = evaluate_experience_batch(batch, LineageGraph(), ())
    assert supplied.accepted and not supplied.authoritative
    result = stored.admit(batch)
    code = "holdout_descends_from_admitted" if reverse else "holdout_contamination"
    assert result.reason_codes == (code,)
    (violation,) = result.contamination.violations
    assert (violation.holdout_digest, violation.hop_count) == (HOLDOUT, 2)
    with pytest.raises(TypeError):
        admit_experience_batch(batch, LineageGraph(), ())


@pytest.mark.parametrize(
    "missing", ["artifact_digest", "generator_or_policy_digest", "archived_log_digest"]
)
def test_a_digest_without_stored_lineage_is_refused(stored, missing):
    record = make_record(archived_log_digest=LOG)
    known = replace(record, **{missing: digest("known")})
    stored.register(make_batch(known))
    result = stored.admit(make_batch(record))
    assert result.reason_codes == ("unknown_provenance",)
    assert missing.removesuffix("_digest") in result.refusals[0].message


@pytest.mark.parametrize("pinned_by", ["digest", "id"])
def test_a_file_of_a_sealed_snapshot_is_sealed_too(stored, pinned_by):
    env = stored.env
    if pinned_by == "digest":
        stored.seal(env.snapshot_digest, "snap_example_other")
    else:
        stored.seal(HOLDOUT, env.snapshot_id)
    (row,) = env.query("SELECT manifest_json FROM source_snapshots WHERE id=?", env.snapshot_id)
    entry = next(e for e in json.loads(row["manifest_json"])["entries"] if e["size"])
    batch = stored.register(make_batch(make_record(artifact_digest=entry["sha256"])))
    assert stored.admit(batch).reason_codes == ("holdout_contamination",)
    env.execute("UPDATE source_snapshots SET manifest_json='{}' WHERE id=?", env.snapshot_id)
    assert_unreadable(stored.admit(batch), "sealed_digests_unreadable")


def add_snapshot_copy(stored, sha256, size=1):
    """Store another snapshot that lists one given file, and return its digest."""
    copied = digest("snapshot-copy")
    stored.env.execute(
        """INSERT INTO source_snapshots
        (id, project_id, digest, manifest_json, created_at, actor_principal_id)
        SELECT 'snap_copy', project_id, ?, ?, created_at, actor_principal_id
        FROM source_snapshots WHERE id=?""",
        copied,
        json.dumps({"entries": [{"sha256": sha256, "size": size, "relative_path": "renamed"}]}),
        stored.env.snapshot_id,
    )
    return copied


@pytest.mark.parametrize("derived", [False, True])
def test_a_snapshot_that_repackages_a_sealed_file_is_sealed_too(stored, derived):
    stored.seal(HOLDOUT)
    copied = add_snapshot_copy(stored, HOLDOUT)
    artifact = digest("child") if derived else copied
    batch = stored.register(make_batch(make_record(artifact_digest=artifact, data_class="public")))
    if derived:
        stored.edge(artifact, copied)
    assert stored.admit(batch).reason_codes == ("holdout_contamination",)
    stored.env.execute("UPDATE source_snapshots SET manifest_json='{}' WHERE id='snap_copy'")
    assert_unreadable(stored.admit(batch), "snapshot_inventory_unreadable")


def test_a_snapshot_of_other_files_stays_admissible(stored):
    stored.seal(HOLDOUT)
    copied = add_snapshot_copy(stored, digest("unrelated"))
    batch = stored.register(make_batch(make_record(artifact_digest=copied)))
    assert stored.admit(batch).accepted


@pytest.mark.parametrize("reverse", [False, True])
def test_the_lineage_of_a_file_inside_a_snapshot_is_followed(stored, reverse):
    stored.seal(HOLDOUT)
    member = digest("member")
    batch = make_batch(make_record(artifact_digest=add_snapshot_copy(stored, member)))
    stored.register(batch)
    assert stored.admit(batch).accepted
    ends = (HOLDOUT, member) if reverse else (member, HOLDOUT)
    stored.edge(*ends)
    result = stored.admit(batch)
    code = "holdout_descends_from_admitted" if reverse else "holdout_contamination"
    assert result.reason_codes == (code,)
    (violation,) = result.contamination.violations
    assert violation.record_id == "r1"


@pytest.mark.parametrize("bad_part", ["snapshot", "file"])
def test_quarantined_evidence_cannot_be_admitted_by_repackaging_it(stored, bad_part):
    member = digest("member")
    copied = add_snapshot_copy(stored, member)
    ok, bad = (member, copied) if bad_part == "snapshot" else (copied, member)
    batch = make_batch(
        make_record("ok", artifact_digest=ok),
        make_record("bad", artifact_digest=bad, evidence_status="quarantined"),
        admissions=(AdmissionEntry("ok", True), AdmissionEntry("bad", False, "untrusted")),
    )
    result = stored.admit(stored.register(batch))
    assert [(r.code, r.subject_id) for r in result.refusals] == [("quarantined_ancestor", "ok")]


@pytest.mark.parametrize("sha256", ["A" * 64, "short"])
def test_a_malformed_file_digest_in_an_inventory_refuses(stored, sha256):
    batch = make_batch(make_record(artifact_digest=add_snapshot_copy(stored, sha256)))
    assert_unreadable(stored.admit(stored.register(batch)), "snapshot_inventory_unreadable")


def record_output(stored, campaign_id, stage_key, sha256):
    stored.env.execute(
        """INSERT INTO campaign_stage_io (id, org_id, project_id, campaign_id, stage_key,
        direction, name, kind, sha256, size_bytes, data_class, created_at)
        VALUES (?,?,?,?,?,'output','result','metrics',?,1,'public','2026-01-01T00:00:00Z')""",
        f"io-{stage_key}",
        stored.org,
        stored.project,
        campaign_id,
        stage_key,
        sha256,
    )


@pytest.mark.parametrize("derived", [False, True])
def test_the_output_of_a_holdout_stage_is_sealed_whatever_the_record_declares(
    stored, tmp_path, derived
):
    env = stored.env
    providers.configure_providers({"local_docker": {"worker_principal_id": env.worker["id"]}})
    labels = _labels(SimpleNamespace(env=env, tmp=tmp_path))
    campaign = env.submit(spec=_spec(env, labels))

    def admit_from(stage_key):
        """Admit a record that is, or descends from, one stage's recorded output."""
        output = digest(f"output-{stage_key}")
        record_output(stored, campaign["id"], stage_key, output)
        artifact = digest(f"child-{stage_key}") if derived else output
        batch = make_batch(make_record(artifact_digest=artifact, data_class="public"))
        stored.register(batch)
        if derived:
            stored.edge(artifact, output)
        return stored.admit(batch)

    assert admit_from("select").accepted
    assert admit_from("final").reason_codes == ("sealed_stage_output",)


def record_manifest(stored, campaign_id, stage_key, sha256):
    """Give one stage an attempt whose manifest holds a file that no declared output names."""
    artifacts = [{"relative_path": "undeclared.jsonl", "sha256": sha256, "size": 1}]
    connection = sqlite3.connect(stored.env.state / "tessera.sqlite3")
    try:
        # The task, grant and lease behind a real manifest do not matter here.
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            """INSERT INTO artifact_manifests VALUES (?,?,'task','grant',?,'worker',1,'operation',
            ?,?,1,?,'2026-01-01T00:00:00Z','quarantined','unclassified',0)""",
            (
                f"manifest-{stage_key}",
                stored.project,
                f"lease-{stage_key}",
                digest("plan"),
                json.dumps(artifacts),
                digest(f"manifest-{stage_key}"),
            ),
        )
        connection.execute(
            """INSERT INTO campaign_stage_attempts
            (id, campaign_id, stage_key, attempt, status, hold_cents, manifest_id, revision,
            created_at, updated_at) VALUES (?,?,?,1,'succeeded',0,?,1,
            '2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')""",
            (f"attempt-{stage_key}", campaign_id, stage_key, f"manifest-{stage_key}"),
        )
        connection.commit()
    finally:
        connection.close()


@pytest.mark.parametrize("named_by", ["file", "manifest", "snapshot"])
def test_an_undeclared_file_of_a_holdout_stage_is_sealed_too(stored, tmp_path, named_by):
    env = stored.env
    providers.configure_providers({"local_docker": {"worker_principal_id": env.worker["id"]}})
    labels = _labels(SimpleNamespace(env=env, tmp=tmp_path))
    campaign = env.submit(spec=_spec(env, labels))
    results = {}
    for stage_key in ("select", "final"):
        output = digest(f"undeclared-{stage_key}")
        record_manifest(stored, campaign["id"], stage_key, output)
        artifact = {"file": output, "manifest": digest(f"manifest-{stage_key}")}.get(named_by)
        if artifact is None:
            env.execute("DELETE FROM source_snapshots WHERE id='snap_copy'")
            artifact = add_snapshot_copy(stored, output)
        batch = make_batch(make_record(artifact_digest=artifact, data_class="public"))
        results[stage_key] = stored.admit(stored.register(batch))
    assert results["select"].accepted
    assert results["final"].reason_codes == ("sealed_stage_output",)
    env.execute("UPDATE artifact_manifests SET artifacts_json='?' WHERE id='manifest-select'")
    assert stored.admit(batch).reason_codes == ("sealed_stage_output",)
    env.execute("UPDATE artifact_manifests SET artifacts_json='?' WHERE id='manifest-final'")
    assert_unreadable(stored.admit(batch), "stage_outputs_unreadable")


@pytest.mark.parametrize("admitted", [True, False])
def test_an_ordinary_stage_manifest_that_lists_a_sealed_file_is_refused(stored, admitted):
    """A holdout may be one file that an ordinary stage produced; its manifest holds it too."""
    campaign = stored.env.submit()
    (stage,) = stored.env.query(
        "SELECT stage_key FROM campaign_stages WHERE campaign_id=? LIMIT 1", campaign["id"]
    )
    record_manifest(stored, campaign["id"], stage["stage_key"], HOLDOUT)
    bad = make_record(
        "bad", artifact_digest=digest(f"manifest-{stage['stage_key']}"), data_class="public"
    )
    entries = (AdmissionEntry("ok", True), AdmissionEntry("bad", admitted))
    batch = stored.register(make_batch(make_record("ok"), bad, admissions=entries))
    assert stored.admit(batch).accepted
    stored.seal(HOLDOUT)
    result = stored.admit(batch)
    code = "holdout_contamination" if admitted else "sealed_record"
    assert [(r.code, r.subject_id) for r in result.refusals] == [(code, "bad")]


def test_an_excluded_stage_output_cannot_appear_whatever_it_declares(stored, tmp_path):
    env = stored.env
    providers.configure_providers({"local_docker": {"worker_principal_id": env.worker["id"]}})
    labels = _labels(SimpleNamespace(env=env, tmp=tmp_path))
    campaign = env.submit(spec=_spec(env, labels))
    bad = make_record("bad", data_class="public")
    record_output(stored, campaign["id"], "final", bad.artifact_digest)
    entries = (AdmissionEntry("ok", True), AdmissionEntry("bad", False, "holdout_overlap"))
    batch = stored.register(make_batch(make_record("ok"), bad, admissions=entries))
    result = stored.admit(batch)
    assert [(r.code, r.subject_id) for r in result.refusals] == [("sealed_record", "bad")]


def test_an_output_of_a_stage_whose_spec_is_unreadable_counts_as_sealed(stored):
    campaign = stored.env.submit()
    (stage,) = stored.env.query(
        "SELECT stage_key FROM campaign_stages WHERE campaign_id=? LIMIT 1", campaign["id"]
    )
    record = make_record()
    record_output(stored, campaign["id"], stage["stage_key"], record.artifact_digest)
    batch = stored.register(make_batch(record))
    assert stored.admit(batch).accepted
    stored.env.execute("UPDATE campaigns SET spec_json='{}' WHERE id=?", campaign["id"])
    assert stored.admit(batch).reason_codes == ("sealed_stage_output",)


def test_unreadable_seals_refuse(stored, monkeypatch):
    batch = stored.register(make_batch(make_record()))

    def refuse(connection, project_id):
        raise PlanSealRefused("plan_seal_unreadable", "synthetic")

    monkeypatch.setattr(campaign_holdout, "sealed_digests", refuse)
    assert_unreadable(stored.admit(batch), "sealed_digests_unreadable")


def test_a_broken_plan_seal_hook_refuses(stored, monkeypatch):
    stored.seal(HOLDOUT)
    batch = stored.register(make_batch(make_record()))
    assert stored.admit(batch).accepted

    def broken(extension):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(synthetic(), "plan_sealed_inputs", broken)
    assert_unreadable(stored.admit(batch), "sealed_digests_unreadable")


@pytest.mark.parametrize("limit", ["EXPORT_MAX_NODES", "EXPORT_MAX_EDGES"])
def test_lineage_too_large_to_read_completely_refuses(stored, monkeypatch, limit):
    record = make_record()
    batch = stored.register(make_batch(record))
    stored.edge(record.artifact_digest, POLICY)
    monkeypatch.setattr(artifact_lineage, limit, 0)
    assert_unreadable(stored.admit(batch), "lineage_over_limit")


def test_missing_tables_and_unusable_connections_refuse(stored):
    batch = stored.register(make_batch(make_record()))

    def without(table):
        def prepare(connection):
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute(f"ALTER TABLE {table} RENAME TO {table}_gone")

        return prepare

    def plain_rows(connection):
        connection.row_factory = None

    assert_unreadable(stored.admit(batch, prepare=plain_rows), "lineage_unreadable")
    assert_unreadable(
        stored.admit(batch, prepare=without("campaign_stage_io")), "stage_outputs_unreadable"
    )
    assert_unreadable(
        stored.admit(batch, prepare=without("artifact_lineage_edges")), "lineage_unreadable"
    )
    closed = sqlite3.connect(":memory:")
    closed.close()
    result = admit_experience_batch(closed, batch, org_id=stored.org, project_id=stored.project)
    assert_unreadable(result, "stored_evidence_unreadable")


def test_another_tenants_project_is_not_found_and_not_read(stored, monkeypatch):
    batch = stored.register(make_batch(make_record()))

    def unexpected(*arguments):
        raise AssertionError("lineage was read before the tenant check")

    monkeypatch.setattr(artifact_lineage, "lineage_export_payload", unexpected)
    for tenant in ({"org": "org_other"}, {"project": "project_other"}):
        assert_unreadable(stored.admit(batch, **tenant), "project_not_found")


def test_batch_problems_are_reported_with_unreadable_evidence(stored, monkeypatch):
    monkeypatch.setattr(artifact_lineage, "EXPORT_MAX_NODES", -1)
    result = stored.admit(make_batch(make_record(data_class="sealed")))
    assert result.reason_codes == ("sealed_record", "lineage_over_limit")


def test_admission_keeps_the_callers_transaction_open(stored):
    batch = stored.register(make_batch(make_record()))
    connection = _connect(stored.env.state / "tessera.sqlite3")
    try:
        connection.execute("BEGIN IMMEDIATE")
        result = admit_experience_batch(
            connection, batch, org_id=stored.org, project_id=stored.project
        )
        assert result.accepted
        assert connection.in_transaction
        connection.execute("ROLLBACK")
    finally:
        connection.close()
