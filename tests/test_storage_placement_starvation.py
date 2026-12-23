"""Placement behind outputs that can never be placed, and paging the status past one page."""

# ruff: noqa: F811
from __future__ import annotations

import argparse
import json

import pytest
from platform_storage_fixture import r2_state, standin_registry
from s3_standin import s3_standin  # noqa: F401
from test_stage_output_storage import _add_label, _raw, _refs, _seed

from tessera_control import stage_output_storage, storage_cli
from tessera_control.stage_output_storage import (
    place_stage_outputs,
    report_failed,
    stage_output_status,
)
from tessera_control.storage_placement_run import placement_run


@pytest.fixture
def world(tmp_path, s3_standin, monkeypatch):
    monkeypatch.setattr(stage_output_storage, "SCAN_FACTOR", 2)
    monkeypatch.setattr("tessera_control.storage_placement_run.SCAN_FACTOR", 2)
    state = r2_state(tmp_path, s3_standin)
    return state, s3_standin, standin_registry(state, s3_standin)


def _held(state, count: int = 5, **over) -> None:
    options = {"campaign": "camp-lic", "labels": ["unlabelled", "vendor-x"], **over}
    _seed(state, {f"held{i}": b"licensed %d" % i for i in range(count)}, **options)


def _missing(state, count: int = 5) -> None:
    """Outputs whose artifacts are gone: scanned, never attempted, not in any label row."""
    ids = _seed(state, {f"gone{i}": b"gone %d" % i for i in range(count)}, campaign="camp-gone")
    connection = _raw(state)
    try:
        marks = ",".join("?" for _ in ids)
        connection.execute(f"DELETE FROM artifacts WHERE id IN ({marks})", list(ids.values()))
    finally:
        connection.close()


def _cli(state, *words, registry=None) -> int:
    parser = argparse.ArgumentParser()
    storage_cli.add_parser(parser.add_subparsers(dest="command"))
    arguments = parser.parse_args(["storage", words[0], "--state-dir", str(state), *words[1:]])
    return storage_cli.run(arguments, registry=registry)


def test_a_scan_capped_without_an_attempt_is_starved_and_failed(world):
    state, standin, registry = world
    _held(state)
    report = place_stage_outputs(state, registry=registry, limit=1)
    assert report["scanned"] == 2 and report["starved"] is True and report_failed(report)
    assert report["next_cursor"] and standin.requests == []
    rest = place_stage_outputs(state, registry=registry, limit=4)
    assert rest["scanned"] == 5 and "starved" not in rest and not report_failed(rest)


def test_an_index_that_ends_at_the_scan_cap_is_not_starved(world, capsys):
    state, _, registry = world
    _missing(state, 2)  # exactly the cap for limit 1
    report = place_stage_outputs(state, registry=registry, limit=1)
    assert report["scanned"] == 2 and report["counts"] == {"local_missing": 2}
    assert "starved" not in report and report["next_cursor"] is None
    assert not report_failed(report)
    assert _cli(state, "place-stage-outputs", "--limit", "1", registry=registry) == 0
    capsys.readouterr()
    command = ("placement-run", "--limit", "1", "--max-batches", "1")
    assert _cli(state, *command, registry=registry) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["starved"] is False and receipt["index_exhausted"] is True
    _missing(state, 1)  # one row more than the cap
    assert place_stage_outputs(state, registry=registry, limit=1)["starved"] is True


def test_an_attempt_within_the_scan_is_not_starved(world):
    state, _, registry = world
    _seed(state, {"free": b"placeable"})
    report = place_stage_outputs(state, registry=registry, limit=1)
    assert report["counts"] == {"verified": 1} and "starved" not in report


def test_terminally_held_rows_are_left_out_of_the_scan_but_counted(world):
    state, _, registry = world
    _held(state)
    _seed(state, {"free": b"placeable"}, campaign="camp-free")
    report = place_stage_outputs(state, registry=registry, limit=1, skip_terminal_held=True)
    assert report["counts"] == {"verified": 1} and report["scanned"] == 1
    assert report["held_excluded"] == 5 and "starved" not in report
    statuses = [o["status"] for o in stage_output_status(state)["outputs"]]
    assert sorted(statuses) == ["held_local_licensed"] * 5 + ["verified"]


@pytest.mark.parametrize("labels", [None, [], ["unlabelled"], ["cc0"]])
def test_rows_that_may_become_placeable_are_still_scanned(world, labels):
    state, _, registry = world
    _seed(state, {"result": b"bytes"}, labels=labels)
    report = place_stage_outputs(state, registry=registry, dry_run=True, skip_terminal_held=True)
    assert report["held_excluded"] == 0 and report["scanned"] == 1
    held = labels in (None, [])
    assert report["counts"] == ({"held_local": 1} if held else {"pending": 1})


def test_a_placed_copy_of_a_later_licensed_output_is_still_reported(world):
    state, _, registry = world
    _seed(state, {"result": b"bytes"})
    assert place_stage_outputs(state, registry=registry)["counts"] == {"verified": 1}
    _add_label(state, "camp-1", "a", "vendor-x")
    report = place_stage_outputs(state, registry=registry, skip_terminal_held=True)
    assert report["counts"] == {"placed_licensed_violation": 1} and report_failed(report)
    assert report["held_excluded"] == 0  # it is placed: a violation, not a held row


def test_unreadable_labels_are_not_terminal():
    for text in (None, "", "not json", "{}", "[]", "[7]", '["unlabelled"]'):
        assert stage_output_storage._terminal_held(text) == 0
    assert stage_output_storage._terminal_held('["unlabelled", "vendor-x"]') == 1
    assert stage_output_storage._terminal_held('["unknown-lineage"]') == 1


def test_the_commands_place_behind_held_rows_and_exit_zero(world, capsys):
    state, _, registry = world
    _held(state, 9)
    _seed(state, {"one": b"placeable 1", "two": b"placeable 2"}, campaign="camp-free")
    assert _cli(state, "place-stage-outputs", "--limit", "1", registry=registry) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["counts"] == {"verified": 1} and first["held_excluded"] == 9
    assert _cli(state, "placement-run", "--limit", "1", registry=registry) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["counts"] == {"verified": 1} and receipt["held_excluded"] == 9
    assert receipt["starved"] is False and len(_refs(state)) == 2


def test_the_commands_exit_nonzero_when_other_rows_starve_them(world, capsys):
    state, _, registry = world
    _missing(state)
    assert _cli(state, "place-stage-outputs", "--limit", "1", registry=registry) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["starved"] is True and report["counts"] == {"local_missing": 2}
    command = ("placement-run", "--limit", "1", "--max-batches", "1")
    assert _cli(state, *command, registry=registry) == 1
    receipt = json.loads(capsys.readouterr().out)
    assert (receipt["status"], receipt["reason"]) == ("failed", "starved")
    assert receipt["starved"] is True and receipt["exit_code"] == 1
    assert receipt["cursor_after"]  # the next run still looks further


def test_a_run_that_scans_held_rows_only_reports_starvation_as_information(world):
    state, _, registry = world
    _held(state)
    receipt = placement_run(state, registry=registry, limit=1, max_batches=1)
    assert receipt["starved"] is True and receipt["exit_code"] == 0
    skipping = placement_run(state, registry=registry, limit=1, skip_terminal_held=True)
    assert skipping["exit_code"] == 0 and skipping["scanned"] == 0
    assert skipping["held_excluded"] == 5


# -- status paging --------------------------------------------------------------------------------


def _pages(state, **over) -> list[dict]:
    pages, cursor = [], None
    while True:
        page = stage_output_status(state, cursor=cursor, **over)
        pages.append(page)
        cursor = page.get("next_cursor")
        if cursor is None:
            return pages


def test_status_pages_through_every_output_once(world):
    state, _, _ = world
    _seed(state, {f"o{i}": b"output %d" % i for i in range(7)})
    pages = _pages(state, limit=3)
    assert [len(page["outputs"]) for page in pages] == [3, 3, 1]
    assert [page["truncated"] for page in pages] == [True, True, False]
    names = [item["name"] for page in pages for item in page["outputs"]]
    assert names == [f"o{i}" for i in range(7)]
    assert "next_cursor" not in pages[-1]


def test_an_exactly_full_last_page_is_not_truncated(world):
    state, _, _ = world
    _seed(state, {f"o{i}": b"output %d" % i for i in range(3)})
    [page] = _pages(state, limit=3)
    assert len(page["outputs"]) == 3 and page["truncated"] is False


def test_status_past_one_thousand_rows_from_the_command(world, capsys, monkeypatch):
    state, _, _ = world
    monkeypatch.setattr(stage_output_storage, "classify", lambda *args, **kwargs: [])
    _seed(state, {f"o{i:04d}": b"" for i in range(1003)})
    assert _cli(state, "stage-outputs") == 0
    first = json.loads(capsys.readouterr().out)
    assert len(first["outputs"]) == 1000 and first["truncated"] is True
    assert _cli(state, "stage-outputs", "--cursor", first["next_cursor"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert len(second["outputs"]) == 3 and second["truncated"] is False
    seen = {item["name"] for item in [*first["outputs"], *second["outputs"]]}
    assert len(seen) == 1003


def test_bad_cursors_and_limits_are_refused(world, capsys):
    state, _, _ = world
    assert _cli(state, "stage-outputs", "--cursor", "nonsense") == 2
    assert "next_cursor" in capsys.readouterr().err
    for limit in (0, 1001, True):
        with pytest.raises(ValueError, match="limit"):
            stage_output_status(state, limit=limit)
