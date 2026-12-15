"""The Salad settlement policy file: absent or unusable means off; floors cannot be lowered."""

from __future__ import annotations

import json
import os

import pytest
from pydantic import ValidationError

from tessera_control import salad_settlement_policy as policy


@pytest.fixture(autouse=True)
def _clean_policy():
    policy.reset()
    yield
    policy.reset()


def _document(**changes):
    return {"schema": policy.SETTLEMENT_POLICY_SCHEMA, "mode": "record", **changes}


def _file(tmp_path, content, *, mode=0o600):
    path = tmp_path / "settlement-policy.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    os.chmod(path, mode)
    return path


def test_absent_policy_is_off(tmp_path):
    assert policy.mode() == "off"
    assert policy.current() is None and policy.warning() is None
    policy.configure_from_file(None)
    assert policy.mode() == "off" and policy.warning() is None

    policy.configure_from_file(_file(tmp_path, _document()))
    assert policy.mode() == "record" and policy.warning() is None
    loaded = policy.current()
    assert (
        loaded.rate_uplift_percent,
        loaded.tail_seconds,
        loaded.min_period_age_seconds,
        loaded.quiet_seconds,
        loaded.trueup_margin_percent,
    ) == (25, 120, 86400, 3600, 10)

    policy.configure_from_file(_file(tmp_path, _document(mode="release")))
    assert policy.mode() == "release"
    policy.configure_from_file(_file(tmp_path, _document(mode="off")))
    assert policy.mode() == "off" and policy.warning() is None
    policy.configure_from_file(None)
    assert policy.mode() == "off" and policy.current() is None


def test_unusable_policy_is_off_and_reported(tmp_path):
    for build in (
        lambda: tmp_path / "missing.json",
        lambda: _file(tmp_path, "{not json"),
        lambda: _file(tmp_path, _document(schema="tessera.other.v1")),
        lambda: _file(tmp_path, _document(mode="on")),
        lambda: _file(tmp_path, _document(extra=1)),
        lambda: _file(tmp_path, {"schema": policy.SETTLEMENT_POLICY_SCHEMA}),
        lambda: _file(tmp_path, _document(mode="release"), mode=0o644),
        lambda: _file(tmp_path, _document(mode="release", tail_seconds=60)),
    ):
        # A usable release policy first: an unusable file must replace it with off.
        policy.configure(policy.SettlementPolicy.model_validate(_document(mode="release")))
        path = build()
        with pytest.raises(ValueError):
            policy.load_policy_file(path)
        policy.configure_from_file(path)
        assert policy.mode() == "off"
        assert policy.current() is None
        assert policy.warning() == policy.POLICY_UNUSABLE
    # A usable file clears the warning.
    policy.configure_from_file(_file(tmp_path, _document()))
    assert policy.mode() == "record" and policy.warning() is None


@pytest.mark.parametrize(
    ("key", "floor"),
    [
        ("rate_uplift_percent", 25),
        ("tail_seconds", 120),
        ("min_period_age_seconds", 3600),
        ("quiet_seconds", 600),
        ("trueup_margin_percent", 10),
    ],
)
def test_policy_rejects_constants_below_floors(tmp_path, key, floor):
    assert getattr(policy.SettlementPolicy.model_validate(_document(**{key: floor})), key) == floor
    for bad in (floor - 1, 0, -1, float(floor), str(floor), True, None):
        with pytest.raises(ValidationError):
            policy.SettlementPolicy.model_validate(_document(**{key: bad}))
    # Never clamped: the whole file is unusable and the mode is off.
    policy.configure_from_file(_file(tmp_path, _document(mode="release", **{key: floor - 1})))
    assert policy.mode() == "off" and policy.warning() == policy.POLICY_UNUSABLE


def test_an_unusable_policy_is_a_warning_on_the_readiness_read(tmp_path):
    from fastapi.testclient import TestClient

    from tessera_control.api import create_app
    from tessera_control.store import initialize_state

    state = tmp_path / "state"
    initialize_state(state)
    client = TestClient(create_app(state))
    plain = client.get("/health/ready").json()
    assert "warnings" not in plain
    policy.configure_from_file(_file(tmp_path, "{not json"))
    warned = client.get("/health/ready").json()
    assert warned == {**plain, "warnings": [policy.POLICY_UNUSABLE]}
    policy.configure(policy.SettlementPolicy.model_validate(_document()))
    assert client.get("/health/ready").json() == plain
