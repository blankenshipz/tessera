"""One paper trading day, start to finish, in one call. Sends nothing to anyone.

:func:`run_paper_day` runs the stages of :data:`PAPER_DAY_STAGES` in that order. Each one is an
existing function of the packages this one joins:

============== ================================================================================
``freeze``     :func:`.runner.read_inputs` checks every row of the cuts and builds the panel;
               :func:`.snapshot_adapter.freeze_rows` seals the prices known at the decision
``forecast``   :func:`.forecast_step.walk_forward`, for the one session
``commit``     the tournament's ``commit_forecast``, into the season ledger, before the cutoff
``plan``       the book's ``RankBufferPlanner``, from the book the day before left
``guard``      the book's ``apply_guard``; what it leaves is the plan that is filled
``paper_fill`` :func:`.paper_adapter.execute`: the operator's cap and kill switch, core's gate
               records, then a simulated fill at the next session's open
``reconcile``  positions, cost and cash rebuilt from the orders alone, compared with the fill, and
               the tournament's ``reconcile`` of planned against held weights
============== ================================================================================

**Clock.** ``session`` is the session that decides, and the ledger's ``trading_date``. The fill is
at the next exchange session's open, so the cut must already hold that open: a day is run over
recorded data, and the record says so (``data_timing``). The commitment fixes the forecast before
the season's cutoff by the ledger's own clock; it does not show that the outcome was unknown then.
Only the forecast is limited to what was known at the decision; the plan and the guard see the
fill's opens, as in the backtest.

**What is recorded.** The ledger gets the forecast. Everything else is one file of canonical JSON
beside the ledger, ``paper-days/<contestant>/<session>.json``, written whole or not at all. It has
no wall-clock time in it. The next day's book is read from it, so a missed day leaves the book as
it was, and days must be run in order.

**Runs again.** A recorded day is returned as its recorded bytes, and nothing is computed or
written. With other inputs it is refused (``day_inputs_changed``). The operator's config is not one
of those inputs: a later cap or kill switch does not change what was done.

**Failures.** A day that stops before the commit leaves nothing. A missed cutoff is a status, not an
entry. The later stages are rehearsed in memory before the commit, so what they would refuse is
refused while nothing is recorded. After the commit the ledger, which is append-only, keeps the
forecast, and there is no day file; running the day again takes up that same forecast, even after
the cutoff, and finishes. ``<session>.pending.json``, written just before the commit and removed
when the day is done, holds the inputs of such a day: with others it is refused.

**Unfinished days.** No other day runs while a committed one has no day file, because the next book
depends on it. :func:`abandon_paper_day` gives up a day that cannot finish. That leaves
``<session>.abandoned.json``, and every later day's record names it.

**One at a time.** A contestant's days hold an exclusive lock from the first look at the recorded
days to the last write. A second run waits.

**Paper only.** Any other mode is refused before anything is read. The simulator of
``tessera-trading-execution`` is not the one that fills: it trades whole shares at dollar prices,
and positions here are in units of the adjusted tape. That package supplies the refusal codes.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import importlib
import json
import math
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass, fields
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Any

from tessera_trading_book import (
    BookLimits,
    BookState,
    GuardLimits,
    GuardState,
    Holding,
    MarketInputs,
    PlanningState,
    RankBufferPlanner,
    WindDownSchedule,
    apply_guard,
    mark_positions,
    price_moves,
)
from tessera_trading_forecast.baselines import FEATURE_HISTORY
from tessera_trading_forecast.records import forecast_filename

from .book_step import _records
from .cut_reader import inspect_cut
from .errors import (
    DAY_INPUTS_CHANGED,
    NON_SESSION_ROW,
    PAPER_MODE_REQUIRED,
    SEGMENT_DIGEST_MISMATCH,
    StrategyError,
)
from .feature_table import build_feature_table, fixed_utc
from .forecast_step import walk_forward
from .paper_adapter import (
    _boundary,
    _checked_book,
    _number,
    _request,
    _tournament,
    _tournament_refusals,
    execute,
    fill_session,
    read_json,
    starting_book,
)
from .price_tape import build_open_tape, trailing_volume
from .runner import (
    BOOK_REFUSED,
    FINAL_RETURNS_FILE,
    HISTORY_INSUFFICIENT,
    MASTER_DIR,
    RunSettings,
    _check_label_share,
    find_cuts,
    load_run_settings,
    planner_config,
    read_inputs,
    security_type_files,
)
from .snapshot_adapter import freeze_rows
from .spec import StrategySpec, strategy_spec_digest

DAY_FORMAT = "tessera-trading-strategy-paper-day-v1"
PENDING_FORMAT = "tessera-trading-strategy-paper-day-pending-v1"
ABANDONED_FORMAT = "tessera-trading-strategy-paper-day-abandoned-v1"
DAYS_DIR = "paper-days"
LOCK_FILE = ".lock"
PAPER_DAY_STAGES = ("freeze", "forecast", "commit", "plan", "guard", "paper_fill", "reconcile")

COMMITTED = "committed"  # the tournament's status of an entry that was in time
RECORDED = "recorded"  # the cut already held the outcome when the day ran

MISSED_CUTOFF = "missed_cutoff"  # the tournament's code
ALREADY_COMMITTED = "already_committed"  # the tournament's code
CAPITAL_CAP_EXCEEDED = "capital_cap_exceeded"  # the tournament's code
NOTIONAL_UNDERSTATED = "notional_understated"  # the tournament's code
SETTINGS_CHANGED = "settings_changed"  # the tournament's code
UNIVERSE_MISMATCH = "universe_mismatch"  # the tournament's code
DAY_OUT_OF_ORDER = "day_out_of_order"
DAY_RECORD_DAMAGED = "day_record_damaged"
PREVIOUS_DAY_UNFINISHED = "previous_day_unfinished"
DAY_ABANDONED = "day_abandoned"
DAY_NOT_COMMITTED = "day_not_committed"
DAY_ALREADY_RECORDED = "day_already_recorded"
ABANDON_REASON_INVALID = "abandon_reason_invalid"
FILL_OPEN_MISSING = "fill_open_missing"
GUARD_LIMITS_INVALID = "guard_limits_invalid"
RECONCILE_FAILED = "reconcile_failed"

TOLERANCE = 1e-6  # of net asset value
_SCRATCH = ".day-"
_FROZEN_FIELDS = ("open", "high", "low", "close", "volume", "volume.provisional")
_DAY_FILE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.json")


class PaperDayStatus(StrEnum):
    COMPLETED = "completed"
    ALREADY_RECORDED = "already_recorded"
    MISSED_CUTOFF = MISSED_CUTOFF
    ABANDONED = "abandoned"


@dataclass(frozen=True, kw_only=True)
class PaperDayRequest:
    """What one day is run on.

    The first completed run fixes the day, and the same request then returns it. What that run
    records also depends on what the operator config and the gate records said at the time: the
    record holds the operator's cap, for one, which is not among the inputs a rerun must match.

    ``inputs_dir`` and ``spec`` are those of :func:`.runner.run_strategy`. ``starting_cash`` is
    what the first day started with, on every day. ``guard_limits`` has no default, so that a day
    without limits is asked for by name (``GuardLimits()``). ``notional``, ``model_version`` and
    ``operator_config`` are those of :func:`.paper_adapter.execute`."""

    session: str
    contestant_id: str
    inputs_dir: str | Path
    spec: RunSettings | StrategySpec | Mapping[str, Any] | str | Path
    guard_limits: GuardLimits
    starting_cash: float
    notional: float
    model_version: Mapping[str, Any]
    operator_config: str | Path
    mode: Any = "paper"


@dataclass(frozen=True)
class PaperDayResult:
    """``content`` is the recorded file, byte for byte, and None when the cutoff was missed;
    ``reason`` then says which."""

    status: PaperDayStatus
    session: str
    content: bytes | None = None
    reason: str | None = None

    @property
    def record(self) -> dict[str, Any] | None:
        return None if self.content is None else json.loads(self.content)


def require_paper_mode(mode: Any) -> None:
    """Refuse every mode but ``paper``, by the execution package's code where it has one."""
    if isinstance(mode, str) and mode == "paper":
        return
    try:
        execution = importlib.import_module("tessera_trading_execution")
    except ModuleNotFoundError as error:
        if error.name != "tessera_trading_execution":
            raise  # installed but broken
    else:
        try:
            execution.require_simulated_mode(mode)
        except execution.ExecutionRefused as error:
            raise StrategyError(error.code, error.detail) from error
    # shadow_live is simulated too, but it stands for a current market feed.
    raise StrategyError(PAPER_MODE_REQUIRED, "a paper day has no mode but paper")


# -- records -------------------------------------------------------------------------------


def _canonical(value: Any) -> str:
    return _tournament("records").canonical_json(value)


def _plain(value: Any) -> Any:
    """As it reads back from a record, so that new and recorded values compare."""
    return json.loads(_canonical(value))


def _digest(value: Any) -> str:
    return sha256(_canonical(value).encode("ascii")).hexdigest()


def _sealed(body: Mapping[str, Any]) -> bytes:
    """The body as a file: canonical, with its own digest."""
    return (_canonical({**body, "record_digest": _digest(body)}) + "\n").encode("ascii")


def _owner(ledger: Any, contestant_id: str) -> dict[str, str]:
    """Whose files a folder holds, as each of them says."""
    return {"season_id": ledger.season_id, "contestant_id": contestant_id}


def _read_day(
    path: Path, owner: Mapping[str, str], kind: str = DAY_FORMAT
) -> tuple[bytes, dict[str, Any]]:
    try:
        content = path.read_bytes()
        record = json.loads(content)
        body = {name: value for name, value in record.items() if name != "record_digest"}
        sound = content == _sealed(body) and record["format"] == kind
        sound = sound and record["session"] == path.name.partition(".")[0]
        foreign = [name for name, value in owner.items() if record[name] != value]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise StrategyError(DAY_RECORD_DAMAGED, f"{path} could not be read: {error}") from error
    if not sound:
        raise StrategyError(DAY_RECORD_DAMAGED, f"{path} is not what was recorded")
    if foreign:
        raise StrategyError(DAY_RECORD_DAMAGED, f"{path} has another {' and '.join(foreign)}")
    return content, record


def _sync(folder: Path) -> None:
    """Make the folder's own entries durable."""
    handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _write_file(path: Path, content: bytes, *, replace: bool = False) -> None:
    """The whole file under its name, or nothing. An existing one is refused
    (``FileExistsError``) unless ``replace``."""
    handle, scratch = tempfile.mkstemp(dir=path.parent, prefix=_SCRATCH)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        if replace:
            os.replace(scratch, path)
        else:
            os.link(scratch, path)
    finally:
        with contextlib.suppress(FileNotFoundError):  # it was moved into place
            os.unlink(scratch)
    _sync(path.parent)


def _remove(path: Path) -> None:
    if path.exists():
        path.unlink()
        _sync(path.parent)


def _pending(folder: Path, session: str) -> Path:
    return folder / f"{session}.pending.json"


def _abandoned(folder: Path, session: str) -> Path:
    return folder / f"{session}.abandoned.json"


@contextlib.contextmanager
def _days_folder(ledger: Any, contestant_id: str) -> Iterator[Path]:
    """The contestant's folder, held by one run at a time; another one waits here.

    The lock file and the folders are removed again when nothing was recorded. So a lock counts
    only if the file locked is still the one under that name. Scratch files are only written with
    the lock held, so any found on taking it were left by a crash, and are removed."""
    season = ledger.path.parent
    folder = season / DAYS_DIR / contestant_id
    lock = folder / LOCK_FILE
    while True:
        try:
            for made in (folder.parent, folder):
                if not made.is_dir():
                    made.mkdir(exist_ok=True, mode=0o700)
                    _sync(made.parent)
            handle = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        except FileNotFoundError:  # a run that ended just removed a folder
            if not season.is_dir():
                raise
            continue
        except FileExistsError:  # the same, between mkdir's failure and its look at what is there
            if _is_obstacle(folder.parent) or _is_obstacle(folder):
                raise
            continue
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            if not _is_open_file(handle, lock):
                continue
            try:
                for scratch in folder.glob(f"{_SCRATCH}*"):
                    scratch.unlink()
                yield folder
            finally:
                lock.unlink(missing_ok=True)
                with contextlib.suppress(OSError):  # not empty, or taken up by another run
                    folder.rmdir()
                    folder.parent.rmdir()
            return
        finally:
            os.close(handle)


def _is_obstacle(path: Path) -> bool:
    """Whether something other than a folder has the name. One look, as folders come and go."""
    try:
        return not stat.S_ISDIR(path.stat().st_mode)
    except FileNotFoundError:
        return path.is_symlink()  # to nothing


def _is_open_file(handle: int, path: Path) -> bool:
    try:
        return os.path.samestat(os.fstat(handle), os.stat(path))
    except FileNotFoundError:
        return False


def _input_files(root: Path) -> dict[str, Any]:
    """What identifies the inputs. A cut's manifest pins its rows, which the freeze checks."""
    others = [root / FINAL_RETURNS_FILE, *root.glob(f"*/{FINAL_RETURNS_FILE}")]
    others += (root / MASTER_DIR).glob("*.json*")
    others += security_type_files(root)
    return {
        "cuts": sorted(inspect_cut(cut).cut_id for cut in find_cuts(root)),
        "others": sorted(
            [path.name, sha256(path.read_bytes()).hexdigest()] for path in others if path.is_file()
        ),
    }


def _book_state(raw: Mapping[str, Any]) -> BookState:
    holdings = tuple(Holding(**held) for held in raw["holdings"])
    return BookState(**{**raw, "holdings": holdings})


# -- the stages ----------------------------------------------------------------------------


class _Day:
    """One day's stages. Each returns what the record says of it; later ones read its fields."""

    def __init__(
        self,
        request: PaperDayRequest,
        settings: RunSettings,
        files: Mapping[str, Any],
        ledger: Any,
        records: Any,
        previous: Mapping[str, Any] | None,
        pending: Path,
        inputs: Mapping[str, Any],
    ) -> None:
        self.pending, self.inputs_record = pending, inputs
        self.request, self.settings, self.spec = request, settings, settings.spec
        self.files, self.ledger, self.records = files, ledger, records
        self.session, self.fill = request.session, fill_session(request.session)
        if previous is None:
            self.paper_book = starting_book(request.starting_cash)
            self.book, self.guard_state = BookState(), GuardState()
        else:
            self.paper_book = previous["book_after"]
            self.book = _book_state(previous["planner_state"])
            self.guard_state = GuardState(**previous["guard_state"])

    def freeze(self) -> dict[str, Any]:
        self.inputs = read_inputs(self.spec, self.request.inputs_dir)
        build, session = self.inputs.build, self.session
        self.panel = panel = build.panel
        if sorted(build.cut_ids) != self.files["cuts"]:
            raise StrategyError(SEGMENT_DIGEST_MISMATCH, "the cuts changed while they were read")
        if session not in self.inputs.decisions:
            raise StrategyError(
                HISTORY_INSUFFICIENT,
                f"{session} cannot decide: the cuts and the spec allow "
                f"{self.inputs.decisions[0]} to {self.inputs.decisions[-1]}",
            )
        following = panel.sessions[panel.index(session) + 1]
        if following != self.fill:
            raise StrategyError(
                NON_SESSION_ROW, f"after {session} the cuts have {following}, not {self.fill}"
            )
        self.tape = build_open_tape(panel).opens
        self.prices = {n: v[self.fill] for n, v in self.tape.items() if self.fill in v}
        if gone := sorted(set(self.paper_book["positions"]) - set(self.prices)):
            raise StrategyError(FILL_OPEN_MISSING, f"held {gone[0]} has no open on {self.fill}")
        _checked_book(self.paper_book, self.fill, self.tape)
        self._check_value()
        if _input_files(Path(self.request.inputs_dir)) != self.files:
            raise StrategyError(SEGMENT_DIGEST_MISMATCH, "the inputs changed while they were read")
        moment = panel.decision_time(session)
        manifest = freeze_rows(panel.rows, as_of=moment, fields=_FROZEN_FIELDS)
        return {
            "as_of": fixed_utc(moment),
            "cut_ids": sorted(build.cut_ids),
            "panel_digest": build.panel_digest,
            "snapshot_digest": manifest["snapshot_digest"],
            "snapshot_inputs": len(manifest["inputs"]),
        }

    def _check_value(self) -> None:
        """Refuse a book worth more at the fill than may be held. The fill checks what it holds
        exactly; this is the most a plan could hold, whatever the forecast says."""
        book, gross = self.paper_book, self.request.guard_limits.max_gross
        held = [size * self.prices[name] for name, size in book["positions"].items()]
        most = math.fsum([book["cash"], *held]) * (1.0 if gross is None else gross)
        with _tournament_refusals():
            config = _tournament("capital_boundary").OperatorConfig
            cap = config.load(self.request.operator_config).capital_cap
        if most > cap * (1 + 1e-9):
            raise StrategyError(
                CAPITAL_CAP_EXCEEDED, f"the book may hold {most:.2f}; the cap is {cap}"
            )
        if most > self.request.notional * (1 + 1e-9):
            raise StrategyError(
                NOTIONAL_UNDERSTATED,
                f"the book may hold {most:.2f}, more than the notional {self.request.notional}",
            )

    def rehearse(self) -> None:
        """Every later stage, on a copy and in memory, so that what they refuse is refused before
        the commit."""
        trial = copy.copy(self)
        for name in PAPER_DAY_STAGES[PAPER_DAY_STAGES.index("commit") + 1 :]:
            trial.run(name)

    def run(self, name: str) -> dict[str, Any]:
        stage: Callable[[], dict[str, Any]] = getattr(self, name)
        try:
            return stage()
        except ValueError as error:
            if name not in ("plan", "guard") or hasattr(error, "code"):
                raise
            raise StrategyError(BOOK_REFUSED, str(error)) from error

    def forecast(self) -> dict[str, Any]:
        panel, spec = self.panel, self.spec
        table = build_feature_table(
            panel,
            panel.sessions[FEATURE_HISTORY : panel.index(self.session) + 1],
            final_returns=self.inputs.finals.returns,
        )
        _check_label_share(table, spec)
        moment = panel.decision_time(self.session)
        with tempfile.TemporaryDirectory() as scratch:
            (self.scores,) = walk_forward(
                table.rows,
                {self.session: moment},
                scratch,
                target=spec.target,
                horizon=spec.horizon,
                model=spec.model_kind,
                synthetic=spec.synthetic,
            )
            name = forecast_filename(spec.model_kind, fixed_utc(moment))
            self.forecast_bytes = (Path(scratch) / name).read_bytes()
        self._check_names()
        return {
            "as_of": fixed_utc(moment),
            "file": name,
            "sha256": sha256(self.forecast_bytes).hexdigest(),
            "target": spec.target,
            "horizon": spec.horizon,
            "scores": dict(self.scores.scores),
        }

    def _check_names(self) -> None:
        """Refuse a forecast of names the season did not pin. The ledger compares only the list a
        file is said to be made for, and counts the names the file covers. So a name without a
        forecast is not refused: it lowers the day's coverage, by the tournament's rule."""
        if outside := sorted(set(self.scores.scores) - set(self.ledger.universe)):
            raise StrategyError(
                UNIVERSE_MISMATCH,
                f"{len(outside)} of {len(self.scores.scores)} forecast names, such as "
                f"{outside[0]}, are not in the universe pinned for this season",
            )

    def _entry(self) -> bytes:
        """The forecast in the season's format. Rows have no header to say the data is made up,
        so each of them says it."""
        commitments = _tournament("commitments")
        if self.ledger.forecast_format.format == commitments.FORECAST_FILE_FORMAT:
            return self.forecast_bytes
        label = {"synthetic": True} if self.spec.synthetic else {}
        return commitments.forecast_bytes(
            [
                {"name": name, "forecast": score, **label}
                for name, score in sorted(self.scores.scores.items())
            ]
        )

    def commit(self) -> dict[str, Any]:
        content = self._entry()
        digest = sha256(content).hexdigest()
        found = self._entry_found(digest)
        if found is not None and self.pending.exists():
            owner = _owner(self.ledger, self.request.contestant_id)
            pinned = _read_day(self.pending, owner, PENDING_FORMAT)[1]
            _same_inputs(pinned, self.inputs_record, COMMITTED)
        else:
            if found is not None and self.ledger.now() >= found["cutoff"]:
                raise StrategyError(
                    DAY_INPUTS_CHANGED,
                    f"{self.session} was committed without a record of the day's inputs, and its "
                    "cutoff has passed",
                )
            # Before the entry, so that no entry of a paper day is ever without its inputs.
            _write_file(self.pending, self._pending_record(digest), replace=True)
        if found is None:
            try:
                self._add_entry(content)
                found = self._entry_found(digest)
            except Exception:
                row = _commitment(self.ledger, self.request)
                if row is None or (row["status"], row["sha256"]) != (COMMITTED, digest):
                    _remove(self.pending)
                raise
        # The row's time and sequence number are the ledger's; the digest leads to them.
        return {name: value for name, value in found.items() if name not in ("seq", "recorded_at")}

    def _entry_found(self, digest: str) -> dict[str, Any] | None:
        """The day's entry, if there is one. One that is late or not this forecast is refused."""
        found = _commitment(self.ledger, self.request)
        if found is not None and found["status"] != COMMITTED:
            raise StrategyError(MISSED_CUTOFF, "the ledger already has the day as missed")
        if found is not None and found["sha256"] != digest:
            raise StrategyError(
                DAY_INPUTS_CHANGED, f"another forecast is already committed for {self.session}"
            )
        return found

    def _add_entry(self, content: bytes) -> None:
        try:
            with _tournament_refusals():
                _tournament("commitments").commit_forecast(
                    self.ledger,
                    self.request.contestant_id,
                    self.session,
                    content,
                    universe=self.ledger.universe,
                    record_missed=False,
                )
        except StrategyError as error:
            if error.code != ALREADY_COMMITTED:  # the caller compares what is there
                raise

    def _pending_record(self, digest: str) -> bytes:
        return _sealed(
            {
                "format": PENDING_FORMAT,
                "season_id": self.ledger.season_id,
                "contestant_id": self.request.contestant_id,
                "session": self.session,
                "forecast_sha256": digest,
                "inputs": self.inputs_record,
                "inputs_digest": _digest(self.inputs_record),
            }
        )

    def plan(self) -> dict[str, Any]:
        volume = trailing_volume(self.panel, (self.session,))
        dollars = volume.dollar_volume[self.session]
        names = {*self.book.weights, *dollars, *self.scores.scores}
        market = MarketInputs(
            dollar_volume=dollars,
            adv_usd=volume.adv_usd[self.session],
            returns=price_moves(self.book.weights, self.paper_book["marks"], self.prices),
            halted=names - set(self.prices),
        )
        self.approved = RankBufferPlanner(planner_config(self.spec)).plan(
            _records(self.scores, self.fill),
            PlanningState(self.fill, self.book, market),
            BookLimits(capital_usd=self.settings.capital_usd),
        )
        return self.approved.to_dict()

    def guard(self) -> dict[str, Any]:
        plan = self.approved
        state = mark_positions(
            self.guard_state, self.book.weights, self.paper_book["marks"], self.prices
        )
        before = {
            name: values[max(seen)]
            for name, values in self.tape.items()
            if (seen := [day for day in values if day < self.fill])
        }
        output, self.guard_state = apply_guard(
            period=self.fill,
            positions=plan.previous_weights,
            prices=self.prices,
            previous_prices=before,
            limits=self.request.guard_limits,
            state=state,
            proposed=plan.target_weights,
        )
        self.book = plan.next_state.settle(output.weights)
        trimmed = dict(output.weights) != dict(plan.target_weights)
        done = {**asdict(output), "trimmed": trimmed}
        # A trimmed plan is another plan, so its orders do not carry the approved plan's id.
        self.guarded = {
            "plan_id": _digest([plan.plan_id, done]) if trimmed else plan.plan_id,
            "period": plan.period,
            "as_of": plan.as_of,
            # A name the guard cut to nothing stays, at 0: the plan was to hold none of it.
            "target_weights": {name: output.weights.get(name, 0.0) for name in plan.target_weights},
            "cost_model": plan.cost_model.to_dict(),
        }
        return {**done, "guarded_plan": self.guarded}

    def paper_fill(self) -> dict[str, Any]:
        self.done = execute(
            self.guarded,
            forecast_session=self.session,
            book=self.paper_book,
            tape=self.tape,
            notional=self.request.notional,
            model_version=self.request.model_version,
            operator_config=self.request.operator_config,
            records=self.records,
            allow_empty=True,  # a book in cash with nothing to buy still has its day
        )
        return self.done

    def reconcile(self) -> dict[str, Any]:
        fill, after = self.done["execution"], self.done["book_after"]
        positions, cash, traded = dict(self.paper_book["positions"]), [self.paper_book["cash"]], []
        for order in fill["orders"]:
            signed = order["filled_quantity"] * (1 if order["side"] == "buy" else -1)
            positions[order["name"]] = positions.get(order["name"], 0.0) + signed
            cash.append(-signed * order["fill_price"])
            traded.append(abs(signed) * order["fill_price"])
        cost = math.fsum(traded) * fill["bps_per_side"] / 1e4
        left = math.fsum([*cash, -cost])
        gaps = {
            name: (positions.get(name, 0.0) - after["positions"].get(name, 0.0)) * self.prices[name]
            for name in {*positions, *after["positions"]}
        }
        difference = {
            "positions": max(map(abs, gaps.values()), default=0.0),
            "cost": abs(cost - fill["cost"]),
            "cash": abs(left - after["cash"]),
        }
        with _tournament_refusals():
            weights = _tournament("paper").reconcile(
                self.guarded["target_weights"], positions, self.prices, left, tolerance=TOLERANCE
            )
        off = sorted(k for k, v in difference.items() if v > TOLERANCE * fill["nav_before"])
        if off or not weights["reconciled"]:
            raise StrategyError(
                RECONCILE_FAILED,
                f"the orders do not give the recorded {off[0] if off else 'weights'}",
            )
        return {"orders": len(fill["orders"]), "differences": difference, "weights": weights}


# -- the day -------------------------------------------------------------------------------


def _commitment(ledger: Any, request: PaperDayRequest) -> dict[str, Any] | None:
    found = ledger.rows(
        "commitments", contestant_id=request.contestant_id, trading_date=request.session
    )
    return found[0] if found else None


def _check_order(ledger: Any, request: PaperDayRequest, folder: Path) -> None:
    """Refuse a day whose book another committed day, still without a file, has a part in."""
    for entry in ledger.rows("commitments", contestant_id=request.contestant_id, status=COMMITTED):
        day = entry["trading_date"]
        if day == request.session or _abandoned(folder, day).exists():
            continue
        if (folder / f"{day}.json").exists():
            continue
        if day < request.session:
            raise StrategyError(
                PREVIOUS_DAY_UNFINISHED,
                f"{day} is committed but has no day file; run it again, or abandon it",
            )
        if _pending(folder, day).exists():
            raise StrategyError(DAY_OUT_OF_ORDER, f"{day} is already committed; finish it first")


def _missed(ledger: Any, request: PaperDayRequest) -> str | None:
    """Why the day can have no entry any more, or None. A void or unknown day is refused, with
    the tournament's codes."""
    day = next((d for d in ledger.schedule if d["trading_date"] == request.session), None)
    if day is None:
        raise StrategyError("not_a_season_day", f"{request.session} is not in the schedule")
    if ledger.rows("void_days", trading_date=request.session):
        raise StrategyError("day_is_void", f"{request.session} was voided")
    entry = _commitment(ledger, request)
    if entry is not None:
        late = entry["status"] != COMMITTED
        return "the ledger already has the day as missed" if late else None
    return f"the cutoff was {day['cutoff']}" if ledger.now() >= day["cutoff"] else None


def run_paper_day(request: PaperDayRequest, *, ledger: Any, records: Any) -> PaperDayResult:
    """Run the day of ``request.session``, or return it if it is already recorded.

    ``ledger`` is the open, started ``SeasonLedger``. ``records`` is
    :func:`.paper_adapter.open_core_records` or anything with the tournament's three read methods.
    Everything but a missed cutoff that stops a day is a refusal with a code."""
    require_paper_mode(request.mode)
    session = request.session
    fill = fill_session(session)  # so that the name of the day's file is a date
    settings = load_run_settings(request.spec)
    files = _input_files(Path(request.inputs_dir))
    fixed = _plain(
        {
            "spec_digest": strategy_spec_digest(settings.spec),
            "capital_usd": settings.capital_usd,
            "planner": asdict(planner_config(settings.spec)),
            "guard_limits": asdict(request.guard_limits),
            "starting_cash": _number(request.starting_cash, "starting_cash"),
        }
    )
    inputs = _plain(
        {
            "files": files,
            "settings": fixed,
            "notional": _number(request.notional, "notional"),
            "model_version": dict(request.model_version),
        }
    )

    with _tournament_refusals():
        ledger.contestant(request.contestant_id)
    with _days_folder(ledger, request.contestant_id) as folder:
        return _run_day(request, settings, files, inputs, fill, ledger, records, folder)


def _run_day(
    request: PaperDayRequest,
    settings: RunSettings,
    files: Mapping[str, Any],
    inputs: Mapping[str, Any],
    fill: str,
    ledger: Any,
    records: Any,
    folder: Path,
) -> PaperDayResult:
    """The day itself, with the contestant's folder held."""
    session, fixed = request.session, inputs["settings"]
    path, pending = folder / f"{session}.json", _pending(folder, session)
    owner = _owner(ledger, request.contestant_id)
    if path.exists():
        done = _recorded(path, owner, inputs)
        _remove(pending)  # left by a run that ended between its last two writes
        return done
    if (given := _abandoned(folder, session)).exists():
        _read_day(given, owner, ABANDONED_FORMAT)
        raise StrategyError(DAY_ABANDONED, f"{session} was abandoned and cannot be run")
    days = sorted(p for p in folder.glob("*.json") if _DAY_FILE.fullmatch(p.name))
    if days and days[-1].stem > session:
        raise StrategyError(DAY_OUT_OF_ORDER, f"{days[-1].stem} is already recorded")
    previous = _read_day(days[-1], owner)[1] if days else None
    if previous is not None and previous["inputs"]["settings"] != fixed:
        raise StrategyError(
            SETTINGS_CHANGED,
            f"the settings are not those of {previous['session']}; changed settings are a new "
            "contestant",
        )
    given_up = _abandoned_days(folder, owner, session)
    _check_order(ledger, request, folder)
    reason = _missed(ledger, request)
    if reason is not None:
        _remove(pending)  # there is no entry for it to belong to
        return PaperDayResult(PaperDayStatus.MISSED_CUTOFF, session, reason=reason)
    if pending.exists() and _commitment(ledger, request) is not None:
        _same_inputs(_read_day(pending, owner, PENDING_FORMAT)[1], inputs, COMMITTED)
    # The fill asks again. Asked now, a day that may not trade leaves no entry either.
    with _tournament_refusals():
        _boundary(request.operator_config, records).authorize(
            _request(request.notional, request.model_version)
        )

    day = _Day(request, settings, files, ledger, records, previous, pending, inputs)
    trace = []
    for name in PAPER_DAY_STAGES:
        try:
            if name == "commit":
                day.rehearse()
            trace.append({"stage": name, "output": day.run(name)})
        except StrategyError as error:
            if name == "commit" and error.code == MISSED_CUTOFF:
                return PaperDayResult(PaperDayStatus.MISSED_CUTOFF, session, reason=error.detail)
            raise
    body = _tournament("records").labelled(
        {
            "format": DAY_FORMAT,
            "status": PaperDayStatus.COMPLETED,
            "mode": "paper",
            "data_timing": RECORDED,
            "synthetic": settings.spec.synthetic,
            "season_id": ledger.season_id,
            "contestant_id": request.contestant_id,
            "session": session,
            "fill_session": fill,
            "previous_record": None if previous is None else previous["record_digest"],
            "abandoned_days": given_up,
            "inputs": inputs,
            "stages": trace,
            "book_after": day.done["book_after"],
            "planner_state": asdict(day.book),
            "guard_state": asdict(day.guard_state),
        }
    )
    content = _sealed(body)
    _write_file(path, content)
    _remove(pending)
    return PaperDayResult(PaperDayStatus.COMPLETED, session, content)


def _abandoned_days(folder: Path, owner: Mapping[str, str], session: str) -> list[dict[str, str]]:
    """The days given up before this one, so that its record shows the gap in the book."""
    paths = sorted(folder.glob("*.abandoned.json"))
    found = [_read_day(path, owner, ABANDONED_FORMAT)[1] for path in paths]
    return [
        {"session": item["session"], "record_digest": item["record_digest"]}
        for item in found
        if item["session"] < session
    ]


def _same_inputs(record: Mapping[str, Any], inputs: Mapping[str, Any], state: str) -> None:
    if record["inputs"] != inputs:
        changed = sorted(name for name in inputs if record["inputs"].get(name) != inputs[name])
        raise StrategyError(
            DAY_INPUTS_CHANGED,
            f"{record['session']} is already {state} with other {', '.join(changed)}",
        )


def _recorded(path: Path, owner: Mapping[str, str], inputs: Mapping[str, Any]) -> PaperDayResult:
    content, record = _read_day(path, owner)
    _same_inputs(record, inputs, "recorded")
    return PaperDayResult(PaperDayStatus.ALREADY_RECORDED, path.stem, content)


def abandon_paper_day(
    *, ledger: Any, contestant_id: str, session: str, reason: str
) -> PaperDayResult:
    """Give up a committed day that has no day file, so that later days can run.

    The entry stays in the ledger and is scored like any other. The book stays as the day before
    left it. ``reason`` is kept in the record, which cannot be changed or taken back; the same
    call again returns the same bytes."""
    fill_session(session)  # so that the name of the file is a date
    if not isinstance(reason, str) or not reason.strip():
        raise StrategyError(ABANDON_REASON_INVALID, "say why the day is given up")
    with _tournament_refusals():
        ledger.contestant(contestant_id)
    owner = _owner(ledger, contestant_id)
    with _days_folder(ledger, contestant_id) as folder:
        path, pending = _abandoned(folder, session), _pending(folder, session)
        if (folder / f"{session}.json").exists():
            raise StrategyError(DAY_ALREADY_RECORDED, f"{session} is finished")
        if path.exists():
            content, record = _read_day(path, owner, ABANDONED_FORMAT)
            if record["reason"] != reason:
                raise StrategyError(DAY_ABANDONED, f"{session} was abandoned for another reason")
        else:
            entries = ledger.rows(
                "commitments", contestant_id=contestant_id, trading_date=session, status=COMMITTED
            )
            if not entries:
                raise StrategyError(DAY_NOT_COMMITTED, f"{session} has no entry to abandon")
            try:
                inputs = _read_day(pending, owner, PENDING_FORMAT)[1]["inputs"]
            except StrategyError:  # missing or not sound, which may be why the day is given up
                inputs = None
            content = _sealed(
                _tournament("records").labelled(
                    {
                        "format": ABANDONED_FORMAT,
                        "status": PaperDayStatus.ABANDONED,
                        "mode": "paper",
                        "season_id": ledger.season_id,
                        "contestant_id": contestant_id,
                        "session": session,
                        "commitment_sha256": entries[0]["sha256"],
                        "inputs": inputs,
                        "reason": reason,
                    }
                )
            )
            _write_file(path, content)
        _remove(pending)
    return PaperDayResult(PaperDayStatus.ABANDONED, session, content)


# -- for the command -----------------------------------------------------------------------


@contextlib.contextmanager
def open_season(state_dir: str | Path, season_id: str) -> Iterator[Any]:
    """The season's ledger under the instance's data root, as ``tournament`` finds it."""
    with _tournament_refusals():
        root = _tournament("cli").data_root(Path(state_dir))
        ledger = _tournament("season_ledger").SeasonLedger.open(root, season_id)
    with ledger:
        yield ledger


def read_guard_limits(path: str | Path) -> GuardLimits:
    """The book's ``GuardLimits`` from a JSON object of its fields. ``wind_down`` is the list of
    its fractions. An empty object asks for no limits."""
    raw = read_json(path)
    if unknown := sorted(set(raw) - {field.name for field in fields(GuardLimits)}):
        raise StrategyError(GUARD_LIMITS_INVALID, f"unknown fields {unknown}")
    try:
        if raw.get("wind_down") is not None:
            raw["wind_down"] = WindDownSchedule(tuple(raw["wind_down"]))
        return GuardLimits(**raw)
    except (TypeError, ValueError) as error:
        raise StrategyError(GUARD_LIMITS_INVALID, str(error)) from error
