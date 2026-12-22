"""Run each service's own ``--check-config`` under this release before a deploy stops anything.

``deploy-check`` (and ``deploy-upgrade``'s preflight, which shares its checks) used to re-check the
operator files with their own, weaker readers: a providers file that ``tessera serve`` would refuse
passed the preflight. Here the check is the startup path itself. Each service is started in
``--check-config`` mode with its real arguments, under the interpreter running this command (run
the deploy check from the release you are about to install), and a fresh process so nothing it
registers leaks into this one. ``--check-config`` parses and validates exactly what startup does
and exits without binding, without opening the control database for writing and without contacting
anything (ADR 0214).

The exit code is the contract (``exit_codes``): 0 startup would go on, 2 startup would refuse the
configuration, anything else the check itself failed. A successful check prints one
``tessera.config-check.v1`` JSON line naming the route widths it read, so the widths are compared
from the same parsed values the services start with: control's ``salad_max_concurrent_routes``
must not exceed the executors' ``max_concurrent_paid_routes``, which must not exceed the
guardians' ``max_open_billable_frames``. With several Salad guardians the labels must be
distinct and, when a program budget exists, their summed ``total_cap_cents`` must fit under it.

Above four routes two more things must hold (ADR 0349): the control database is in write-ahead
log mode, and every wide executor counts its Salad requests in the ledger of a wide guardian.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import exit_codes
from .deploy_check import Finding
from .route_width import ROLLBACK_JOURNAL_WIDTH_MAX, UNSHARED_BUDGET_WIDTH_MAX

AREA = "startup"
# Program name -> the module run with ``python -m`` and the arguments placed before the operator's.
PROGRAMS: dict[str, tuple[str, tuple[str, ...]]] = {
    "serve": ("tessera_control.cli", ("serve", "--check-config")),
    "salad-executor": ("tessera_control.campaign_salad_executor", ("--check-config",)),
    "salad-guardian": ("tessera_control.salad_safety_service", ("--check-config",)),
}
# The width each program reports, in the order they must not decrease.
WIDTH_KEYS = {
    "serve": "salad_max_concurrent_routes",
    "salad-executor": "max_concurrent_paid_routes",
    "salad-guardian": "max_open_billable_frames",
}
DEFAULT_TIMEOUT_SECONDS = 60
MAX_MESSAGE_CHARS = 400
MAX_ARGS = 64

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class StartupCheck:
    """One service's startup arguments, as its unit passes them (without ``--check-config``)."""

    program: str
    args: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.program not in PROGRAMS:
            raise ValueError(f"unknown startup check program: {self.program}")
        if len(self.args) > MAX_ARGS or any("\0" in item for item in self.args):
            raise ValueError("startup check arguments are malformed")
        if "--check-config" in self.args:
            raise ValueError("give the service's own arguments; --check-config is added")


def command(check: StartupCheck, python: str | None = None) -> list[str]:
    module, prefix = PROGRAMS[check.program]
    return [python or sys.executable, "-m", module, *prefix, *check.args]


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:MAX_MESSAGE_CHARS]
    return ""


def _report(stdout: str) -> dict[str, Any] | None:
    """The last ``tessera.config-check.v1`` line on stdout, if any."""
    for line in reversed((stdout or "").splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("schema") == exit_codes.CONFIG_CHECK_SCHEMA:
            return value
    return None


def run_check(
    check: StartupCheck,
    label: str,
    *,
    python: str | None = None,
    runner: Runner = subprocess.run,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[Finding, dict[str, Any] | None]:
    """Run one ``--check-config``; the finding and, when it passed, its parsed report."""
    check_id = f"startup.{check.program}.{label}"
    detail: dict[str, Any] = {"program": check.program}
    try:
        result = runner(
            command(check, python),
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Finding(
            check_id, AREA, "fail", f"{check.program} --check-config timed out.", detail
        ), None
    except OSError:
        return Finding(
            check_id, AREA, "fail", f"{check.program} --check-config could not be started.", detail
        ), None
    detail["exit_code"] = result.returncode
    if result.returncode == exit_codes.CONFIG_REFUSED:
        message = _first_line(result.stderr) or _first_line(result.stdout) or "no message"
        return Finding(
            check_id,
            AREA,
            "fail",
            f"{check.program} startup would refuse its configuration: {message}",
            detail,
        ), None
    report = _report(result.stdout) if result.returncode == exit_codes.OK else None
    if report is None or report.get("status") != "ok" or report.get("program") != check.program:
        message = _first_line(result.stderr)
        return Finding(
            check_id,
            AREA,
            "fail",
            f"{check.program} --check-config did not complete"
            + (f": {message}" if message else "."),
            detail,
        ), None
    widths = report.get("widths") if isinstance(report.get("widths"), dict) else {}
    notes = [str(n)[:MAX_MESSAGE_CHARS] for n in report.get("notes") or [] if isinstance(n, str)]
    detail.update({"widths": widths, "notes": notes})
    summary = f"{check.program} startup accepts its configuration under this release."
    if notes:
        summary += " Notes: " + "; ".join(notes) + "."
    return Finding(check_id, AREA, "ok", summary, detail), report


_UNSET = object()
_NOT_AN_INTEGER = object()


def _width(report: dict[str, Any], program: str) -> object:
    """The reported width, ``_UNSET`` when absent or null, ``_NOT_AN_INTEGER`` otherwise.

    A boolean is not an integer width here: ``True`` never counts as 1."""
    widths = report.get("widths")
    value = widths.get(WIDTH_KEYS[program]) if isinstance(widths, dict) else None
    if value is None:
        return _UNSET
    return value if type(value) is int else _NOT_AN_INTEGER


def width_finding(reports: Sequence[tuple[str, dict[str, Any]]]) -> Finding | None:
    """control ≤ executors ≤ guardians, from the widths the passing checks reported.

    With several executors or guardians their widths are summed: control's width bounds every
    Salad grant at once, and each executor (and guardian) admits its own routes (frames). Each
    executor uses one guardian, so one executor set wider than a guardian's frame limit can be
    (``MAX_OPEN_BILLABLE_FRAMES_LIMIT``) warns: wider fleets need more executor + guardian
    pairs.
    Every level that is set is compared, so an executor wider than its guardians fails even
    when control's width is unset; a reported width that is not an integer fails. Only then
    does an unset level (control unbounded, or a service that reported no width) warn."""
    present = {program for program, _ in reports}
    if len(present & set(WIDTH_KEYS)) < 2:
        return None
    check_id = "startup.route_width"
    levels: dict[str, int | None] = {}
    invalid: list[str] = []
    for program in WIDTH_KEYS:
        values = [_width(report, program) for name, report in reports if name == program]
        if not values:
            continue
        if any(v is _NOT_AN_INTEGER for v in values):
            invalid.append(WIDTH_KEYS[program])
            levels[program] = None
        elif any(v is _UNSET for v in values):
            levels[program] = None
        else:
            levels[program] = sum(values)  # type: ignore[arg-type]
    detail: dict[str, Any] = {WIDTH_KEYS[program]: value for program, value in levels.items()}
    if invalid:
        detail["not_an_integer"] = invalid
        return Finding(
            check_id,
            AREA,
            "fail",
            "A reported route width is not an integer: " + ", ".join(invalid) + ".",
            detail,
        )
    ordered = [(program, value) for program, value in levels.items() if value is not None]
    for i, (lower_name, lower) in enumerate(ordered):
        for upper_name, upper in ordered[i + 1 :]:
            if lower > upper:  # type: ignore[operator]
                named = {}
                if lower_name == "serve" and upper_name == "salad-executor":
                    # ADR 0241: the same finding name serve start refuses with.
                    named = {"finding": "salad_executor_width_below_control"}
                return Finding(
                    check_id,
                    AREA,
                    "fail",
                    f"Route widths disagree: {WIDTH_KEYS[lower_name]} ({lower}) is larger than "
                    f"{WIDTH_KEYS[upper_name]} ({upper}). Set control ≤ executor ≤ guardian.",
                    {**detail, **named},
                )
    from .salad_safety_service import MAX_OPEN_BILLABLE_FRAMES_LIMIT as frame_limit

    executor_key = WIDTH_KEYS["salad-executor"]
    too_wide = sorted(
        value
        for name, report in reports
        if name == "salad-executor"
        for value in [_width(report, name)]
        if type(value) is int and value > frame_limit
    )
    if too_wide:
        # ADR 0254: one executor has one guardian (its single guardian_socket), whose frame
        # limit is at most MAX_OPEN_BILLABLE_FRAMES_LIMIT (16 since ADR 0275), so an executor set
        # wider only ever defers past its guardian's frames. Wider fleets need more executor and
        # guardian pairs, each pair at most that limit.
        return Finding(
            check_id,
            AREA,
            "warn",
            f"An executor's {executor_key} ({', '.join(map(str, too_wide))}) is wider than one "
            f"guardian's frame limit can be ({frame_limit}); each executor uses one guardian, "
            f"so it runs at most {frame_limit} routes. Run more executor and guardian pairs, "
            f"each at most {frame_limit}.",
            {**detail, "executor_wider_than_one_guardian": too_wide},
        )
    if levels.get("serve", 0) is None:
        return Finding(
            check_id,
            AREA,
            "warn",
            "Control's salad_max_concurrent_routes is unset (unbounded): control may grant more "
            "Salad stages than the executor runs at once.",
            detail,
        )
    unset = [WIDTH_KEYS[program] for program, value in levels.items() if value is None]
    if unset:
        return Finding(
            check_id,
            AREA,
            "warn",
            "No route width was reported for " + ", ".join(unset) + "; it was not compared.",
            detail,
        )
    return Finding(
        check_id, AREA, "ok", "Route widths agree (control ≤ executor ≤ guardian).", detail
    )


def _state_dir_of(checks: Sequence[StartupCheck]) -> Path | None:
    """The control state directory named in ``serve``'s own arguments, if any."""
    for check in checks:
        if check.program != "serve":
            continue
        for index, item in enumerate(check.args):
            if item == "--state-dir" and index + 1 < len(check.args):
                return Path(check.args[index + 1])
            if item.startswith("--state-dir="):
                return Path(item.partition("=")[2])
    return None


def journal_finding(
    reports: Sequence[tuple[str, dict[str, Any]]], state_dir: Path | None
) -> Finding | None:
    """Any width setting above four needs the control database in WAL mode (ADR 0349).

    None when no reported width is above ROLLBACK_JOURNAL_WIDTH_MAX. A mode that cannot be read
    (no state directory given, no database yet, a lock) warns: it was not checked, not found
    good. The services themselves do not start then: their own ``--check-config`` fails."""
    from .db_journal import FINDING_WIDTH_NEEDS_WAL, recorded_journal_mode

    wide = {}
    for program, report in reports:
        width = _width(report, program)
        if type(width) is int and width > ROLLBACK_JOURNAL_WIDTH_MAX:
            key = WIDTH_KEYS[program]
            wide[key] = max(width, wide.get(key, 0))
    if not wide:
        return None
    check_id = "startup.width_journal_mode"
    named = ", ".join(f"{key} ({value})" for key, value in wide.items())
    mode = None if state_dir is None else recorded_journal_mode(state_dir)
    detail: dict[str, Any] = {**wide, "journal_mode": mode}
    if mode is None:
        return Finding(
            check_id,
            AREA,
            "warn",
            f"A route width is above {ROLLBACK_JOURNAL_WIDTH_MAX}: {named}. The control "
            "database's journal mode could not be read; it must be wal, and the services do not "
            "start until it is. Give --state-dir.",
            detail,
        )
    if mode != "wal":
        return Finding(
            check_id,
            AREA,
            "fail",
            f"A route width is above {ROLLBACK_JOURNAL_WIDTH_MAX}: {named}, but the control "
            f"database uses the {mode} journal. Stop every service and run `tessera db "
            "journal-mode --to wal`, or lower the width.",
            {**detail, "finding": FINDING_WIDTH_NEEDS_WAL},
        )
    return Finding(
        check_id, AREA, "ok", f"The control database is in WAL mode for {named}.", detail
    )


def request_budget_finding(reports: Sequence[tuple[str, dict[str, Any]]]) -> Finding | None:
    """Every executor set above four routes counts its Salad requests in the ledger of a wide
    guardian (ADR 0349): both derive it from the guardian's unix socket, so the sockets must be
    the same one. None unless an executor and a guardian are both that wide: a guardian of at
    most four frames never runs more routes than the plain request share allows."""

    def budgets(program: str) -> list[dict[str, Any]]:
        found = []
        for name, report in reports:
            width = _width(report, name) if name == program else None
            if type(width) is int and width > UNSHARED_BUDGET_WIDTH_MAX:
                block = report.get("request_budget")
                found.append(block if isinstance(block, dict) else {})
        return found

    executors, guardians = budgets("salad-executor"), budgets("salad-guardian")
    if not executors or not guardians:
        return None
    check_id = "startup.request_budget"
    ledgers = {g.get("socket") for g in guardians if g.get("shared") is True}
    apart = sum(e.get("shared") is not True or e.get("socket") not in ledgers for e in executors)
    detail = {"executors": len(executors), "guardians": len(guardians), "not_shared": apart}
    if apart or len(ledgers) != len(guardians):
        return Finding(
            check_id,
            AREA,
            "fail",
            "An executor and its guardian above "
            f"{UNSHARED_BUDGET_WIDTH_MAX} routes do not count their Salad requests together: "
            "the guardian needs a unix_socket, and the executor's guardian_socket must be the "
            "same path.",
            detail,
        )
    return Finding(
        check_id,
        AREA,
        "ok",
        "Every wide executor counts its Salad requests with its guardian.",
        detail,
    )


def _int_or_none(value: object) -> int | None:
    return value if type(value) is int else None


# serve's ``program_budget.state``: no budget configured, or none of its programs covers the
# Salad profiles' projects. Every other outcome without a number is an error (fail closed).
NO_PROGRAM_BUDGET_STATES = frozenset({"none", "uncovered"})


def program_cap(serve: dict[str, Any] | None) -> tuple[str, int | None]:
    """``(state, cap)`` from serve's report: ``("cap", n)`` for a usable number; ``"none"`` or
    ``"uncovered"`` when no program budget applies; ``"missing_serve_check"`` with no passing
    serve report; ``"error"`` (with serve's short reason, e.g. ``"error: KeyError"``) when serve
    could not compute it; ``"unreadable"`` for any other shape (an older serve that does not
    report it, a non-integer cap)."""
    if serve is None:
        return "missing_serve_check", None
    budget = serve.get("program_budget")
    if not isinstance(budget, dict):
        return "unreadable", None
    state, cap = budget.get("state"), budget.get("salad_cap_cents")
    if state == "cap" and type(cap) is int:
        return "cap", cap
    if state in NO_PROGRAM_BUDGET_STATES and cap is None:
        return state, None
    if state == "error":
        reason = budget.get("reason")
        if isinstance(reason, str) and reason.isidentifier() and len(reason) <= 64:
            return f"error: {reason}", None
        return "error", None
    return "unreadable", None


def guardian_findings(reports: Sequence[tuple[str, dict[str, Any]]]) -> list[Finding]:
    """Checks for several Salad guardians on one organization: distinct labels, capped total."""
    guardians = [r.get("guardian") for name, r in reports if name == "salad-guardian"]
    guardians = [g if isinstance(g, dict) else {} for g in guardians]
    count = len(guardians)
    findings: list[Finding] = []
    if count >= 2:
        labels = [g.get("group_label") for g in guardians]
        good = [x for x in labels if isinstance(x, str) and x]
        missing = count - len(good)
        duplicates = sorted({x for x in good if good.count(x) > 1})
        detail = {"guardians": count, "unlabelled": missing, "duplicates": duplicates}
        rule = "Several Salad guardians on one organization need distinct group_label values"
        if missing or duplicates:
            parts = []
            if duplicates:
                parts.append("shared: " + ", ".join(duplicates))
            if missing:
                parts.append(f"{missing} without a group_label")
            findings.append(
                Finding(
                    "startup.guardian_labels", AREA, "fail", f"{rule} ({'; '.join(parts)}).", detail
                )
            )
        else:
            findings.append(
                Finding(
                    "startup.guardian_labels",
                    AREA,
                    "ok",
                    f"{count} guardians have distinct group_label values.",
                    detail,
                )
            )
    if count >= 1:
        check_id = "startup.guardian_total_cap"
        serve = next((r for name, r in reports if name == "serve"), None)
        state, cap = program_cap(serve)
        caps = [_int_or_none(g.get("total_cap_cents")) for g in guardians]
        if cap is None:
            # One guardian: no finding, as before. Several: no budget at all only warns, but a
            # budget that could not be read or a missing serve check fails closed.
            if count >= 2:
                unbudgeted = state in NO_PROGRAM_BUDGET_STATES
                findings.append(
                    Finding(
                        check_id,
                        AREA,
                        "warn" if unbudgeted else "fail",
                        "There is no program budget to compare the guardians' summed "
                        "total_cap_cents with."
                        if unbudgeted
                        else "The guardians' summed total_cap_cents could not be compared with "
                        f"the program budget ({state}); run deploy-check with --serve-args "
                        "under this release.",
                        {"guardians": count, "program_cap_cents": None, "program_budget": state},
                    )
                )
        elif any(c is None for c in caps):
            detail = {"guardians": count, "program_cap_cents": cap}
            if count >= 2:
                findings.append(
                    Finding(
                        check_id,
                        AREA,
                        "fail",
                        "Each guardian of several must set its own total_cap_cents under the "
                        "program budget.",
                        detail,
                    )
                )
            else:
                findings.append(
                    Finding(
                        check_id,
                        AREA,
                        "warn",
                        "The guardian has no total_cap_cents although a program budget exists.",
                        detail,
                    )
                )
        else:
            total = sum(c for c in caps if c is not None)
            detail = {"guardians": count, "sum_cents": total, "program_cap_cents": cap}
            if total > cap:
                # One guardian keeps today's deploy-check outcome (a warning, never a new
                # refusal); several guardians over the program budget are refused.
                findings.append(
                    Finding(
                        check_id,
                        AREA,
                        "fail" if count >= 2 else "warn",
                        f"The guardians' total_cap_cents sum to {total} cents, above the program "
                        f"budget's {cap} cents.",
                        detail,
                    )
                )
            else:
                findings.append(
                    Finding(
                        check_id,
                        AREA,
                        "ok",
                        f"The guardians' total_cap_cents sum to {total} cents, within the "
                        f"program budget's {cap} cents.",
                        detail,
                    )
                )
    return findings


def check_all(
    checks: Sequence[StartupCheck],
    *,
    python: str | None = None,
    runner: Runner = subprocess.run,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    state_dir: Path | None = None,
) -> list[Finding]:
    """Every startup check in order, then the width cross-check when two levels passed and, for
    a width above four, the journal mode of ``state_dir`` (else of serve's own ``--state-dir``)
    and the shared request count."""
    findings: list[Finding] = []
    reports: list[tuple[str, dict[str, Any]]] = []
    counts: dict[str, int] = {}
    for check in checks:
        counts[check.program] = counts.get(check.program, 0) + 1
        finding, report = run_check(
            check, str(counts[check.program]), python=python, runner=runner, timeout=timeout
        )
        findings.append(finding)
        if report is not None:
            reports.append((check.program, report))
    width = width_finding(reports)
    if width is not None:
        findings.append(width)
    for extra in (
        journal_finding(reports, state_dir or _state_dir_of(checks)),
        request_budget_finding(reports),
    ):
        if extra is not None:
            findings.append(extra)
    findings.extend(guardian_findings(reports))
    return findings
