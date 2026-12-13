# ruff: noqa: F811
"""ADR 0296: ``tessera campaign rehearse`` catches the three smoke mismatches offline.

Each regression test puts the pre-fix behaviour back (monkeypatch) and shows the rehearsal
reports a FAIL with a MISMATCH line; the same spec passes on current code. Fake Salad, real
in-process guardian, no network, no spend."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

pytest.importorskip("cryptography")
from test_salad_package_argv_bound import _argv, _boundary  # noqa: F401
from test_salad_stage_adapter import cpu_world, expanded, near  # noqa: F401

from tessera_control import campaign_provider_salad, runtime_packages, salad_live_check
from tessera_control import campaign_salad_adapter as adapter
from tessera_control import salad_safety_service as guardian
from tessera_control.campaign_models import _PROVIDER_CHECKS
from tessera_control.campaign_provider_salad import SaladRouteProvider
from tessera_control.campaign_rehearse import rehearse, render
from tessera_control.models import MAX_KUBERNETES_ARGV_ITEMS

RATE, FRAMES = "0.20", 8  # smoke A4/A5: 0.20 USD/h, 8 guardian frames


def spec_text(world, *, hold=10, seconds=600, argv=None, duration=None):
    """A real expanded spec (adapter output), with the smoke's seconds and hold."""
    over = {} if argv is None else dict(argv=argv)
    data = json.loads(json.dumps(expanded(world, **over).model_dump(mode="json")))
    (item,) = data["stages"][0]["alternate_providers"]
    item["max_exposure_cents"] = hold
    item["provider_config"]["workload"]["workload_seconds"] = seconds
    if duration is not None:
        assert "max_duration_seconds" in data["stages"][0]
        data["stages"][0]["max_duration_seconds"] = duration
        item.pop("max_duration_seconds", None)
    return json.dumps(data)


def checks(report):
    (stage,) = report["stages"]
    return {c["check"]: c for c in stage["checks"]}


def test_a_smoke_shaped_spec_passes_every_check_with_the_numbers(tmp_path, near):
    world = cpu_world(tmp_path, near)
    report = rehearse(spec_text(world), rate=RATE, frames=FRAMES, workdir=tmp_path)
    text = render(report)
    assert report["ok"] is True, text
    found = checks(report)
    assert all(c["ok"] for c in found.values()), text
    # Create: the guardian's reserve bound and the live check agree (600 + 120 + 344 s).
    create = guardian.billed_bound_cents(RATE, 600 + 120 + 344)
    assert found["create"]["live_cents"] == found["create"]["guardian_cents"] == "5.91"
    assert Decimal(found["create"]["live_cents"]) == create.quantize(Decimal("0.01"))
    # Start on a created, never started group: same bound, no backdate (ADR 0292).
    assert found["start"]["live_cents"] == "5.91"
    assert "cents: create 5.91 vs start 5.91 vs hold 10" in text
    assert "RESULT: PASS" in text and "MISMATCH" not in text


def test_a_hold_below_the_guardian_bound_fails_without_a_mismatch(tmp_path, near):
    world = cpu_world(tmp_path, near)
    report = rehearse(spec_text(world, hold=5), rate=RATE, frames=FRAMES, workdir=tmp_path)
    found = checks(report)
    assert report["ok"] is False and found["create"]["ok"] is False
    assert "does not cover the guardian's bound" in " ".join(found["create"]["detail"])


# -- (1) smoke A3: a 32-token template leaves no room for the command (ADR 0290) ---------------


def _stored_32_token_spec(world, monkeypatch):
    """A spec expanded by the old adapter bound (32 tokens), as smoke A3's was stored."""
    _, refused = _boundary(world)
    monkeypatch.setattr(adapter, "MAX_TEMPLATE_TOKENS", MAX_KUBERNETES_ARGV_ITEMS)
    token = _PROVIDER_CHECKS.set(False)
    try:
        text = spec_text(world, argv=_argv(refused))
    finally:
        _PROVIDER_CHECKS.reset(token)
    monkeypatch.setattr(adapter, "MAX_TEMPLATE_TOKENS", MAX_KUBERNETES_ARGV_ITEMS - 1)
    return text


def test_old_submit_check_on_a_32_token_template_is_a_package_mismatch(tmp_path, near, monkeypatch):
    world = cpu_world(tmp_path, near)
    text = _stored_32_token_spec(world, monkeypatch)
    # Pre-0290 the submit check did not bound an adapted stage's task argv.
    monkeypatch.setattr(campaign_provider_salad, "MAX_KUBERNETES_ARGV_ITEMS", 1 << 30)
    report = rehearse(text, rate=RATE, frames=FRAMES, workdir=tmp_path)
    package = checks(report)["package"]
    assert report["ok"] is False and package["ok"] is False and package["argv_items"] == 33
    assert "MISMATCH: submit admits a stage the package refuses" in render(report)


def test_current_submit_check_refuses_the_32_token_template_by_name(tmp_path, near, monkeypatch):
    world = cpu_world(tmp_path, near)
    report = rehearse(
        _stored_32_token_spec(world, monkeypatch), rate=RATE, frames=FRAMES, workdir=tmp_path
    )
    package = checks(report)["package"]
    assert package["ok"] is False and "MISMATCH" not in " ".join(package["detail"])
    assert "task argv would have 33 items" in package["detail"][0]


# -- the package side is the package's own predicate on the plan's real execution spec -------


def test_an_over_4096_byte_task_argv_item_is_a_package_mismatch(tmp_path, near, monkeypatch):
    world = cpu_world(tmp_path, near)
    original = SaladRouteProvider.execution_spec
    seen = []

    def packed(self, stage, input_digest):
        # A drift in how the plan argv is built: one item of 2049 two-byte characters (4098
        # bytes, under the plan model's 4000-character bound, over the package's 4096 bytes).
        spec = original(self, stage, input_digest)
        seen.append(input_digest)
        return dict(spec, argv=[*spec["argv"][:-1], "\u00e9" * 2049])

    monkeypatch.setattr(SaladRouteProvider, "execution_spec", packed)
    report = rehearse(spec_text(world), rate=RATE, frames=FRAMES, workdir=tmp_path)
    package = checks(report)["package"]
    assert seen and report["ok"] is False and package["ok"] is False
    assert any("is 4098 bytes (at most 4096)" in line for line in package["detail"])
    assert "MISMATCH: submit admits a stage the package refuses" in render(report)


def test_a_plan_over_3600_seconds_is_refused_by_the_package_itself(tmp_path, near, monkeypatch):
    world = cpu_world(tmp_path, near)
    token = _PROVIDER_CHECKS.set(False)
    try:
        text = spec_text(world, duration=3601)
    finally:
        _PROVIDER_CHECKS.reset(token)
    # Current code: the submit check and the package refuse it alike (no mismatch).
    package = checks(rehearse(text, rate=RATE, frames=FRAMES, workdir=tmp_path))["package"]
    assert package["ok"] is False and "MISMATCH" not in " ".join(package["detail"])
    assert "package refuses: max_duration_seconds 3601 exceeds 3600" in package["detail"]
    # A submit check that stopped bounding the duration is caught by the package's own bound.
    monkeypatch.setattr(SaladRouteProvider, "validate_stage", lambda self, stage: None)
    package = checks(rehearse(text, rate=RATE, frames=FRAMES, workdir=tmp_path))["package"]
    assert package["detail"][0] == "submit check admits"
    assert (
        "MISMATCH: submit admits a stage the package refuses on every attempt"
        in (package["detail"])
    )


def test_the_package_side_calls_the_shared_package_predicate(tmp_path, near, monkeypatch):
    world = cpu_world(tmp_path, near)
    calls = []

    def refusal(argv, max_duration_seconds):
        calls.append((list(argv), max_duration_seconds))
        return "refused by the package"

    monkeypatch.setattr(runtime_packages, "kubernetes_package_refusal", refusal)
    package = checks(rehearse(spec_text(world), rate=RATE, frames=FRAMES, workdir=tmp_path))[
        "package"
    ]
    ((argv, duration),) = calls
    assert argv[0] == campaign_provider_salad.SALAD_COMMAND and duration >= 600
    assert "package refuses: refused by the package" in package["detail"]


# -- MISMATCH both ways, and guardian errors as a FAIL ------------------------------------------


def test_a_live_check_admitting_what_the_guardian_refuses_is_a_mismatch(
    tmp_path, near, monkeypatch
):
    world = cpu_world(tmp_path, near)
    # A live check that understates: it charges no billed time at all.
    monkeypatch.setattr(salad_live_check, "_billed_bound_seconds", lambda *a: 0)
    report = rehearse(spec_text(world, hold=5), rate=RATE, frames=FRAMES, workdir=tmp_path)
    create = checks(report)["create"]
    assert report["ok"] is False and create["ok"] is False
    assert "MISMATCH: the live check admits what the guardian refuses" in create["detail"]
    assert create["live_cents"] == "0.00" and create["guardian_cents"] == "5.91"


def test_a_hold_below_both_bounds_reads_the_live_check_on_a_probe(tmp_path, near):
    world = cpu_world(tmp_path, near)
    create = checks(rehearse(spec_text(world, hold=5), rate=RATE, frames=FRAMES, workdir=tmp_path))[
        "create"
    ]
    # The live check refuses too (5.91 c, reported rounded up as its refusal does): no mismatch.
    assert create["live_cents"] == "6.00" and "MISMATCH" not in " ".join(create["detail"])
    assert any(line.startswith("live create check (on a") for line in create["detail"])


def test_a_guardian_error_is_a_failed_check_not_unusable_input(tmp_path, near, monkeypatch, capsys):
    from tessera_control.cli import main

    world = cpu_world(tmp_path, near)
    original = guardian.SaladSafetyService.admin

    def admin(self, body, *args, **kwargs):
        if body.get("operation") == "bind":
            raise ValueError("provider_id_mismatch")
        return original(self, body, *args, **kwargs)

    monkeypatch.setattr(guardian.SaladSafetyService, "admin", admin)
    spec = tmp_path / "spec.json"
    spec.write_text(spec_text(world))
    base = ["campaign", "rehearse", "--rate", RATE, "--frames", str(FRAMES), "--spec"]
    assert main([*base, str(spec)]) == 1
    out = capsys.readouterr().out
    assert "start: FAIL" in out and "guardian error during the start check" in out
    assert "create: PASS" in out and "RESULT: FAIL" in out


# -- (2) smoke A4: the live check charged unbilled provisioning time (ADR 0291) ---------------


def _pre_0291_bound(state, status, now):
    return max(0, state["guardian_deadline"] - now)  # the whole remaining route deadline


def test_old_live_check_charging_the_provisioning_window_is_a_create_mismatch(
    tmp_path, near, monkeypatch
):
    world = cpu_world(tmp_path, near)
    monkeypatch.setattr(salad_live_check, "_billed_bound_seconds", _pre_0291_bound)
    report = rehearse(spec_text(world), rate=RATE, frames=FRAMES, workdir=tmp_path)
    create = checks(report)["create"]
    assert report["ok"] is False and create["ok"] is False
    assert (
        create["guardian_cents"] == "5.91" and create["live_cents"] == "12.00"
    )  # 11.67 rounded up
    assert "MISMATCH: the guardian admits what the live check refuses" in create["detail"]


# -- (3) smoke A5: accrual backdated before the start was admitted (ADR 0292) ----------------


def test_old_backdate_on_a_never_started_group_is_a_start_mismatch(tmp_path, near, monkeypatch):
    world = cpu_world(tmp_path, near)
    # Pre-0292 guardian: every bound frame counted as start-admitted at time 0, so the stopped
    # empty pre-start read backdates first_running_at by the admission gap; pre-0292 live check
    # charged the whole remaining deadline once first_running_at is set.
    original = guardian.SaladSafetyService._row

    def row(self, *args, **kwargs):
        value = original(self, *args, **kwargs)
        if value is not None and value["provider_id"] and value["start_admitted_at"] is None:
            self.db.execute(
                "UPDATE reservations SET start_admitted_at=0 WHERE reservation=?",
                (value["reservation"],),
            )
            value = original(self, *args, **kwargs)
        return value

    monkeypatch.setattr(guardian.SaladSafetyService, "_row", row)
    old = salad_live_check._billed_bound_seconds

    def bound(state, status, now):
        if status.get("first_running_at") is not None:
            return _pre_0291_bound(state, status, now)
        return old(state, status, now)

    monkeypatch.setattr(salad_live_check, "_billed_bound_seconds", bound)
    report = rehearse(spec_text(world), rate=RATE, frames=FRAMES, workdir=tmp_path)
    found = checks(report)
    assert found["create"]["ok"] is True, render(report)
    start = found["start"]
    assert report["ok"] is False and start["ok"] is False, render(report)
    assert "MISMATCH: the guardian admits what the live check refuses" in start["detail"]
    assert start["live_cents"] == "12.00"  # smoke A5: "need 12 c, hold 10 c"


def test_the_cli_prints_plain_words_and_exits_by_result(tmp_path, near, capsys):
    from tessera_control.cli import main

    world = cpu_world(tmp_path, near)
    good, bad = tmp_path / "good.json", tmp_path / "bad.json"
    good.write_text(spec_text(world))
    bad.write_text(spec_text(world, hold=5))
    base = ["campaign", "rehearse", "--rate", RATE, "--frames", str(FRAMES), "--spec"]
    assert main([*base, str(good)]) == 0
    out = capsys.readouterr().out
    assert "create: PASS" in out and "start: PASS" in out and "RESULT: PASS" in out
    assert main([*base, str(bad)]) == 1
    assert "RESULT: FAIL" in capsys.readouterr().out
    assert main([*base, str(good), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert main(["campaign", "rehearse", "--rate", "x", "--frames", "8", "--spec", str(good)]) == 2
    assert main([*base[:-3], "--frames", "17", "--spec", str(good)]) == 2
