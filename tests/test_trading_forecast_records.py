"""``tessera-trading-forecast-v1``, the scorecard references and the CLI. All data is synthetic."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages" / "tessera-trading-forecast"
if str(PACKAGE / "src") not in sys.path:
    sys.path.insert(0, str(PACKAGE / "src"))

from tessera_trading_forecast import cli, scorecard_refs  # noqa: E402
from tessera_trading_forecast.records import (  # noqa: E402
    COLUMNS,
    QUANTILE_IDS,
    QUANTILE_LEVELS,
    ForecastFile,
    ForecastRecordError,
    ForecastRow,
    fingerprint,
    forecast_filename,
    parse_forecast_bytes,
    quantile_rows,
    rank_score_rows,
    read_forecast_file,
    write_forecast_file,
)
from tessera_trading_forecast.scorecard_refs import (  # noqa: E402
    ScoredUnit,
    build_scorecard,
    normalized_qlike,
    rank_loss,
)

from tessera_control import research_modules  # noqa: E402

AS_OF = "2026-01-05T21:00:00Z"
TARGET = "residual_return"


def _file(**changes) -> ForecastFile:
    grid = {"sm_a": [i / 10 for i in range(23)], "sm_b": [-1.0] * 23}
    rows = [
        *quantile_rows(AS_OF, TARGET, 5, grid),
        *rank_score_rows(AS_OF, TARGET, 1, {"sm_b": -0.0, "sm_a": 0.1}),
        *(ForecastRow(AS_OF, "sm_a", TARGET, 1, "sample", str(i), i) for i in range(12)),
    ]
    given = {"producer": "ridge", "as_of": AS_OF, "rows": tuple(rows), "synthetic": True}
    return ForecastFile(**{**given, **changes})


def _row(**changes) -> dict:
    row = {
        "as_of": AS_OF,
        "instrument": "sm_a",
        "target": TARGET,
        "horizon": 1,
        "output_type": "rank_score",
        "output_id": "score",
        "value": 0.5,
    }
    return {**row, **changes}


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(ForecastRecordError) as refused:
        call(*args, **kwargs)
    assert str(refused.value).startswith(refused.value.code)
    return refused.value.code


def test_the_quantile_grid_is_the_frozen_23_levels() -> None:
    assert len(QUANTILE_LEVELS) == len(set(QUANTILE_IDS)) == 23
    assert QUANTILE_LEVELS[:4] == (0.01, 0.025, 0.05, 0.1)
    assert QUANTILE_LEVELS[11] == 0.5 and QUANTILE_LEVELS[-3:] == (0.95, 0.975, 0.99)
    assert all(a < b for a, b in zip(QUANTILE_LEVELS, QUANTILE_LEVELS[1:], strict=False))
    for low, high in zip(QUANTILE_LEVELS, reversed(QUANTILE_LEVELS), strict=True):
        assert low + high == pytest.approx(1.0)
    assert [float(i) for i in QUANTILE_IDS] == list(QUANTILE_LEVELS)


def test_canonical_bytes_round_trip_and_do_not_depend_on_row_order() -> None:
    first = _file()
    content = first.to_bytes()
    again = _file(rows=tuple(reversed(first.rows)))
    assert again.to_bytes() == content and again.fingerprint == first.fingerprint
    assert parse_forecast_bytes(content) == first
    assert fingerprint(content) == fingerprint(first) == first.fingerprint
    lines = content.decode().splitlines()
    assert json.loads(lines[0]) == {
        "as_of": AS_OF,
        "format": "tessera-trading-forecast-v1",
        "producer": "ridge",
        "synthetic": True,
    }
    assert all(tuple(sorted(json.loads(line))) == tuple(sorted(COLUMNS)) for line in lines[1:])
    assert b"-0.0" not in content
    # Samples keep their numeric order: 2 before 10.
    assert first.samples(TARGET, 1) == {"sm_a": tuple(float(i) for i in range(12))}
    assert first.rank_scores(TARGET, 1) == {"sm_a": 0.1, "sm_b": 0.0}
    assert len(first.quantiles(TARGET, 5)["sm_a"]) == 23
    assert first.heads() == ((TARGET, 1), (TARGET, 5))


def test_the_synthetic_label_is_omitted_when_unset_and_moves_the_fingerprint() -> None:
    plain = _file(synthetic=False)
    assert b"synthetic" not in plain.to_bytes()
    assert plain.fingerprint != _file().fingerprint


@pytest.mark.parametrize(
    "field",
    ["action", "position", "target_weight", "orderId", "trades", "pnl", "return_pnl", "P&L"]
    + ["netPnL", "shares", "profit", "side"],
)
def test_action_and_pnl_fields_are_refused(field) -> None:
    assert _code(ForecastRow.from_mapping, _row(**{field: 1.0})) == "action_field_refused"


@pytest.mark.parametrize(
    "field", ["rollout", "rollout_step", "multi_step_rollout", "recursive", "isAutoregressive"]
)
def test_rollout_fields_are_refused(field) -> None:
    assert _code(ForecastRow.from_mapping, _row(**{field: 1})) == "rollout_field_refused"


def test_actions_are_refused_in_the_header_the_target_and_the_producer() -> None:
    header, rest = _file().to_bytes().split(b"\n", 1)
    with_pnl = json.dumps({**json.loads(header), "pnl": 3}).encode() + b"\n" + rest
    assert _code(parse_forecast_bytes, with_pnl) == "action_field_refused"
    assert _code(ForecastRow.from_mapping, _row(target="target_position")) == "action_field_refused"
    assert _code(_file, producer="order_maker") == "action_field_refused"
    # Ordinary forecast targets are not caught.
    for target in ("residual_return", "realized_variance", "relative_volume", "rank"):
        ForecastRow.from_mapping(_row(target=target))


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"comment": "x"}, "unknown_field"),
        ({"output_type": "point"}, "output_type_invalid"),
        ({"output_type": ["quantile"]}, "output_type_invalid"),
        ({"output_id": "0"}, "output_id_invalid"),
        ({"output_type": "quantile", "output_id": "0.5"}, "output_id_invalid"),
        ({"output_type": "quantile", "output_id": "0.510"}, "output_id_invalid"),
        ({"output_type": "sample", "output_id": "01"}, "output_id_invalid"),
        ({"value": float("nan")}, "value_invalid"),
        ({"value": float("inf")}, "value_invalid"),
        ({"value": 10**400}, "value_invalid"),
        ({"value": True}, "value_invalid"),
        ({"value": "0.5"}, "value_invalid"),
        ({"value": None}, "value_invalid"),
        ({"horizon": 0}, "horizon_invalid"),
        ({"horizon": 1.0}, "horizon_invalid"),
        ({"horizon": True}, "horizon_invalid"),
        ({"as_of": "2026-01-05"}, "time_invalid"),
        ({"as_of": "2026-02-30T00:00:00Z"}, "time_invalid"),
        ({"instrument": ""}, "instrument_invalid"),
        ({"target": "Residual"}, "name_invalid"),
    ],
)
def test_bad_rows_are_refused(changes, code) -> None:
    assert _code(ForecastRow.from_mapping, _row(**changes)) == code


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"as_of": AS_OF + "\n"}, "time_invalid"),
        ({"instrument": "sm_a\n"}, "instrument_invalid"),
        ({"target": TARGET + "\n"}, "name_invalid"),
        ({"output_type": "sample", "output_id": "0\n"}, "output_id_invalid"),
        ({"output_type": "sample", "output_id": "12\n"}, "output_id_invalid"),
    ],
)
def test_a_trailing_newline_is_refused(changes, code) -> None:
    assert _code(ForecastRow.from_mapping, _row(**changes)) == code


def test_a_trailing_newline_is_refused_in_the_producer() -> None:
    assert _code(_file, producer="ridge\n") == "name_invalid"
    assert _code(forecast_filename, "ridge\n", AS_OF) == "name_invalid"
    content = _file().to_bytes().replace(b'"producer":"ridge"', b'"producer":"ridge\\n"', 1)
    assert _code(parse_forecast_bytes, content) == "name_invalid"


def test_every_column_is_required() -> None:
    for name in COLUMNS:
        row = _row()
        del row[name]
        assert _code(ForecastRow.from_mapping, row) == "missing_field"


def test_file_level_rules() -> None:
    score = ForecastRow.from_mapping(_row())
    other = ForecastRow.from_mapping(_row(value=0.7))
    assert _code(_file, rows=()) == "no_rows"
    # One direct output per horizon.
    assert _code(_file, rows=(score, other)) == "duplicate_output"
    assert _code(_file, as_of="2026-01-06T21:00:00Z") == "as_of_mismatch"
    grid = quantile_rows(AS_OF, TARGET, 1, {"sm_a": range(23)})
    assert _code(_file, rows=tuple(grid[1:])) == "quantile_grid_incomplete"
    assert _code(quantile_rows, AS_OF, TARGET, 1, {"a": [0.0]}) == "quantile_grid_incomplete"
    crossed = quantile_rows(AS_OF, TARGET, 1, {"sm_a": [*range(21), 5, 22]})
    assert _code(_file, rows=tuple(crossed)) == "quantile_crossing"
    gap = [ForecastRow(AS_OF, "sm_a", TARGET, 1, "sample", i, 0.0) for i in ("0", "2")]
    assert _code(_file, rows=tuple(gap)) == "sample_ids_not_contiguous"


def test_only_canonical_bytes_are_accepted() -> None:
    content = _file().to_bytes()
    lines = content.split(b"\n")
    swapped = b"\n".join([lines[0], lines[2], lines[1], *lines[3:]])
    explicit_false = _file(synthetic=False).to_bytes().replace(b"}", b',"synthetic":false}', 1)
    # A repeated key would let two readers disagree.
    repeated = content.replace(b'"value":', b'"value":9.0,"value":', 1)
    for bad in (content[:-1], content + b"\n", swapped, explicit_false, repeated):
        assert _code(parse_forecast_bytes, bad) in {"not_canonical", "not_json"}
    assert _code(parse_forecast_bytes, b"") == "not_json"
    assert _code(parse_forecast_bytes, b"\xff") == "not_canonical"
    assert _code(parse_forecast_bytes, content.replace(b"forecast-v1", b"forecast-v2")) == (
        "format_unknown"
    )
    nan = content.replace(b'"value":0.1}', b'"value":NaN}')
    assert nan != content and _code(parse_forecast_bytes, nan) == "value_invalid"


def test_files_are_written_once(tmp_path) -> None:
    item = _file()
    path = tmp_path / forecast_filename(item.producer, item.as_of)
    assert path.name == "ridge__20260105T210000Z.jsonl"
    assert write_forecast_file(path, item) == item.fingerprint
    assert read_forecast_file(path) == item
    with pytest.raises(FileExistsError):
        write_forecast_file(path, item)


# -- scorecard references -------------------------------------------------------------------


def _units(producer, losses, target="ret", group="large"):
    return [ScoredUnit(producer, target, 1, group, f"d{i}", x) for i, x in enumerate(losses)]


def test_scorecard_reports_by_size_group_and_over_the_full_sample() -> None:
    scored = [
        *_units("random_ranking", [1.0, 1.0]),
        *_units("lightgbm", [0.8, 0.8]),
        *_units("mine", [0.4, 0.8]),
        *_units("bystander", [0.0]),
        *_units("random_ranking", [1.0], group="small"),
        *_units("lightgbm", [0.9], group="small"),
        *_units("mine", [0.9], group="small"),
    ]
    entries = build_scorecard(scored, candidate="mine", families={"ret": "return"})
    by_group = {entry.size_group: entry for entry in entries}
    assert set(by_group) == {"all", "large", "small"}
    assert by_group["large"].references.skill_vs_no_skill == pytest.approx(0.4)
    assert by_group["large"].references.skill_vs_baseline == pytest.approx(0.25)
    # Unweighted over units, not over groups.
    assert by_group["all"].units == 3
    assert by_group["all"].references.candidate == pytest.approx(0.7)
    assert by_group["small"].as_dict()["baseline"] == {"producer": "lightgbm", "loss": 0.9}


def test_scorecard_references_are_fixed_per_family() -> None:
    pair = scorecard_refs.references_for("variance")
    assert (pair.no_skill, pair.baseline) == ("long_run_average", "har")
    assert scorecard_refs.references_for("rank").baseline == "lightgbm"
    with pytest.raises(ValueError, match="family"):
        scorecard_refs.references_for("alpha")


def test_scorecard_refuses_partial_or_misleading_samples() -> None:
    base = [*_units("long_run_average", [1.0, 2.0]), *_units("har", [1.0, 1.0])]
    families = {"ret": "variance"}
    with pytest.raises(ValueError, match="different units"):
        build_scorecard([*base, *_units("mine", [0.1])], candidate="mine", families=families)
    with pytest.raises(ValueError, match="no scores from 'mine'"):
        build_scorecard(base, candidate="mine", families=families)
    with pytest.raises(ValueError, match="non-negative"):
        build_scorecard(_units("har", [-1.0]), candidate="har", families=families)
    with pytest.raises(ValueError, match="twice"):
        build_scorecard(_units("har", [1.0]) * 2, candidate="har", families=families)
    with pytest.raises(ValueError, match="reserved"):
        build_scorecard(_units("har", [1.0], group="all"), candidate="har", families=families)


def test_an_undefined_skill_is_omitted_and_losses_have_their_fixed_points() -> None:
    scored = [*_units("long_run_average", [0.0]), *_units("har", [1.0]), *_units("me", [0.5])]
    entry = build_scorecard(scored, candidate="me", families={"ret": "variance"})[0]
    assert "skill_vs_no_skill" not in entry.as_dict()
    assert entry.as_dict()["skill_vs_baseline"] == pytest.approx(0.5)
    assert (rank_loss(1.0), rank_loss(0.0), rank_loss(-1.0)) == (0.0, 1.0, 2.0)
    assert normalized_qlike(1e-4, 1e-4) == 0.0
    assert normalized_qlike(1e-4, 2e-4) > 0.0 and normalized_qlike(1e-4, 5e-5) > 0.0


# -- CLI and packaging ----------------------------------------------------------------------


@pytest.fixture
def trading(monkeypatch):
    state = {"on": True}
    monkeypatch.setattr(
        research_modules, "module_ids", lambda: ("tessera.trading",) if state["on"] else ()
    )
    return state


def test_cli_validate_and_fingerprint(tmp_path, capsys, trading) -> None:
    path = tmp_path / "f.jsonl"
    digest = write_forecast_file(path, _file())
    base = ["forecast", "--state-dir", str(tmp_path / "state")]
    assert cli.main([*base, "validate", str(path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["valid"] is True and summary["synthetic"] is True
    assert summary["fingerprint"] == digest and summary["instruments"] == 2
    assert summary["heads"] == [{"target": TARGET, "horizon": 1}, {"target": TARGET, "horizon": 5}]
    assert cli.main([*base, "fingerprint", str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"fingerprint": digest}
    bad = tmp_path / "bad.jsonl"
    bad.write_bytes(path.read_bytes().replace(b'"value":0.1}', b'"value":0.1,"weight":1}'))
    for action in ("validate", "fingerprint"):
        assert cli.main([*base, action, str(bad)]) == 2
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err.startswith("action_field_refused: ")
    assert cli.main([*base, "validate", str(tmp_path / "none")]) == 2
    assert capsys.readouterr().err.startswith("file_unreadable:")


def test_cli_refuses_when_the_trading_module_is_off(tmp_path, capsys, trading) -> None:
    path = tmp_path / "f.jsonl"
    write_forecast_file(path, _file())
    trading["on"] = False
    with pytest.raises(SystemExit, match="trading_module_disabled"):
        cli.main(["forecast", "--state-dir", str(tmp_path / "state"), "validate", str(path)])
    assert capsys.readouterr().out == ""


def test_the_distribution_is_flat_and_registers_its_command() -> None:
    meta = tomllib.loads((PACKAGE / "pyproject.toml").read_text("utf-8"))
    assert meta["project"]["name"] == "tessera-trading-forecast"
    assert meta["project"]["entry-points"] == {
        "tessera.trading.cli": {"forecast": "tessera_trading_forecast.cli:add_parser"}
    }
    assert callable(cli.add_parser)
    source = PACKAGE / "src" / "tessera_trading_forecast"
    assert not [p for p in source.iterdir() if p.is_dir() and p.name != "__pycache__"]


def test_imports_are_stdlib_and_tessera_stats_only() -> None:
    allowed = set(sys.stdlib_module_names) | {"tessera_stats"}
    for path in (PACKAGE / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                names = [node.module]
            for name in names:
                parts = name.split(".")
                # Core is reached only by the CLI, inside a function, through its plugin hooks.
                if name == "tessera_control.trading_plugins" and path.name == "cli.py":
                    assert node.col_offset > 0
                    continue
                assert parts[0] in allowed, (path.name, name)
                assert not any(part.startswith("_") and part != "__future__" for part in parts)
    probe = (
        "import sys, tessera_trading_forecast.cli, tessera_trading_forecast.lookahead,"
        " tessera_trading_forecast.baselines, tessera_trading_forecast.scorecard_refs;"
        "print([m for m in ('numpy', 'scipy', 'lightgbm', 'tessera_control') if m in sys.modules])"
    )
    found = subprocess.run(
        [sys.executable, "-c", probe],
        env={"PYTHONPATH": f"{ROOT / 'src'}:{PACKAGE / 'src'}"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert found.stdout.strip() == "[]"


def test_nothing_accepts_or_returns_an_outcome_weight() -> None:
    """Change 28: scores are unweighted, so no function has a weight parameter."""
    for path in (PACKAGE / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args
                names = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
                assert not [n for n in (node.name, *names) if "weight" in n], (path.name, node.name)
