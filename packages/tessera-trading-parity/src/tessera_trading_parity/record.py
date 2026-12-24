"""The parity record, the log of recorded runs, and the hook that blocks without a passing record.

:func:`build_record` runs every R1 check on one synthetic panel and writes the figures down with a
verdict, ``pass`` or ``blocked``. The verdict is a fixed rule, not a statistical gate. It is
``blocked`` by:

* any flip, between the two paths or in any comparison under a perturbation. The spec's
  ``max_flip_count`` does not excuse one; it is only carried into :meth:`ParityRecord.plan_terms`,
  for a locked plan to argue about;
* a training/serving difference above the spec's tolerance, here or under a perturbation, or a
  forecast that only one path made;
* a check that compared nothing or did not apply, since that is evidence of nothing;
* a failed tabular control. That says nothing about the model, so the record's
  ``classification`` is ``pipeline_defect`` rather than ``parity_failure``, but it cannot pass.

The model is also run a second time and compared with the run whose figures are recorded. A rerun
that differs by more than the spec's tolerance, or makes other forecasts, blocks as
``rerun_above_tolerance``. Each path's decisions are compared with the same path's in the rerun, and
any flip blocks as ``rerun_flips``, however small the difference that caused it. A rerun within the
tolerance and without flips, but not bitwise equal, does not block, since the tolerance is for
models that cannot reach bitwise equality; the record and :meth:`ParityRecord.plan_terms` state it.

A record holds for one code digest, one token-definition digest and one hardware descriptor. When
any of them changes, :func:`require_parity_pass` refuses it and the check must be run again.

A record counts only with its run log. :func:`build_record` gives a draft whose ``history`` is
null; :func:`append_run`, which :func:`run_and_record` calls, writes the evidence of the log check
into it and logs its digest. The hook needs both, so an edited record is refused even when its own
digest was recomputed.

A later blocked run in the log withdraws an earlier pass for the same code, tokens and hardware,
whatever its panel or planner: the same setup has since failed, so the pass no longer describes it.
A new passing run, presented instead, clears that; the log keeps all of them. A code digest does not
say which model in the digested files ran, so models that share one also withdraw each other's
passes. That refuses too much rather than too little; give each model its own log.

What this cannot detect: the digests are unkeyed and nothing outside the log vouches for it. Someone
who can write the log can delete it and start a new one, cut runs from its end, rewrite it whole, or
log a forged record. Catching that needs an external anchor, such as the log's latest entry digest
kept where that person cannot write.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from tessera_trading_book import BookLimits, PlannerConfig
from tessera_trading_panel import Panel, token_definition_digest

from .flips import RERUN_PATHS, flips_between_paths, rerun_flips
from .harness import compare_rerun, max_abs_difference, missing_pairs, rerun_paths, run_paths
from .perturbations import (
    CHECKED,
    PERTURBATIONS,
    Comparison,
    ModelFactory,
    PerturbationResult,
    run_all_perturbations,
)
from .spec import (
    ParityRefused,
    ParitySpec,
    canonical_bytes,
    load_pinned_spec,
    load_spec,
    spec_digest,
)
from .tabular_control import OK, PIPELINE_DEFECT, TabularControlResult, tabular_control

RECORD_FORMAT = "tessera-trading-parity-record-v1"
PASS, BLOCKED = "pass", "blocked"
PARITY_FAILURE = "parity_failure"
SYNTHETIC = "synthetic"
INFINITE = "infinite"  # JSON has no infinity
MAX_MISMATCHES = 20  # listed in full; the count covers all of them
CODE_PACKAGES = (
    "tessera_trading_parity",
    "tessera_trading_panel",
    "tessera_trading_historicaldata",
    "tessera_trading_book",
    "tessera_trading",  # the book takes its turnover arithmetic from it
)
_HEX = re.compile(r"[0-9a-f]{64}")
_KEYS = frozenset(
    "format label spec spec_digest code_digest token_digest hardware panel_digest sessions planner "
    "comparison flips perturbations tabular_control classification blocked_by verdict "
    "history record_digest".split()
)
_COMPARISON_KEYS = frozenset(
    "max_abs_difference missing_pair_count train_serve_bitwise_equal rerun_bitwise_equal "
    "rerun_max_abs_difference rerun_flips rerun_decisions_compared".split()
)
_ENTRY_KEYS = frozenset(
    "run spec_digest record_digest code_digest token_digest hardware_digest verdict "
    "previous".split()
)
_EVIDENCE_KEYS = frozenset({"run", "first_spec_digest", "previous_entry_digest"})


@dataclass(frozen=True)
class ParityRecord:
    """A record as its canonical bytes. Build one with :func:`build_record` or :meth:`load`,
    which check it; the constructor does not."""

    content: bytes

    @property
    def payload(self) -> dict[str, Any]:
        """A new copy each time, so a change to it does not reach the record."""
        return json.loads(self.content)

    @property
    def verdict(self) -> str:
        return self.payload["verdict"]

    @property
    def blocked_by(self) -> tuple[str, ...]:
        return tuple(self.payload["blocked_by"])

    @property
    def record_digest(self) -> str:
        return self.payload["record_digest"]

    @classmethod
    def load(cls, source: ParityRecord | bytes | str | Path | Mapping[str, Any]) -> ParityRecord:
        """Check a record, its bytes, its path or its payload; ``parity_record_invalid`` if it is
        not one, was changed, or states a verdict that its own figures do not give."""
        if isinstance(source, str | Path):
            try:
                source = Path(source).read_bytes()
            except OSError as error:
                raise _invalid(f"{source}: {error.strerror}") from None
        try:
            if isinstance(source, Mapping):
                content = canonical_bytes(source)
            else:
                given = source.content if isinstance(source, ParityRecord) else source
                content = given.removesuffix(b"\n")
            payload = json.loads(content)
            # Also refuses a repeated key, which json.loads would silently drop.
            if canonical_bytes(payload) != content:
                raise _invalid("not in canonical form")
            _check_payload(payload)
        except ParityRefused as refused:
            if refused.code == "parity_record_invalid":
                raise
            raise _invalid(str(refused)) from None
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
            raise _invalid(f"malformed ({type(error).__name__}: {error})") from None
        return cls(content)

    def write(self, path: str | Path) -> str:
        """Write the record to a new file and return its digest. Never overwrites."""
        try:
            with Path(path).open("xb") as handle:
                handle.write(self.content + b"\n")
        except FileExistsError:
            raise ParityRefused("output_exists", f"{path} is not overwritten") from None
        except OSError as error:
            raise ParityRefused("output_unwritable", f"{path}: {error.strerror}") from None
        return self.record_digest

    def plan_terms(self) -> dict[str, Any]:
        """The tolerance and the measured flip rate, in a form a model's locked plan can carry.
        Carrying them does not change the verdict: a non-zero flip rate stays ``blocked``."""
        payload = self.payload
        flips, compared = payload["flips"], payload["comparison"]
        return {
            "parity_record_digest": payload["record_digest"],
            "parity_spec_digest": payload["spec_digest"],
            "max_abs_difference_tolerance": payload["spec"]["max_abs_difference"],
            "max_flip_count": payload["spec"]["max_flip_count"],
            "measured_max_abs_difference": compared["max_abs_difference"],
            "measured_flip_count": flips["count"],
            "measured_flip_rate": flips["rate"],
            "decisions_compared": flips["compared"],
            "train_serve_bitwise_equal": compared["train_serve_bitwise_equal"],
            "rerun_bitwise_equal": compared["rerun_bitwise_equal"],
            "measured_rerun_max_abs_difference": compared["rerun_max_abs_difference"],
            "measured_rerun_flips": compared["rerun_flips"],
            "rerun_decisions_compared": compared["rerun_decisions_compared"],
            "label": payload["label"],
            "verdict": payload["verdict"],
        }


def build_record(
    spec: ParitySpec | str | Path | Mapping[str, Any],
    *,
    model_factory: ModelFactory,
    panel: Panel,
    code_digest: str,
    hardware: Mapping[str, Any],
    planner: PlannerConfig,
    limits: BookLimits | None = None,
    token_digest: str | None = None,
    first_recorded_spec_digest: str | None = None,
) -> ParityRecord:
    """Run every check on the whole of ``panel`` and draft a record of the figures and verdict.

    The draft is not logged, so :func:`require_parity_pass` refuses it whatever its verdict; use
    :func:`run_and_record` for a record that counts.

    ``spec`` is a :class:`ParitySpec`, or a pinned spec file or mapping whose digest is checked.
    ``code_digest`` identifies the code that ran; see :func:`code_path_digest`. ``token_digest``
    defaults to the digest of the tokens the harness uses, and any other value is refused. The
    record holds no time, so equal inputs give equal bytes. Refuses before running anything when
    the spec is not the first recorded run's."""
    spec = spec if isinstance(spec, ParitySpec) else load_pinned_spec(spec)
    pinned = spec_digest(spec)
    if first_recorded_spec_digest is not None:
        _same_spec(pinned, _digest(first_recorded_spec_digest, "first_recorded_spec_digest"))
    _digest(code_digest, "code_digest")
    machine = check_hardware(hardware)
    tokens = token_definition_digest()
    if token_digest is not None and token_digest != tokens:
        raise ParityRefused("parity_token_changed", f"the harness uses tokens {tokens}")
    if panel.label != SYNTHETIC:
        raise ParityRefused("panel_not_synthetic", "the parity check runs on synthetic panels only")
    limits = BookLimits() if limits is None else limits

    control = tabular_control(panel)
    outputs = run_paths(model_factory(), panel)
    flips = flips_between_paths(outputs, panel, planner, limits)
    difference = max_abs_difference(outputs.train, outputs.serve)
    again = rerun_paths(outputs, model_factory, panel)
    rerun = compare_rerun(outputs, again)
    changed = rerun_flips(outputs, again, panel, planner, limits)
    missing = missing_pairs(outputs.train, outputs.serve)
    payload = {
        "format": RECORD_FORMAT,
        "label": SYNTHETIC,
        "spec": asdict(spec),
        "spec_digest": pinned,
        "code_digest": code_digest,
        "token_digest": tokens,
        "hardware": machine,
        "panel_digest": outputs.input_digest,
        "sessions": len(outputs.sessions),
        "planner": {"config": _plain(asdict(planner)), "limits": _plain(asdict(limits))},
        "comparison": {
            "max_abs_difference": _number(difference),
            "missing_pair_count": len(missing),
            "train_serve_bitwise_equal": canonical_bytes(outputs.train)
            == canonical_bytes(outputs.serve),
            "rerun_bitwise_equal": rerun.bitwise_equal,
            "rerun_max_abs_difference": _number(rerun.max_abs_difference),
            "rerun_flips": {
                **{path: report.count for path, report in changed.items()},
                "total": sum(report.count for report in changed.values()),
            },
            "rerun_decisions_compared": {path: report.compared for path, report in changed.items()},
        },
        "flips": {**flips.to_dict(), "rate": _rate(flips.count, flips.compared)},
        "perturbations": [
            _perturbation(result)
            for result in run_all_perturbations(
                model_factory, panel, planner=planner, limits=limits
            ).results
        ],
        "tabular_control": _control(control),
        "history": None,  # only append_run fills this in
    }
    payload["blocked_by"] = _blocked_by(payload, spec)
    payload["classification"] = _classification(payload)
    payload["verdict"] = BLOCKED if payload["blocked_by"] else PASS
    return _sealed(payload)


def require_parity_pass(
    record: ParityRecord | bytes | str | Path | Mapping[str, Any],
    *,
    code_digest: str,
    token_digest: str,
    hardware: Mapping[str, Any],
    history: str | Path | None,
    expected_spec_digest: str | None = None,
) -> ParityRecord:
    """The blocking hook: a stage calls it before any neural training on real data.

    ``history`` is the path of the run log the record was logged in. The record must be in it, as
    the run it says it is, and judged by the spec of the log's first run. No later run in it with
    the same code, tokens and hardware may be blocked. ``expected_spec_digest`` pins the spec:
    without it the hook accepts whatever tolerances the log's first run was judged by.

    Returns the checked record, whose :meth:`~ParityRecord.plan_terms` a stage can declare as an
    output. Otherwise refuses with ``parity_history_required``, ``digest_invalid``,
    ``hardware_invalid``, ``parity_record_invalid``, ``parity_history_missing``,
    ``parity_history_invalid``, ``parity_record_not_logged``, ``parity_spec_newer_than_first_run``,
    ``parity_spec_changed``, ``parity_blocked``, ``parity_code_changed``, ``parity_token_changed``,
    ``parity_hardware_changed`` or ``parity_later_run_blocked``. When several apply it names one of
    them. The caller states what it is about to run with, not what the record says."""
    if not isinstance(history, str | Path):
        raise ParityRefused("parity_history_required", "name the run log the record is in")
    _digest(code_digest, "code_digest")
    _digest(token_digest, "token_digest")
    if expected_spec_digest is not None:
        _digest(expected_spec_digest, "expected_spec_digest")
    machine = check_hardware(hardware)
    checked = ParityRecord.load(record)
    payload = checked.payload
    runs = load_history(history)
    entry = _check_logged(payload, runs)
    if expected_spec_digest not in (None, payload["spec_digest"]):
        raise ParityRefused(
            "parity_spec_changed",
            f"the record is for {payload['spec_digest']}, not {expected_spec_digest}",
        )
    if payload["verdict"] != PASS:
        raise ParityRefused(
            "parity_blocked", f"{payload['classification']}: {', '.join(payload['blocked_by'])}"
        )
    for name, code, now in (
        ("code_digest", "parity_code_changed", code_digest),
        ("token_digest", "parity_token_changed", token_digest),
        ("hardware", "parity_hardware_changed", machine),
    ):
        # As bytes: 1, 1.0 and True are equal in Python but are not the same descriptor.
        if canonical_bytes(payload[name]) != canonical_bytes(now):
            raise ParityRefused(code, f"the record is for {payload[name]}; run the check again")
    setup = _setup(entry)
    for later in runs[entry["run"] :]:
        if later["verdict"] == BLOCKED and _setup(later) == setup:
            raise ParityRefused(
                "parity_later_run_blocked",
                f"run {later['run']}, with the same code, tokens and hardware, was blocked after "
                f"run {entry['run']} passed; run the check again",
            )
    return checked


def code_path_digest(*model_sources: str | Path) -> str:
    """A digest of the code a check runs: :data:`CODE_PACKAGES` and the model's own source
    files. Files are named without their directory, so it does not depend on
    where they are installed. It does not cover what those packages or the model import in turn;
    a model must list every source file its forecasts depend on."""
    files: dict[str, Path] = {}
    for package in CODE_PACKAGES:
        found = importlib.util.find_spec(package)
        if found is None or not found.submodule_search_locations:
            raise ParityRefused("code_unreadable", f"{package} is not installed")
        root = Path(next(iter(found.submodule_search_locations)))
        for path in root.rglob("*.py"):
            files[f"{package}/{path.relative_to(root).as_posix()}"] = path
    for source in map(Path, model_sources):
        name = f"model/{source.name}"
        if name in files:
            raise ParityRefused("code_ambiguous", f"two model sources are named {source.name}")
        files[name] = source
    try:
        hashes = {
            name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()
        }
    except OSError as error:
        raise ParityRefused("code_unreadable", f"{error.filename}: {error.strerror}") from None
    return _sha(hashes)


# -- the log of recorded runs --------------------------------------------------------------------


def create_history(path: str | Path) -> None:
    """Start a new, empty log. This is the only way to get one, so that a wrong path or a deleted
    log is not taken for a log with no runs. Refuses if anything is at ``path``."""
    try:
        Path(path).open("xb").close()
    except FileExistsError:
        raise ParityRefused("parity_history_exists", f"{path} is not overwritten") from None
    except OSError as error:
        raise ParityRefused("output_unwritable", f"{path}: {error.strerror}") from None


def load_history(source: str | Path | Iterable[Mapping[str, Any]]) -> tuple[dict[str, Any], ...]:
    """The recorded runs, oldest first. A file that does not exist is ``parity_history_missing``.

    Each entry holds the digest of the one before it, so an entry changed, dropped from the front
    or the middle, or added by two runs at once is refused. Entries cut from the end, a log
    rewritten whole, and one deleted and started again go unnoticed.
    """
    try:
        if isinstance(source, str | Path):
            try:
                lines = Path(source).read_bytes().splitlines()
            except FileNotFoundError:
                raise ParityRefused(
                    "parity_history_missing",
                    f"{source} does not exist; a new log must be started explicitly",
                ) from None
            entries = [json.loads(line) for line in lines]
        else:
            entries = [dict(entry) for entry in source]
        previous = None
        for number, entry in enumerate(entries, 1):
            body = {key: value for key, value in entry.items() if key != "entry_digest"}
            if (
                set(body) != _ENTRY_KEYS
                or body["verdict"] not in (PASS, BLOCKED)
                or (body["run"], body["previous"]) != (number, previous)
                or entry.get("entry_digest") != _sha(body)
            ):
                raise ParityRefused("parity_history_invalid", f"run {number} is not intact")
            for name in ("spec", "record", "code", "token", "hardware"):
                _digest(body[f"{name}_digest"], f"{name}_digest")
            previous = entry["entry_digest"]
    except OSError as error:
        raise ParityRefused("parity_history_invalid", f"{source}: {error.strerror}") from None
    except (ValueError, TypeError, AttributeError) as error:
        if isinstance(error, ParityRefused) and error.code.startswith("parity_history_"):
            raise
        raise ParityRefused("parity_history_invalid", f"malformed: {error}") from None
    return tuple(entries)


def check_spec_not_newer(
    spec_digest: str, history: str | Path | Iterable[Mapping[str, Any]]
) -> None:
    """Refuse a spec other than the first recorded run's: its tolerances could have been chosen
    after seeing a result. A log with no recorded run accepts any spec."""
    runs = load_history(history)
    if runs:
        _same_spec(spec_digest, runs[0]["spec_digest"])


def append_run(history: str | Path, record: ParityRecord) -> ParityRecord:
    """Log a draft from :func:`build_record`, passing or blocked, in an existing log.

    Returns the logged record. It differs from the draft in its ``history``, which states the run's
    number, the first run's spec digest and the digest of the entry before it, and so in its own
    digest. A record that already has them is refused."""
    payload = ParityRecord.load(record).payload
    if payload["history"] is not None:
        raise ParityRefused("parity_record_already_logged", "log the draft of a new run instead")
    runs = load_history(history)
    check_spec_not_newer(payload["spec_digest"], runs)
    payload["history"] = {
        "run": len(runs) + 1,
        "first_spec_digest": runs[0]["spec_digest"] if runs else payload["spec_digest"],
        "previous_entry_digest": runs[-1]["entry_digest"] if runs else None,
    }
    logged = _sealed(payload)
    entry = {
        "run": len(runs) + 1,
        **_logged_figures(logged.payload),
        "previous": runs[-1]["entry_digest"] if runs else None,
    }
    entry["entry_digest"] = _sha(entry)
    try:
        with Path(history).open("ab") as handle:
            handle.write(canonical_bytes(entry) + b"\n")
    except OSError as error:
        raise ParityRefused("output_unwritable", f"{history}: {error.strerror}") from None
    return logged


def run_and_record(
    spec: ParitySpec | str | Path | Mapping[str, Any], history: str | Path, **checks: Any
) -> ParityRecord:
    """:func:`build_record` against an existing log (see :func:`create_history`): the spec is
    checked before anything runs, and the run is logged whatever its verdict. Returns the logged
    record. ``checks`` are ``build_record``'s keyword arguments."""
    runs = load_history(history)
    first = runs[0]["spec_digest"] if runs else None
    record = build_record(spec, first_recorded_spec_digest=first, **checks)
    return append_run(history, record)


# -- helpers -------------------------------------------------------------------------------------


def _invalid(detail: str) -> ParityRefused:
    return ParityRefused("parity_record_invalid", detail)


def _sha(payload: Any) -> str:
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()


def _sealed(payload: Mapping[str, Any]) -> ParityRecord:
    """The checked record of ``payload``, with the digest of its content."""
    body = {key: value for key, value in payload.items() if key != "record_digest"}
    return ParityRecord.load({**body, "record_digest": _sha(body)})


def _logged_figures(payload: Mapping[str, Any]) -> dict[str, str]:
    """What a log entry repeats from its record."""
    return {
        "spec_digest": payload["spec_digest"],
        "record_digest": payload["record_digest"],
        "code_digest": payload["code_digest"],
        "token_digest": payload["token_digest"],
        "hardware_digest": _sha(payload["hardware"]),
        "verdict": payload["verdict"],
    }


def _setup(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    """What a pass holds for, from a log entry."""
    return entry["code_digest"], entry["token_digest"], entry["hardware_digest"]


def _check_logged(
    payload: Mapping[str, Any], runs: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any]:
    """The record's log entry. Refuse one that is not in ``runs``, or not the run it says it is."""
    digest = payload["record_digest"]
    entry = next((run for run in runs if run["record_digest"] == digest), None)
    if entry is None:
        raise ParityRefused("parity_record_not_logged", f"the run log does not hold {digest}")
    _same_spec(payload["spec_digest"], runs[0]["spec_digest"])
    evidence = {
        "run": entry["run"],
        "first_spec_digest": runs[0]["spec_digest"],
        "previous_entry_digest": entry["previous"],
    }
    repeated = _logged_figures(payload)
    if payload["history"] != evidence or any(entry[key] != repeated[key] for key in repeated):
        raise ParityRefused(
            "parity_record_not_logged", f"the record and run {entry['run']} of the log disagree"
        )
    return entry


def _digest(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _HEX.fullmatch(value):
        raise ParityRefused("digest_invalid", f"{name} must be 64 lowercase hex digits")
    return value


def _same_spec(presented: str, first: str) -> None:
    if presented != first:
        raise ParityRefused(
            "parity_spec_newer_than_first_run",
            f"spec {presented} is not {first}, which the first recorded run was judged against",
        )


def check_hardware(hardware: Any) -> dict[str, Any]:
    """The descriptor as plain JSON; ``hardware_invalid`` unless it is a non-empty object."""
    if isinstance(hardware, Mapping) and hardware:
        try:
            return json.loads(canonical_bytes(dict(hardware)))
        except (ValueError, TypeError, RecursionError):
            pass
    raise ParityRefused("hardware_invalid", "hardware must be a non-empty JSON object")


def _plain(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, set | frozenset):
        return sorted(_plain(item) for item in value)
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


def _number(value: float | None) -> float | str | None:
    return INFINITE if value == math.inf else value


def _rate(count: int, compared: int) -> float | None:
    return count / compared if compared else None


def _perturbation(result: PerturbationResult) -> dict[str, Any]:
    def listed(comparisons: Sequence[Comparison]) -> list[dict[str, Any]]:
        return [
            {**asdict(item), "max_abs_difference": _number(item.max_abs_difference)}
            for item in comparisons
        ]

    return {
        "name": result.name,
        "status": result.status,
        "reason": result.reason,
        "comparisons": listed(result.comparisons),
        "parity": listed(result.parity),
        "detail": _plain(result.detail),
    }


def _control(result: TabularControlResult) -> dict[str, Any]:
    return {
        "classification": result.classification,
        "action": result.action,
        "sessions_checked": len(result.sessions_checked),
        "rows_compared": result.rows_compared,
        "mismatch_count": len(result.mismatches),
        "mismatches": [asdict(mismatch) for mismatch in result.mismatches[:MAX_MISMATCHES]],
        "batch_digest": result.batch_digest,
    }


def _exceeds(value: Any, tolerance: float) -> bool:
    if value == INFINITE:
        return True
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise _invalid(f"{value!r} is not a difference")
    return value > tolerance


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _invalid(f"{value!r} is not a count")
    return value


def _blocked_by(payload: Mapping[str, Any], spec: ParitySpec) -> list[str]:
    """What blocks a pass, from the recorded figures alone, so that a reader can redo it."""
    tolerance, found = spec.max_abs_difference, []
    control, flips, compared = payload["tabular_control"], payload["flips"], payload["comparison"]
    if control["classification"] != OK or control["mismatch_count"]:
        found.append(PIPELINE_DEFECT)
    if compared["missing_pair_count"]:
        found.append("missing_pairs")
    if _exceeds(compared["max_abs_difference"], tolerance):
        found.append("difference_above_tolerance")
    if _exceeds(compared["rerun_max_abs_difference"], tolerance):
        found.append("rerun_above_tolerance")
    if compared["rerun_flips"]["total"]:
        found.append("rerun_flips")
    if not all(compared["rerun_decisions_compared"].values()):
        found.append("rerun_nothing_compared")
    if flips["count"]:
        found.append("flips")
    if not flips["compared"]:
        found.append("no_decisions_compared")
    for result in payload["perturbations"]:
        measured = [*result["comparisons"], *result["parity"]]
        if result["status"] != CHECKED or not result["comparisons"] or not result["parity"]:
            found.append(f"perturbation_not_checked:{result['name']}")
        if any(_exceeds(item["max_abs_difference"], tolerance) for item in measured):
            found.append(f"perturbation_above_tolerance:{result['name']}")
        decisions = [
            (_count(item["flips"]), _count(item["decisions_compared"])) for item in measured
        ]
        if any(changed > decided for changed, decided in decisions):
            raise _invalid(f"{result['name']} has more flips than decisions")
        if any(changed for changed, _ in decisions):
            found.append(f"perturbation_flips:{result['name']}")
        if not all(decided for _, decided in decisions):
            found.append(f"perturbation_nothing_compared:{result['name']}")
    return found


def _classification(payload: Mapping[str, Any]) -> str:
    """A pipeline defect comes first: until it is fixed, the other figures judge no model."""
    blocked_by = payload["blocked_by"]
    if PIPELINE_DEFECT in blocked_by:
        return PIPELINE_DEFECT
    return PARITY_FAILURE if blocked_by else OK


def _check_rerun(compared: Mapping[str, Any]) -> None:
    flips, decided = compared["rerun_flips"], compared["rerun_decisions_compared"]
    if set(flips) != {*RERUN_PATHS, "total"} or set(decided) != set(RERUN_PATHS):
        raise _invalid("the rerun's decision counts have the wrong fields")
    if any(_count(flips[path]) > _count(decided[path]) for path in RERUN_PATHS):
        raise _invalid("the rerun has more flips than decisions")
    if _count(flips["total"]) != sum(flips[path] for path in RERUN_PATHS):
        raise _invalid("the rerun's flips do not add up")
    same = compared["rerun_bitwise_equal"]
    if not isinstance(same, bool) or (
        same and (compared["rerun_max_abs_difference"] != 0 or flips["total"])
    ):
        raise _invalid("the rerun figures disagree")


def _check_evidence(history: Any) -> None:
    """Its form only; whether it is true, only the log can say."""
    if history is None:
        return
    if set(history) != _EVIDENCE_KEYS:
        raise _invalid("the history evidence has the wrong fields")
    run, previous = history["run"], history["previous_entry_digest"]
    if isinstance(run, bool) or not isinstance(run, int) or run < 1:
        raise _invalid(f"{run!r} is not a run number")
    if (run == 1) != (previous is None):
        raise _invalid("only the first run has no entry before it")
    if previous is not None:
        _digest(previous, "previous_entry_digest")
    _digest(history["first_spec_digest"], "first_spec_digest")


def _check_payload(payload: Any) -> None:
    if not isinstance(payload, dict) or payload.get("format") != RECORD_FORMAT:
        raise _invalid(f"not a {RECORD_FORMAT}")
    if set(payload) != _KEYS:
        raise _invalid(f"wrong fields: {', '.join(sorted(set(payload) ^ _KEYS))}")
    body = {key: value for key, value in payload.items() if key != "record_digest"}
    if payload["record_digest"] != _sha(body):
        raise _invalid("the record digest does not match its content")
    spec = load_spec(payload["spec"])
    if payload["spec_digest"] != spec_digest(spec):
        raise _invalid("the spec digest is not the recorded spec's")
    for name in ("code_digest", "token_digest", "panel_digest"):
        _digest(payload[name], name)
    check_hardware(payload["hardware"])
    _check_evidence(payload["history"])
    if payload["label"] != SYNTHETIC:
        raise _invalid("the label is not synthetic")
    compared = payload["comparison"]
    if set(compared) != _COMPARISON_KEYS:
        raise _invalid("the comparison has the wrong fields")
    _check_rerun(compared)
    flips = payload["flips"]
    if flips["count"] != len(flips["flips"]) or flips["rate"] != _rate(
        flips["count"], flips["compared"]
    ):
        raise _invalid("the flip figures disagree")
    if tuple(result["name"] for result in payload["perturbations"]) != PERTURBATIONS:
        raise _invalid("not the seven perturbations")
    blocked_by = _blocked_by(payload, spec)
    if (
        payload["blocked_by"] != blocked_by
        or payload["classification"] != _classification(payload)
        or payload["verdict"] != (BLOCKED if blocked_by else PASS)
    ):
        raise _invalid("the verdict is not the one its figures give")
