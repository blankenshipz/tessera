"""Campaign preflight: run each distinct stage type briefly before the real campaign (ADR 0276).

A v2 spec may ask for a preflight with ``preflight: {seconds, budget_cap_cents, append_argv,
split_by_argv}``. Such a campaign is admitted (first approval, an owner delegation or a standing
start) only after a preflight campaign derived from its exact stored spec has succeeded in the
same project. The preflight spec is derived here, deterministically, from the stored spec:

* each distinct stage type runs once: stages on the same candidates (provider, runtime and
  config, alternates), with the same image, code input, declared outputs, and argv and env that
  differ at most in their numbers (seeds, sizes, indices) are one type (with ``split_by_argv``
  the argv and env must match exactly); the first in run order represents it;
* the representative keeps its image, inputs, candidates, outputs, metric declarations and
  retry policy, gets ``append_argv`` (default ``--preflight``) after its argv, a
  ``max_duration_seconds`` of ``seconds`` and no stop rules or completion checks; an input
  from another stage reads that stage type's representative instead;
* a stage that opens a holdout (``evaluation``), declares roles or mounts sealed data is never
  preflighted, nor is anything downstream of it: preflight never touches sealed scopes;
* the derived spec carries ``preflight_of`` (the source spec digest, what each stage covers and
  what was left out). Such a spec cannot declare seals, evaluation, gate evidence or roles, and
  another campaign cannot take its outputs as ``receipt_output`` inputs, so nothing it produces
  is ever scored. Its cap counts against the program budget like any campaign's.

Binding: submit may rewrite parts of a spec before its digest (a Salad adapter request is
expanded for the operator's profile, an operator heavy remote candidate is recomputed, the
Salad retry default is written in). The admission check therefore compares a projection of the
stored preflight spec with the same projection of a fresh derivation from the real campaign's
stored spec, in which only those submit-computed parts are folded back to their request form.
Every image digest, argv, input pin, output, profile name and budget stays in the comparison,
so a preflight passes only for the exact spec digest and images it ran.

A spec without ``preflight`` is admitted exactly as before.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from .campaign_models import (
    _PROVIDER_CHECKS,
    SALAD_PROVIDER,
    CampaignSpecV2,
    PreflightPolicy,
    is_adapter_request,
    normalize,
    parse_spec_json,
    spec_digest,
    topological_order,
)
from .campaign_seals import sealed_access
from .store import canonical_digest

PREFLIGHT_NOT_PASSED = "preflight_not_passed"
PREFLIGHT_READS_HOLDOUT = "preflight_reads_holdout"
PREFLIGHT_UNDERIVABLE = "preflight_underivable"
PREFLIGHT_OUTPUT_INPUT = "preflight_output_input"
NAME_PREFIX = "preflight: "
_DIGITS = re.compile(r"[0-9]+")
# Refusal reasons are stored in columns bounded at 300 characters.
MAX_REFUSAL = 300


class PreflightError(ValueError):
    """The spec has no stage that can be preflighted, or the derived spec is not valid."""


@dataclass(frozen=True)
class Derived:
    spec: CampaignSpecV2
    source_spec_digest: str
    covers: dict[str, list[str]]
    excluded: dict[str, str]


def _strip_heavy(spec: CampaignSpecV2) -> CampaignSpecV2:
    from .campaign_heavy_remote import _strip

    return _strip(spec)


def _adapt_request(config: dict[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {"profile": config["profile"]}
    if config.get("alternate_profiles"):
        body["alternate_profiles"] = list(config["alternate_profiles"])
    return {"adapt": body}


def _fold_candidate(item: dict[str, Any]) -> dict[str, Any]:
    """An alternate in request form: an expanded Salad adapter candidate becomes its adapter
    request again (submit re-derives it, and its estimate, for the stage as it now is)."""
    config = item.get("provider_config") or {}
    if isinstance(config, dict) and config.get("adapted") is True and "profile" in config:
        folded = {k: v for k, v in item.items() if k != "max_exposure_cents"}
        folded["provider_config"] = _adapt_request(config)
        return folded
    if is_adapter_request(config):
        return {k: v for k, v in item.items() if k != "max_exposure_cents"}
    return dict(item)


def _type_key(stage: dict[str, Any], policy: PreflightPolicy) -> str:
    code = None
    if stage.get("code_input"):
        for item in stage["inputs"]:
            if item.get("name") == stage["code_input"]:
                code = item.get("digest")
    parts = {
        "provider": stage["provider"],
        "runtime": stage["runtime"],
        "provider_config": stage.get("provider_config") or {},
        "alternates": [_fold_candidate(a) for a in stage.get("alternate_providers") or ()],
        "image": stage.get("image"),
        "code": code,
        "outputs": stage["outputs"],
        "placement_tags": stage.get("placement_tags"),
    }
    env = stage.get("env") or {}
    if policy.split_by_argv:
        parts["argv"] = stage["argv"]
        parts["env"] = env
    else:
        # Numbers (seeds, sizes, indices) do not make a new type; anything else in the argv or
        # env (another module, flag or path) does.
        parts["argv"] = [_DIGITS.sub("#", token) for token in stage["argv"]]
        parts["env"] = {key: _DIGITS.sub("#", value) for key, value in env.items()}
    return canonical_digest(parts)


def _shorten_salad_config(config: dict[str, Any], seconds: int, extra: list[str]) -> None:
    """A hand-written Salad contract runs the stage argv itself: it gets the same argv tail and
    the preflight bound (an adapted one is re-derived at submit instead)."""
    workload = config.get("workload")
    if not isinstance(workload, dict):
        return
    workload["workload_seconds"] = min(int(workload.get("workload_seconds", seconds)), seconds)
    workload["argv_template"] = [*workload.get("argv_template", []), *extra]


def _excluded(spec: CampaignSpecV2) -> dict[str, str]:
    normal = normalize(spec)
    stages = {stage.key: stage for stage in spec.stages}
    out: dict[str, str] = {}
    for key in topological_order(spec):
        stage = stages[key]
        if stage.evaluation is not None or stage.gate_evidence is not None:
            out[key] = "evaluation"
        elif stage.build is not None:
            out[key] = "build"
        elif stage.roles is not None or sealed_access(normal, key):
            out[key] = "sealed"
        elif any(
            getattr(item, "kind", None) == "stage" and item.stage in out for item in stage.inputs
        ):
            out[key] = "upstream_excluded"
    return out


def derive_preflight(spec: Any, policy: PreflightPolicy | None = None) -> Derived:
    """The preflight spec of ``spec`` (a stored v2 spec), with what it covers and leaves out.

    ``policy`` defaults to the spec's own ``preflight`` (else the defaults). Structural only:
    the provider checks (and the Salad adapter expansion) run when the derived spec is
    submitted, as for any spec."""
    token = _PROVIDER_CHECKS.set(False)
    try:
        return _derive(spec, policy)
    finally:
        _PROVIDER_CHECKS.reset(token)


def _derive(spec: Any, policy: PreflightPolicy | None) -> Derived:
    if not isinstance(spec, CampaignSpecV2):
        raise PreflightError("Only a version 2 campaign spec can have a preflight")
    if spec.preflight_of is not None:
        raise PreflightError("A preflight campaign has no preflight of its own")
    policy = policy or spec.preflight or PreflightPolicy()
    source_digest = spec_digest(spec)
    base = _strip_heavy(spec)
    excluded = _excluded(base)
    data = base.model_dump(mode="json")
    by_key = {stage["key"]: stage for stage in data["stages"]}
    order = topological_order(base)
    representative: dict[str, str] = {}
    rep_of: dict[str, str] = {}
    covers: dict[str, list[str]] = {}
    for key in order:
        if key in excluded:
            continue
        rep = representative.setdefault(_type_key(by_key[key], policy), key)
        rep_of[key] = rep
        covers.setdefault(rep, []).append(key)
    if not covers:
        raise PreflightError(
            "No stage of this spec can be preflighted (every stage opens a holdout, reads sealed "
            "data or depends on one that does)"
        )
    extra = list(policy.append_argv)
    seconds = policy.seconds
    cap = policy.budget_cap_cents
    stages = []
    for key in order:
        if key not in covers:
            continue
        stage = json.loads(json.dumps(by_key[key]))
        # The real run's own rules, and submit-time lineage records (a submitted spec may not
        # carry them): the pinned image and artifact digests they explain stay.
        for field in (
            "expected_duration_seconds",
            "stop_when",
            "completion",
            "on_stage_failure",
            "image_resolved_from",
            # ADR 0278: the real run's checkpoint interval would exceed the preflight's short
            # ``max_duration_seconds`` and fail the derived spec's own validation.
            "checkpoint_every_seconds",
        ):
            stage.pop(field, None)
        for item in stage["inputs"]:
            item.pop("resolved_from", None)
        stage["argv"] = [*stage["argv"], *extra]
        stage["max_duration_seconds"] = seconds
        stage["max_exposure_cents"] = min(int(stage.get("max_exposure_cents", 0)), cap)
        for item in stage["inputs"]:
            if item.get("kind") == "stage":
                item["stage"] = rep_of[item["stage"]]
        if stage["provider"] == SALAD_PROVIDER:
            _shorten_salad_config(stage.setdefault("provider_config", {}), seconds, extra)
        alternates = []
        for item in stage.get("alternate_providers") or ():
            folded = _fold_candidate(item)
            if folded["provider"] == SALAD_PROVIDER and not is_adapter_request(
                folded.get("provider_config")
            ):
                _shorten_salad_config(folded.setdefault("provider_config", {}), seconds, extra)
            if folded.get("max_exposure_cents") is not None:
                folded["max_exposure_cents"] = min(
                    folded["max_exposure_cents"], stage["max_exposure_cents"]
                )
            alternates.append(folded)
        if alternates:
            stage["alternate_providers"] = alternates
        stages.append(stage)
    derived = {
        "version": 2,
        "name": (NAME_PREFIX + spec.name)[:200],
        "budget_cap_cents": cap,
        "currency": spec.currency,
        "deadline_seconds": spec.deadline_seconds,
        "forbid_providers": list(spec.forbid_providers),
        "stages": stages,
        "preflight_of": {
            "source_spec_digest": source_digest,
            "seconds": seconds,
            "stages": [{"stage": rep, "covers": keys} for rep, keys in covers.items()],
            **(
                {"excluded": [{"stage": k, "reason": v} for k, v in excluded.items()]}
                if excluded
                else {}
            ),
        },
    }
    try:
        model = CampaignSpecV2.model_validate(derived)
    except ValueError as error:
        raise PreflightError(f"The derived preflight spec is not valid: {error}") from None
    return Derived(model, source_digest, covers, excluded)


def binding_digest(spec: CampaignSpecV2) -> str:
    """The digest a preflight is bound by: the spec with only submit-computed parts folded back
    (adapter expansions and their estimates, the operator heavy remote candidate, the Salad
    retry default). Everything that decides what runs and where stays in it."""
    token = _PROVIDER_CHECKS.set(False)
    try:
        data = _strip_heavy(spec).model_dump(mode="json")
    finally:
        _PROVIDER_CHECKS.reset(token)
    for stage in data["stages"]:
        if stage.get("alternate_providers"):
            stage["alternate_providers"] = [
                _fold_candidate(item) for item in stage["alternate_providers"]
            ]
        retry = stage.get("retry")
        if isinstance(retry, dict):
            retry.pop("infra_retries", None)
    return canonical_digest(data)


def passed_preflight(
    connection: sqlite3.Connection, org_id: str, project_id: str, spec: CampaignSpecV2
) -> str | None:
    """The id of a succeeded preflight campaign of ``spec`` in this project, else None.

    A preflight passes only when the campaign succeeded, every one of its stages succeeded and
    its spec binds to a fresh derivation of ``spec``."""
    expected = binding_digest(derive_preflight(spec).spec)
    rows = connection.execute(
        """SELECT id, spec_json FROM campaigns WHERE org_id=? AND project_id=?
        AND status='succeeded'
        AND json_extract(spec_json, '$.preflight_of.source_spec_digest')=?
        ORDER BY created_at, id""",
        (org_id, project_id, spec_digest(spec)),
    ).fetchall()
    for row in rows:
        try:
            candidate = parse_spec_json(row["spec_json"])
        except ValueError:
            continue
        if not isinstance(candidate, CampaignSpecV2) or binding_digest(candidate) != expected:
            continue
        unfinished = connection.execute(
            """SELECT COUNT(*) AS n FROM campaign_stages WHERE campaign_id=?
            AND status<>'succeeded'""",
            (row["id"],),
        ).fetchone()["n"]
        if unfinished == 0:
            return row["id"]
    return None


def _holdout_digests(connection: sqlite3.Connection, project_id: str) -> set[str]:
    try:
        rows = connection.execute(
            "SELECT partition_digest FROM campaign_holdout_claims WHERE project_id=?",
            (project_id,),
        ).fetchall()
    except sqlite3.OperationalError as error:
        if "no such table" in str(error):
            return set()
        raise
    return {row["partition_digest"] for row in rows}


def _pinned_digests(spec: CampaignSpecV2) -> set[str]:
    out: set[str] = set()
    for stage in spec.stages:
        for item in stage.inputs:
            if item.kind == "snapshot":
                out.add(item.digest)
            elif item.kind == "artifact":
                out.add(item.sha256)
            elif item.kind == "artifact_folder":
                out.update(sha for _output, _path, sha in item.files)
    return out


def preflight_sources(connection: sqlite3.Connection, org_id: str, spec: Any) -> list[str]:
    """The preflight campaigns whose outputs ``spec`` pins as ``artifact`` or
    ``artifact_folder`` inputs (sorted ids); preflight outputs never feed another campaign."""
    named = sorted(
        {
            item.campaign_id
            for stage in getattr(spec, "stages", ())
            for item in stage.inputs
            if getattr(item, "kind", None) in {"artifact", "artifact_folder"}
        }
    )
    found = []
    for ident in named:
        row = connection.execute(
            "SELECT spec_json FROM campaigns WHERE id=? AND org_id=?", (ident, org_id)
        ).fetchone()
        if row is not None and json.loads(row["spec_json"]).get("preflight_of") is not None:
            found.append(ident)
    return found


def admission_refusal(connection: sqlite3.Connection, campaign: Any, spec: Any) -> str | None:
    """Why this campaign may not be admitted under its preflight rules, else None.

    * a campaign asking for a preflight needs a passed one for its exact stored spec;
    * a preflight campaign never mounts a partition any holdout claim of the project names.

    Every other campaign is admitted exactly as before (None)."""
    if not isinstance(spec, CampaignSpecV2):
        return None
    if preflight_sources(connection, campaign["org_id"], spec):
        return (
            f"{PREFLIGHT_OUTPUT_INPUT}: an input pins an output of a preflight campaign, which "
            "never feeds another campaign"
        )
    if spec.preflight_of is not None:
        if _pinned_digests(spec) & _holdout_digests(connection, campaign["project_id"]):
            return (
                f"{PREFLIGHT_READS_HOLDOUT}: a preflight campaign may not mount a claimed "
                "holdout partition"
            )
        return None
    if spec.preflight is None:
        return None
    try:
        found = passed_preflight(connection, campaign["org_id"], campaign["project_id"], spec)
    except PreflightError as error:
        return f"{PREFLIGHT_UNDERIVABLE}: {error}"[:MAX_REFUSAL]
    if found is None:
        return (
            f"{PREFLIGHT_NOT_PASSED}: no succeeded preflight campaign for spec digest "
            f"{campaign['spec_digest']}; derive one with `tessera campaign preflight-spec`, "
            "submit and run it first"
        )[:MAX_REFUSAL]
    return None


def preflight_view(
    connection: sqlite3.Connection, campaign: Any, spec: Any, actor: Any = None
) -> dict[str, Any]:
    """The read model of a campaign's preflight: the derived spec and whether it passed.

    ``passed`` says whether a succeeded preflight binds to the spec (what admission checks).
    ``passed_by`` names that preflight campaign only when ``actor`` may read it (audit O-05:
    an agent never learns the id of a campaign it did not submit); otherwise it is None."""
    from .campaign_read_scope import may_read

    derived = derive_preflight(spec)
    passed = passed_preflight(connection, campaign["org_id"], campaign["project_id"], spec)
    shown = passed if actor is None or may_read(connection, actor, passed) else None
    return {
        "campaign_id": campaign["id"],
        "source_spec_digest": derived.source_spec_digest,
        "required": isinstance(spec, CampaignSpecV2) and spec.preflight is not None,
        "passed": passed is not None,
        "passed_by": shown,
        "covers": derived.covers,
        "excluded": derived.excluded,
        "spec": derived.spec.model_dump(mode="json"),
    }


__all__ = [
    "PREFLIGHT_NOT_PASSED",
    "PREFLIGHT_READS_HOLDOUT",
    "Derived",
    "PreflightError",
    "admission_refusal",
    "binding_digest",
    "derive_preflight",
    "passed_preflight",
    "preflight_view",
]
