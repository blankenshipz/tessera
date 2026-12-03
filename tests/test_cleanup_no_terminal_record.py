"""A stopped frame with no ``terminal`` frame record is cleaned only once proven settled (ADR 0238).

The guardian's own ``stopped`` status proves the frame settled: the first request records the
terminal row and is refused as too recent; the group is deleted only after the minimum age from
that row. A frame that is not stopped never gets a row and is never deleted. Fake provider
only; no network."""

from __future__ import annotations

import hashlib

import pytest

pytest.importorskip("cryptography")
from test_salad_guardian_read_budget import (  # noqa: F401 (service_case is a fixture)
    ListingProvider,
    _delete,
    _stopped_frame,
    service_case,
)
from test_salad_safety_service import GROUP

from tessera_control.salad_safety_service import SETTLED_GROUP_MIN_AGE_SECONDS, encoded


def _terminal_rows(s, b):
    return s.db.execute(
        "SELECT at FROM frame_records WHERE reservation=? AND kind='terminal'",
        (b["reservation"],),
    ).fetchall()


def _stopped_without_terminal(case):
    """A stopped frame whose terminal row was never written (frame_records is append-only, so
    the write is suppressed while the loop and a status call first see the frame stopped)."""
    s = case[0]
    s._frame_record = lambda reservation, status: None
    try:
        s, b, clock, provider = _stopped_frame(case)
    finally:
        del s._frame_record
    assert not _terminal_rows(s, b)
    return s, b, clock, provider


def test_a_stopped_frame_without_a_terminal_record_is_cleaned_only_after_the_min_age(
    service_case,  # noqa: F811
):
    s, b, clock, provider = _stopped_without_terminal(service_case)
    # First request: the terminal row is recorded now and the request is refused.
    with pytest.raises(ValueError, match="group_cleanup_too_recent"):
        _delete(s, b, clock)
    rows = _terminal_rows(s, b)
    assert len(rows) == 1
    recorded = rows[0][0]
    assert "delete" not in provider.calls
    assert not s._row(b["reservation"])["group_deleted"]
    # Still too recent one second before the age runs out, and the row is not rewritten.
    clock[0] = recorded + SETTLED_GROUP_MIN_AGE_SECONDS - 1
    with pytest.raises(ValueError, match="group_cleanup_too_recent"):
        _delete(s, b, clock)
    assert "delete" not in provider.calls
    assert _terminal_rows(s, b) == rows
    # At the age, with the fresh exact read stopped and empty, it is deleted once.
    clock[0] = recorded + SETTLED_GROUP_MIN_AGE_SECONDS
    reply = _delete(s, b, clock)
    assert reply["deleted"] is True and reply["already_deleted"] is False
    assert reply["provider_id"] == GROUP
    assert provider.calls.count("delete") == 1


def test_the_age_before_the_recorded_terminal_row_is_not_counted(service_case):  # noqa: F811
    """The frame stopped long ago, but with no row the age starts at the first request."""
    s, b, clock, provider = _stopped_without_terminal(service_case)
    clock[0] += 10 * SETTLED_GROUP_MIN_AGE_SECONDS
    s.resolver.expires_at = clock[0] + 3 * SETTLED_GROUP_MIN_AGE_SECONDS
    with pytest.raises(ValueError, match="group_cleanup_too_recent"):
        _delete(s, b, clock)
    assert "delete" not in provider.calls


def test_an_uncertain_group_without_a_terminal_record_is_still_not_deleted(
    service_case,  # noqa: F811
):
    s, b, clock, provider = _stopped_without_terminal(service_case)
    with pytest.raises(ValueError, match="group_cleanup_too_recent"):
        _delete(s, b, clock)
    clock[0] += SETTLED_GROUP_MIN_AGE_SECONDS
    provider.group_state = "running"  # the fresh exact read is not stopped
    with pytest.raises(ValueError, match="group_cleanup_not_stopped"):
        _delete(s, b, clock)
    assert "delete" not in provider.calls
    assert not s._row(b["reservation"])["group_deleted"]


def test_a_frame_that_is_not_stopped_gets_no_terminal_row_and_no_delete(
    service_case,  # noqa: F811
):
    s, b, request, token, clock, provider, *_ = service_case
    listing = ListingProvider()
    listing.now = clock
    listing.clock = provider.clock
    listing.state = "running"
    s.transport_factory = listing.factory
    clock[0] += SETTLED_GROUP_MIN_AGE_SECONDS
    s.resolver.expires_at = clock[0] + 3 * SETTLED_GROUP_MIN_AGE_SECONDS
    assert not _terminal_rows(s, b)
    for _ in range(2):
        with pytest.raises(ValueError, match="group_cleanup_not_stopped"):
            _delete(s, b, clock)
    assert not _terminal_rows(s, b)
    assert "delete" not in listing.calls
    assert not s._row(b["reservation"])["group_deleted"]


def test_the_loop_writes_the_terminal_row_when_it_first_sees_the_frame_stopped(
    service_case,  # noqa: F811
):
    """Only the loop sees the frame stopped: no status call (the other path that writes the
    row) is made, so without the loop's own write there would be no terminal row at all."""
    s, b, request, token, clock, provider, *_ = service_case
    listing = ListingProvider()
    listing.now = clock
    listing.clock = provider.clock
    listing.state = "running"
    s.transport_factory = listing.factory
    assert s.workload("/v1/workload/begin-once", dict(binding=request), token)["granted"]
    output = {"schema": "isolated-output", "result": 1}
    digest = hashlib.sha256(encoded(output)).hexdigest()
    s.workload("/v1/workload/output", dict(binding=request, output=output, sha256=digest), token)
    statuses = []
    real_frame_record = s._frame_record

    def frame_record(reservation, status):
        statuses.append(status.get("status"))
        return real_frame_record(reservation, status)

    s._frame_record = frame_record
    assert not _terminal_rows(s, b)
    listing.state = "stopped"
    for _ in range(3):  # the stop is observed, then the loop sees the frame final
        clock[0] += 5
        s.loop()
    # The guardian's own read, which writes no frame record (unlike a status call).
    assert s.guardian.status(s._row(b["reservation"])["operation"])["status"] == "stopped"
    rows = _terminal_rows(s, b)
    assert len(rows) == 1  # written by the loop, with no status call asking for it
    assert statuses == ["stopped"]  # exactly the loop's one write
    s.loop()
    assert _terminal_rows(s, b) == rows
