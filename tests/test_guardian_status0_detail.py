"""A status-0 (create never sent) rejection report keeps its closed pre-send detail token.

``_rejection_summary`` accepts only ``None`` or a ``PRESEND_DETAILS`` token as the detail of a
status-0 report, leaves 400/422 reports unaffected by that check, and ``_create_rejected``
stores the validated detail with the report and in the ``create_rejection_reported`` event.
"""

from __future__ import annotations

import json

import pytest
from test_salad_safety_service import _ready_reservation

from tessera_control.salad_presend import PRESEND_DETAILS
from tessera_control.salad_safety_service import SaladSafetyService

summary = SaladSafetyService._rejection_summary


def _report(status=0, title="create not sent", detail=None, error_fields=()):
    return dict(status=status, title=title, detail=detail, error_fields=list(error_fields))


def test_there_are_presend_tokens_to_check():
    assert PRESEND_DETAILS


@pytest.mark.parametrize("token", sorted(PRESEND_DETAILS))
def test_every_presend_token_is_accepted_for_status_0(token):
    report = _report(detail=token)
    assert summary(report) == report


def test_none_detail_is_accepted_for_status_0():
    assert summary(_report(detail=None))["detail"] is None


@pytest.mark.parametrize("detail", ["bogus", "", "DNS", "dns ", "storage_amount must be whole"])
def test_unknown_status_0_detail_is_refused(detail):
    with pytest.raises(ValueError, match="invalid_admin_request"):
        summary(_report(detail=detail))


@pytest.mark.parametrize("status", [400, 422])
def test_non_token_detail_is_accepted_for_400_and_422(status):
    report = _report(status=status, title="Validation", detail="bogus", error_fields=["a.b"])
    assert summary(report) == report


@pytest.mark.parametrize("status", [400, 422])
def test_token_and_none_detail_still_accepted_for_400_and_422(status):
    for detail in (None, *sorted(PRESEND_DETAILS)[:1]):
        assert summary(_report(status=status, detail=detail))["detail"] == detail


@pytest.mark.parametrize("status", [1, 200, 401, 500, -1, True, "0", 0.0, None])
def test_other_statuses_are_refused(status):
    with pytest.raises(ValueError, match="invalid_admin_request"):
        summary(_report(status=status))


def _without(key):
    report = _report()
    del report[key]
    return report


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        "x",
        _without("detail"),
        _without("title"),
        _without("status"),
        _without("error_fields"),
        dict(_report(), extra=1),
        dict(_report(), error_fields="a"),
        _report(error_fields=[None]),
        _report(error_fields=[1]),
        _report(error_fields=["f"] * 17),
        _report(title="x" * 201),
        _report(title="bad\nline"),
        _report(title=5),
        _report(detail=5),
        _report(detail=["dns"]),
        _report(error_fields=["bad\x00"]),
    ],
)
def test_malformed_shapes_are_refused(bad):
    with pytest.raises(ValueError, match="invalid_admin_request"):
        summary(bad)


def test_a_dict_subclass_is_refused():
    class Sub(dict):
        pass

    with pytest.raises(ValueError, match="invalid_admin_request"):
        summary(Sub(_report()))


def _send(s, b, rejection):
    return s.admin(
        dict(operation="create_rejected", reservation=b["reservation"], rejection=rejection)
    )


def _events(s, reservation):
    return [
        (kind, json.loads(detail))
        for kind, detail in s.db.execute(
            "SELECT kind, detail FROM events WHERE reservation=? "
            "AND kind='create_rejection_reported' ORDER BY sequence",
            (reservation,),
        )
    ]


@pytest.mark.parametrize("token", sorted(PRESEND_DETAILS))
def test_status_0_detail_is_stored_with_the_report_and_event(tmp_path, token):
    s, b, _clock, _provider = _ready_reservation(tmp_path)
    try:
        rejection = _report(detail=token)
        status = _send(s, b, rejection)
        expected = dict(rejection, reported_at=100.0)
        assert status["create_rejection"] == expected
        row = s._row(b["reservation"])
        assert json.loads(row["create_rejection"]) == expected
        assert json.loads(row["create_rejection"])["detail"] == token
        assert _events(s, b["reservation"]) == [("create_rejection_reported", expected)]
    finally:
        s.close()


def test_status_0_none_detail_is_stored_as_null(tmp_path):
    s, b, _clock, _provider = _ready_reservation(tmp_path)
    try:
        _send(s, b, _report(detail=None))
        stored = json.loads(s._row(b["reservation"])["create_rejection"])
        assert stored["detail"] is None and stored["status"] == 0
    finally:
        s.close()


def test_invalid_status_0_detail_is_refused_without_storing(tmp_path):
    s, b, _clock, _provider = _ready_reservation(tmp_path)
    try:
        with pytest.raises(ValueError, match="invalid_admin_request"):
            _send(s, b, _report(detail="bogus"))
        row = s._row(b["reservation"])
        assert row["create_rejection"] is None
        assert row["recovery"] == 0
        assert _events(s, b["reservation"]) == []
    finally:
        s.close()


def test_a_400_with_a_free_text_detail_is_stored_unchanged(tmp_path):
    s, b, _clock, _provider = _ready_reservation(tmp_path)
    try:
        rejection = _report(status=400, title="Invalid", detail="free text", error_fields=["a"])
        status = _send(s, b, rejection)
        assert status["create_rejection"] == dict(rejection, reported_at=100.0)
        assert _events(s, b["reservation"])[0][1]["detail"] == "free text"
    finally:
        s.close()
