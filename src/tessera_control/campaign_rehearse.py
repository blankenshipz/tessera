"""Offline rehearsal of a campaign spec's Salad stages (ADR 0296).

``tessera campaign rehearse --spec FILE`` pushes each Salad stage of a real (expanded) campaign
spec through the checks where the last three smokes found a mismatch between two layers, with
no network, no control database and no spend:

1. **package**: the submit check (``SaladRouteProvider.validate_stage``) against the
   Kubernetes-job package's own allowlist (``runtime_packages.kubernetes_package_refusal``) on
   the task argv ``SaladRouteProvider.execution_spec`` builds. Smoke A3 (ADR 0290).
2. **create**: the REAL guardian (``SaladSafetyService``, in-process, temporary directory, fake
   Salad transport) reserves the frame at the recorded frame count, and the REAL live check's
   cost check (``salad_live_check._require_exposure_within_cap``) runs on its status. Smoke A4
   (ADR 0291).
3. **start**: the guardian binds a created, not yet started group, runs one pass that reads it
   ``stopped`` and empty, then the live check's start check runs on the new status and the
   guardian answers ``ready``. Smoke A5 (ADR 0292).

A check fails when one layer admits what the other refuses (``MISMATCH``, in either direction),
when the stage's hold does not cover what both charge, or when the guardian errors outside its
admission answers. The rate is the caller's (``--rate``, the published USD/h of the profile's
machine); nothing is read from Salad. A pass is a rehearsal, not evidence that a stage ran.
"""

from __future__ import annotations

import base64
import datetime
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

FAKE_ORG = "a" * 32
FAKE_GROUP = "b" * 32
FAKE_MACHINE = "c" * 32
FAKE_GPU_CLASS = "550e8400-e29b-41d4-a716-446655440000"
OPERATION = "e" * 32
T0 = 100000.0
DEFAULT_SETTLE_SECONDS = 10  # create -> the guardian's pre-start read, as in smoke A5
# The hold of the probe reserve that gives the live create check a guardian status to read when
# the guardian refused the stage's own reserve (the live check still checks the stage's hold).
PROBE_HOLD = 10_000


def _cents(value) -> str:
    return f"{Decimal(value).quantize(Decimal('0.01'))}"


class _FakeSalad:
    """Salad transport stand-in: a published rate and a group that is created stopped (the
    ``autostart_policy=false`` shape). Never touches the network."""

    def __init__(self, rate: str, clock):
        self.rate, self.clock, self.state = rate, clock, "stopped"

    def factory(self, selection):
        owner = self

        def result(status, observation):
            return type("Result", (), dict(status=status, observation=observation))()

        class Transport:
            def gpu_class(self, selection, secret):
                from .store import canonical_digest

                at = datetime.datetime.fromtimestamp(owner.clock(), datetime.UTC)
                return result(
                    "observed",
                    dict(
                        gpu_class_id=selection.resources.gpu_class,
                        hourly_price_usd=owner.rate,
                        # A CPU-only route's rate is the operator's reviewed CPU rate (ADR 0062).
                        price_basis="published_gpu_hourly_rate_not_actual_cost"
                        if selection.resources.gpu_class is not None
                        else "operator_cpu_rate_not_actual_cost",
                        selection_digest=canonical_digest(selection.model_dump(mode="json")),
                        observed_at=at.isoformat().replace("+00:00", "Z"),
                    ),
                )

            def read_absence(self, selection, secret):
                return result("observed", dict(group_not_found=True, list_read="absent"))

            def send(self, action, selection, provider_id, secret):
                if action == "stop":
                    return result("pending", {})
                running = owner.state == "running"
                return result(
                    "observed",
                    dict(
                        provider_id=FAKE_GROUP,
                        state=owner.state,
                        instance_status_counts={
                            k: int(running and k == "running_count")
                            for k in (
                                "allocating_count",
                                "creating_count",
                                "running_count",
                                "stopping_count",
                            )
                        },
                        pending_change=False,
                        instances=[]
                        if not running
                        else [
                            dict(
                                instance_id="d" * 32,
                                machine_id=FAKE_MACHINE,
                                state="running",
                                version=1,
                            )
                        ],
                    ),
                )

        return Transport()


def _key_document():
    from cryptography.hazmat.primitives.asymmetric import ec

    numbers = ec.generate_private_key(ec.SECP256R1()).public_key().public_numbers()

    def b64(value: int) -> str:
        return base64.urlsafe_b64encode(value.to_bytes(32, "big")).rstrip(b"=").decode()

    return {
        "keys": [
            dict(
                kid="rehearsal",
                kty="EC",
                crv="P-256",
                alg="ES256",
                x=b64(numbers.x),
                y=b64(numbers.y),
            )
        ]
    }


def _reservation(workload: dict, *, gpu: bool, window: int, now: int, hold: int) -> dict:
    """A guardian ``reserve`` body for one route of this workload, shaped as the trusted server
    builds it (synthetic identities, the stage's own workload contract, seconds and hold)."""
    from .models import ExecutionSpec
    from .remote_execution_models import ExecutionSelection, RemoteProposal
    from .salad_workload_contract import WorkloadContractV1
    from .store import canonical_digest

    model = WorkloadContractV1.model_validate(workload)
    digest = "a" * 64
    # The route's data manifest is the stage's own input snapshot when it declares one.
    data = (workload.get("input") or {}).get("snapshot_digest") or digest
    selection = ExecutionSelection.model_validate(
        dict(
            target="salad_container",
            target_digest=digest,
            resources=dict(
                cpu_millicores=2000,
                memory_mb=2048,
                disk_mb=2048,
                gpu_count=1 if gpu else 0,
                gpu_class=FAKE_GPU_CLASS if gpu else None,
                max_seconds=window,
            ),
            manifests=dict(
                image="public/workload@sha256:" + digest,
                data=data,
                **{k: digest for k in ("code", "model", "environment")},
            ),
            salad=dict(
                organization="rehearsal",
                project="rehearsal",
                group="attempt-" + "a" * 32,
                country="US",
                provider_trust="broad_egress_ephemeral_reallocation_credit_not_hard_cap",
                execution=dict(
                    platform="linux/amd64",
                    command="/tessera/bin/run",
                    argv=model.derived_argv(OPERATION, 1)[1:],
                    argv_binding="workload_v1",
                    workload=workload,
                    env=workload.get("env", {}),
                    max_output_bytes=model.output_bytes,
                    max_output_files=len(model.outputs),
                    capability_digest=digest,
                    network_policy="provider_broad_egress_explicitly_accepted",
                    data_policy="public_released_only",
                    artifact_destination="artifact-ref:output",
                    checkpoint_destination="checkpoint-ref:output",
                    monitor_profile=digest,
                    watchdog_profile=digest,
                    max_cost_cents=hold,
                    credit_exposure="unknown_blocks_new_work_credit_not_hard_cap",
                ),
            ),
        )
    ).model_dump(mode="json")
    plan = dict(
        budget_cents=hold,
        max_duration_seconds=window,
        execution_spec=ExecutionSpec.model_validate(
            dict(
                argv=["/tessera/bin/run", *workload["argv_template"]],
                max_output_bytes=model.output_bytes,
                input_snapshot_digest=data,
                pinned_skill_digests=[],
                output_paths=[o.name for o in model.outputs],
                profile="kubernetes-opencode",
                network_enabled=False,
            )
        ).model_dump(mode="json"),
    )
    expires = datetime.datetime.fromtimestamp(now + max(3600, window), datetime.UTC)
    runtime = dict(
        operation_id=OPERATION,
        epoch=1,
        lease_id="lease",
        org_id="tenant",
        project_id="project",
        task_id="task",
        plan=plan,
        plan_digest=canonical_digest(plan),
        pinned_image=selection["manifests"]["image"],
        snapshot_digest=data,
        hard_expires_at=expires.isoformat().replace("+00:00", "Z"),
    )
    proposal = RemoteProposal.model_validate(
        dict(
            operation_id=OPERATION,
            package_digest=canonical_digest(runtime),
            attempt_id="attempt",
            plan_digest=canonical_digest(plan),
            lease_id="lease",
            epoch=1,
            selection=selection,
            study_id="study",
            program_review_id="review",
            source_review_id="source",
        )
    ).model_dump(mode="json")
    package = dict(
        version=1,
        org_id="tenant",
        project_id="project",
        task_id="task",
        proposal=proposal,
        mode="offline",
        capability_expansion=False,
    )
    route = canonical_digest(package)
    return dict(
        operation="reserve",
        reservation=canonical_digest(["route", route]),
        route_id="route",
        org_id="tenant",
        project_id="project",
        proposal=proposal,
        routing_package=package,
        runtime_package=runtime,
        budget_binding=dict(
            experiment_id="experiment",
            admitted_attempt_id="attempt",
            grant_id="grant",
            authorization_revision=1,
            reservation_digest=canonical_digest(["experiment", "attempt", "grant", 1, hold]),
            operation_id=OPERATION,
            lease_id="lease",
            epoch=1,
            package_digest=canonical_digest(runtime),
            max_exposure_cents=hold,
            expires_at=runtime["hard_expires_at"],
        ),
        deadline=now + window,
        route_digest=route,
    )


def _refusal(error: BaseException) -> str:
    return str(error) or type(error).__name__


def rehearse_costs(
    workload: dict, *, gpu: bool, hold: int, rate: str, frames: int, settle: int, root: Path
) -> list[dict]:
    """The create and start cost checks for one stage on a real in-process guardian.

    A ``ValueError`` the guardian raises outside its admission answers (constructing it, its
    pass, ``bind``) is reported as a FAIL of the check it happened in, not as unusable input."""
    from . import salad_live_check as live
    from . import salad_safety_service as guardian
    from .remote_execution_models import salad_route_need_seconds
    from .salad_secrets import FakeSecretResolver
    from .salad_workload_jwt import SaladWorkloadJWT

    clock = [T0]
    now = lambda: clock[0]  # noqa: E731
    seconds = int(workload["workload_seconds"])
    window = salad_route_need_seconds(seconds)
    checks: list[dict] = []
    phase = "create"
    service = None
    try:
        provider = _FakeSalad(rate, now)
        jwt = SaladWorkloadJWT(clock=now)
        jwt.load(_key_document(), observed_at=now())
        resolver = FakeSecretResolver("credential-ref:rehearsal", now=now)
        resolver.expires_at = T0 + window + 3600
        root.chmod(0o700)
        service = guardian.SaladSafetyService(
            root,
            organization_ids={"rehearsal": FAKE_ORG},
            resolver=resolver,
            reference="credential-ref:rehearsal",
            version=1,
            destination=workload.get("custody_host") or "localhost",
            verifier=jwt,
            transport_factory=provider.factory,
            clock=now,
            max_open_billable_frames=frames,
        )
        body = _reservation(workload, gpu=gpu, window=window, now=int(T0), hold=hold)
        reservation = body["reservation"]
        state = dict(proposal=body["proposal"], guardian_deadline=body["deadline"])

        def admin(operation, **extra):
            return service.admin(dict(operation=operation, reservation=reservation, **extra))

        def guardian_charge():
            row = service._row(reservation)
            return Decimal(row["accrued_cents"]) + guardian.billed_bound_cents(
                rate, max(0, service._billed_remaining(row))
            )

        def live_check(label, route_state=state, route=reservation):
            status = service.admin(dict(operation="status", reservation=route))
            try:
                need = live._require_exposure_within_cap(route_state, status, hold, now())
                return dict(ok=True, need=need, text=f"{label} needs {_cents(need)} c")
            except ValueError as error:
                need = getattr(error, "need_cents", None)
                return dict(ok=False, need=need, text=f"{label} refused: {_refusal(error)}")

        def probe_live_check():
            """The live create check when the guardian refused the stage's reserve: the same
            route reserved with a probe hold, so the guardian has a status for the live check
            to read; the live check still checks against the stage's own hold."""
            probe = _reservation(workload, gpu=gpu, window=window, now=int(T0), hold=PROBE_HOLD)
            try:
                service.admin(probe)
            except Exception as error:
                return None, f"live create check not run: no guardian status ({_refusal(error)})"
            label = f"live create check (on a {PROBE_HOLD} c probe reserve, against the hold)"
            route_state = dict(proposal=probe["proposal"], guardian_deadline=probe["deadline"])
            return live_check(label, route_state, probe["reservation"]), None

        service.loop()
        # -- create: the guardian reserves, then the live check's create check -------------
        try:
            service.admin(body)
            reserved = dict(ok=True, text="guardian reserve admitted")
        except Exception as error:  # the guardian's own refusal, e.g. budget_insufficient
            reserved = dict(ok=False, text=f"guardian reserve refused: {_refusal(error)}")
        admission = guardian.billed_bound_cents(
            rate, guardian.admission_billed_bound_seconds("workload_v1", seconds, window, frames)
        )
        if reserved["ok"]:
            create, note = live_check("live create check"), None
        else:
            create, note = probe_live_check()
        checks.append(
            _verdict(
                "create",
                hold,
                guardian_ok=reserved["ok"],
                guardian_text=f"{reserved['text']} (charges {_cents(admission)} c)",
                live=create,
                guardian_cents=admission,
                note=note,
            )
        )
        if not reserved["ok"]:
            return checks
        # -- start: bound to a created, never started group; one pass reads it stopped ------
        phase = "start"
        admin("bind", provider_id=FAKE_GROUP, allocation_id=None)
        clock[0] += settle
        service.loop()
        start = live_check("live start check")
        charge = guardian_charge()
        try:
            ready = admin("ready").get("state") == "ready"
            ready_text = "guardian ready admitted" if ready else "guardian ready not ready"
        except Exception as error:
            ready, ready_text = False, f"guardian ready refused: {_refusal(error)}"
        checks.append(
            _verdict(
                "start",
                hold,
                guardian_ok=ready,
                guardian_text=f"{ready_text} (charges {_cents(charge)} c)",
                live=start,
                guardian_cents=charge,
            )
        )
        return checks
    except ValueError as error:
        # Not an admission answer: the rehearsal could not finish this check, so it fails.
        checks.append(
            dict(
                check=phase,
                ok=False,
                hold_cents=hold,
                guardian_cents=None,
                live_cents=None,
                detail=[f"guardian error during the {phase} check: {_refusal(error)}"],
            )
        )
        return checks
    finally:
        if service is not None:
            service.close()


def _verdict(name, hold, *, guardian_ok, guardian_text, live, guardian_cents, note=None) -> dict:
    lines = [guardian_text]
    if live is not None:
        lines.append(live["text"])
    if note:
        lines.append(note)
    ok = bool(guardian_ok) and live is not None and live["ok"]
    if guardian_ok and live is not None and not live["ok"]:
        lines.append("MISMATCH: the guardian admits what the live check refuses")
    elif not guardian_ok and live is not None and live["ok"]:
        lines.append("MISMATCH: the live check admits what the guardian refuses")
    if not guardian_ok and "budget_insufficient" in guardian_text:
        lines.append(f"the hold ({hold} c) does not cover the guardian's bound")
    return dict(
        check=name,
        ok=ok,
        hold_cents=hold,
        guardian_cents=_cents(guardian_cents),
        live_cents=None if live is None or live["need"] is None else _cents(live["need"]),
        detail=lines,
    )


SYNTHETIC_INPUT_DIGEST = "f" * 64  # a late-bound stage's composed input (not known offline)


def package_check(stage, config) -> dict:
    """Submit's provider check versus the package's own allowlist on the task plan.

    The task argv is the one the runner puts in the plan: ``SaladRouteProvider.execution_spec``
    (``bind_workload`` included for a late-bound stage), and the package side is the package's
    own predicate (``runtime_packages.kubernetes_package_refusal``: argv items, bytes per item,
    ``max_duration_seconds``), so a change to either is rehearsed as deployed."""
    from .campaign_provider_salad import SaladRouteProvider
    from .campaign_salad_adapter import is_late_bound
    from .runtime_packages import kubernetes_package_refusal

    # Pure: neither the submit check nor the plan's execution spec needs provider state (no
    # network, no registry), so an instance without one is enough.
    provider = SaladRouteProvider.__new__(SaladRouteProvider)
    declared = config.workload.input
    digest = (
        SYNTHETIC_INPUT_DIGEST
        if declared is None or is_late_bound(stage, config.workload)
        else declared.snapshot_digest
    )
    try:
        argv = provider.execution_spec(stage, digest)["argv"]
        refusal = kubernetes_package_refusal(argv, stage.max_duration_seconds)
    except ValueError as error:  # the plan's execution spec itself does not validate
        argv, refusal = None, f"the task plan's execution spec is invalid: {_refusal(error)}"
    try:
        SaladRouteProvider.validate_stage(provider, stage)
        submit_ok, submit_text = True, "submit check admits"
    except ValueError as error:
        submit_ok, submit_text = False, f"submit check refuses: {_refusal(error)}"
    package_ok = refusal is None
    items = "" if argv is None else f" a task argv of {len(argv)} items,"
    package_text = (
        f"package accepts{items} max_duration_seconds {stage.max_duration_seconds}"
        if package_ok
        else f"package refuses: {refusal}"
    )
    lines = [submit_text, package_text]
    if submit_ok and not package_ok:
        lines.append("MISMATCH: submit admits a stage the package refuses on every attempt")
    return dict(
        check="package",
        ok=submit_ok and package_ok,
        argv_items=None if argv is None else len(argv),
        detail=lines,
    )


def rehearse(
    text: str,
    *,
    rate: str,
    frames: int,
    settle: int = DEFAULT_SETTLE_SECONDS,
    workdir: Path | None = None,
) -> dict:
    """Rehearse every Salad candidate of the spec in ``text``. Returns a plain report."""
    from .campaign_models import SaladStageSpec, normalize, parse_spec_json, stage_on_candidate
    from .salad_safety_service import MAX_OPEN_BILLABLE_FRAMES_LIMIT

    if type(frames) is not int or not 1 <= frames <= MAX_OPEN_BILLABLE_FRAMES_LIMIT:
        raise ValueError(f"frames must be 1..{MAX_OPEN_BILLABLE_FRAMES_LIMIT}")
    if not Decimal(rate).is_finite() or Decimal(rate) <= 0:
        raise ValueError("rate must be a positive USD/h number")
    stages: list[dict] = []
    try:
        spec = normalize(parse_spec_json(text))
        submit = dict(check="submit", ok=True, detail=["the spec parses and normalizes"])
    except ValueError as error:
        return dict(
            ok=False,
            rate=rate,
            frames=frames,
            submit=dict(check="submit", ok=False, detail=[_refusal(error)]),
            stages=[],
        )
    with tempfile.TemporaryDirectory(prefix="tessera-rehearse-", dir=workdir) as tmp:
        for stage in spec.stages:
            for provider in (stage.provider, *(item.provider for item in stage.alternates)):
                placed = stage_on_candidate(stage, provider)
                try:
                    config = SaladStageSpec.model_validate(placed.provider_config)
                except ValueError:
                    continue  # not a Salad candidate (or an unexpanded adapter request)
                root = Path(tmp) / f"guardian-{len(stages)}"
                root.mkdir()
                checks = [package_check(placed, config)]
                checks += rehearse_costs(
                    config.workload.model_dump(mode="json"),
                    gpu=config.gpu,
                    hold=placed.max_exposure_cents,
                    rate=rate,
                    frames=frames,
                    settle=settle,
                    root=root,
                )
                stages.append(
                    dict(
                        stage=stage.key,
                        provider=provider,
                        workload_seconds=config.workload.workload_seconds,
                        hold_cents=placed.max_exposure_cents,
                        checks=checks,
                        ok=all(c["ok"] for c in checks),
                    )
                )
    return dict(
        ok=bool(stages) and all(s["ok"] for s in stages),
        rate=rate,
        frames=frames,
        submit=submit,
        stages=stages,
        note=None if stages else "no expanded Salad stage to rehearse (run preflight-spec first)",
    )


def render(report: dict) -> str:
    """Plain words: each check, pass/fail, and the cents at create vs start vs hold."""
    out = [
        f"Rehearsal at {report['rate']} USD/h, {report['frames']} guardian frames "
        "(offline: fake Salad, in-process guardian, no spend)."
    ]
    submit = report["submit"]
    out.append(f"submit: {'PASS' if submit['ok'] else 'FAIL'} - {'; '.join(submit['detail'])}")
    for stage in report["stages"]:
        out.append(
            f"stage {stage['stage']} on {stage['provider']}: {stage['workload_seconds']} s, "
            f"hold {stage['hold_cents']} c"
        )
        for check in stage["checks"]:
            out.append(f"  {check['check']}: {'PASS' if check['ok'] else 'FAIL'}")
            out.extend(f"    {line}" for line in check["detail"])
        cents = {c["check"]: c for c in stage["checks"]}
        if "create" in cents and "start" in cents:
            out.append(
                f"  cents: create {cents['create']['live_cents'] or '-'} vs start "
                f"{cents['start']['live_cents'] or '-'} vs hold {stage['hold_cents']}"
            )
    if report.get("note"):
        out.append(report["note"])
    out.append("RESULT: " + ("PASS" if report["ok"] else "FAIL"))
    return "\n".join(out)


def add_rehearse_parser(actions) -> None:
    sub = actions.add_parser(
        "rehearse",
        help="offline: push an expanded campaign spec's Salad stages through the submit, "
        "package and create/start cost checks on a fake provider and an in-process guardian "
        "(no network, no control API, no spend)",
    )
    sub.add_argument("--spec", type=Path, required=True, help="expanded campaign spec JSON file")
    sub.add_argument(
        "--rate", required=True, help="published USD/h of the profile's machine, e.g. 0.20"
    )
    sub.add_argument(
        "--frames", type=int, required=True, help="the guardian's max_open_billable_frames"
    )
    sub.add_argument(
        "--settle-seconds",
        type=int,
        default=DEFAULT_SETTLE_SECONDS,
        help="seconds from create to the guardian's pre-start read (default %(default)s)",
    )
    sub.add_argument("--json", action="store_true", help="print the report as JSON")


def run(arguments) -> int:
    """CLI entry: 0 when every check passes, 1 when any fails, 2 on unusable input."""
    import json
    import sys

    try:
        text = arguments.spec.read_text(encoding="utf-8")
        report = rehearse(
            text, rate=arguments.rate, frames=arguments.frames, settle=arguments.settle_seconds
        )
    except (OSError, ValueError, ArithmeticError) as error:
        print(f"rehearse: {_refusal(error)}", file=sys.stderr)
        return 2
    if arguments.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render(report))
    return 0 if report["ok"] else 1


__all__: list[Any] = ["rehearse", "render", "package_check", "rehearse_costs", "run"]
