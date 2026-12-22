"""Submit-time default of ``retry.infra_retries`` for a stage that may run on Salad (ADR 0215).

A Salad route can be stopped by its own safety plane (a guardian restart, an unreadable rate or
accounting) or by the provider moving it: infrastructure, never evidence about the stage. With
``infra_retries`` at the model default of 0 every such stop fails the stage permanently, so a
submitted stage that may run on Salad and does not set ``retry.infra_retries`` gets
``SALAD_DEFAULT_INFRA_RETRIES`` written into its spec here, before the spec is digested.

The value is explicit in the stored spec, so it is in the digest the approver approves and in
the stage's worst-case exposure (``RetryPolicy.worst_case_attempts``), exactly as if the author
had written it. Nothing is applied to a stored spec: a spec stored without the key keeps meaning
0 and keeps its digest, and a re-run derived from a stored spec is not defaulted again. An
explicit value (0 included) is always kept. The default is not applied where the stage would no
longer validate with it (a one-time holdout claim, which allows no infrastructure retry, or a
worst-case hold over the experiment ceiling or the per-task ceiling of a named operator profile
or of a profile on its operator fallback chain): every check runs unchanged and none is loosened.

ADR 0270 adds ``retry.startup_retries`` the same way: a Salad stage that leaves it unset gets
``SALAD_DEFAULT_STARTUP_RETRIES`` written in before the digest, under the same rules (explicit
values kept, never applied to a stored spec, skipped where the stage would not validate or fit).
Each key is tried on its own, infrastructure retries first, so one that does not fit never
removes the other.

``retry.max_class_fallbacks`` follows the same pattern for a stage that lists Salad
``alternate_profiles``. The provider refuses such a stage at a bound of 0 (nothing could ever
reach the alternates), so leaving it unset was always a 409; it now gets
``ALTERNATES_DEFAULT_CLASS_FALLBACKS`` (1, one move, whatever the length of the list: each move
adds a hold). It is tried before the optional defaults above, because the stage cannot be
submitted without it. An explicit 0 is kept and still refused. No spec that was ever stored is
affected: every stored spec with alternates already states its bound.

"Unset" is read from the parsed request's ``model_fields_set``. ``RetryPolicy`` serializes a
value equal to its model default as absent (digests of older specs hold), so a route that dumps
its body and lets the store re-parse the dump would turn an explicit 0 into "unset" and default
it. Every route that hands a submitted spec to the store therefore dumps it with
``request_payload`` (or ``author_spec_json``), which writes back the keys the author set. The
stored spec and its digest are unchanged by this: an explicit 0 still serializes as absent.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from .campaign_models import SALAD_BACKEND, SALAD_PROVIDER

SALAD_DEFAULT_INFRA_RETRIES = 3
# v0.149.0: the v0.148.0 default, tried when 3 does not fit. 3 is written only when the
# stage's worst case with it is also within the campaign's ``budget_cap_cents``; 2 is tried
# under exactly the v0.148.0 rules, so no stage gets fewer retries than it did before.
SALAD_FALLBACK_INFRA_RETRIES = 2
# ADR 0270: with the model default of 2 reallocation retries this makes a startup pool of 4
# fresh attempts; the attempt-number cap of 5 per stage still binds.
SALAD_DEFAULT_STARTUP_RETRIES = 2
ALTERNATES_DEFAULT_CLASS_FALLBACKS = 1
_CLASS_FALLBACKS = "max_class_fallbacks"
_DEFAULTS = (
    ("infra_retries", SALAD_DEFAULT_INFRA_RETRIES),
    ("startup_retries", SALAD_DEFAULT_STARTUP_RETRIES),
)


def may_run_on_salad(stage: Any) -> bool:
    """True for a v1 ``salad-gpu-v1`` stage or a v2 stage with Salad as any candidate."""
    if getattr(stage, "backend", None) == SALAD_BACKEND:
        return True
    if getattr(stage, "provider", None) == SALAD_PROVIDER:
        return True
    return any(
        getattr(item, "provider", None) == SALAD_PROVIDER
        for item in (getattr(stage, "alternate_providers", None) or ())
    )


def _salad_configs(stage: Any) -> list[dict[str, Any]]:
    """Each Salad config of the stage: its v1 block, v2 candidate configs or adapter requests."""
    configs: list[Any] = []
    salad = getattr(stage, "salad", None)
    if salad is not None:
        configs.append(salad.model_dump(mode="json"))
    if getattr(stage, "provider", None) == SALAD_PROVIDER:
        configs.append(getattr(stage, "provider_config", None))
    for item in getattr(stage, "alternate_providers", None) or ():
        if getattr(item, "provider", None) == SALAD_PROVIDER:
            configs.append(item.provider_config)
    found = [config for config in configs if isinstance(config, dict)]
    return [c["adapt"] if isinstance(c.get("adapt"), dict) else c for c in found]


def lists_alternate_profiles(stage: Any) -> bool:
    return any(config.get("alternate_profiles") for config in _salad_configs(stage))


def _profile_names(stage: Any) -> set[str]:
    """Every Salad operator profile the stage names, primary and alternates."""
    names: set[str] = set()
    for config in _salad_configs(stage):
        if isinstance(config.get("profile"), str):
            names.add(config["profile"])
        names.update(n for n in config.get("alternate_profiles") or () if isinstance(n, str))
    return names


def _with_operator_chain(names: set[str], profiles: Any) -> set[str]:
    """``names`` plus every profile of their operator ``fallback_profiles`` chains: a stage may
    be moved onto one of those at runtime, where ``operator_fallback_refusal`` applies the same
    per-task bound to the stage's approved ``hold_attempts``."""
    chain = getattr(profiles, "fallback_chain", None)
    if chain is None:
        return names
    found = set(names)
    for name in names:
        found.update(chain(name))
    return found


def _fits_profiles(stage: Any, profiles: Any) -> bool:
    """True unless a named operator profile's per-task ceiling, or that of a profile on their
    operator fallback chain, would refuse the stage's worst-case hold with the default (the
    bound ``check_stage`` applies at submit and ``operator_fallback_refusal`` at a move), so
    the default never silently removes a fallback the stage would have run on at 0."""
    if profiles is None:
        return True  # nothing configured: submit refuses the stage on its own terms
    for name in sorted(_with_operator_chain(_profile_names(stage), profiles)):
        profile = profiles.get(name)
        if profile is None:
            continue  # an unknown profile is refused by submit, default or not
        if stage.max_exposure_cents * stage.retry.hold_attempts > profile.max_task_cents:
            return False
    return True


def _registered_profiles() -> Any:
    from .campaign_models import stage_provider

    try:
        return getattr(stage_provider(SALAD_PROVIDER), "profiles", None)
    except KeyError:
        return None


def _unset(stage: Any, name: str = "infra_retries") -> bool:
    """True when the submitted stage did not write ``retry.<name>`` itself."""
    return "retry" not in stage.model_fields_set or name not in stage.retry.model_fields_set


def with_salad_infra_retry_default(spec: Any, profiles: Any = None) -> Any:
    """``spec`` with ``retry.infra_retries`` (ADR 0215) and ``retry.startup_retries`` (ADR 0270)
    set to the Salad defaults on each Salad stage that left them unset and validates with them,
    and ``retry.max_class_fallbacks`` on each that lists alternate profiles; ``spec`` itself
    when nothing changes.

    Only for a freshly submitted spec (parsed from the request body, so ``model_fields_set``
    says what the author wrote), never for a stored spec or a re-run derived from one."""
    # Decided on the submitted spec only: a round trip through the dump drops an explicit 0
    # (it serializes as absent), so it must never be re-read from ``current``.
    targets = [
        (index, _CLASS_FALLBACKS, ALTERNATES_DEFAULT_CLASS_FALLBACKS)
        for index, stage in enumerate(spec.stages)
        if lists_alternate_profiles(stage) and _unset(stage, _CLASS_FALLBACKS)
    ] + [
        (index, name, value)
        for name, value in _DEFAULTS
        for index, stage in enumerate(spec.stages)
        if may_run_on_salad(stage) and _unset(stage, name)
    ]
    if not targets:
        return spec
    if profiles is None:
        profiles = _registered_profiles()
    # 3 must hold within the campaign cap with every default the stage ends up with (the
    # start-up default adds to the worst case too): a stage over it is redone without 3.
    no_three: set[int] = set()
    while True:
        current = _apply(spec, targets, profiles, no_three)
        over = {
            index
            for index, name, _ in targets
            if name == "infra_retries"
            and index not in no_three
            and current.stages[index].retry.infra_retries > SALAD_FALLBACK_INFRA_RETRIES
            and not _within_campaign_cap(current, index)
        }
        if not over:
            return current
        no_three |= over


def _apply(spec: Any, targets: list[Any], profiles: Any, no_three: set[int]) -> Any:
    current = spec
    for index, name, value in targets:
        for candidate, within_cap in _candidates(name, value):
            if within_cap and index in no_three:
                continue
            trial = _trial(current, index, name, candidate)
            if trial is None or not _fits_profiles(trial.stages[index], profiles):
                continue  # the stage does not admit it: unchanged, every check as before
            if within_cap and not _within_campaign_cap(trial, index):
                continue
            current = trial
            break
    return current


def _candidates(name: str, value: int) -> tuple[tuple[int, bool], ...]:
    """Values to try for ``name``, highest first, each with whether it must also fit the
    campaign cap. Infrastructure retries try 3 (campaign-cap bound) then the v0.148.0 value 2
    under the v0.148.0 rules."""
    if name == "infra_retries" and value > SALAD_FALLBACK_INFRA_RETRIES:
        return ((value, True), (SALAD_FALLBACK_INFRA_RETRIES, False))
    return ((value, False),)


def _trial(current: Any, index: int, name: str, value: int) -> Any:
    data = current.model_dump(mode="json")
    retry = dict(data["stages"][index].get("retry") or {})
    retry[name] = value
    data["stages"][index]["retry"] = retry
    try:
        return type(current).model_validate(data)
    except (ValidationError, ValueError):
        return None


def _within_campaign_cap(spec: Any, index: int) -> bool:
    """True when the stage's worst case is within the campaign's own budget cap."""
    stage = spec.stages[index]
    cap = getattr(spec, "budget_cap_cents", None)
    if cap is None:
        return False
    return stage.max_exposure_cents * stage.retry.worst_case_attempts <= cap


def author_spec_json(spec: Any) -> dict[str, Any]:
    """``spec``'s JSON dump with each Salad default retry key the author wrote on a Salad stage
    written back (the canonical dump drops a value equal to the model default), so re-parsing it
    keeps ``model_fields_set`` and an explicit 0 is never defaulted. Not a canonical form: never
    digest it as a spec."""
    data = spec.model_dump(mode="json")
    for index, stage in enumerate(getattr(spec, "stages", None) or ()):
        if not may_run_on_salad(stage) or "retry" not in stage.model_fields_set:
            continue
        names = [name for name, _ in _DEFAULTS]
        if lists_alternate_profiles(stage):
            # Only here: for any other stage the key would change the digest of a request that
            # was accepted without it, and so break the replay of its idempotency key.
            names.append(_CLASS_FALLBACKS)
        written = {
            name: getattr(stage.retry, name)
            for name in names
            if name in stage.retry.model_fields_set
        }
        if written:
            retry = dict(data["stages"][index].get("retry") or {})
            retry.update(written)
            data["stages"][index]["retry"] = retry
    return data


def request_payload(body: Any, **dump: Any) -> dict[str, Any]:
    """A request body's JSON payload (``model_dump(mode="json", **dump)``) whose ``spec``, when
    present, keeps the author's explicit Salad default retry keys (``author_spec_json``)."""
    payload = body.model_dump(mode="json", **dump)
    spec = getattr(body, "spec", None)
    if spec is not None and isinstance(payload.get("spec"), dict):
        payload["spec"] = author_spec_json(spec)
    return payload


__all__ = [
    "ALTERNATES_DEFAULT_CLASS_FALLBACKS",
    "SALAD_DEFAULT_INFRA_RETRIES",
    "SALAD_FALLBACK_INFRA_RETRIES",
    "SALAD_DEFAULT_STARTUP_RETRIES",
    "author_spec_json",
    "lists_alternate_profiles",
    "may_run_on_salad",
    "request_payload",
    "with_salad_infra_retry_default",
]
