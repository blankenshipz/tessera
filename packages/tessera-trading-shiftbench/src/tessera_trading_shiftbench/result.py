"""The result record, and the run that makes one.

A result is a synthetic elimination record. Its only verdicts are ``cut`` and ``survives``, and
surviving is not a pass: a survivor still owes the replay gate.

**A record proves its own verdicts.** It holds the pre-registration and the measures, and
:func:`validate_result` applies the elimination rules to them again. A verdict that does not follow
from them is refused, even in a file whose digest was recomputed. The measures themselves can only
be checked against the run log (:func:`check_recorded`) or by running the screen again.

**Later thresholds.** :func:`reread` applies thresholds set after the run. They can only cut more.
The re-read record names the run's own result in ``reread_of``, which is what the run log holds.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from tessera_trading_panel.panel import PANEL_VERSION
from tessera_trading_panel.synth import ARMS, GENERATOR, SYNTHETIC

from . import contestants_basic, contestants_c, contestants_d, elimination, measures
from .contestants_basic import BETA_RULE, MATURITY_LAG
from .elimination import CONTESTANTS, CUT, VERDICTS, eliminate, tighten
from .prereg import (
    PANEL_REPLAY_POLICY,
    PANEL_START,
    Prereg,
    ShiftBenchRefused,
    canonical_bytes,
    parse_json,
)
from .runlog import RunLog

RESULT_FORMAT = "tessera-trading-shiftbench-result-v1"

# Everything in the pre-registration that the panels, or the choice of scored shifts, depend on.
PANEL_FIELDS = (
    "seed",
    "sessions",
    "names",
    "panel_ic",
    "panel_half_life",
    "panel_phi",
    "panel_reducible_share",
    "panel_log_vol_sd",
    "panel_universe_size",
    "shift_grid",
    "d_state_shift_tie_strength",
    "a_frozen_sessions",
)

_DIGESTS = ("prereg_digest", "panel_digest", "settings_digest", "run_log_head", "result_digest")
_FIELDS = {"format", "label", "prereg", "measures", "elimination", "reread_of", *_DIGESTS}
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _invalid(detail: str) -> ShiftBenchRefused:
    return ShiftBenchRefused("result_invalid", detail)


def _sha256(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def panel_digest(prereg: Prereg) -> str:
    """One digest for every panel of the screen, all arms and shifts together.

    It covers the inputs and the generator's version, not the generated rows: a change to the
    generator that keeps its version is not seen here."""
    fields = prereg.to_mapping()
    return _sha256(
        {
            "label": SYNTHETIC,
            "generator": GENERATOR,
            "panel_version": PANEL_VERSION,
            "start": PANEL_START,
            "replay_policy": PANEL_REPLAY_POLICY,
            "arms": list(ARMS),
            "maturity_lag": MATURITY_LAG,
            "beta_rule": asdict(BETA_RULE),
            "prereg": {name: fields[name] for name in PANEL_FIELDS},
        }
    )


def settings_digest() -> str:
    """The digest of every public constant of the contestants, the measures and the rules: the
    settings that are fixed in code and not in the pre-registration."""

    def plain(value: Any) -> Any:
        return asdict(value) if is_dataclass(value) else value

    modules = (contestants_basic, contestants_c, contestants_d, measures, elimination)
    return _sha256(
        {
            module.__name__.rpartition(".")[2]: {
                name: plain(value)
                for name, value in vars(module).items()
                if name.isupper() and not name.startswith("_")
            }
            for module in modules
        }
    )


# -- the record ------------------------------------------------------------------------------


def result_digest(result: Mapping[str, Any]) -> str:
    """The SHA-256 of the canonical record without its own ``result_digest``."""
    return _sha256({name: value for name, value in result.items() if name != "result_digest"})


def _record(
    prereg: Prereg,
    found: Mapping[str, Any],
    *,
    panel: str,
    settings: str,
    head: str,
    later: Mapping[str, float] | None = None,
    reread_of: str | None = None,
) -> dict[str, Any]:
    body = {
        "format": RESULT_FORMAT,
        "label": SYNTHETIC,
        "prereg": prereg.to_mapping(),
        "prereg_digest": prereg.digest,
        "panel_digest": panel,
        "settings_digest": settings,
        "run_log_head": head,
        "measures": found,
        "elimination": eliminate(prereg, found, later),
        "reread_of": reread_of,
    }
    plain = parse_json(canonical_bytes(body))  # what a reader of the file will see
    return {**plain, "result_digest": result_digest(plain)}


def build_result(
    prereg: Prereg,
    found: Mapping[str, Any],
    *,
    panel_digest: str,
    settings_digest: str,
    run_log_head: str,
) -> dict[str, Any]:
    """The validated record of one run. ``run_log_head`` is the log's head before the run was
    recorded, because the log's entry for the run holds this record's digest."""
    if found.get("label") != SYNTHETIC:
        raise ShiftBenchRefused("result_not_synthetic", "the measures are not labelled synthetic")
    return validate_result(
        _record(prereg, found, panel=panel_digest, settings=settings_digest, head=run_log_head)
    )


def _check_verdicts(eliminated: Any) -> None:
    verdicts = eliminated.get("verdicts") if isinstance(eliminated, Mapping) else None
    if not isinstance(verdicts, Mapping) or set(verdicts) != set(CONTESTANTS):
        raise _invalid(f"there must be one verdict for each of {', '.join(CONTESTANTS)}")
    for name, item in verdicts.items():
        if not isinstance(item, Mapping) or item.get("contestant") != name:
            raise _invalid(f"the verdict for {name} is not about {name}")
        if item.get("verdict") not in VERDICTS:
            raise ShiftBenchRefused(
                "verdict_invalid", f"{name}: a verdict is one of {', '.join(VERDICTS)}"
            )


def _rebuilt(result: Mapping[str, Any]) -> dict[str, Any]:
    """The record that the rules give for this one's own pre-registration and measures."""
    prereg = Prereg.from_mapping(result["prereg"])
    parts = {
        "panel": result["panel_digest"],
        "settings": result["settings_digest"],
        "head": result["run_log_head"],
    }
    first = _record(prereg, result["measures"], **parts)
    if result["reread_of"] is None:
        return first
    if result["reread_of"] != first["result_digest"]:
        raise _invalid("reread_of is not the digest of the run's own result")
    later = result["elimination"]["later_thresholds"]
    return _record(
        prereg, result["measures"], **parts, later=later, reread_of=first["result_digest"]
    )


def validate_result(value: Any) -> dict[str, Any]:
    """The record, refused unless it is synthetic, unchanged and follows from its measures."""
    if not isinstance(value, Mapping):
        raise _invalid("a result must be an object")
    if value.get("format") != RESULT_FORMAT:
        raise _invalid(f"format must be {RESULT_FORMAT}")
    if value.get("label") != SYNTHETIC:
        raise ShiftBenchRefused("result_not_synthetic", f"label must be {SYNTHETIC}")
    if set(value) != _FIELDS:
        raise _invalid(f"wrong fields: {', '.join(sorted(map(str, set(value) ^ _FIELDS)))}")
    for name in _DIGESTS:
        if not isinstance(value[name], str) or not _HEX64.fullmatch(value[name]):
            raise _invalid(f"{name} must be a SHA-256 hex digest")
    if not isinstance(value["measures"], Mapping) or value["measures"].get("label") != SYNTHETIC:
        raise ShiftBenchRefused("result_not_synthetic", "the measures are not labelled synthetic")
    _check_verdicts(value["elimination"])
    if result_digest(value) != value["result_digest"]:
        raise ShiftBenchRefused("result_digest_mismatch", "the result was changed")
    try:
        rebuilt = _rebuilt(value)
    except (KeyError, IndexError, TypeError, AttributeError, ArithmeticError) as error:
        raise _invalid(f"the measures cannot be read ({type(error).__name__})") from None
    if canonical_bytes(rebuilt) != canonical_bytes(value):
        raise ShiftBenchRefused(
            "result_verdicts_mismatch", "the verdicts do not follow from the measures"
        )
    return rebuilt


def write_result(path: str | os.PathLike[str], result: Mapping[str, Any]) -> str:
    """Write the validated record to a new file and return its digest."""
    checked = validate_result(result)
    try:
        with open(path, "xb") as handle:
            handle.write(canonical_bytes(checked) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError:
        raise ShiftBenchRefused("result_exists", "a result file is never overwritten") from None
    return checked["result_digest"]


def read_result(path: str | os.PathLike[str]) -> dict[str, Any]:
    raw = Path(path).read_bytes()
    try:
        value = parse_json(raw)
    except ShiftBenchRefused as refused:
        raise _invalid(refused.detail) from None
    return validate_result(value)


# -- reading verdicts ------------------------------------------------------------------------


def verdict_for(result: Mapping[str, Any], contestant: str) -> dict[str, str]:
    """``{"contestant": ..., "verdict": "cut" | "survives"}``, as the replay gate takes it."""
    if contestant not in CONTESTANTS:
        raise ShiftBenchRefused("contestant_unknown", f"one of {', '.join(CONTESTANTS)}")
    found = validate_result(result)["elimination"]["verdicts"][contestant]
    return {"contestant": contestant, "verdict": found["verdict"]}


def reread(result: Mapping[str, Any], later: Mapping[str, float]) -> dict[str, Any]:
    """The same run read with later thresholds, which may only cut more.

    Thresholds of an earlier re-read stay in force unless ``later`` tightens them further."""
    checked = validate_result(result)
    prereg = Prereg.from_mapping(checked["prereg"])
    before = checked["elimination"]["later_thresholds"]
    tighten(tighten(prereg, before), later)
    found = validate_result(
        _record(
            prereg,
            checked["measures"],
            panel=checked["panel_digest"],
            settings=checked["settings_digest"],
            head=checked["run_log_head"],
            later={**before, **later},
            reread_of=checked["reread_of"] or checked["result_digest"],
        )
    )
    for name, item in checked["elimination"]["verdicts"].items():
        if item["verdict"] == CUT and found["elimination"]["verdicts"][name]["verdict"] != CUT:
            raise ShiftBenchRefused("verdict_reinstated", f"{name} was cut and stays cut")
    return found


def check_recorded(result: Mapping[str, Any], log: RunLog) -> str:
    """The id of the logged run that made this result; refused when the log has none."""
    checked = validate_result(result)
    wanted = {name: checked[name] for name in ("prereg_digest", "panel_digest", "settings_digest")}
    wanted["result_digest"] = checked["reread_of"] or checked["result_digest"]
    if checked["run_log_head"] in log.entry_digests:
        for run in log.runs:
            if all(run[name] == digest for name, digest in wanted.items()):
                return run["run_id"]
    raise ShiftBenchRefused("result_not_recorded", "the run log has no run with this result")


# -- running ---------------------------------------------------------------------------------


def run_benchmark(
    prereg: Prereg, runlog_path: str | os.PathLike[str], *, expected_head: str | None = None
) -> dict[str, Any]:
    """Score the whole grid and return the record, which is in the run log by then.

    The log is checked first, so a run under an unrecorded or different pre-registration, or on a
    changed panel or with changed settings, is refused before anything is scored. A run that fails
    is not logged."""
    log = RunLog.open(runlog_path, expected_head=expected_head)
    panel, settings = panel_digest(prereg), settings_digest()
    log.check_run(prereg, panel_digest=panel, settings_digest=settings)
    head = log.head
    result = build_result(
        prereg,
        measures.run_measures(prereg),
        panel_digest=panel,
        settings_digest=settings,
        run_log_head=head,
    )
    log.record_run(
        prereg,
        panel_digest=panel,
        settings_digest=settings,
        result_digest=result["result_digest"],
    )
    return result
