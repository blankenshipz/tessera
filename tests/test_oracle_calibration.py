from __future__ import annotations

import errno
import os
import resource

import pytest
from pydantic import ValidationError

from tessera_control.external_oracles import (
    ExternalOracleStore,
    OracleActor,
    OracleSignerRegistry,
    PhysicalRequestProposal,
)
from tessera_control.oracle_calibration import (
    DomainExclusion,
    OracleCalibrationError,
    OracleCalibrationRecord,
    OracleCalibrationRegistry,
    OracleCalibrationStatus,
    ValidityDomain,
)
from tessera_control.oracle_journal import JsonlOracleJournal, OracleJournalError

NOW = "2030-06-01T00:00:00Z"
AFTER_EXPIRY = "2031-01-01T00:00:00Z"
A = {"project_id": "project-a"}
INSIDE = {"temperature_k": 300, "solvent": "water"}
OUTSIDE = {"temperature_k": 900, "solvent": "water"}
TIN = DomainExclusion(reason="tin is known bad", values={"additive": ("tin",)})


def with_additive(value, calibration_id="no-tin", clear="zinc") -> dict:
    """Request changes whose second item reports ``value`` to an additive exclusion."""
    return {
        "calibration_id": calibration_id,
        "item_parameters": {
            "a": {**INSIDE, "additive": clear},
            "b": {**INSIDE, "additive": value},
        },
    }


# An excluded choice, and values of another kind that must not rule it out.
MISMATCHES = [
    (True, 1),
    (True, 1.0),
    (True, 0),
    (True, "true"),
    (1, True),
    (1, False),
    (1, "1"),
    (False, 0),
    ("tin", True),
    ("tin", False),
    ("tin", 0),
    ("tin", 1.5),
]


def excluding(*choices) -> ValidityDomain:
    return domain(exclusions=(DomainExclusion(reason="bad", values={"additive": choices}),))


def domain(**changes) -> ValidityDomain:
    return ValidityDomain(
        **{
            "numeric_bounds": {"temperature_k": (250, 400)},
            "categorical_values": {"solvent": ("water", "ethanol")},
            **changes,
        }
    )


def record(calibration_id="cal-1", **changes) -> OracleCalibrationRecord:
    return OracleCalibrationRecord(
        **{
            "calibration_id": calibration_id,
            "project_id": "project-a",
            "oracle_id": "fake-lab",
            "oracle_version": "v1",
            "quantity": "yield_fraction",
            "reference_set_digest": "a" * 64,
            "error_metrics": {"mae": 0.02},
            "validity_domain": domain(),
            "issued_at": "2030-01-01T00:00:00Z",
            "expires_at": "2031-01-01T00:00:00Z",
            **changes,
        }
    )


@pytest.fixture
def path(tmp_path):
    return tmp_path / "calibrations.jsonl"


@pytest.mark.parametrize(
    ("point", "fragment"),
    [
        (INSIDE, None),
        ({"temperature_k": 250, "solvent": "ethanol"}, None),
        ({"temperature_k": 400, "solvent": "water", "unmentioned": 1}, None),
        ({"temperature_k": 249.9, "solvent": "water"}, "outside"),
        (OUTSIDE, "outside"),
        ({"temperature_k": 300, "solvent": "acetone"}, "not a calibrated category"),
        ({"solvent": "water"}, "temperature_k is missing"),
        ({"temperature_k": 300}, "solvent is missing"),
        ({"temperature_k": float("nan"), "solvent": "water"}, "finite"),
        ({"temperature_k": True, "solvent": "water"}, "finite"),
        ({"temperature_k": "300", "solvent": "water"}, "finite"),
        ({"temperature_k": 10**400, "solvent": "water"}, "finite"),
    ],
)
def test_domain_checks_numeric_and_categorical_bounds(point, fragment):
    inside, reason = domain().evaluate_point(point)
    assert inside is (fragment is None)
    assert reason is None if fragment is None else fragment in reason


def test_categorical_values_do_not_confuse_true_with_one():
    limited = ValidityDomain(categorical_values={"sealed": (True,)})
    assert limited.evaluate_point({"sealed": True}) == (True, None)
    assert limited.evaluate_point({"sealed": 1})[0] is False


def test_exclusions_match_values_ranges_and_labels():
    limited = domain(
        exclusions=(
            DomainExclusion(
                reason="boils over",
                values={"solvent": ("ethanol",)},
                ranges={"temperature_k": (350, None)},
            ),
            DomainExclusion(reason="unstable family", labels=("unstable",)),
        )
    )
    clear = {"labels": []}
    assert limited.evaluate_point({"temperature_k": 360, "solvent": "water", **clear})[0]
    assert limited.evaluate_point({"temperature_k": 300, "solvent": "ethanol", **clear})[0]
    inside, reason = limited.evaluate_point({"temperature_k": 360, "solvent": "ethanol", **clear})
    assert not inside and "boils over" in reason
    assert limited.evaluate_point({**INSIDE, "labels": ["other"]})[0]
    for labels in ("unstable", ["other", "unstable"]):
        inside, reason = limited.evaluate_point({**INSIDE, "labels": labels})
        assert not inside and "unstable family" in reason
    assert limited.evaluate_point({**INSIDE, "labels": 3})[0] is False


def test_label_exclusion_needs_the_point_to_state_its_labels():
    limited = domain(exclusions=(DomainExclusion(reason="unstable", labels=("unstable",)),))
    inside, reason = limited.evaluate_point(INSIDE)
    assert not inside and "labels are missing" in reason
    for labels in ([], ()):
        assert limited.evaluate_point({**INSIDE, "labels": labels}) == (True, None)
    assert limited.evaluate_point({**INSIDE, "labels": None})[0] is False


def test_exclusion_on_an_unstated_parameter_is_not_assumed_clear():
    limited = domain(exclusions=(DomainExclusion(reason="wet", ranges={"humidity": (0.8, 1)}),))
    inside, reason = limited.evaluate_point(INSIDE)
    assert not inside and "cannot be ruled out without a comparable value for humidity" in reason
    assert limited.evaluate_point({**INSIDE, "humidity": 0.1})[0]


UNUSABLE = [None, ["tin"], [], {"name": "tin"}, float("nan"), float("inf"), 10**400]


@pytest.mark.parametrize("value", UNUSABLE)
def test_an_unusable_value_does_not_rule_out_a_categorical_exclusion(path, value):
    limited = domain(exclusions=(TIN,))
    point = {**INSIDE, "additive": value}
    inside, reason = limited.evaluate_point(point)
    assert not inside and "cannot be ruled out without a comparable value for additive" in reason
    registry = OracleCalibrationRegistry(path)
    registry.register(record(validity_domain=limited))
    decision = registry.check_admission(
        calibration_id="cal-1",
        oracle_id="fake-lab",
        oracle_version="v1",
        quantity="yield_fraction",
        query_point=point,
        now=NOW,
        **A,
    )
    assert not decision.admitted and decision.code == "calibration_out_of_domain"


@pytest.mark.parametrize(
    ("choice", "value"),
    [("tin", "zinc"), ("tin", ""), (True, False), (False, True), (1, 0), (1, 1.5), (1.5, 1)],
)
def test_a_value_of_the_same_kind_matching_no_choice_rules_out_an_exclusion(choice, value):
    assert excluding(choice).evaluate_point({**INSIDE, "additive": value}) == (True, None)


@pytest.mark.parametrize(("choice", "value"), MISMATCHES)
def test_a_value_of_another_kind_does_not_rule_out_an_exclusion(path, choice, value):
    limited = excluding(choice)
    point = {**INSIDE, "additive": value}
    inside, reason = limited.evaluate_point(point)
    assert not inside and "cannot be ruled out without a comparable value for additive" in reason
    registry = OracleCalibrationRegistry(path)
    registry.register(record(validity_domain=limited))
    decision = registry.check_admission(calibration_id="cal-1", query_point=point, now=NOW, **A)
    assert (decision.admitted, decision.code) == (False, "calibration_out_of_domain")


def test_an_exclusion_of_mixed_kinds_is_never_ruled_out_by_its_values():
    limited = excluding("tin", 1)
    for value, fragment in (
        ("tin", "matches an exclusion"),
        (1.0, "matches an exclusion"),
        ("zinc", "cannot be ruled out"),
        (2, "cannot be ruled out"),
    ):
        inside, reason = limited.evaluate_point({**INSIDE, "additive": value})
        assert not inside and fragment in reason


def test_another_condition_can_still_rule_out_an_exclusion_of_another_kind():
    exclusion = DomainExclusion(
        reason="bad", values={"additive": (True,)}, ranges={"humidity": (0.8, 1)}
    )
    limited = domain(exclusions=(exclusion,))
    assert limited.evaluate_point({**INSIDE, "additive": 1, "humidity": 0.1})[0] is True
    assert limited.evaluate_point({**INSIDE, "additive": 1, "humidity": 0.9})[0] is False


def test_a_categorical_exclusion_blocks_a_missing_or_matching_parameter():
    limited = domain(exclusions=(TIN,))
    inside, reason = limited.evaluate_point(INSIDE)
    assert not inside and "cannot be ruled out without a comparable value for additive" in reason
    inside, reason = limited.evaluate_point({**INSIDE, "additive": "tin"})
    assert not inside and "matches an exclusion" in reason


@pytest.mark.parametrize("value", UNUSABLE)
@pytest.mark.parametrize("name", ["solvent", "temperature_k"])
def test_an_unusable_value_is_outside_domain_bounds(name, value):
    assert domain().evaluate_point({**INSIDE, name: value})[0] is False


@pytest.mark.parametrize(
    "build",
    [
        lambda: domain(numeric_bounds={"temperature_k": (2, 1)}),
        lambda: domain(numeric_bounds={"temperature_k": (None, None)}),
        lambda: domain(numeric_bounds={"temperature_k": (0, float("inf"))}),
        lambda: domain(numeric_bounds={"solvent": (0, 1)}),
        lambda: domain(categorical_values={"solvent": ()}),
        lambda: domain(categorical_values={"labels": ("x",)}),
        lambda: DomainExclusion(reason="nothing"),
        lambda: record(reference_set_digest="A" * 64),
        lambda: record(reference_set_digest="abc"),
        lambda: record(error_metrics={"mae": float("nan")}),
        lambda: record(error_metrics={"mae": 10**400}),
        lambda: record(project_id=""),
        lambda: domain(numeric_bounds={"temperature_k": (0, 10**400)}),
        lambda: domain(categorical_values={"solvent": (10**400,)}),
        lambda: record(error_metrics={}),
        lambda: record(expires_at="2030-01-01T00:00:00Z"),
        lambda: record(issued_at="2030-01-01T00:00:00"),
        lambda: record(issued_at="2030-01-01T00:00:00+02:00"),
        lambda: record(revoked_at=NOW),
    ],
)
def test_invalid_records_are_refused(build):
    with pytest.raises(ValidationError):
        build()


def test_records_are_deeply_immutable_and_labelled_synthetic():
    original = record()
    digest = original.record_digest()
    assert original.synthetic is True
    with pytest.raises(ValidationError):
        original.oracle_id = "other"
    with pytest.raises(TypeError):
        original.error_metrics["mae"] = 0.0
    with pytest.raises(TypeError):
        original.validity_domain.numeric_bounds.clear()
    assert original.record_digest() == digest
    assert record(error_metrics={"mae": 0.03}).record_digest() != digest


def test_status_order_is_revoked_then_expired_then_domain():
    active = record()
    revoked = record(revoked_at=NOW, revocation_reason="bad reference set")
    status = OracleCalibrationStatus
    assert active.evaluate_status(NOW)[0] is status.VALID
    assert active.evaluate_status(NOW, INSIDE)[0] is status.VALID
    assert active.evaluate_status(NOW, OUTSIDE)[0] is status.OUT_OF_DOMAIN
    assert active.evaluate_status("2030-12-31T23:59:59Z")[0] is status.VALID
    assert active.evaluate_status(AFTER_EXPIRY, OUTSIDE)[0] is status.EXPIRED
    assert revoked.evaluate_status(AFTER_EXPIRY, OUTSIDE)[0] is status.REVOKED
    assert active.evaluate_status("2029-01-01T00:00:00Z")[0] is status.OUT_OF_DOMAIN


def test_registry_replays_registration_and_revocation_after_restart(path):
    first = OracleCalibrationRegistry(path)
    kept = first.register(record())
    first.register(record("cal-2", issued_at="2030-02-01T00:00:00Z"))
    first.revoke("cal-2", reason="bad reference set", now=NOW, **A)

    reopened = OracleCalibrationRegistry(path)
    assert reopened.get("cal-1", **A) == kept
    assert reopened.get("cal-2", **A).revoked_at == NOW
    assert [item.calibration_id for item in reopened.list_records(**A)] == ["cal-1", "cal-2"]
    assert reopened.list_records(oracle_id="other", **A) == ()
    # The newest record blocks; an older valid one is not silently substituted.
    assert reopened.latest_for("fake-lab", **A).calibration_id == "cal-2"
    decision = reopened.check_admission(oracle_id="fake-lab", now=NOW, **A)
    assert decision.code == "calibration_revoked"


def test_registration_is_idempotent_and_cannot_undo_revocation(path):
    registry = OracleCalibrationRegistry(path)
    registry.register(record())
    revoked = registry.revoke("cal-1", reason="drift", now=NOW, **A)
    size = path.stat().st_size
    assert registry.register(record()) == revoked
    assert registry.revoke("cal-1", reason="another reason", **A) == revoked
    assert path.stat().st_size == size
    with pytest.raises(OracleCalibrationError) as error:
        registry.register(record(quantity="purity"))
    assert error.value.code == "calibration_conflict"
    with pytest.raises(OracleCalibrationError):
        registry.revoke("absent", reason="drift", **A)


@pytest.mark.parametrize(
    ("criteria", "code"),
    [
        ({"calibration_id": "absent"}, "calibration_missing"),
        ({"oracle_id": "absent"}, "calibration_missing"),
        ({"calibration_id": "cal-1", "oracle_id": "other"}, "calibration_mismatch"),
        ({"calibration_id": "cal-1", "oracle_version": "v2"}, "calibration_mismatch"),
        ({"calibration_id": "cal-1", "quantity": "purity"}, "calibration_mismatch"),
        ({"calibration_id": "cal-1", "now": AFTER_EXPIRY}, "calibration_expired"),
        ({"calibration_id": "cal-1", "query_point": OUTSIDE}, "calibration_out_of_domain"),
        ({"calibration_id": "revoked"}, "calibration_revoked"),
        ({"calibration_id": "cal-1"}, "domain_not_checked"),
    ],
)
def test_admission_blocks_unusable_calibration(path, criteria, code):
    registry = OracleCalibrationRegistry(path)
    registry.register(record())
    registry.register(record("revoked"))
    registry.revoke("revoked", reason="drift", now=NOW, **A)
    criteria = {"now": NOW, **A, **criteria}
    decision = registry.check_admission(**criteria)
    assert (decision.admitted, decision.code) == (False, code)
    with pytest.raises(OracleCalibrationError) as error:
        registry.require_valid_calibration(**criteria)
    assert error.value.decision == decision


def test_admission_accepts_a_valid_calibration(path):
    registry = OracleCalibrationRegistry(path)
    registered = registry.register(record())
    criteria = {"oracle_id": "fake-lab", "query_point": INSIDE, "now": NOW, **A}
    decision = registry.check_admission(**criteria)
    assert decision.admitted and decision.record_digest == registered.record_digest()
    assert decision.synthetic is True
    unchecked = registry.check_admission(oracle_id="fake-lab", now=NOW, **A)
    assert (unchecked.admitted, unchecked.code) == (False, "domain_not_checked")
    assert unchecked.status is None
    assert registry.require_valid_calibration(**criteria) == registered
    with pytest.raises(ValueError):
        registry.check_admission(now=NOW, **A)


def test_two_open_registries_see_each_other(path):
    left, right = OracleCalibrationRegistry(path), OracleCalibrationRegistry(path)
    left.register(record())
    right.revoke("cal-1", reason="drift", now=NOW, **A)
    decision = left.check_admission(calibration_id="cal-1", now=NOW, **A)
    assert decision.code == "calibration_revoked"


def test_torn_tail_is_discarded_but_other_damage_is_refused(path):
    registry = OracleCalibrationRegistry(path)
    registry.register(record())
    committed = path.read_bytes()
    path.write_bytes(committed + b'{"journal_version":1,"payl')
    reopened = OracleCalibrationRegistry(path)
    assert reopened.get("cal-1", **A) is not None and path.read_bytes() == committed
    reopened.register(record("cal-2"))
    assert len(OracleCalibrationRegistry(path).list_records(**A)) == 2

    path.write_bytes(path.read_bytes().replace(b"0.02", b"0.01", 1))
    with pytest.raises(OracleJournalError):
        OracleCalibrationRegistry(path)


def test_calibrations_are_scoped_to_their_project(path):
    registry = OracleCalibrationRegistry(path)
    ours = registry.register(record())
    registry.revoke("cal-1", reason="private reason", now=NOW, **A)
    other = {"project_id": "project-b"}
    assert registry.get("cal-1", **other) is None
    assert registry.latest_for("fake-lab", **other) is None
    assert registry.list_records(**other) == ()
    point = {"query_point": INSIDE, "now": NOW}
    foreign = registry.check_admission(calibration_id="cal-1", **point, **other)
    assert foreign.code == "calibration_missing" and foreign.record_digest is None
    unknown = registry.check_admission(calibration_id="cal-0", **point, **other)
    assert foreign.model_copy(update={"calibration_id": "cal-0"}) == unknown
    by_oracle = registry.check_admission(oracle_id="fake-lab", **point, **other)
    assert by_oracle.code == "calibration_missing"
    for call in (
        lambda: registry.revoke("cal-1", reason="x", **other),
        lambda: registry.require_valid_calibration(calibration_id="cal-1", **point, **other),
    ):
        with pytest.raises(OracleCalibrationError) as error:
            call()
        assert error.value.code == "calibration_missing"
        assert "private reason" not in str(error.value)
    # The same ID in another project neither conflicts nor inherits the revocation.
    theirs = registry.register(record(**other))
    reopened = OracleCalibrationRegistry(path)
    assert reopened.get("cal-1", **other) == theirs and theirs.revoked_at is None
    assert reopened.get("cal-1", **A).revoked_at == NOW and ours.revoked_at is None


def test_an_invalid_calibration_copy_is_refused_before_it_is_written(path):
    registry = OracleCalibrationRegistry(path)
    for change in (
        {"expires_at": "2031-01-01T00:00:00"},
        {"error_metrics": {"mae": 10**400}},
        {"validity_domain": "anywhere"},
    ):
        with pytest.raises(ValidationError):
            registry.register(record().model_copy(update=change))
    assert path.read_bytes() == b""
    assert OracleCalibrationRegistry(path).register(record()) == record()


# --- Journal ----------------------------------------------------------------------


def test_surrogates_in_a_calibration_are_refused_before_writing(path):
    registry = OracleCalibrationRegistry(path)
    stored = registry.register(record())
    before = path.read_bytes()
    bad = "x\ud800"
    for build in (
        lambda: record(quantity=bad),
        lambda: record(error_metrics={bad: 1}),
        lambda: domain(categorical_values={"solvent": (bad,)}),
        lambda: domain(numeric_bounds={bad: (0, 1)}),
        lambda: DomainExclusion(reason="r", labels=(bad,)),
        lambda: registry.register(record("cal-2").model_copy(update={"quantity": bad})),
        lambda: registry.revoke("cal-1", reason=bad, **A),
    ):
        with pytest.raises(ValueError):
            build()
    assert path.read_bytes() == before
    assert OracleCalibrationRegistry(path).get("cal-1", **A) == stored


@pytest.mark.parametrize("value", ["unstable", b"unstable"])
def test_a_plain_string_is_not_a_list_of_labels_or_categories(value):
    with pytest.raises(ValidationError):
        DomainExclusion(reason="r", labels=value)
    with pytest.raises(ValidationError):
        domain(categorical_values={"solvent": value})


def test_an_entry_that_would_not_replay_exactly_is_never_written(tmp_path):
    path = tmp_path / "journal.jsonl"
    applied = []

    def parse(kind, payload):
        if kind == "refused":
            raise ValueError("Unknown event.")
        return {**payload, "x": 0} if kind == "rewritten" else payload

    def reopen():
        journal = JsonlOracleJournal(path)
        journal.attach(stream="s", parse=parse, apply=lambda kind, payload: applied.append(kind))
        return journal

    journal = reopen()
    with journal.transaction():
        assert journal.append("good", {"x": 1}) == 1
        before = path.read_bytes()
        for kind in ("refused", "rewritten"):
            with pytest.raises(ValueError):
                journal.append(kind, {"x": 1})
        assert path.read_bytes() == before
        assert journal.append("good", {"x": 2}) == 2
    reopen()
    assert applied == ["good"] * 4


def test_a_journal_serves_exactly_one_store(tmp_path):
    journal = JsonlOracleJournal(tmp_path / "journal.jsonl")
    with pytest.raises(OracleJournalError), journal.transaction():
        pass
    OracleCalibrationRegistry(journal)
    with pytest.raises(OracleJournalError):
        OracleSignerRegistry(journal)


@pytest.mark.parametrize("live", [True, False])
def test_an_interrupt_while_applying_stops_the_instance(tmp_path, live):
    path = tmp_path / "journal.jsonl"
    applied = []
    interrupts = []

    def apply(kind, payload):
        applied.append(payload["x"])
        if interrupts:
            raise interrupts.pop()

    def attached():
        journal = JsonlOracleJournal(path)
        journal.attach(stream="s", parse=lambda kind, payload: payload, apply=apply)
        return journal

    journal, writer = attached(), attached()
    if live:
        writer = journal
    else:
        with writer.transaction():
            writer.append("good", {"x": 1})
        applied.clear()
    interrupts.append(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt), journal.transaction():
        journal.append("good", {"x": 1})
    # The entry was applied once, and this instance must not replay it on top.
    for _ in range(2):
        with pytest.raises(OracleJournalError), journal.transaction():
            pass
    assert applied == [1]
    applied.clear()
    attached()
    assert applied == [1]


def test_partial_write_leaves_the_journal_intact(path):
    registry = OracleCalibrationRegistry(path)
    registry.register(record())
    committed = path.read_bytes()
    # A real file-size limit makes the kernel accept part of the line, then fail.
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (len(committed) + 100, hard))
    try:
        with pytest.raises(OSError) as error:
            registry.register(record("cal-2"))
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    assert error.value.errno == errno.EFBIG
    assert path.read_bytes() == committed
    with pytest.raises(OracleJournalError):
        registry.get("cal-1", **A)
    reopened = OracleCalibrationRegistry(path)
    reopened.register(record("cal-2"))
    assert len(OracleCalibrationRegistry(path).list_records(**A)) == 2


def test_disk_full_after_a_short_write_is_withdrawn(path, monkeypatch):
    registry = OracleCalibrationRegistry(path)
    registry.register(record())
    committed = path.read_bytes()
    write = os.write
    calls = []

    def fill_disk(fd, data):
        calls.append(len(data))
        if len(calls) > 1:
            raise OSError(errno.ENOSPC, "No space left on device")
        return write(fd, data[:50])

    with monkeypatch.context() as patch:
        patch.setattr("tessera_control.oracle_journal.os.write", fill_disk)
        with pytest.raises(OSError):
            registry.register(record("cal-2"))
    assert calls[1] == calls[0] - 50
    assert path.read_bytes() == committed
    assert len(OracleCalibrationRegistry(path).list_records(**A)) == 1


def test_short_writes_are_completed(path, monkeypatch):
    write = os.write
    with monkeypatch.context() as patch:
        patch.setattr(
            "tessera_control.oracle_journal.os.write", lambda fd, data: write(fd, data[:7])
        )
        OracleCalibrationRegistry(path).register(record())
    assert OracleCalibrationRegistry(path).get("cal-1", **A) == record()


@pytest.mark.parametrize(
    "content",
    [b'{"setting": 1}', b'{"setting": 1}\n', b"{", b"plain text", b'{"entry_digest":"', b"\n"],
)
def test_opening_a_file_that_is_not_a_journal_leaves_it_alone(path, content):
    path.write_bytes(content)
    for _ in range(2):
        with pytest.raises(OracleJournalError):
            OracleCalibrationRegistry(path)
    assert path.read_bytes() == content
    assert [item.name for item in path.parent.iterdir()] == [path.name]


def test_a_torn_first_entry_is_discarded_only_if_it_looks_like_one(path):
    OracleCalibrationRegistry(path)
    for torn in (b"{", b'{"entry_digest":"ab'):
        path.write_bytes(torn)
        assert OracleCalibrationRegistry(path).list_records(**A) == ()
        assert path.read_bytes() == b""
    path.write_bytes(b'{"setting": 1}')
    with pytest.raises(OracleJournalError):
        OracleCalibrationRegistry(path)
    assert path.read_bytes() == b'{"setting": 1}'


def head(path):
    return path.with_name(f"{path.name}.head")


def test_losing_acknowledged_entries_is_refused(path):
    registry = OracleCalibrationRegistry(path)
    registry.register(record())
    older = path.read_bytes()
    registry.revoke("cal-1", reason="drift", now=NOW, **A)
    full = path.read_bytes()
    for damaged in (full[:-5], older, b""):
        path.write_bytes(damaged)
        with pytest.raises(OracleJournalError, match="Acknowledged entries"):
            OracleCalibrationRegistry(path)
        assert path.read_bytes() == damaged
    path.write_bytes(full)
    assert OracleCalibrationRegistry(path).get("cal-1", **A).revoked_at == NOW


def test_a_missing_damaged_or_foreign_head_is_refused(path, tmp_path):
    registry = OracleCalibrationRegistry(path)
    registry.register(record())
    good = head(path).read_bytes()
    assert head(path).stat().st_mode & 0o777 == 0o600
    OracleSignerRegistry(tmp_path / "signers.jsonl")
    foreign = head(tmp_path / "signers.jsonl").read_bytes()
    wrong_digest = good.replace(b'"last_digest":"', b'"last_digest":"0')
    for damaged in (b"", b"[]", b"{}\n", good[:-1], foreign, wrong_digest):
        head(path).write_bytes(damaged)
        with pytest.raises(OracleJournalError):
            OracleCalibrationRegistry(path)
    head(path).unlink()
    with pytest.raises(OracleJournalError):
        OracleCalibrationRegistry(path)
    with pytest.raises(OracleJournalError):
        registry.get("cal-1", **A)
    head(path).write_bytes(good)
    assert OracleCalibrationRegistry(path).get("cal-1", **A) == record()


def test_a_head_left_behind_by_a_crash_catches_up(path, monkeypatch):
    registry = OracleCalibrationRegistry(path)
    registry.register(record())
    before = head(path).read_bytes()

    def crash(*_args):
        raise OSError("crashed before the head was replaced")

    with monkeypatch.context() as patch:
        patch.setattr("tessera_control.oracle_journal.os.replace", crash)
        with pytest.raises(OSError):
            registry.revoke("cal-1", reason="drift", now=NOW, **A)
    assert head(path).read_bytes() == before
    with pytest.raises(OracleJournalError):
        registry.get("cal-1", **A)
    # The entry was already on disk, so it counts, and the head now protects it.
    assert OracleCalibrationRegistry(path).get("cal-1", **A).revoked_at == NOW
    assert head(path).read_bytes() != before


def test_failed_fsync_stores_nothing_and_requires_reopen(path, monkeypatch):
    registry = OracleCalibrationRegistry(path)
    with monkeypatch.context() as patch:

        def fail(_fd):
            raise OSError("disk full")

        patch.setattr("tessera_control.oracle_journal.os.fsync", fail)
        with pytest.raises(OSError):
            registry.register(record())
    with pytest.raises(OracleJournalError):
        registry.get("cal-1", **A)
    assert OracleCalibrationRegistry(path).list_records(**A) == ()


def test_journal_of_another_store_is_refused(path):
    OracleCalibrationRegistry(path).register(record())
    with pytest.raises(OracleJournalError):
        OracleSignerRegistry(path)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({}, None),
        ({"calibration_id": None}, "calibration_missing"),
        ({"calibration_id": "absent"}, "calibration_missing"),
        ({"calibration_id": "revoked"}, "calibration_revoked"),
        ({"calibration_id": "expired"}, "calibration_expired"),
        ({"oracle_version": "v2"}, "calibration_mismatch"),
        ({"quantity": "unrelated-quantity"}, "calibration_mismatch"),
        ({"calibration_id": "elsewhere"}, "calibration_missing"),
        ({"item_parameters": {"a": INSIDE, "b": OUTSIDE}}, "calibration_out_of_domain"),
        ({"item_parameters": {"a": INSIDE}}, "calibration_out_of_domain"),
        ({"synthetic": False}, "calibration_synthetic"),
        (with_additive("zinc"), None),
        (with_additive("tin"), "calibration_out_of_domain"),
        (with_additive(None), "calibration_out_of_domain"),
        (with_additive(["tin"]), "calibration_out_of_domain"),
        (with_additive({"name": "tin"}), "calibration_out_of_domain"),
        (with_additive(False, "no-true", False), None),
        (with_additive(1, "no-true", False), "calibration_out_of_domain"),
        (with_additive(1.0, "no-true", False), "calibration_out_of_domain"),
        (with_additive(True, "no-one", 2), "calibration_out_of_domain"),
        (with_additive("1", "no-one", 2), "calibration_out_of_domain"),
        (with_additive(0, "no-false", True), "calibration_out_of_domain"),
    ],
)
def test_release_requires_a_valid_calibration_for_every_item(tmp_path, change, code):
    registry = OracleCalibrationRegistry(tmp_path / "calibrations.jsonl")
    registry.register(record())
    registry.register(record("expired", expires_at="2030-02-01T00:00:00Z"))
    registry.register(record("elsewhere", project_id="project-b"))
    registry.register(record("no-tin", validity_domain=domain(exclusions=(TIN,))))
    for calibration_id, choice in (("no-true", True), ("no-one", 1), ("no-false", False)):
        registry.register(record(calibration_id, validity_domain=excluding(choice)))
    registry.register(record("revoked"))
    registry.revoke("revoked", reason="drift", now=NOW, **A)
    store = ExternalOracleStore(
        tmp_path / "oracles.jsonl",
        signers=OracleSignerRegistry(tmp_path / "signers.jsonl"),
        calibrations=registry,
    )
    request = store.draft_request(
        **{
            "project_id": "project-a",
            "campaign_id": "campaign-1",
            "stage_id": "stage-1",
            "oracle_id": "fake-lab",
            "oracle_version": "v1",
            "quantity": "yield_fraction",
            "protocol_digest": "b" * 64,
            "item_ids": ["a", "b"],
            "item_parameters": {"a": INSIDE, "b": INSIDE},
            "calibration_id": "cal-1",
            "proposal": PhysicalRequestProposal(
                decision_changed_by="Pick a candidate.",
                uncertainty_before="Wide.",
                expected_after="Narrow.",
                cheaper_alternatives=["Simulated both."],
                max_cost_cents=0,
                physical_units={"samples": 2},
                failure_plan="Stop.",
                hazard_class="none",
            ),
            "proposer_run_id": "run-1",
            "settlement_deadline": "2030-07-01T00:00:00Z",
            **change,
        }
    )
    ids = {"project_id": "project-a"}
    store.submit_for_release(request.request_id, **ids)
    (item,) = store.owner_inbox(now=NOW, **ids)
    expected = "valid" if code is None else code.removeprefix("calibration_")
    assert item["server_facts"]["calibration"]["status"] == expected

    release = {
        **ids,
        "actor": OracleActor("owner-1", "owner"),
        "expected_digest": request.request_digest,
        "idempotency_key": "release-1",
        "now": NOW,
    }
    if code is None:
        released = store.release_request(request.request_id, **release)
        assert released.state == "released"
        # The release already happened, so a retry is not judged again.
        registry.revoke(request.calibration_id, reason="drift", now=NOW, **A)
        assert store.release_request(request.request_id, **release) == released
        return
    with pytest.raises(OracleCalibrationError) as error:
        store.release_request(request.request_id, **release)
    assert error.value.code == code
    assert store.get_request(request.request_id, **ids).state == "awaiting_owner_release"


def test_an_oversized_parameter_cannot_block_the_owner_inbox(tmp_path):
    registry = OracleCalibrationRegistry(tmp_path / "calibrations.jsonl")
    registry.register(record())
    store = ExternalOracleStore(
        tmp_path / "oracles.jsonl",
        signers=OracleSignerRegistry(tmp_path / "signers.jsonl"),
        calibrations=registry,
    )

    def submit(request_id, temperature):
        store.draft_request(
            request_id=request_id,
            campaign_id="campaign-1",
            stage_id="stage-1",
            oracle_id="fake-lab",
            oracle_version="v1",
            quantity="yield_fraction",
            protocol_digest="b" * 64,
            item_ids=["a"],
            item_parameters={"a": {**INSIDE, "temperature_k": temperature}},
            calibration_id="cal-1",
            proposal=PhysicalRequestProposal(
                decision_changed_by="Pick a candidate.",
                uncertainty_before="Wide.",
                expected_after="Narrow.",
                cheaper_alternatives=["Simulated both."],
                max_cost_cents=0,
                physical_units={"samples": 1},
                failure_plan="Stop.",
                hazard_class="none",
            ),
            proposer_run_id="run-1",
            settlement_deadline="2030-07-01T00:00:00Z",
            **A,
        )
        store.submit_for_release(request_id, **A)

    submit("good", 300)
    with pytest.raises(ValidationError):
        submit("oversized", 10**400)
    (item,) = store.owner_inbox(now=NOW, **A)
    assert item["request_id"] == "good"
    assert item["server_facts"]["quantity"] == "yield_fraction"
    assert item["server_facts"]["calibration"]["status"] == "valid"
