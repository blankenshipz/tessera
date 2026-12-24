"""Expand one campaign template over arms and seeds, server-side, as one labelled wave.

A wave request holds a version 2 campaign spec as a template, a list of named arms (each with
its own parameters) and a list of seeds. ``campaigns`` mode gives one campaign per arm and seed;
``stages`` mode gives one campaign whose templated stages are repeated per arm and seed. Every
campaign carries ``metadata.wave_label``, so the wave's results are one read
(``campaign_results_digest``).

Placeholders are ``{arm}``, ``{seed}``, ``{wave_label}`` and an arm's parameter names, replaced
as text inside string values only. Replacement is a single pass over the parsed template, so a
value can never add a field, close a string or introduce another placeholder. ``{{name}}`` is a
literal ``{name}``; ``${NAME}`` and braces around anything that is not a plain name are left
alone, so shell and JSON text pass through.

Expansion is checked as a whole: every expanded spec passes the same checks as a single submit
before anything is stored, and all campaigns are stored in one transaction. Submitting a wave
grants nothing. Each campaign is an ordinary submission that a person, or a delegation within
its own rule, approves by its own digest; the stated ceiling only refuses a wave whose caps add
up to more, and is recorded for the approver.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
)

from .campaign_models import (
    MAX_STAGES_V2,
    MAX_WAVE_BUDGET_CENTS,
    WAVE_LABEL_PATTERN,
    Identifier,
    Key,
    SubmitCampaign,
)
from .campaign_results_digest import wave_size
from .campaign_salad_retry_default import request_payload
from .store import Forbidden, StoreError, _connect

MAX_WAVE_VARIANTS = 64
MAX_WAVE_ERRORS = 50
MAX_ERRORS_PER_SPEC = 8
MAX_PARAM_CHARS = 4096
MAX_ARM_PARAMS = 64
# The whole expansion, every variant together, as ``_rendered_size`` counts it. Four times what
# 64 campaigns of 64 KiB each need; one spec is still held to its own 1 MiB when it is parsed.
MAX_WAVE_RENDERED_CHARS = 16 * 1024 * 1024
# How deeply a template may nest objects and lists. A spec needs fewer than ten levels; the
# functions that walk a template recurse once per level, so the bound keeps them off the stack.
MAX_TEMPLATE_DEPTH = 64
# A body nested deeper than this is refused while it is parsed: the submit route serialises the
# request for its digest before ``expand_wave`` sees it, and that fails at about 255 levels.
MAX_PARSED_TEMPLATE_DEPTH = 200
MAX_SHOWN_NAME = 100
_VALUE_COST = 8  # what each JSON value counts besides its text, so empty containers are not free
_RESERVED = ("arm", "seed", "wave_label")
# Every arm must supply every other placeholder, so a template with more names is never valid.
MAX_PLACEHOLDER_NAMES = len(_RESERVED) + MAX_ARM_PARAMS
_WAVE_METADATA = (*_RESERVED, "wave_budget_ceiling")
_LABEL = re.compile(WAVE_LABEL_PATTERN)
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
# In order: a shell-style ${...} (kept), an escaped {{name}}, a placeholder {name}.
_PLACEHOLDER = re.compile(
    r"\$\{[^{}]*\}|\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}|\{([A-Za-z_][A-Za-z0-9_]*)\}"
)
BOUNDARY = (
    "Submission grants nothing: each campaign waits for its own approval, by its own spec "
    "digest. The wave's budget ceiling is a stated total, not an approval."
)


def _refuse_int(value: Any) -> Any:
    """A strict float accepts an int, so without this an int over 64 bits would become a float."""
    if isinstance(value, int):
        raise ValueError("an integer parameter must fit in 64 bits")
    return value


Param = (
    Annotated[StrictStr, Field(max_length=MAX_PARAM_CHARS)]
    | StrictBool
    | Annotated[StrictInt, Field(ge=-(2**63), le=2**63 - 1)]
    | Annotated[StrictFloat, BeforeValidator(_refuse_int)]
)


class WaveArm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=200, description="Unique arm name, used for {arm}.")
    params: dict[str, Param] = Field(
        default_factory=dict,
        max_length=MAX_ARM_PARAMS,
        description="Values for the template's {name} placeholders in this arm.",
    )


class ExpandWave(BaseModel):
    """What to expand. Counts, names and labels are checked by ``expand_wave``, which reports
    every problem with a code instead of a bare 422."""

    model_config = ConfigDict(extra="forbid")
    template: dict[str, Any] = Field(
        description="A version 2 campaign spec whose strings may hold {arm}, {seed}, "
        "{wave_label} and arm parameter placeholders. Write {{name}} for a literal {name}."
    )
    wave_label: str = Field(
        max_length=200, description="1-64 letters, digits, '.', '_' or '-'; shared by the wave."
    )
    arms: list[WaveArm] = Field(max_length=256)
    seeds: list[Annotated[int, Field(strict=True)]] = Field(max_length=256)
    mode: Literal["campaigns", "stages"] = Field(
        default="campaigns",
        description="campaigns: one campaign per arm and seed. stages: one campaign with the "
        "templated stages repeated per arm and seed.",
    )
    wave_budget_ceiling: (
        Annotated[int, Field(strict=True, ge=0, le=MAX_WAVE_BUDGET_CENTS)] | None
    ) = Field(
        default=None,
        description="Most the campaign caps may add up to, in cents. Not an approval.",
    )
    predecessors: dict[Key, Identifier] = Field(default_factory=dict, max_length=16)

    @field_validator("template")
    @classmethod
    def _parsed_depth(cls, value: dict[str, Any]) -> dict[str, Any]:
        if _deeper_than(value, MAX_PARSED_TEMPLATE_DEPTH):
            raise ValueError(f"the template nests deeper than {MAX_TEMPLATE_DEPTH} levels")
        return value


class ExpandWaveRequest(ExpandWave):
    include_specs: bool = Field(
        default=False, description="Also return each expanded spec (large for a wide wave)."
    )


class WaveInvalid(StoreError):
    """The wave cannot be submitted; nothing was stored. ``errors`` says why, item by item."""

    code = "wave_invalid"

    def __init__(self, errors: list[dict[str, Any]], count: int) -> None:
        super().__init__(f"The wave has {count} problem(s); nothing was submitted.")
        self.errors, self.error_count = errors, count


@dataclass
class WaveItem:
    """One expanded campaign: its spec and, in ``campaigns`` mode, its arm and seed."""

    spec: dict[str, Any]
    arm: str | None = None
    seed: int | None = None
    payload: dict[str, Any] | None = None
    checked: dict[str, Any] = field(default_factory=dict)

    def label(self, index: int) -> dict[str, Any]:
        variant = {} if self.arm is None else {"arm": self.arm, "seed": self.seed}
        return {"index": index, **variant}


def _problem(code: str, message: str, **where: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **where}


def _shown(name: str) -> str:
    """A submitted name as a message repeats it: cut, because it can be of any length."""
    return name if len(name) <= MAX_SHOWN_NAME else name[:MAX_SHOWN_NAME] + "..."


def _deeper_than(node: dict[str, Any], limit: int) -> bool:
    """Whether objects and lists nest more than ``limit`` levels. Walks level by level, not by
    recursion: a template may nest as deeply as its sender likes."""
    level: list[Any] = [node]
    for _ in range(limit):
        level = [
            item
            for parent in level
            for item in (parent.values() if isinstance(parent, dict) else parent)
            if isinstance(item, (list, dict))
        ]
        if not level:
            return False
    return True


def _text(value: str | bool | int | float) -> str:
    """How a parameter reads inside a string: JSON's spelling, without quotes for text."""
    return value if isinstance(value, str) else json.dumps(value)


def _names(node: Any) -> set[str]:
    """The placeholder names used in the string values of a template node. Collection stops at
    one more than ``MAX_PLACEHOLDER_NAMES``, which is enough to refuse the template."""
    found: set[str] = set()
    _collect_names(node, found)
    return found


def _collect_names(node: Any, found: set[str]) -> None:
    if isinstance(node, str):
        for match in _PLACEHOLDER.finditer(node):
            if match.group(2):
                found.add(match.group(2))
                if len(found) > MAX_PLACEHOLDER_NAMES:
                    return
    elif isinstance(node, (list, dict)):
        for item in node.values() if isinstance(node, dict) else node:
            _collect_names(item, found)
            if len(found) > MAX_PLACEHOLDER_NAMES:
                return


def _placeholder_key(node: Any) -> str | None:
    """An object key holding a placeholder (keys are structure, so it is refused), if any."""
    if isinstance(node, dict):
        for key, value in node.items():
            found = key if _names(key) else _placeholder_key(value)
            if found is not None:
                return found
    if isinstance(node, list):
        return next((k for k in map(_placeholder_key, node) if k is not None), None)
    return None


def _render(node: Any, values: Mapping[str, str]) -> Any:
    if isinstance(node, str):

        def replace(match: re.Match[str]) -> str:
            if match.group(1):
                return "{" + match.group(1) + "}"
            return values[match.group(2)] if match.group(2) else match.group(0)

        return _PLACEHOLDER.sub(replace, node)
    if isinstance(node, list):
        return [_render(item, values) for item in node]
    if isinstance(node, dict):
        return {key: _render(item, values) for key, item in node.items()}
    return node


def _measure(node: Any, uses: Counter[str]) -> int:
    """The size of a template node without its placeholders, which are counted into ``uses``."""
    if isinstance(node, str):
        size = _VALUE_COST + len(node)
        for match in _PLACEHOLDER.finditer(node):
            if match.group(2):
                uses[match.group(2)] += 1
                size -= len(match.group(0))
        return size
    if isinstance(node, list):
        return _VALUE_COST + sum(_measure(item, uses) for item in node)
    if isinstance(node, dict):
        return _VALUE_COST + sum(len(key) + _measure(item, uses) for key, item in node.items())
    return _VALUE_COST


def _rendered_size(node: Any, variants: Iterable[Mapping[str, str]]) -> int:
    """How large ``node`` is once rendered for every variant, found without rendering it."""
    uses: Counter[str] = Counter()
    fixed = _measure(node, uses)
    return sum(
        fixed + sum(count * len(values[name]) for name, count in uses.items())
        for values in variants
    )


def _size_problems(size: int) -> list[dict[str, Any]]:
    if size <= MAX_WAVE_RENDERED_CHARS:
        return []
    return [
        _problem(
            "wave_too_large",
            f"The expansion would hold about {size} characters over all arms and seeds; a wave "
            f"holds {MAX_WAVE_RENDERED_CHARS}.",
            path="template",
        )
    ]


def _request_problems(body: ExpandWave) -> list[dict[str, Any]]:
    """Problems of the label, arms and seeds themselves."""
    found = []
    if not _LABEL.fullmatch(body.wave_label):
        found.append(
            _problem(
                "wave_label_invalid",
                "wave_label must be 1-64 letters, digits, '.', '_' or '-', starting with a "
                "letter or digit.",
                path="wave_label",
            )
        )
    for name, values in (("arms", body.arms), ("seeds", body.seeds)):
        if not values:
            found.append(_problem(f"{name}_empty", f"Give at least one of {name}.", path=name))
    names = [arm.name for arm in body.arms]
    if len(set(names)) != len(names):
        found.append(_problem("arm_duplicate", "Arm names must be unique.", path="arms"))
    if len(set(body.seeds)) != len(body.seeds):
        found.append(_problem("seed_duplicate", "Seeds must be unique.", path="seeds"))
    if any(not 0 <= seed <= 2**63 - 1 for seed in body.seeds):
        found.append(_problem("seed_invalid", "Seeds must be 0 to 2^63-1.", path="seeds"))
    if len(body.arms) * len(body.seeds) > MAX_WAVE_VARIANTS:
        found.append(
            _problem(
                "wave_too_large",
                f"{len(body.arms)} arms x {len(body.seeds)} seeds exceeds {MAX_WAVE_VARIANTS}.",
            )
        )
    for arm in body.arms:
        where = {"arm": arm.name, "path": "arms"}
        if not _LABEL.fullmatch(arm.name):
            found.append(
                _problem(
                    "arm_invalid",
                    "An arm name must be 1-64 letters, digits, '.', '_' or '-'.",
                    **where,
                )
            )
        for name, value in arm.params.items():
            if not _NAME.fullmatch(name) or name in _RESERVED:
                found.append(
                    _problem(
                        "parameter_invalid",
                        f"Parameter {_shown(name)!r} must be a plain name other than arm, seed and "
                        "wave_label.",
                        **where,
                    )
                )
            elif isinstance(value, float) and not math.isfinite(value):
                found.append(
                    _problem(
                        "parameter_invalid",
                        f"Parameter {_shown(name)!r} must be finite.",
                        **where,
                    )
                )
    return found


def _template_problems(body: ExpandWave) -> list[dict[str, Any]]:
    """Problems of the template against the arms and seeds: a placeholder nothing fills, a
    parameter nothing uses, or an axis that would give identical runs."""
    template = body.template
    if _deeper_than(template, MAX_TEMPLATE_DEPTH):  # first: every check below recurses
        return [
            _problem(
                "template_too_deep",
                f"The template nests objects and lists deeper than {MAX_TEMPLATE_DEPTH} levels.",
                path="template",
            )
        ]
    stages = template.get("stages")
    if not isinstance(stages, list) or not all(isinstance(s, dict) for s in stages) or not stages:
        return [
            _problem("template_invalid", "The template needs a list of stages.", path="template")
        ]
    if len(stages) > MAX_STAGES_V2:
        return [
            _problem(
                "wave_too_large",
                f"The template has {len(stages)} stages; a campaign holds {MAX_STAGES_V2}.",
                path="template.stages",
            )
        ]
    found = []
    if template.get("version") != 2:
        found.append(
            _problem(
                "template_version",
                "A wave template is a version 2 campaign spec (version 1 has no metadata).",
                path="template.version",
            )
        )
    key = _placeholder_key(template)
    if key is not None:
        found.append(
            _problem(
                "placeholder_in_key",
                f"A placeholder is not allowed in an object key ({key[:100]!r}).",
                path="template",
            )
        )
    metadata = template.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        found.append(
            _problem("metadata_invalid", "metadata must be an object.", path="template.metadata")
        )
    if len(_names(template)) > MAX_PLACEHOLDER_NAMES:
        found.append(
            _problem(
                "placeholder_unknown",
                f"The template uses more than {MAX_PLACEHOLDER_NAMES} different placeholders; an "
                f"arm can supply {MAX_ARM_PARAMS} besides {{arm}}, {{seed}} and {{wave_label}}. "
                "Write {{name}} for literal braces.",
                path="template",
            )
        )
        return found
    outer = _names({k: v for k, v in template.items() if k != "stages"})
    if body.mode == "stages":
        for name in sorted(outer - {"wave_label"})[:MAX_WAVE_ERRORS]:
            found.append(
                _problem(
                    "placeholder_unknown",
                    f"In stages mode {{{name[:100]}}} can be used only inside stages: the campaign "
                    "itself has no single arm or seed.",
                    path="template",
                )
            )
        outer = set()
    used = outer | _names(stages)
    for arm in body.arms:
        where = {"arm": arm.name}
        # Bounded per arm, and each name is cut: a template can hold names of any length.
        for name in sorted(used - set(_RESERVED) - set(arm.params))[:MAX_WAVE_ERRORS]:
            shown = name[:100]
            found.append(
                _problem(
                    "placeholder_unknown",
                    f"The template uses {{{shown}}} but this arm has no such parameter. Write "
                    f"{{{{{shown}}}}} for literal braces.",
                    **where,
                )
            )
        for name in sorted(set(arm.params) - used):
            found.append(
                _problem("parameter_unused", f"The template never uses {{{name}}}.", **where)
            )
    # Stage keys only name a stage: an axis that reaches nothing else would run the same work
    # several times and report it as different arms or seeds.
    effective = _names([{k: v for k, v in stage.items() if k != "key"} for stage in stages])
    if len(body.seeds) > 1 and "seed" not in effective:
        found.append(
            _problem(
                "placeholder_missing",
                "No stage uses {seed} outside its key, so every seed would run the same work.",
                path="template.stages",
            )
        )
    arm_names = {"arm"}.union(*(arm.params for arm in body.arms))
    if len(body.arms) > 1 and not effective & arm_names:
        found.append(
            _problem(
                "placeholder_missing",
                "No stage uses {arm} or an arm parameter outside its key, so every arm would "
                "run the same work.",
                path="template.stages",
            )
        )
    return found


def _with_metadata(
    spec: dict[str, Any], labels: dict[str, Any], where: dict[str, Any]
) -> list[dict[str, Any]]:
    """Set the wave's labels on an expanded spec; a different value in the template is refused."""
    given = spec.get("metadata") or {}
    clash = sorted(
        k for k, v in given.items() if k in _WAVE_METADATA and str(v) != str(labels.get(k))
    )
    spec["metadata"] = {**given, **labels}
    if not clash:
        return []
    return [
        _problem(
            "metadata_conflict",
            f"The template's metadata sets {', '.join(clash)} to something other than this wave's.",
            path="template.metadata",
            **where,
        )
    ]


def _duplicate_stages(item: WaveItem, index: int) -> list[dict[str, Any]]:
    # Only text can be a key; anything else (possibly unhashable) is refused by the spec model.
    keys = (stage.get("key") for stage in item.spec["stages"])
    counts = Counter(key for key in keys if isinstance(key, str))
    repeated = sorted(key for key, count in counts.items() if count > 1)
    if not repeated:
        return []
    return [
        _problem(
            "stage_key_duplicate",
            f"Stage keys repeat after expansion: {', '.join(repeated[:8])}. Put {{arm}} and "
            "{seed} in the key of each stage that uses them.",
            path="template.stages",
            **item.label(index),
        )
    ]


def expand_wave(body: ExpandWave) -> tuple[list[WaveItem], list[dict[str, Any]]]:
    """The expanded campaigns, or the problems that prevent expansion. Pure and ordered: arms
    as given, then seeds as given. The template is checked, once per arm, only when the label,
    arms and seeds are themselves valid and within bounds."""
    problems = _request_problems(body)
    if problems:
        return [], problems
    problems = _template_problems(body)
    if problems:
        return [], problems
    label = body.wave_label
    shared: dict[str, Any] = {"wave_label": label}
    if body.wave_budget_ceiling is not None:
        shared["wave_budget_ceiling"] = body.wave_budget_ceiling
    variants = [
        (
            arm.name,
            seed,
            {
                **{name: _text(value) for name, value in arm.params.items()},
                "arm": arm.name,
                "seed": str(seed),
                "wave_label": label,
            },
        )
        for arm in body.arms
        for seed in body.seeds
    ]
    # Sizes are checked before anything is rendered: a short request can expand to gigabytes.
    if body.mode == "campaigns":
        problems = _size_problems(_rendered_size(body.template, (v for _, _, v in variants)))
        if problems:
            return [], problems
        items = [
            WaveItem(_render(body.template, values), arm, seed) for arm, seed, values in variants
        ]
        for index, item in enumerate(items):
            labels = {**shared, "arm": item.arm, "seed": item.seed}
            problems += _with_metadata(item.spec, labels, item.label(index))
    else:
        # A stage with no arm, seed or parameter placeholder (a shared input step) is the same
        # for every variant, so it appears once.
        varying = [bool(_names(s) - {"wave_label"}) for s in body.template["stages"]]
        total = varying.count(False) + varying.count(True) * len(variants)
        if total > MAX_STAGES_V2:
            return [], [
                _problem(
                    "wave_too_large",
                    f"The expansion has {total} stages; a campaign holds {MAX_STAGES_V2}.",
                )
            ]
        outer = {k: v for k, v in body.template.items() if k != "stages"}
        size = _rendered_size(outer, [{"wave_label": label}])
        for stage, varies in zip(body.template["stages"], varying, strict=True):
            size += _rendered_size(stage, (v for _, _, v in (variants if varies else variants[:1])))
        problems = _size_problems(size)
        if problems:
            return [], problems
        spec = _render(outer, {"wave_label": label})
        spec["stages"] = [
            _render(stage, values)
            for stage, varies in zip(body.template["stages"], varying, strict=True)
            for _, _, values in (variants if varies else variants[:1])
        ]
        items = [WaveItem(spec)]
        problems += _with_metadata(spec, shared, {})
    for index, item in enumerate(items):
        problems += _duplicate_stages(item, index)
    return items, problems


def _parse(item: WaveItem, index: int, predecessors: dict[str, str]) -> list[dict[str, Any]]:
    """Parse one expanded spec with the submit model; every problem, never the rejected value."""
    raw: dict[str, Any] = {"spec": item.spec}
    if predecessors:
        raw["predecessors"] = predecessors
    try:
        item.payload = request_payload(SubmitCampaign.model_validate(raw))
    except ValidationError as error:
        return [
            _problem(
                "spec_invalid",
                str(found.get("msg", ""))[:300],
                path=".".join(str(part) for part in found.get("loc", ()))[:200],
                **item.label(index),
            )
            for found in error.errors()[:MAX_ERRORS_PER_SPEC]
        ]
    return []


def _require_submitter(store: Any, principal: Any, project_id: str) -> None:
    """The submit command's own admission, asked once so that a missing scope is one refusal."""
    connection = _connect(store.database_path)
    try:
        live = store._actor(connection, principal)
        store._project(connection, live, project_id)
        store._require_action(connection, live, "campaign:submit")
        if live["role"] not in {"human", "agent"}:
            raise Forbidden("This credential cannot submit campaigns.")
    finally:
        connection.close()


def _plan(
    store: Any, principal: Any, project_id: str, body: ExpandWave
) -> tuple[list[WaveItem], list[dict[str, Any]]]:
    """Expand the wave and check every expanded spec as a submit would; nothing is stored."""
    items, problems = expand_wave(body)
    if problems:
        return items, problems
    for index, item in enumerate(items):
        found = _parse(item, index, body.predecessors)
        if not found:
            try:
                item.checked = store.validate_campaign_spec(principal, project_id, item.payload)
            except StoreError as error:
                code = getattr(error, "code", None)
                found = [
                    _problem(
                        code if isinstance(code, str) else "spec_refused",
                        str(error)[:300],
                        **item.label(index),
                    )
                ]
        problems += found
    ceiling = body.wave_budget_ceiling
    if not problems and ceiling is not None:
        total = _total_cap(items)
        if total > ceiling:
            problems.append(
                _problem(
                    "wave_over_ceiling",
                    f"The campaign caps add up to {total} cents, over the wave's stated ceiling "
                    f"of {ceiling}.",
                    path="wave_budget_ceiling",
                )
            )
    return items, problems


def _total_cap(items: list[WaveItem]) -> int:
    return sum(item.checked["budget_cap_cents"] for item in items)


def _warnings(items: list[WaveItem]) -> list[dict[str, Any]]:
    """What may go wrong when the wave runs, though every spec is valid on its own."""
    if len(items) < 2:
        return []
    users: dict[str, set[int]] = {}
    for index, item in enumerate(items):
        for stage in item.spec["stages"]:
            for source in stage.get("inputs") or ():
                if source.get("kind") == "snapshot":
                    users.setdefault(source["snapshot_id"], set()).add(index)
    if not any(len(found) > 1 for found in users.values()):
        return []
    return [
        _problem(
            "shared_input_release",
            "Several campaigns of this wave pin the same input snapshot. The runner holds one "
            "release per snapshot and worker, so while one of them runs, another that starts may "
            "fail with step_refused_release_unavailable. Use mode stages, whose stages share the "
            "release, or approve these campaigns one after another.",
        )
    ]


def _summary(project_id: str, body: ExpandWave, items: list[WaveItem]) -> dict[str, Any]:
    return {
        "project_id": project_id,
        "wave_label": body.wave_label,
        "mode": body.mode,
        "campaign_count": len(items),
        "stage_count": sum(len(item.spec["stages"]) for item in items),
        "total_budget_cap_cents": _total_cap(items),
        "wave_budget_ceiling": body.wave_budget_ceiling,
        "warnings": _warnings(items),
    }


def preview_wave(
    store: Any, principal: Any, project_id: str, body: ExpandWaveRequest
) -> dict[str, Any]:
    """Dry run: what the wave would submit, or every problem. Nothing is stored or granted."""
    _require_submitter(store, principal, project_id)
    items, problems = _plan(store, principal, project_id, body)
    if problems:
        return {
            "valid": False,
            "wave_label": body.wave_label,
            "error_count": len(problems),
            "errors": problems[:MAX_WAVE_ERRORS],
        }
    connection = _connect(store.database_path)
    try:
        # The label may be reused (a rerun or extra seeds joins the wave), so say so up front.
        existing = wave_size(
            connection, store._actor(connection, principal), project_id, body.wave_label
        )
    finally:
        connection.close()
    return {
        "valid": True,
        **_summary(project_id, body, items),
        "existing_campaigns_with_label": existing,
        "campaigns": [
            {
                **item.label(index),
                "name": item.spec["name"],
                "spec_digest": item.checked["spec_digest"],
                "budget_cap_cents": item.checked["budget_cap_cents"],
                "stage_keys": item.checked["stage_order"],
                **({"spec": item.payload["spec"]} if body.include_specs and item.payload else {}),
            }
            for index, item in enumerate(items)
        ],
        "boundary": "Dry run: nothing was stored or submitted. " + BOUNDARY,
    }


def _already_answered(store: Any, principal: Any, path: str, key: str) -> bool:
    connection = _connect(store.database_path)
    try:
        actor = store._actor(connection, principal)
        return (
            connection.execute(
                "SELECT 1 FROM idempotency WHERE principal_id=? AND org_id=? AND "
                "idempotency_key=? AND method='POST' AND path=?",
                (actor["id"], actor["org_id"], key, path),
            ).fetchone()
            is not None
        )
    finally:
        connection.close()


def submit_wave(
    store: Any, principal: Any, project_id: str, key: str, digest: str, body: ExpandWave
) -> tuple[int, dict[str, Any]]:
    """Submit every campaign of the wave, or none.

    All specs are checked first (``WaveInvalid`` lists every problem). Then one transaction runs
    the ordinary submit command for each, so a refusal found only there rolls all of them back.
    One idempotency key covers the wave; a replay answers from the record without re-checking."""
    path = f"/projects/{project_id}/campaign-waves"
    items: list[WaveItem] = []
    if not _already_answered(store, principal, path, key):
        _require_submitter(store, principal, project_id)
        items, problems = _plan(store, principal, project_id, body)
        if problems:
            raise WaveInvalid(problems[:MAX_WAVE_ERRORS], len(problems))
    commands = [store.submission_command(project_id, item.payload) for item in items]
    summary = _summary(project_id, body, items) if items else {}

    def command(connection, live):
        if not commands:  # the recorded answer went away between the look-up and this lock
            raise StoreError("The wave's recorded answer is gone; submit it again.")
        submitted = [run(connection, live)[1] for run in commands]
        return 201, {
            **summary,
            "campaign_ids": [campaign["id"] for campaign in submitted],
            "campaigns": [
                {
                    **item.label(index),
                    "campaign_id": campaign["id"],
                    "name": campaign["spec"]["name"],
                    "status": campaign["status"],
                    "revision": campaign["revision"],
                    "spec_digest": campaign["spec_digest"],
                    "budget_cap_cents": campaign["budget_cap_cents"],
                }
                for index, (item, campaign) in enumerate(zip(items, submitted, strict=True))
            ],
            "boundary": BOUNDARY,
        }

    return store._mutate(principal, key, "POST", path, digest, command)
