"""Every adapter against the shared conformance contract."""

from __future__ import annotations

import pytest
from compute_vendor_payloads import HARNESSES, FakeHarness, RunPodHarness

from tessera_control import compute_vendor_conformance as conformance


@pytest.mark.parametrize("harness", HARNESSES, ids=lambda harness: harness.vendor_id)
@pytest.mark.parametrize("check", conformance.CHECKS, ids=lambda check: check.__name__)
def test_conformance(harness, check):
    check(harness)


def test_there_are_28_checks_in_order():
    numbers = [int(check.__name__[1:3]) for check in conformance.CHECKS]
    assert numbers == list(range(1, 29))


def test_run_checks_reports_without_pytest():
    results = conformance.run_checks(FakeHarness())
    assert len(results) == 28 and set(results.values()) == {None}


def _broken(harness_class, attribute, replacement):
    """The harness with one adapter method replaced, to prove that a check can fail."""

    class Broken(harness_class):
        def world(self, **changes):
            world = super().world(**changes)
            setattr(world.adapter, attribute, replacement(world))
            return world

    return Broken()


def test_the_checks_catch_an_adapter_that_ignores_the_cap_decision():
    def launch(world):
        adapter = world.adapter
        real = type(adapter).launch

        def ungated(spec, binding, quote, decision):
            from tessera_control.compute_vendor_money import CapDecision

            forged = CapDecision(
                quote.vendor_id,
                binding.token,
                binding.spec_digest,
                quote.digest,
                quote.max_exposure_cents,
                10**9,
                "none",
                quote.observed_at,
                "2099-01-01T00:00:00Z",
            )
            return real(adapter, spec, binding, quote, forged)

        return ungated

    with pytest.raises(conformance.ConformanceFailure):
        conformance.c06_no_decision_no_launch(_broken(RunPodHarness, "launch", launch))


def test_the_checks_catch_a_leaking_raw_status():
    def observe(world):
        from dataclasses import replace

        real = type(world.adapter).observe

        def leaky(external_id):
            found = real(world.adapter, external_id)
            return replace(found, raw_status={**found.raw_status, "env": "x"})

        return leaky

    with pytest.raises(conformance.ConformanceFailure, match="unlisted fields"):
        conformance.c23_raw_status_allowlist(_broken(RunPodHarness, "observe", observe))
