# ruff: noqa: F811
"""ADR 0290: an adapted Salad stage's argv_template leaves room for the command.

The task argv is ``[SALAD_COMMAND, *argv_template]`` and the Kubernetes-job package refuses
more than ``MAX_KUBERNETES_ARGV_ITEMS`` items, so a template of that many tokens used to pass
submit, approval, admission and the lease and then never package. The adapter and the submit
check now derive the template bound from the package's one constant."""

from __future__ import annotations

import json

import pytest
from test_salad_stage_adapter import (  # noqa: F401
    candidate,
    cpu_world,
    expanded,
    near,
    spec_of,
)

from tessera_control import campaign_salad_adapter as adapter
from tessera_control.campaign_models import (
    _PROVIDER_CHECKS,
    SaladStageSpec,
    _validate_provider,
    normalize,
    parse_spec_json,
    spec_digest,
    stage_on_candidate,
)
from tessera_control.models import MAX_KUBERNETES_ARGV_ITEMS
from tessera_control.salad_workload_contract import COMMAND
from tessera_control.store import Conflict


def _argv(payload: int) -> list[str]:
    """A stage argv whose adapted manifest grows with ``payload`` (tokens under 4000 chars)."""
    parts = ["python", "/inputs/main.py"]
    while payload > 0:
        parts.append("x" * min(payload, 3000))
        payload -= 3000
    return parts


def _template_len(world, payload: int) -> int | None:
    """The adapted template's token count for ``payload``, or None when the adapter refuses."""
    try:
        spec = expanded(world, argv=_argv(payload))
    except Conflict:
        return None
    config = SaladStageSpec.model_validate(candidate(spec).provider_config)
    return len(config.workload.argv_template)


def _boundary(world) -> tuple[int, int]:
    """The largest admitted payload and the first refused one. A 100-byte step adds under one
    250-character b64 chunk, so no template length is skipped."""
    payload, last = 0, None
    while True:
        size = _template_len(world, payload)
        if size is None:
            assert last is not None
            return last, payload
        last = payload
        payload += 100


def test_the_template_bound_leaves_room_for_the_command():
    assert MAX_KUBERNETES_ARGV_ITEMS == 32
    assert adapter.MAX_TEMPLATE_TOKENS == MAX_KUBERNETES_ARGV_ITEMS - 1


def test_the_largest_admitted_template_packages_and_one_more_token_is_refused(tmp_path, near):
    world = cpu_world(tmp_path, near)
    admitted, refused = _boundary(world)
    size = _template_len(world, admitted)
    # The largest admitted template is exactly the bound, and its task argv fits the package.
    assert size == adapter.MAX_TEMPLATE_TOKENS
    spec = expanded(world, argv=_argv(admitted))
    workload = SaladStageSpec.model_validate(candidate(spec).provider_config).workload
    assert len([COMMAND, *workload.argv_template]) == MAX_KUBERNETES_ARGV_ITEMS
    # The next size up (a 32-token template, the smoke A3 case) is refused at expansion, by name.
    with pytest.raises(Conflict, match=r"32 template tokens, at most 31 .*including the command"):
        expanded(world, argv=_argv(refused))


def test_submit_checks_the_package_bound_even_past_the_adapter(tmp_path, near, monkeypatch):
    """The provider's submit check is a second, independent guard: with the adapter's own bound
    put back to the old 32 the expansion is still refused, by the task argv it would build."""
    world = cpu_world(tmp_path, near)
    _, refused = _boundary(world)
    monkeypatch.setattr(adapter, "MAX_TEMPLATE_TOKENS", MAX_KUBERNETES_ARGV_ITEMS)
    with pytest.raises(ValueError, match=r"task argv would have 33 items .*at most 31 tokens"):
        expanded(world, argv=_argv(refused))


def test_a_stored_32_token_spec_still_parses_and_placement_refuses_it(tmp_path, near, monkeypatch):
    """A spec stored by the old bound (the smoke A3 campaign) still parses structurally, so its
    campaign stays readable and cancellable after deploy; the provider validation placement
    runs on the candidate (``_validate_provider``) refuses it by name instead of routing it."""
    world = cpu_world(tmp_path, near)
    _, refused = _boundary(world)
    monkeypatch.setattr(adapter, "MAX_TEMPLATE_TOKENS", MAX_KUBERNETES_ARGV_ITEMS)
    token = _PROVIDER_CHECKS.set(False)
    try:
        old = expanded(world, argv=_argv(refused))
    finally:
        _PROVIDER_CHECKS.reset(token)
    monkeypatch.undo()
    item = candidate(old)
    assert len(SaladStageSpec.model_validate(item.provider_config).workload.argv_template) == 32
    stored = parse_spec_json(json.dumps(old.model_dump(mode="json")))
    assert spec_digest(stored) == spec_digest(old)
    stage = stage_on_candidate(normalize(stored).stages[0], item.provider)
    with pytest.raises(ValueError, match=r"task argv would have 33 items .*at most 31 tokens"):
        _validate_provider(stage)


def test_a_31_token_adapted_template_passes_the_submit_check(tmp_path, near):
    world = cpu_world(tmp_path, near)
    admitted, _ = _boundary(world)
    env = world.env
    checked = env.store.validate_campaign_spec(
        env.owner, env.project["id"], {"spec": spec_of(world, argv=_argv(admitted))}
    )
    assert checked["valid"] is True, checked
