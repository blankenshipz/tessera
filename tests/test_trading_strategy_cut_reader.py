"""Reading v1 and segmented v2 cuts for a strategy run. Synthetic rows only."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

_PACKAGE = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-strategy"
if str(_PACKAGE / "src") not in sys.path:
    sys.path.insert(0, str(_PACKAGE / "src"))

from tessera_trading_strategy import cut_reader  # noqa: E402
from tessera_trading_strategy.cut_reader import inspect_cut, read_cut_rows  # noqa: E402
from tessera_trading_strategy.errors import (  # noqa: E402
    LATEST_MODE_FORBIDDEN,
    SEGMENT_DIGEST_MISMATCH,
    StrategyError,
)

from tessera_control import dated_rows  # noqa: E402
from tessera_control.dated_rows import (  # noqa: E402
    CutSource,
    DatedRowLog,
    NewObservation,
    write_cut,
    write_log_export,
)
from tessera_control.dated_rows_segments import write_segmented_cut  # noqa: E402
from tessera_control.segment_store import SegmentStore  # noqa: E402

CONNECTOR = "tests.batch"
SOURCE = CutSource(CONNECTOR, "synthetic", "source")
AS_OF = "2022-02-20T00:00:00Z"
VERSIONS = ("v1", "v2")


def _obs(entity, value, event, known, **more):
    return NewObservation(
        entity=entity,
        field="close",
        event_time=f"{event}T21:00:00Z",
        known_at=f"{known}T22:00:00Z",
        source=CONNECTOR,
        payload_sha256="a" * 64,
        value=value,
        **more,
    )


@pytest.fixture
def log(tmp_path):
    log = DatedRowLog(tmp_path / "logs" / "rows.jsonl")
    log.append(
        [
            _obs("a", 1.5, "2021-12-31", "2021-12-31"),
            _obs("a", 2, "2022-01-03", "2022-01-03"),
            _obs("a", 3, "2022-01-03", "2022-01-05"),  # a restatement
            _obs("a", 4, "2022-01-03", "2022-02-25"),  # known only after the cut
            _obs("b\u2028é", "text\u2028é", "2022-01-04", "2022-01-04"),
            _obs("c", 5, "2022-01-04", "2022-01-04", attributes=(("k", "v"),)),
            _obs("c", None, "2022-01-04", "2022-01-06", retracted=True),
        ],
        recorded_at="2022-03-01T00:00:00Z",
    )
    return log


def _cut(log, tmp_path, version, mode="vintages", **options) -> Path:
    """A cut directory as a stage sees it: for v2, with each segment at its listed path."""
    directory = tmp_path / "inputs" / f"{version}-{mode}"
    options = {"as_of": AS_OF, "mode": mode, "sources": [SOURCE]} | options
    if version == "v1":
        write_cut(log, directory, **options)
        return directory
    store = SegmentStore(tmp_path / "data")
    manifest = write_segmented_cut(log, directory, store=store, **options)
    for entry in manifest["segments"]:
        path = directory / entry["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        with store.open(entry["sha256"]) as handle:
            path.write_bytes(handle.read())
    return directory


def _refused(code, call, *args) -> str:
    with pytest.raises(StrategyError) as caught:
        call(*args)
    assert caught.value.code == code
    return caught.value.detail


def _read(directory):
    return list(read_cut_rows(directory))


def _rows_files(directory) -> list[Path]:
    return sorted(directory.rglob("*.jsonl"))


def _edit(directory, change) -> None:
    path = directory / "dated-rows.json"
    manifest = json.loads(path.read_bytes())
    change(manifest)
    path.write_text(json.dumps(manifest))


def test_the_repeated_names_are_cores():
    names = ("CUT_MANIFEST", "CUT_ROWS", "CUT_VERSION_V2")
    assert all(getattr(cut_reader, name) == getattr(dated_rows, name) for name in names)
    assert cut_reader.CUT_VERSION_V1 == dated_rows.CUT_VERSION


@pytest.mark.parametrize("version", VERSIONS)
def test_rows_round_trip(log, tmp_path, version):
    expected = [view.to_json() for view in log.vintages(AS_OF)]
    assert len(expected) == 6 and 4 not in [row["value"] for row in expected]
    rows = read_cut_rows(_cut(log, tmp_path, version))
    assert iter(rows) is rows  # a stream, not a list

    def order(row):
        return row["event_time"], row["entity"], row["release"]

    assert sorted(rows, key=order) == sorted(expected, key=order)


def test_a_month_in_several_parts_is_read_in_the_listed_order(log, tmp_path):
    directory = _cut(log, tmp_path, "v2", segment_max_bytes=1)
    info = inspect_cut(directory)
    assert [file.path.split("/", 2)[2] for file in info.files] == [
        "2021-12/part-0000.jsonl",
        "2022-01/part-0000.jsonl",
        "2022-01/part-0001.jsonl",
        "2022-01/part-0002.jsonl",
    ]
    assert [row["value"] for row in _read(directory)] == [1.5, 2, 3, "text\u2028é", 5, None]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_cut_without_rows_is_empty(log, tmp_path, version):
    directory = _cut(log, tmp_path, version, as_of="2020-01-01T00:00:00Z")
    assert _read(directory) == [] and inspect_cut(directory).row_count == 0


@pytest.mark.parametrize("mode", ["vintages", "latest"])
@pytest.mark.parametrize("version", VERSIONS)
def test_the_metadata_of_either_mode_can_be_inspected(log, tmp_path, version, mode):
    directory = _cut(log, tmp_path, version, mode)
    info = inspect_cut(str(directory))
    digest = hashlib.sha256((directory / "dated-rows.json").read_bytes()).hexdigest()
    assert info.cut_id == info.manifest_sha256 == digest
    assert (info.version, info.mode, info.as_of) == (f"tessera-dated-rows-{version}", mode, AS_OF)
    assert info.row_count == (6 if mode == "vintages" else 3)


@pytest.mark.parametrize("version", VERSIONS)
def test_a_latest_cut_is_refused_before_any_row(log, tmp_path, version):
    directory = _cut(log, tmp_path, version, "latest")
    assert "vintages" in _refused(LATEST_MODE_FORBIDDEN, read_cut_rows, directory)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    "damage",
    [
        lambda data: data.replace(b'"value":2}', b'"value":9}'),  # same size, still JSON
        lambda data: data[:-1],
        lambda data: data + data,
        lambda data: b"",
    ],
    ids=["changed", "cut_short", "doubled", "emptied"],
)
def test_a_tampered_rows_file_gives_none_of_its_rows(log, tmp_path, version, damage):
    directory = _cut(log, tmp_path, version)
    path = _rows_files(directory)[-1]
    before = path.read_bytes()
    path.write_bytes(damage(before))
    assert path.read_bytes() != before
    seen = []
    detail = _refused(SEGMENT_DIGEST_MISMATCH, lambda: seen.extend(read_cut_rows(directory)))
    assert str(path.relative_to(directory)) in detail
    seen = []
    with pytest.raises(StrategyError):
        for row in read_cut_rows(directory):
            seen.append(row["event_time"][:7])
    assert seen == ([] if version == "v1" else ["2021-12"])  # only the intact earlier segment


@pytest.mark.parametrize("version", VERSIONS)
def test_a_missing_rows_file_is_refused_before_any_row(log, tmp_path, version):
    directory = _cut(log, tmp_path, version)
    path = _rows_files(directory)[-1]
    path.unlink()
    detail = _refused(SEGMENT_DIGEST_MISMATCH, read_cut_rows, directory)
    assert str(path.relative_to(directory)) in detail


def test_a_missing_or_unreadable_manifest_is_refused(tmp_path):
    _refused(SEGMENT_DIGEST_MISMATCH, inspect_cut, tmp_path)
    for content in (b"{", b"[]", b"\xff", b'{"version":"tessera-dated-rows-v3"}'):
        (tmp_path / "dated-rows.json").write_bytes(content)
        _refused(SEGMENT_DIGEST_MISMATCH, inspect_cut, tmp_path)


def test_a_log_export_is_not_a_cut(log, tmp_path):
    write_log_export(log, tmp_path / "export", sources=[SOURCE])
    assert "as_of_cut" in _refused(SEGMENT_DIGEST_MISMATCH, read_cut_rows, tmp_path / "export")


@pytest.mark.parametrize(
    ("version", "change"),
    [
        ("v1", lambda m: m.update(rows_path="../dated-rows.jsonl")),
        ("v1", lambda m: m.update(rows_sha256=None)),
        ("v1", lambda m: m.update(row_count=5)),
        ("v1", lambda m: m.update(mode="other")),
        ("v1", lambda m: m.pop("as_of")),
        ("v2", lambda m: m["segments"][0].update(path="segments/../2022-01/part-0000.jsonl")),
        ("v2", lambda m: m["segments"][0].update(sha256="0" * 64)),
        ("v2", lambda m: m["segments"].pop()),
        ("v2", lambda m: m["segments"].append(m["segments"][0])),
        ("v2", lambda m: m.update(segments=None)),
        ("v2", lambda m: m.update(segments_root="0" * 64)),
        ("v2", lambda m: m.update(row_count=5)),
    ],
)
def test_a_manifest_that_does_not_hold_together_is_refused(log, tmp_path, version, change):
    directory = _cut(log, tmp_path, version)
    _edit(directory, change)
    _refused(SEGMENT_DIGEST_MISMATCH, _read, directory)
