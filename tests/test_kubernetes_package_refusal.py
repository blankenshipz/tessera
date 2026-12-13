"""ADR 0296: the Kubernetes-job package's allowlist is one pure predicate the package and the
offline rehearsal both call (``runtime_packages.kubernetes_package_refusal``)."""

from __future__ import annotations

import pytest
from test_kubernetes_execution import _admitted_package

from tessera_control import runtime_packages
from tessera_control.models import MAX_KUBERNETES_ARGV_ITEMS
from tessera_control.runtime_packages import kubernetes_package_refusal
from tessera_control.store import Conflict


def test_the_predicate_names_each_allowlist_bound():
    assert kubernetes_package_refusal(["run"], 3600) is None
    assert kubernetes_package_refusal(["x"] * MAX_KUBERNETES_ARGV_ITEMS, 3600) is None
    assert "33 items" in kubernetes_package_refusal(["x"] * (MAX_KUBERNETES_ARGV_ITEMS + 1), 60)
    assert "3601 exceeds 3600" in kubernetes_package_refusal(["run"], 3601)
    assert "item 1 is empty" in kubernetes_package_refusal(["run", ""], 60)
    assert kubernetes_package_refusal(["run", "a" * 4096], 60) is None
    assert "item 1 is 4098 bytes" in kubernetes_package_refusal(["run", "é" * 2049], 60)


def test_the_package_refuses_exactly_when_the_shared_predicate_does(tmp_path, monkeypatch):
    calls = []
    original = runtime_packages.kubernetes_package_refusal

    def spy(argv, max_duration_seconds):
        calls.append((list(argv), max_duration_seconds))
        return original(argv, max_duration_seconds)

    for name in ("admits", "refuses"):
        (tmp_path / name).mkdir(mode=0o700)
    monkeypatch.setattr(runtime_packages, "kubernetes_package_refusal", spy)
    _admitted_package(tmp_path / "admits")
    assert (["opencode", "serve"], 300) in calls

    monkeypatch.setattr(runtime_packages, "kubernetes_package_refusal", lambda *a: "refused")
    with pytest.raises(Conflict, match="fixed adapter allowlist"):
        _admitted_package(tmp_path / "refuses")


def test_the_package_refuses_an_over_4096_byte_item(tmp_path):
    with pytest.raises(Conflict, match="fixed adapter allowlist"):
        _admitted_package(tmp_path, argv=["opencode", "é" * 2049])
