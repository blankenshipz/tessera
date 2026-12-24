"""Trading snapshots: selection as of the cut, ages, the digest, the CLI and package imports."""

from __future__ import annotations

import argparse
import ast
import json
import math
import random
import sys
import tomllib
import types
from datetime import UTC, datetime
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-snapshot"
sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-snapshot" / "src"),
)

from tessera_trading_snapshot import (  # noqa: E402
    SnapshotRefused,
    compare,
    digest,
    freeze,
    model_inputs,
    verify,
)
from tessera_trading_snapshot import cli as snapshot_cli  # noqa: E402

from tessera_control import research_modules, trading_plugins  # noqa: E402
from tessera_control.store import initialize_state  # noqa: E402

AS_OF = "2024-03-08T21:00:00Z"
VERDICT_WORDS = {"verdict", "passed", "pass", "gate", "decision", "approved"}
VERBS = ["freeze", "rebuild", "nudge", "attribution", "gap", "margins"]


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(SnapshotRefused) as error:
        call(*args, **kwargs)
    return error.value.code


def _row(entity, event_time, known_at, value, **extra):
    return {
        "entity": entity,
        "event_time": event_time,
        "known_at": known_at,
        "value": value,
        **extra,
    }


def _rows():
    return [
        _row("CPI", "2024-01-31", "2024-02-13T13:30:00Z", 3.0, release=1),
        _row("CPI", "2024-01-31", "2024-03-01T13:30:00Z", 3.1, release=2),
        _row("CPI", "2024-01-31", "2024-03-12T13:30:00Z", 9.9, release=3),
        _row("AAPL/close", "2024-03-07", "2024-03-07T21:00:00Z", 169),
        _row("AAPL/close", "2024-03-08", "2024-03-08T21:00:00Z", 170.73),
    ]


def _values(manifest):
    return {(i["entity"], i["event_time"]): i["value"] for i in model_inputs(manifest)}


# -- selection ----------------------------------------------------------------------------


def test_each_input_is_its_latest_vintage_known_at_the_cut():
    manifest = freeze(_rows(), as_of=AS_OF)
    assert _values(manifest) == {
        ("AAPL/close", "2024-03-07"): 169.0,
        ("AAPL/close", "2024-03-08"): 170.73,  # known exactly at the as-of time
        ("CPI", "2024-01-31"): 3.1,
    }
    earlier = freeze(_rows(), as_of=AS_OF, cut_time="2024-03-08T20:00:00Z")
    assert ("AAPL/close", "2024-03-08") not in _values(earlier)
    assert earlier["cut_lead_seconds"] == 3600.0
    assert _code(freeze, _rows(), as_of=AS_OF, cut_time="2024-03-08T22:00:00Z") == (
        "cut_after_as_of"
    )
    assert _code(freeze, _rows(), as_of="2020-01-01T00:00:00Z") == "snapshot_empty"


def test_rows_known_after_the_as_of_time_change_nothing():
    known = [row for row in _rows() if row["known_at"] <= AS_OF]
    expected = freeze(known, as_of=AS_OF)
    assert freeze(_rows(), as_of=AS_OF) == expected
    # Nothing but known_at is even looked at.
    broken = {"known_at": "2024-03-09T00:00:00Z", "value": "not a number", "entity": None}
    assert freeze([*known, broken], as_of=AS_OF) == expected


def test_a_later_closing_time_does_not_leak_and_an_earlier_one_withdraws():
    row = _row("X", "2024-03-01", "2024-03-02T00:00:00Z", 1.0)
    other = _row("Y", "2024-03-01", "2024-03-02T00:00:00Z", 2.0)
    later = {**row, "known_to": "2024-03-20T00:00:00Z"}
    assert freeze([later, other], as_of=AS_OF) == freeze([row, other], as_of=AS_OF)
    closed = {**row, "known_to": "2024-03-05T00:00:00Z"}
    assert _values(freeze([closed, other], as_of=AS_OF)) == {("Y", "2024-03-01"): 2.0}
    replaced = _row("X", "2024-03-01", "2024-03-05T00:00:00Z", 1.5)
    assert _values(freeze([closed, replaced], as_of=AS_OF)) == {("X", "2024-03-01"): 1.5}
    backwards = {**row, "known_to": row["known_at"]}
    assert _code(freeze, [backwards], as_of=AS_OF) == "known_to_invalid"


def test_release_numbers_order_rows_known_at_one_instant():
    at = "2024-03-02T00:00:00Z"
    two = [_row("X", "2024-03-01", at, 2.0, release=2), _row("X", "2024-03-01", at, 1.0, release=1)]
    assert _values(freeze(two, as_of=AS_OF)) == {("X", "2024-03-01"): 2.0}
    for releases in ((1, 1), (None, None), (None, 1)):
        rows = [_row("X", "2024-03-01", at, 1.0, release=release) for release in releases]
        assert _code(freeze, rows, as_of=AS_OF) == "vintage_ambiguous"


def test_a_release_number_may_not_fall_as_known_at_rises():
    def vintages(*releases):
        return [
            _row("X", "2024-03-01", f"2024-03-0{day}T00:00:00Z", float(day), release=release)
            for day, release in enumerate(releases, start=2)
        ]

    for falling in ((2, 1), (3, None, 1)):
        assert _code(freeze, vintages(*falling), as_of=AS_OF) == "release_order_conflict"
    for rising in ((1, 2, 3), (1, 1), (None, 1), (1, None, 2)):
        rows = vintages(*rising)
        assert _values(freeze(rows, as_of=AS_OF)) == {("X", "2024-03-01"): rows[-1]["value"]}
    # A conflict that starts after the cut is not looked at.
    after = _row("X", "2024-03-01", "2024-03-09T00:00:00Z", 9.0, release=0)
    assert freeze([*vintages(1, 2), after], as_of=AS_OF) == freeze(vintages(1, 2), as_of=AS_OF)


def test_a_closing_time_is_checked_only_up_to_the_cut():
    row = _row("X", "2024-03-01", "2024-03-02T00:00:00Z", 1.0)
    expected = freeze([row], as_of=AS_OF)
    for ignored in (
        "2024-03-08T21:00:01Z",
        "2024-03-10",  # no time of day, but after the cut in any reading
        "2024-03-10T00:00:00",  # no offset, likewise
        "9999-12-31T23:59:59-14:00",  # out of range in UTC
    ):
        assert freeze([{**row, "known_to": ignored}], as_of=AS_OF) == expected
    # These could be a withdrawal before the cut.
    for unclear, code in (
        ("2024-03-05", "time_invalid"),
        ("2024-03-09", "time_invalid"),
        ("2024-03-05T00:00:00", "time_mixed"),
        ("soon", "time_invalid"),
        (7, "time_invalid"),
    ):
        assert _code(freeze, [{**row, "known_to": unclear}], as_of=AS_OF) == code


# -- ages ---------------------------------------------------------------------------------


def test_every_input_carries_its_ages():
    first, _, cpi = model_inputs(freeze(_rows(), as_of=AS_OF))
    assert first["age_seconds"] == 86400.0
    assert first["event_age_seconds"] == 86400.0 + 21 * 3600
    assert cpi["age_seconds"] == (7 * 24 + 7.5) * 3600
    assert cpi["delay_seconds"] is None
    upcoming = freeze([_row("EPS", "2024-03-10", "2024-03-01T00:00:00Z", 1.0)], as_of=AS_OF)
    assert upcoming["inputs"][0]["event_age_seconds"] < 0
    # Counted back from the as-of time, not from the cut.
    cut = freeze(_rows()[:2], as_of=AS_OF, cut_time="2024-03-05T00:00:00Z")
    assert cut["inputs"][0]["age_seconds"] == cpi["age_seconds"]


# -- digest -------------------------------------------------------------------------------


def test_the_digest_depends_on_content_and_not_on_order_or_spelling():
    manifest = freeze(_rows(), as_of=AS_OF)
    rows = [dict(reversed(row.items())) for row in _rows()]
    random.Random(3).shuffle(rows)
    assert freeze(rows, as_of=AS_OF) == manifest
    spelled = [
        {
            "series": row["entity"],
            "event_time": row["event_time"],
            "known_from": row["known_at"].replace("Z", "+00:00"),
            "value": float(row["value"]),
            "revision": row.get("release"),
        }
        for row in _rows()
    ]
    offset = "2024-03-08T16:00:00-05:00"
    assert freeze(spelled, as_of=offset) == manifest
    assert freeze(_rows(), as_of=datetime(2024, 3, 8, 21, tzinfo=UTC)) == manifest


def test_any_change_of_a_value_changes_the_digest():
    before = freeze(_rows(), as_of=AS_OF)["snapshot_digest"]
    changed = _rows()
    changed[1]["value"] = math.nextafter(3.1, 4)
    assert freeze(changed, as_of=AS_OF)["snapshot_digest"] != before
    assert freeze(_rows(), as_of="2024-03-08T21:00:01Z")["snapshot_digest"] != before


def test_verify_catches_edits_even_when_resealed():
    manifest = freeze(_rows(), as_of=AS_OF, delays={"CPI": 60, "AAPL/close": 0})
    assert verify(manifest)
    assert verify(json.loads(json.dumps(manifest)))

    def edited(reseal, **changes):
        body = json.loads(json.dumps(manifest))
        body["inputs"][0].update(changes)
        if reseal:
            del body["snapshot_digest"]
            body["snapshot_digest"] = digest(body)
        return body

    assert not verify(edited(False, value=1.0))
    assert verify(edited(True, value=1.0))  # a consistent snapshot, with another digest
    assert not verify(edited(True, age_seconds=1.0))
    assert not verify(edited(True, known_at="2024-03-09T00:00:00Z"))
    assert not verify(edited(True, note="extra"))
    for broken in (None, {}, [], {**manifest, "inputs": 3}, {**manifest, "extra": 1}):
        assert not verify(broken)


def test_compare_lists_every_difference():
    live = freeze(_rows(), as_of=AS_OF)
    assert compare(live, freeze(_rows(), as_of=AS_OF))["same"] is True
    rows = _rows()
    rows[1]["value"] = 3.2
    rows[3] = _row("MSFT/close", "2024-03-07", "2024-03-07T21:00:00Z", 400)
    found = compare(live, freeze(rows, as_of=AS_OF))
    assert found["same"] is False and found["header_differences"] == []
    assert found["only_in_live"] == [{"entity": "AAPL/close", "event_time": "2024-03-07"}]
    assert found["only_in_rebuilt"] == [{"entity": "MSFT/close", "event_time": "2024-03-07"}]
    (change,) = found["changed"]
    assert (change["live"]["value"], change["rebuilt"]["value"]) == (3.1, 3.2)
    moved = compare(live, freeze(_rows(), as_of=AS_OF, cut_time="2024-03-08T20:59:00Z"))
    assert moved["header_differences"] == ["cut_time", "cut_lead_seconds"]
    assert _code(compare, live, {**live, "as_of": "x"}) == "snapshot_invalid"


# -- refusals -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"value": math.nan}, "value_invalid"),
        ({"value": math.inf}, "value_invalid"),
        ({"value": None}, "value_invalid"),
        ({"value": True}, "value_invalid"),
        ({"value": "3"}, "value_invalid"),
        ({"value": 2**53 + 1}, "value_invalid"),
        ({"value": 10**400}, "value_invalid"),
        ({"entity": ""}, "value_invalid"),
        ({"series": "other"}, "field_conflict"),
        ({"known_from": "2024-03-03T00:00:00Z"}, "field_conflict"),
        ({"release": 1.5}, "release_invalid"),
        ({"known_at": None}, "time_invalid"),
        ({"known_at": "2024-03-02"}, "time_invalid"),
        ({"known_at": "yesterday"}, "time_invalid"),
        ({"known_at": "2024-03-02T00:00:00"}, "time_mixed"),
        ({"event_time": "2024-03-01T00:00:00"}, "time_mixed"),
        ({"event_time": "2024Q1"}, "time_invalid"),
    ],
)
def test_bad_rows_are_refused(changes, code):
    row = {**_row("X", "2024-03-01", "2024-03-02T00:00:00Z", 1.0), **changes}
    assert _code(freeze, [row], as_of=AS_OF) == code


def test_times_without_an_offset_work_when_all_lack_one():
    rows = [_row("X", "2024-03-01", "2024-03-02T00:00:00", 1.0)]
    manifest = freeze(rows, as_of="2024-03-03T00:00:00")
    assert manifest["as_of"] == "2024-03-03T00:00:00" and verify(manifest)
    assert _code(freeze, rows, as_of=AS_OF) == "time_mixed"
    assert _code(freeze, rows, as_of="2024-03-03") == "time_invalid"


def test_one_entity_cannot_mix_days_and_instants():
    rows = [
        _row("X", "2024-03-01", "2024-03-02T00:00:00Z", 1.0),
        _row("X", "2024-03-01T00:00:00Z", "2024-03-02T00:00:00Z", 1.0),
    ]
    assert _code(freeze, rows, as_of=AS_OF) == "event_time_mixed"
    assert _code(freeze, {"a": 1}, as_of=AS_OF) == "rows_invalid"
    assert _code(freeze, [1], as_of=AS_OF) == "rows_invalid"


# -- CLI ----------------------------------------------------------------------------------


def _payloads():
    delays = {"CPI": 60, "AAPL/close": 0}
    before = freeze(_rows(), as_of="2024-03-07T21:00:00Z", delays=delays)
    now = freeze(_rows(), as_of=AS_OF, delays=delays)
    linear = {"intercept": 0.5, "coefficients": {"CPI": 2.0, "AAPL/close": 0.01}}
    entry = {"period": "p1", "as_of": AS_OF, "cut_lead_seconds": 0, "delays": delays}
    return {
        "freeze": {"rows": _rows(), "as_of": AS_OF},
        "rebuild": {"rows": _rows(), "schedule": [entry], "live": {"p1": now}},
        "nudge": {
            "rows": _rows(),
            "snapshot": now,
            "linear_weights": linear,
            "quantile": 0.9,
            "min_revisions": 1,
            "tolerance": 0.5,
            "scale": "absolute",
        },
        "attribution": {
            "previous_snapshot": before,
            "current_snapshot": now,
            "previous_linear_weights": linear,
            "current_linear_weights": {**linear, "intercept": 1.0},
            "revision_threshold": 0.1,
        },
        "gap": {
            "periods": [
                {
                    "period": f"2024-03-0{day}",
                    "predicted_return": 0.01,
                    "realized_return": 0.001 * day,
                    "disagreement": day,
                    "evidence_class": "replay",
                }
                for day in range(1, 5)
            ],
            "floor": 0.5,
            "persistence": 2,
            "min_predicted_return": 0.0,
            "correlation_threshold": 0.5,
            "min_periods": 3,
        },
        "margins": {
            "periods": [
                {
                    "period": "2024-03-01",
                    "planned": {"A": 0.1},
                    "actual": {"A": 0.11},
                    "evidence_class": "replay",
                }
            ],
            "quantile": 0.95,
            "multiplier": 1.5,
            "min_periods": 1,
        },
    }


@pytest.fixture
def enabled(monkeypatch):
    """The trading module on this instance; tests switch it off with ``enabled["on"] = False``."""
    state = {"on": True}
    monkeypatch.setattr(trading_plugins, "configure_for_state", lambda *a, **k: None)
    monkeypatch.setattr(trading_plugins, "trading_enabled", lambda: state["on"])
    return state


def _run(action: str, path: Path) -> int:
    parser = argparse.ArgumentParser()
    snapshot_cli.add_parser(parser.add_subparsers(required=True))
    arguments = parser.parse_args(["snapshot", action, "--input", str(path)])
    return trading_plugins.run_trading_cli(arguments)


def _write(path: Path, payload) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _keys(item)


def test_the_entry_point_names_the_parser():
    project = tomllib.loads((PKG / "pyproject.toml").read_text("utf-8"))["project"]
    assert project["name"] == "tessera-trading-snapshot"
    assert project["dependencies"] == []
    assert project["entry-points"] == {
        "tessera.trading.cli": {"snapshot": "tessera_trading_snapshot.cli:add_parser"}
    }


@pytest.mark.parametrize("action", VERBS)
def test_each_verb_prints_a_sealed_result_without_a_verdict(action, enabled, tmp_path, capsys):
    path = _write(tmp_path / "input.json", {"evidence_class": "replay", **_payloads()[action]})
    assert _run(action, path) == 0
    first = capsys.readouterr().out
    out = json.loads(first)
    assert out["sha256"] == digest(out["record"])
    record = out["record"]
    assert record["kind"] == f"snapshot_{action}" and record["evidence_class"] == "replay"
    assert record["synthetic"] is (action == "nudge")
    assert record.get("label") == ("synthetic" if action == "nudge" else None)
    assert not VERDICT_WORDS & set(_keys(record))
    assert _run(action, path) == 0
    assert capsys.readouterr().out == first


@pytest.mark.parametrize("action", VERBS)
def test_every_verb_refuses_while_the_module_is_disabled(action, enabled, tmp_path, capsys):
    enabled["on"] = False
    # Refused before the input is read: the file does not exist.
    assert _run(action, tmp_path / "absent.json") == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("trading_module_disabled:")


def _refused_for_state(state: Path, tmp_path: Path, capsys) -> str:
    """The refusal of a valid request on ``state``, which nothing here patches."""
    path = _write(tmp_path / "input.json", {"evidence_class": "live", **_payloads()["freeze"]})
    arguments = ["snapshot", "--state-dir", str(state), "freeze", "--input", str(path)]
    assert snapshot_cli.main(arguments) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("trading_module_disabled:")
    return captured.err


def test_a_real_instance_without_the_module_is_refused(tmp_path, capsys):
    research_modules.reset_modules()  # whatever another test registered in this process
    database, _ = initialize_state(tmp_path / "state")
    before = database.read_bytes()
    assert "is not enabled" in _refused_for_state(tmp_path / "state", tmp_path, capsys)
    assert database.read_bytes() == before


def test_a_control_plane_that_fails_to_import_is_refused(tmp_path, capsys, monkeypatch):
    def broken(name):
        raise RuntimeError(name)

    module = types.ModuleType("tessera_control.trading_plugins")
    module.__getattr__ = broken  # not an ImportError
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert "is unavailable" in _refused_for_state(tmp_path, tmp_path, capsys)


def test_cli_refusals_exit_2_with_a_code(enabled, tmp_path, capsys):
    def refused(payload, action="freeze") -> str:
        path = tmp_path / "input.json"
        if isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            _write(path, payload)
        assert _run(action, path) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        return captured.err.split(":")[0]

    good = {"evidence_class": "live", **_payloads()["freeze"]}
    assert refused(_payloads()["freeze"]) == "evidence_class_missing"
    assert refused({**good, "evidence_class": "paper"}) == "evidence_class_invalid"
    assert refused({**good, "synthetic": "no"}) == "input_invalid"
    assert refused({**good, "cut": AS_OF}) == "input_invalid"
    assert refused({"evidence_class": "live", "rows": []}) == "input_invalid"
    assert refused("[]") == "input_invalid"
    assert refused("{") == "input_invalid"
    assert refused('{"rows": 1, "rows": 2}') == "input_invalid"
    tagged = [{**row, "evidence_class": "revised"} for row in _rows()]
    assert refused({**good, "rows": tagged}) == "mixed_evidence_class"
    rebuild = {"evidence_class": "live", **_payloads()["rebuild"]}
    assert refused(rebuild, "rebuild") == "evidence_class_invalid"
    # Policy numbers have no default anywhere.
    for action, name in (
        ("nudge", "tolerance"),
        ("attribution", "revision_threshold"),
        ("nudge", "scale"),
        ("gap", "floor"),
        ("gap", "min_periods"),
        ("margins", "quantile"),
    ):
        payload = {"evidence_class": "replay", **_payloads()[action]}
        assert refused({**payload, name: None}, action) == "parameter_missing"
        del payload[name]
        assert refused(payload, action) == "input_invalid"
    assert _run("freeze", tmp_path / "absent.json") == 2
    assert capsys.readouterr().err.startswith("input_unreadable:")


def _evaluated(action, evidence_class="replay", **changes):
    payload = {"evidence_class": evidence_class, **_payloads()[action], **changes}
    return snapshot_cli.evaluate(action, payload)["record"]


@pytest.mark.parametrize("action", ["gap", "margins"])
def test_every_period_declares_the_class_of_the_record(action):
    periods = _payloads()[action]["periods"]
    assert _evaluated(action)["evidence_class"] == "replay"
    assert _code(_evaluated, action, "live") == "mixed_evidence_class"
    untagged = [{k: v for k, v in p.items() if k != "evidence_class"} for p in periods]
    assert _code(_evaluated, action, periods=untagged) == "evidence_class_missing"
    unset = [{**p, "evidence_class": None} for p in periods]
    assert _code(_evaluated, action, periods=unset) == "evidence_class_missing"


@pytest.mark.parametrize("action", ["freeze", "rebuild", "nudge"])
def test_rows_declare_a_class_all_or_not_at_all(action):
    tagged = [{**row, "evidence_class": "replay"} for row in _rows()]
    assert _evaluated(action, rows=tagged)["evidence_class"] == "replay"
    partly = [*tagged[:-1], _rows()[-1]]
    assert _code(_evaluated, action, rows=partly) == "evidence_class_missing"


def test_snapshot_classes_must_be_the_class_of_the_record():
    both = ("previous_evidence_class", "current_evidence_class")
    for action, fields in (("nudge", ("snapshot_evidence_class",)), ("attribution", both)):
        assert _evaluated(action, **dict.fromkeys(fields, "replay"))["evidence_class"] == "replay"
        assert _code(_evaluated, action, **dict.fromkeys(fields, "live")) == "mixed_evidence_class"
    mixed = dict(zip(both, ("replay", "live"), strict=True))
    assert _code(_evaluated, "attribution", **mixed) == "mixed_evidence_class"
    assert _code(_evaluated, "attribution", current_evidence_class="replay") == (
        "evidence_class_missing"
    )


def test_entities_and_periods_may_be_named_like_labels():
    names = ("synthetic", "evidence_class")
    rows = [
        _row(name, "2024-03-01", f"2024-03-0{day}T00:00:00Z", float(day))
        for name in names
        for day in (2, 3)
    ]
    delays = dict.fromkeys(names, 60)
    now = freeze(rows, as_of=AS_OF, delays=delays)
    linear = {"intercept": 0.0, "coefficients": dict.fromkeys(names, 1.0)}
    entry = {"as_of": AS_OF, "cut_lead_seconds": 0, "delays": delays}
    records = {
        "freeze": _evaluated("freeze", rows=rows, delays=delays),
        "attribution": _evaluated(
            "attribution",
            previous_snapshot=now,
            current_snapshot=now,
            previous_linear_weights=linear,
            current_linear_weights=linear,
        ),
        **{
            f"rebuild {name}": _evaluated(
                "rebuild", rows=rows, schedule=[{**entry, "period": name}], live={name: now}
            )
            for name in names
        },
    }
    for record in records.values():
        assert record["synthetic"] is False and record["evidence_class"] == "replay"
    # The nudge test is synthetic itself; its families may have these names too.
    families = dict(zip(names, reversed(names), strict=True))
    nudged = _evaluated("nudge", rows=rows, snapshot=now, linear_weights=linear, families=families)
    assert nudged["evidence_class"] == "replay"
    # A label beside such a mapping still counts.
    marked = [{**row, "synthetic": True} for row in rows]
    assert _evaluated("freeze", rows=marked, delays=delays)["label"] == "synthetic"


def test_json_nested_too_deeply_is_a_coded_refusal(enabled, tmp_path, capsys, monkeypatch):
    path = tmp_path / "input.json"
    good = json.dumps({"evidence_class": "live", **_payloads()["freeze"]})
    # The first parses and fails only when walked; the second is too deep for the parser.
    for depth in (3000, 200_000):
        nested = "[" * depth + "]" * depth
        path.write_text(good.replace('"release": 1', f'"note": {nested}'), encoding="utf-8")
        assert _run("freeze", path) == 2
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err.startswith("input_invalid:")

    def too_deep(*_):
        raise RecursionError

    monkeypatch.setattr(snapshot_cli, "evaluate", too_deep)
    path.write_text("{}", encoding="utf-8")
    assert _run("freeze", path) == 2
    assert capsys.readouterr().err.startswith("input_invalid:")


# -- imports ------------------------------------------------------------------------------


def _imports(nodes) -> set[tuple[str, str | None]]:
    found = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            found |= {(item.name, None) for item in node.names}
        elif isinstance(node, ast.ImportFrom) and not node.level:
            found |= {(node.module, item.name) for item in node.names}
    return found


def _import_time(tree):
    """Every node that runs on import: all but the bodies of functions."""
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            stack.extend(ast.iter_child_nodes(node))


def test_the_package_imports_only_the_standard_library_and_public_core_names():
    allowed = {*sys.stdlib_module_names, "tessera_trading_snapshot"}
    core = {}
    files = sorted((PKG / "src").rglob("*.py"))
    assert {"freeze.py", "delays.py", "nudge.py", "cli.py"} <= {f.name for f in files}
    for path in files:
        tree = ast.parse(path.read_text("utf-8"))
        for module, _ in _imports(_import_time(tree)):
            assert module.split(".")[0] in allowed, f"{path.name} imports {module}"
        for module, name in _imports(ast.walk(tree)):
            if module.split(".")[0] not in allowed:
                core.setdefault(path.name, set()).add((module, name))
    assert core == {
        "cli.py": {
            ("tessera_control.trading_plugins", "configure_for_state"),
            ("tessera_control.trading_plugins", "trading_enabled"),
        }
    }
