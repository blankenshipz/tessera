"""The required pre-registration of the timing and persistence studies (S26.1)."""

from __future__ import annotations

import dataclasses
import json
import re
import sys
from pathlib import Path

import pytest
from trading_package import trading

trading()
PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in ("panel", "historicaldata", "forecast", "book", "diagnostics"):
    _src = str(PACKAGES / f"tessera-trading-{_name}" / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

import tessera_trading_diagnostics as diagnostics  # noqa: E402
from tessera_trading_diagnostics import cli  # noqa: E402

README = (PACKAGES / "tessera-trading-diagnostics" / "README.md").read_text("utf-8")
EXAMPLE = re.search(r"```json\n(.*?)```", README, re.DOTALL).group(1)


def _raw(**changes):
    return {**json.loads(EXAMPLE), **changes}


def _refusal(call, *args, **kwargs):
    with pytest.raises(diagnostics.DiagnosticsRefused) as caught:
        call(*args, **kwargs)
    return caught.value


def test_the_readme_example_is_valid_and_round_trips():
    prereg = diagnostics.parse_prereg(EXAMPLE)
    assert len(prereg.cells) == len(set(prereg.cells)) == 3 * 2 * 3
    assert diagnostics.Prereg.from_mapping(prereg.to_mapping()) == prereg
    assert prereg.to_mapping()["evidence"] == "synthetic"


@pytest.mark.parametrize("name", sorted(json.loads(EXAMPLE)))
def test_every_field_is_required_and_named_when_missing(name):
    raw = _raw()
    del raw[name]
    error = _refusal(diagnostics.Prereg.from_mapping, raw)
    assert error.code == "prereg_field_missing" and name in error.detail


def test_no_field_has_a_default():
    for field in dataclasses.fields(diagnostics.Prereg):
        assert field.default is field.default_factory is dataclasses.MISSING, field.name


def test_an_unknown_field_is_refused_by_name_at_every_level():
    for raw in (
        _raw(extra=1),
        _raw(change_penalty={"name": "l2", "strength": 1, "extra": 1}),
        _raw(capture_ratio_proxy={"name": "p", "definition": "d", "extra": 1}),
    ):
        error = _refusal(diagnostics.Prereg.from_mapping, raw)
        assert error.code == "prereg_field_unknown" and "extra" in error.detail


@pytest.mark.parametrize(
    "changes",
    [
        {"format": "other"},
        {"evidence": "real"},
        {"keep_share_of_cells": 0},
        {"keep_share_of_cells": 1.01},
        {"keep_share_of_cells": True},
        {"keep_share_of_cells": None},
        {"half_lives": []},
        {"half_lives": [5, 2]},
        {"half_lives": [0, 2]},
        {"phis": [0.5, 0.99]},  # the panel cannot plant 0.99 with a half-life of 2
        {"seeds": [1, 1]},
        {"seeds": [1.5]},
        {"sessions": 10},
        {"panel_ic": 0},
        {"ic_leads": [-1, 1]},
        {"ic_leads": [1, 120]},
        {"weight_1": 0.6},
        {"weight_1": 0, "weight_5": 1},
        {"weight_1": -0.5, "weight_5": 1.5},
        {"smoothing_factors": [0, 0.5]},
        {"smoothing_factors": [0.5, 1.1]},
        {"smoothing_factors": 0.5},
        {"turnover_match_tolerance": 0},
        {"change_penalty": "l2"},
        {"change_penalty": {"name": "", "strength": 1}},
        {"change_penalty": {"name": "l2", "strength": 0}},
        {"response_latency_proxy": {"name": "p", "definition": " "}},
    ],
)
def test_a_bad_value_is_refused(changes):
    assert _refusal(diagnostics.Prereg.from_mapping, _raw(**changes)).code == "prereg_invalid"


@pytest.mark.parametrize("text", ["{", "[]", '{"a": 1, "a": 2}', '{"a": NaN}', b"\xff"])
def test_text_that_is_not_one_strict_json_object_is_refused(text):
    assert _refusal(diagnostics.parse_prereg, text).code == "prereg_invalid"


def test_named_options_are_kept_and_change_the_digest():
    plain = diagnostics.Prereg.from_mapping(_raw())
    named = diagnostics.Prereg.from_mapping(
        _raw(
            change_penalty={"name": "l2", "strength": 1},
            capture_ratio_proxy={"name": "p", "definition": "d"},
        )
    )
    assert plain.change_penalty is None and plain.capture_ratio_proxy is None
    assert named.change_penalty == diagnostics.ChangePenalty("l2", 1.0)
    assert named.capture_ratio_proxy == diagnostics.Proxy("p", "d")
    assert diagnostics.Prereg.from_mapping(named.to_mapping()) == named
    assert named.digest != plain.digest


def test_the_digest_ignores_key_order_and_number_spelling_only():
    prereg = diagnostics.Prereg.from_mapping(_raw())
    reordered = dict(reversed(_raw(half_lives=[2.0, 5.0, 20.0]).items()))
    assert diagnostics.Prereg.from_mapping(reordered).digest == prereg.digest
    changed = diagnostics.Prereg.from_mapping(_raw(keep_share_of_cells=0.81))
    assert changed.digest != prereg.digest


def test_an_expected_digest_is_verified(tmp_path):
    path = tmp_path / "prereg.json"
    path.write_text(EXAMPLE, "utf-8")
    digest = diagnostics.load_prereg(path).digest
    assert diagnostics.load_prereg(path, expected_digest=digest).digest == digest
    path.write_text(json.dumps(_raw(keep_share_of_cells=0.5)), "utf-8")
    error = _refusal(diagnostics.load_prereg, path, expected_digest=digest)
    assert error.code == "prereg_digest_mismatch"


def test_a_pinned_file_is_never_overwritten_and_an_edit_is_refused(tmp_path):
    path = tmp_path / "pinned.json"
    prereg = diagnostics.Prereg.from_mapping(_raw())
    digest = diagnostics.write_pinned(path, prereg)
    assert diagnostics.load_pinned(path, expected_digest=digest) == prereg
    assert _refusal(diagnostics.write_pinned, path, prereg).code == "prereg_exists"

    edited = json.loads(path.read_bytes())
    edited["prereg"]["keep_share_of_cells"] = 0.5
    path.write_text(json.dumps(edited), "utf-8")
    assert _refusal(diagnostics.load_pinned, path).code == "prereg_digest_mismatch"

    # Pinned again after the edit, the file agrees with itself but not with the recorded digest.
    again = tmp_path / "again.json"
    diagnostics.write_pinned(again, diagnostics.Prereg.from_mapping(edited["prereg"]))
    error = _refusal(diagnostics.load_pinned, again, expected_digest=digest)
    assert error.code == "prereg_digest_mismatch"


def test_a_cell_gives_its_own_panel_and_never_an_implicit_shift():
    prereg = diagnostics.Prereg.from_mapping(_raw())
    cell = prereg.cells[-1]
    spec = prereg.synth_spec(cell, "favourable", ())
    assert (spec.half_life, spec.phi, spec.seed) == (20.0, 0.9, 3)
    assert spec.planted_shifts == ()
    assert _refusal(prereg.synth_spec, cell, "favourable", None).code == "shifts_missing"


def test_the_command_refuses_without_the_trading_module(tmp_path):
    with pytest.raises(SystemExit, match="trading_module_disabled"):
        cli.main(["diagnostics", "--state-dir", str(tmp_path), "prereg", "missing.json"])


def test_the_command_prints_the_digest_or_a_coded_refusal(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_require_trading", lambda state_dir: None)
    path = tmp_path / "prereg.json"
    path.write_text(EXAMPLE, "utf-8")
    assert cli.main(["diagnostics", "prereg", str(path)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["digest"] == diagnostics.load_prereg(path).digest
    assert printed["evidence"] == "synthetic" and printed["cells"] == 18

    assert cli.main(["diagnostics", "prereg", str(path), "--expected-digest", "0" * 64]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("prereg_digest_mismatch: ")
