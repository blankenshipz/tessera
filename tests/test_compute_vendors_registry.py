"""Compute vendor registry, contract records and the operator file."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from compute_vendor_payloads import IMAGE, spec

from tessera_control import compute_vendors as cv
from tessera_control.compute_vendor_fixture import FakeComputeVendor, ScriptedVendorTransport
from tessera_control.compute_vendor_runpod import RunPodAdapter

LIMITS = {"max_hourly_rate_cents": 300, "max_launch_cents": 2000, "max_runtime_seconds": 14400}
KEY_VARIABLE = "TESSERA_COMPUTE_RUNPOD"


def entry(**changes):
    return {
        "vendor": "runpod",
        "enabled": True,
        "credential": {"source": "env", "name": KEY_VARIABLE},
        "limits": dict(LIMITS),
        **changes,
    }


def document(*entries):
    return {"schema": cv.VENDORS_FILE_SCHEMA, "vendors": list(entries) or [entry()]}


def write(path: Path, content, mode=0o600) -> Path:
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    path.chmod(mode)
    return path


# -- registry ----------------------------------------------------------------------------------


def test_builtins_are_discovered():
    found = {item.vendor_id: item for item in cv.discover_vendors()}
    assert set(found) >= {"runpod", "vast", "modal", "lambda"}
    assert all(item.error is None for item in found.values())
    assert found["runpod"].adapter is RunPodAdapter
    assert "fake" not in found


def test_importing_the_contract_loads_no_adapter_and_no_http_client():
    code = (
        "import sys, tessera_control.compute_vendors\n"
        "print([m for m in sys.modules if 'compute_vendor_' in m or m == 'httpx'])"
    )
    source = str(Path(cv.__file__).resolve().parents[1])
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "PYTHONPATH": source},
    )
    assert out.stdout.strip() == "[]"


def _entry_points(monkeypatch, **loaders):
    points = [SimpleNamespace(name=name, load=load) for name, load in loaders.items()]
    monkeypatch.setattr(cv, "_entry_points", lambda group: points)


def test_entry_points_are_added_and_broken_ones_are_named_only(monkeypatch):
    def explode():
        raise RuntimeError("secret detail")

    _entry_points(
        monkeypatch,
        fake=lambda: FakeComputeVendor,
        misnamed=lambda: FakeComputeVendor,
        broken=explode,
        shapeless=lambda: object,
    )
    found = {item.vendor_id: item for item in cv.discover_vendors()}
    assert found["fake"].adapter is FakeComputeVendor
    assert found["broken"].error == "RuntimeError" and found["broken"].adapter is None
    assert found["misnamed"].error == found["shapeless"].error == "TypeError"
    with pytest.raises(cv.VendorUnavailable, match="failed to load"):
        cv.vendor_class("broken")


def test_an_entry_point_never_shadows_a_builtin(monkeypatch):
    _entry_points(monkeypatch, runpod=lambda: FakeComputeVendor)
    assert cv.vendor_class("runpod") is RunPodAdapter


def test_unknown_vendor():
    with pytest.raises(cv.VendorUnavailable, match="not installed"):
        cv.vendor_class("nobody")


def test_adapter_shape_is_checked():
    class NoStop(FakeComputeVendor):
        stop = None

    class NoBilling(FakeComputeVendor):
        billed_cost = None

    with pytest.raises(TypeError, match="stop"):
        cv.validate_adapter_class(NoStop)
    with pytest.raises(TypeError, match="billed_cost"):
        cv.validate_adapter_class(NoBilling)
    with pytest.raises(TypeError):
        cv.validate_adapter_class(FakeComputeVendor.__new__(FakeComputeVendor))


@pytest.mark.parametrize(
    "change",
    [
        {"api_origin": "http://api.vendor.test"},
        {"api_origin": "https://api.vendor.test/v1"},
        {"capabilities": frozenset({"launch"})},
        {"capabilities": FakeComputeVendor.manifest.capabilities | {"teleport"}},
        {"capabilities": FakeComputeVendor.manifest.capabilities - {"native_deadline"}},
        {"vendor_id": "Fake"},
        {"stop_margin_seconds": -1},
    ],
)
def test_a_malformed_manifest_is_refused(change):
    with pytest.raises(ValueError):
        replace(FakeComputeVendor.manifest, **change)


# -- records -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("gb", "tier"),
    [
        (6, None),
        (8, "vram_8"),
        (23, "vram_16"),
        (24, "vram_24"),
        (80, "vram_80"),
        (180, "vram_96_plus"),
    ],
)
def test_tier_for_vram(gb, tier):
    assert cv.tier_for_vram(gb) == tier


@pytest.mark.parametrize(
    "change",
    [
        {"image": "Not An Image"},
        {"max_runtime_seconds": 59},
        {"max_runtime_seconds": None},
        {"max_runtime_seconds": True},
        {"env": {"bad-name": "x"}},
        {"env": {"A": "x" * 8193}},
        {"env": {f"A{i}": "x" for i in range(65)}},
        {"secret_env_names": frozenset({"MISSING"})},
        {"command": "sh -c true"},
    ],
)
def test_a_malformed_spec_is_refused(change):
    with pytest.raises(ValueError):
        spec(**change)


def test_the_spec_never_shows_an_environment_value():
    one = spec(env={"API": "very-secret-value"}, secret_env_names=frozenset({"API"}))
    for text in (repr(one), str(one), json.dumps(one.to_public_json())):
        assert "very-secret-value" not in text and "API" in text
    assert one.digest != spec(env={"API": "other"}, secret_env_names=frozenset({"API"})).digest


def test_the_spec_copies_its_environment():
    env = {"A": "1"}
    one = spec(env=env)
    env["A"] = "2"
    assert one.env["A"] == "1"
    with pytest.raises(TypeError):
        one.env["A"] = "3"


@pytest.mark.parametrize(
    ("image", "pinned"),
    [
        (IMAGE, True),
        ("registry.test:5000/team/image:v1.2", False),
        ("python", False),
        ("python:3.13-Slim", False),
    ],
)
def test_image_pinning(image, pinned):
    assert spec(image=image).image_pinned is pinned


@pytest.mark.parametrize(
    "change",
    [
        {"vendor_gpu_id": None},
        {"vendor_gpu_id": "x", "tier": "vram_24"},
        {"gpu_count": 9},
        {"disk_gb": 0},
        {"regions": ("US/../..",)},
        {"pricing": "free"},
    ],
)
def test_a_malformed_profile_is_refused(change):
    with pytest.raises(ValueError):
        cv.ResourceProfile(**({"vendor_gpu_id": "x"} | change))


def test_only_a_bill_can_be_final():
    with pytest.raises(ValueError, match="final"):
        cv.CostObservation("0.4", 60, 1, None, "rate_times_runtime_estimate", True, False)


@pytest.mark.parametrize(
    "value", [None, 5, "", "2026-01-01", "2026-01-01T00:00:00", "soon-ish-now"]
)
def test_parse_utc_refuses(value):
    assert cv.parse_utc(value) is None


def test_parse_utc_normalizes():
    expected = datetime(2026, 1, 1, tzinfo=UTC)
    assert cv.parse_utc("2026-01-01T02:00:00.000+02:00") == expected
    assert cv.utc_text(expected) == "2026-01-01T00:00:00Z"


# -- operator file -----------------------------------------------------------------------------


def test_the_file_loads_and_parses(tmp_path):
    loaded = cv.load_vendors_file(write(tmp_path / "vendors.json", document()))
    parsed = cv.parse_vendors(loaded)
    assert parsed.entry("runpod").limits.reserve_cents == 0
    with pytest.raises(cv.VendorUnavailable, match="not configured"):
        parsed.entry("vast")


def test_the_file_must_be_private_and_well_formed(tmp_path):
    good = write(tmp_path / "good.json", document())
    link = tmp_path / "link.json"
    link.symlink_to(good)
    hard = write(tmp_path / "hard.json", document())
    os.link(hard, tmp_path / "hard2.json")
    big = document() | {"padding": "x" * cv.MAX_VENDORS_FILE_BYTES}
    duplicate = json.dumps(document())[:-1] + ', "schema": "tessera.compute-vendors.v1"}'
    for path in (
        write(tmp_path / "open.json", document(), 0o644),
        link,
        hard,
        write(tmp_path / "big.json", big),
        write(tmp_path / "schema.json", document() | {"schema": "other"}),
        write(tmp_path / "duplicate.json", duplicate),
        write(tmp_path / "text.json", "not json"),
        write(tmp_path / "list.json", "[]"),
        tmp_path / "missing.json",
        Path("relative.json"),
    ):
        with pytest.raises(ValueError, match="owner-only"):
            cv.load_vendors_file(path)


@pytest.mark.parametrize(
    "bad",
    [
        document(entry(), entry()),
        document() | {"extra": 1},
        document() | {"vendors": []},
        document(entry(limits={**LIMITS, "max_launch_cents": True})),
        document(entry(limits={**LIMITS, "max_launch_cents": 0})),
        document(entry(limits={"max_hourly_rate_cents": 1})),
        document(entry(settings={"api_key": "x"})),
        document(entry(settings={"password": "x"})),
        document(entry(credential={"source": "file", "path": "relative"})),
        document(entry(credential={"source": "file", "path": "/a", "name": "b"})),
        document(entry(credential={"source": "env", "name": "HOME"})),
        document(entry(credential={"source": "systemd", "name": "../x"})),
        document(entry(credential={"source": "guess"})),
        document(entry(enabled="yes")),
    ],
)
def test_a_malformed_document_is_refused(bad):
    with pytest.raises(ValueError):
        cv.parse_vendors(bad)


def test_public_key_names_are_not_taken_for_a_secret():
    settings = {"ssh_key_names": ["team-key"]}
    parsed = cv.parse_vendors(document(entry(vendor="lambda", settings=settings)))
    adapter = cv.open_vendor(
        parsed.entry("lambda"),
        transport=ScriptedVendorTransport(),
        environ={KEY_VARIABLE: "k" * 20},
    )
    assert adapter.manifest.vendor_id == "lambda"
    with pytest.raises(ValueError):
        cv.parse_vendors(document(entry(settings={"ssh_key": "x"})))


def test_a_refusal_never_repeats_what_the_file_holds():
    misplaced = "sk-misplaced-secret"
    for bad in (
        document(entry() | {misplaced: 1}),
        document(entry(credential={"source": misplaced})),
        document(entry(limits={**LIMITS, "max_launch_cents": misplaced})),
    ):
        with pytest.raises(ValueError) as caught:
            cv.parse_vendors(bad)
        error = caught.value
        assert misplaced not in str(error)
        assert error.__context__ is None and error.__cause__ is None


def test_an_entry_is_disabled_by_default():
    raw = entry()
    del raw["enabled"]
    parsed = cv.parse_vendors(document(raw)).entry("runpod")
    assert parsed.enabled is False
    with pytest.raises(cv.VendorUnavailable, match="not enabled"):
        cv.open_vendor(parsed, environ={KEY_VARIABLE: "k"})


def test_open_vendor():
    parsed = cv.parse_vendors(document()).entry("runpod")
    adapter = cv.open_vendor(
        parsed, transport=ScriptedVendorTransport(), environ={KEY_VARIABLE: "k" * 20}
    )
    assert isinstance(adapter, cv.ComputeVendorAdapter)
    assert adapter.evidence_class == "synthetic"
    # Opening makes no request; the default transport is the live one.
    assert cv.open_vendor(parsed, environ={KEY_VARIABLE: "k"}).evidence_class == "live"
    with pytest.raises(cv.VendorUnavailable, match="credential unavailable"):
        cv.open_vendor(parsed, environ={})


@pytest.mark.parametrize("settings", [{"cloud": "MOON"}, {"unknown": 1}])
def test_vendor_settings_are_validated(settings):
    parsed = cv.parse_vendors(document(entry(settings=settings))).entry("runpod")
    with pytest.raises(cv.VendorUnavailable, match="settings are invalid"):
        cv.open_vendor(parsed, environ={KEY_VARIABLE: "k"})


def test_describe_names_no_path_variable_or_value(monkeypatch):
    monkeypatch.setenv(KEY_VARIABLE, "environment-value")
    raw = document(
        entry(),
        entry(vendor="vast", credential={"source": "file", "path": "/private/place/key"}),
        entry(vendor="absent", enabled=False),
    )
    described = cv.describe_vendors(raw)
    text = json.dumps(described)
    for hidden in (KEY_VARIABLE, "/private/place", "environment-value"):
        assert hidden not in text
    rows = {row["vendor_id"]: row for row in described["vendors"]}
    assert rows["runpod"]["credential_source"] == "env" and rows["runpod"]["enabled"]
    assert rows["vast"]["credential_source"] == "file"
    assert rows["absent"] == rows["absent"] | {"installed": False, "enabled": False}
    unconfigured = cv.describe_vendors(None)
    assert unconfigured["configured"] is False
    assert not any(row["configured"] for row in unconfigured["vendors"])
