"""A replay ledger's attempt count, written beside a run's ``periods.json`` for core's scorer.

The ledger (``tessera-trading-replay``, optional) counts every setting tried once: a rerun with
nothing changed adds nothing, an abandoned run still counts. The file holds exactly core's
declaration bytes, as ``trial_count.json`` does, so its sha256 is the digest a score binds to.
Writing it submits nothing: the score request must name it and the locked plan must declare it.

* By default it is ``replay_trial_count.json`` and the run's own files stay as they are. It must
  then have another ``name`` than ``trial_count.json``, or one plan declaration would have two
  answers. Core adds up differently named counts, so a setting listed in both raises *N* twice.
* With ``replace=True`` it becomes ``trial_count.json``, for a ledger that covers all the run tried.
  ``run.json`` and ``run_settings.json`` then name the new digests, so ``verify_outputs`` still
  passes, but ``run.json`` no longer has the digest the run printed.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tessera_trading.scoring import write_declaration_output

from .errors import OPTIONAL_PACKAGE_ABSENT, StrategyError
from .returns_writer import PERIODS_FILE, RUN_FILE, TRIAL_COUNT_FILE
from .runner import OUTPUTS_EXIST, SETTINGS_FILE, verify_outputs

if TYPE_CHECKING:
    from tessera_trading_replay.ledger import ReplayLedger

PERIODS_ABSENT = "periods_absent"
TRIAL_DECLARATION_INVALID = "trial_declaration_invalid"
TRIAL_DECLARATION_CONFLICT = "trial_declaration_conflict"
TRIAL_COUNT_LOWERED = "trial_count_lowered"

REPLAY_TRIAL_COUNT_FILE = "replay_trial_count.json"
_REPLAY = "tessera_trading_replay"
_IDENTITY = ("name", "rule_id", "stage_key")


@dataclass(frozen=True)
class TrialExport:
    """What was written. ``ledger_head`` is worth keeping elsewhere: it shows a cut-off ledger."""

    path: Path
    sha256: str
    configurations_tried: int
    ledger_head: str
    data_label: str


def _declared(
    ledger: ReplayLedger | str | Path, names: tuple[str, str, str], expected_head: str | None
) -> dict[str, Any]:
    try:
        from tessera_trading_replay.ledger import ReplayLedger
        from tessera_trading_replay.records import ReplayRefused
    except ModuleNotFoundError as error:
        if (error.name or "").partition(".")[0] != _REPLAY:
            raise
        raise StrategyError(
            OPTIONAL_PACKAGE_ABSENT, "a trial export needs tessera-trading-replay"
        ) from error
    # Always read the file: an open ledger does not see what another writer has added since.
    path = ledger.path if isinstance(ledger, ReplayLedger) else ledger
    try:
        return ReplayLedger.open(path, expected_head=expected_head).trial_declaration(*names)
    except ReplayRefused as error:
        raise StrategyError(error.code, error.detail) from error


def _canonical(value: Any) -> bytes:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return text.encode("ascii")


def _own_declaration(path: Path) -> dict[str, Any] | None:
    """The run's ``trial_count.json``, or None when there is none."""
    try:
        found = json.loads(path.read_bytes())
        write_declaration_output(found, io.BytesIO())  # refuses what core would
        if found["kind"] != "trial_count":
            raise ValueError("it is not a trial count")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise StrategyError(TRIAL_DECLARATION_INVALID, f"{path}: {error}") from error
    return found


def _check_replacement(own: dict[str, Any] | None, declaration: dict[str, Any]) -> None:
    if own is None:
        return
    if any(own[key] != declaration[key] for key in _IDENTITY):
        raise StrategyError(
            TRIAL_DECLARATION_CONFLICT,
            f"{TRIAL_COUNT_FILE} has another name, rule or stage, so it cannot be replaced",
        )
    before, after = own["configurations_tried"], declaration["configurations_tried"]
    if after < before:
        raise StrategyError(
            TRIAL_COUNT_LOWERED,
            f"the run declared {before} configurations and the ledger only {after}",
        )


def _replace(outputs: Path, data: bytes) -> None:
    """Write ``trial_count.json`` and every digest that depends on it. A write that stops half
    way leaves files that ``verify_outputs`` refuses."""
    files = {TRIAL_COUNT_FILE: data}
    if (outputs / RUN_FILE).exists():
        verify_outputs(outputs)  # so a file changed since the run is not given a new digest
        run = json.loads((outputs / RUN_FILE).read_bytes())
        run["outputs"][TRIAL_COUNT_FILE] = sha256(data).hexdigest()
        files[RUN_FILE] = _canonical(run)
        if (outputs / SETTINGS_FILE).exists():
            settings = json.loads((outputs / SETTINGS_FILE).read_bytes())
            settings["run_sha256"] = sha256(files[RUN_FILE]).hexdigest()
            files[SETTINGS_FILE] = _canonical(settings)
    for name, content in files.items():
        (outputs / name).write_bytes(content)


def write_trial_export(
    ledger: ReplayLedger | str | Path,
    outputs_dir: str | Path,
    *,
    name: str,
    rule_id: str,
    stage_key: str,
    replace: bool = False,
    expected_head: str | None = None,
) -> TrialExport:
    """Write the ledger's ``trial_count`` declaration next to ``periods.json``.

    ``name``, ``rule_id`` and ``stage_key`` are the locked plan's own. ``ledger`` is an open
    ledger or its path; either way the file is read again and its chain checked. The ledger's
    refusals keep their codes. Anything refused leaves the directory as it was.
    """
    outputs = Path(outputs_dir)
    if not (outputs / PERIODS_FILE).is_file():
        raise StrategyError(PERIODS_ABSENT, f"{outputs} has no {PERIODS_FILE} to count trials for")
    export = _declared(ledger, (name, rule_id, stage_key), expected_head)
    declaration = export["declaration"]
    buffer = io.BytesIO()
    try:
        digest = write_declaration_output(declaration, buffer)
    except ValueError as error:
        raise StrategyError(TRIAL_DECLARATION_INVALID, str(error)) from error
    data = buffer.getvalue()
    if digest != export["declaration_digest"] or sha256(data).hexdigest() != digest:
        raise StrategyError(
            TRIAL_DECLARATION_INVALID, "the ledger and core disagree on the declaration's bytes"
        )

    own = _own_declaration(outputs / TRIAL_COUNT_FILE)
    if replace:
        path = outputs / TRIAL_COUNT_FILE
        _check_replacement(own, declaration)
        _replace(outputs, data)
    else:
        path = outputs / REPLAY_TRIAL_COUNT_FILE
        if own is not None and own["name"] == name:
            raise StrategyError(
                TRIAL_DECLARATION_CONFLICT,
                f"{TRIAL_COUNT_FILE} already declares {name!r}; replace it or use another name",
            )
        try:
            with path.open("xb") as handle:
                handle.write(data)
        except FileExistsError:
            raise StrategyError(OUTPUTS_EXIST, f"{path} is already written") from None
    return TrialExport(
        path,
        digest,
        declaration["configurations_tried"],
        export["ledger_head"],
        export["data_label"],
    )
