"""One strategy run: cut -> panel -> final returns -> features -> forecasts -> book -> files.

**Inputs directory.** Nothing in it is changed::

    strategy-spec.json     the spec, when the caller names no other file
    <name>/                every sub-directory with a dated-rows.json is a cut; all are joined
    security-master/       optional: vendor.jsonl, edgar.jsonl and review.jsonl, the security
                           master's dated-row logs (vendor.jsonl is needed, the others are not),
                           and final-return-policy.json (default: the master's default policy)
    final-returns.json     optional, synthetic data only and not beside security-master/: a list
                           of {"entity", "last_session", "value", "basis"}. It may be one level
                           down instead: a stage with several inputs has only sub-directories
    security-types.json    optional: {price entity: vendor type}. With it every universe keeps
                           common stock only. It may also be one level down
    forecasts/             only read when the spec has a ``forecast_source``: forecasts made
                           elsewhere, laid out and checked as :mod:`.forecast_source` says

The spec file may hold two keys beside the :class:`StrategySpec` fields: ``capital_usd`` (default
:data:`DEFAULT_CAPITAL_USD`), which only scales participation, and ``trials`` with ``name``,
``rule_id``, ``stage_key`` and ``configurations``, every configuration tried. Without ``trials``
the run declares one, its own.

**Outputs directory.** The seven files of :mod:`.returns_writer`, ``run_settings.json`` with what
``run.json`` has no place for, and every forecast file in the one bundle ``forecasts.jsonl``: a
campaign stage declares each output path, and at most 128 of them. A directory that already has
any of these is refused, and a refused run writes nothing. A spec with ``limits``, ``envelope`` or
``guard`` adds ``risk_controls.json`` (:mod:`.risk_controls`). External forecasts leave in the
bundle byte for byte as they came.

**Which sessions decide.** Without ``start_date``, from the first session at which labels of
:data:`WARM_UP_SESSIONS` earlier sessions are known; a ``start_date`` before that is refused. Up
to ``end_date``, and never the panel's last session, whose fill the panel does not have.

**Excluded labels.** The share is over universe members on the sessions that can have features and
whose label window is in the panel. Earlier sessions feed no fit, so their labels do not count.
"""

from __future__ import annotations

import json
import math
import tempfile
from bisect import bisect_left
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass, fields
from hashlib import sha256
from pathlib import Path
from typing import Any

from tessera_trading_book import MarketInputs, PlannerConfig, RankBufferConfig
from tessera_trading_forecast.baselines import FEATURE_HISTORY
from tessera_trading_panel import FinalReturn, Panel, PanelRefused, as_of_view, build_universes
from tessera_trading_panel.pit import DAILY, PitRow
from tessera_trading_panel.security_types import check_security_types

from .book_step import BookRun, SessionForecast, run_book
from .cut_reader import CUT_MANIFEST
from .errors import (
    INVALID_STRATEGY_SPEC,
    UNRESOLVED_DELISTING_SHARE_EXCEEDED,
    StrategyError,
)
from .feature_table import FeatureTable, build_feature_table, fixed_utc
from .forecast_source import (
    FORECASTS_FILE,
    ExternalForecasts,
    bundle_files,
    check_forecast_names,
    read_external_forecasts,
)
from .forecast_step import RIDGE, RIDGE_PENALTY, walk_forward
from .identity import (
    MasterFinalReturns,
    check_excluded_label_share,
    delisted_final_price,
    final_returns_from_master,
)
from .panel_builder import PanelBuild, panel_from_cut
from .price_tape import OpenTape, build_open_tape, trailing_volume
from .returns_writer import (
    EXCLUSIONS_FILE,
    LEGS_BUYS_FILE,
    LEGS_SELLS_FILE,
    MAX_PARTICIPATION_FILE,
    PERIODS_FILE,
    RISK_CONTROLS_FILE,
    RUN_FILE,
    RUN_FORMAT,
    TRIAL_COUNT_FILE,
    TrialCount,
    check_period_count,
    write_returns,
)
from .risk_controls import book_limits, risk_controls_record
from .spec import (
    SEALED_WINDOW_START,
    StrategySpec,
    load_strategy_spec,
    strategy_spec_digest,
    validate_date_not_sealed,
)

INPUTS_INVALID = "inputs_invalid"
OUTPUTS_EXIST = "outputs_exist"
OUTPUT_DIGEST_MISMATCH = "output_digest_mismatch"
HORIZON_UNSUPPORTED = "horizon_unsupported"
HISTORY_INSUFFICIENT = "history_insufficient"
BOOK_REFUSED = "book_refused"

SPEC_FILE = "strategy-spec.json"
MASTER_DIR = "security-master"
MASTER_POLICY_FILE = "final-return-policy.json"
FINAL_RETURNS_FILE = "final-returns.json"
SECURITY_TYPES_FILE = "security-types.json"
SETTINGS_FILE = "run_settings.json"
SETTINGS_FORMAT = "tessera-trading-strategy-settings-v1"
OUTPUT_FILES = (
    PERIODS_FILE,
    LEGS_BUYS_FILE,
    LEGS_SELLS_FILE,
    MAX_PARTICIPATION_FILE,
    TRIAL_COUNT_FILE,
    EXCLUSIONS_FILE,
    RUN_FILE,
)

TARGET = "open_to_open_1d"  # the one label the feature table builds
LABEL_HORIZON = 1  # the panel's label is open(t+1) -> open(t+2)
WARM_UP_SESSIONS = 21
ENTER_TOP_FRACTION = 0.50
DEFAULT_CAPITAL_USD = 1_000_000.0


@dataclass(frozen=True)
class RunSettings:
    """The spec file: the spec, and what a run needs beside it."""

    spec: StrategySpec
    capital_usd: float = DEFAULT_CAPITAL_USD
    trials: TrialCount | None = None


@dataclass(frozen=True)
class Inputs:
    """Checked inputs, and the sessions that decide."""

    build: PanelBuild
    finals: MasterFinalReturns
    decisions: tuple[str, ...]
    forecasts: ExternalForecasts | None = None  # None: the run fits its own


@dataclass(frozen=True)
class StrategyRun:
    """``digests`` is the sha256 by name of each of the seven files, and of
    ``risk_controls.json`` when the run has one."""

    book: BookRun
    decisions: tuple[str, ...]
    digests: dict[str, str]


def _bad_input(detail: str) -> StrategyError:
    return StrategyError(INPUTS_INVALID, detail)


def _read_json(path: Path) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError("a key is given twice")
        return out

    try:
        return json.loads(path.read_text("utf-8"), object_pairs_hook=unique)
    except (OSError, ValueError, RecursionError) as error:
        raise _bad_input(f"{path} could not be read: {error}") from error


# -- settings ------------------------------------------------------------------------------


def load_run_settings(
    source: RunSettings | StrategySpec | Mapping[str, Any] | str | Path,
) -> RunSettings:
    """A :class:`RunSettings` from the spec file or its content."""
    if isinstance(source, RunSettings):
        return source
    if isinstance(source, StrategySpec):
        return RunSettings(source)
    data = _read_json(Path(source)) if isinstance(source, str | Path) else source
    if not isinstance(data, Mapping):
        raise StrategyError(INVALID_STRATEGY_SPEC, "a spec must be an object")
    data = dict(data)
    capital = data.pop("capital_usd", DEFAULT_CAPITAL_USD)
    if type(capital) not in (int, float) or not 0 < capital < math.inf:
        raise StrategyError(INVALID_STRATEGY_SPEC, "capital_usd must be a number above 0")
    trials = data.pop("trials", None)
    if trials is not None:
        names = {field.name for field in fields(TrialCount)}
        if not isinstance(trials, Mapping) or set(trials) != names:
            raise StrategyError(INVALID_STRATEGY_SPEC, f"trials must have exactly {sorted(names)}")
        if not isinstance(trials["configurations"], list) or not trials["configurations"]:
            raise StrategyError(INVALID_STRATEGY_SPEC, "trials.configurations must be a list")
        trials = TrialCount(**trials)
    return RunSettings(load_strategy_spec(data), float(capital), trials)


def _model(spec: StrategySpec) -> dict[str, Any]:
    """The penalty is the run's own fit's; what made external forecasts is not known here."""
    own = {} if spec.forecast_source is not None else {"penalty": RIDGE_PENALTY}
    return {"kind": spec.model_kind, **own}


def _own_configuration(spec: StrategySpec, external: ExternalForecasts | None) -> dict[str, Any]:
    model = _model(spec)
    found = {"model": model.pop("kind"), **model, "spec_digest": strategy_spec_digest(spec)}
    if external is not None:
        found["forecasts_sha256"] = external.bundle_sha256
    return found


# -- inputs --------------------------------------------------------------------------------


def planner_config(spec: StrategySpec) -> PlannerConfig:
    """The book's settings as the spec gives them."""
    return PlannerConfig(
        cost_bps_per_side=spec.cost_bps_per_side,
        rank_buffer=RankBufferConfig(ENTER_TOP_FRACTION, spec.rank_buffer / 100),
        band_weight=spec.band_bps / 10_000,
    )


def find_cuts(inputs_dir: str | Path) -> list[Path]:
    root = Path(inputs_dir)
    if not root.is_dir():
        raise _bad_input(f"{root} is not a directory")
    cuts = sorted(path.parent for path in root.glob(f"*/{CUT_MANIFEST}"))
    if not cuts:
        raise _bad_input(f"{root} has no cut: no sub-directory holds a {CUT_MANIFEST}")
    return cuts


def _latest_closes(panel: Panel) -> dict[tuple[str, str, str, str], PitRow]:
    rows = as_of_view(panel.rows, panel.as_of).values()
    return {row.key: row for row in rows if row.field == "close" and row.dimension == DAILY}


class _PanelCloses:
    """The panel's closes as the log the master prices an acquirer from. The master and the
    panel have the same ``as_of``, so there is one view."""

    def __init__(self, panel: Panel) -> None:
        self._rows = _latest_closes(panel)

    def visible(self, key: tuple[str, str, str, str], *, at: Any) -> PitRow | None:
        return self._rows.get(key)


def _master_returns(directory: Path, build: PanelBuild, spec: StrategySpec) -> MasterFinalReturns:
    from tessera_trading_securitymaster.master import SecurityMaster
    from tessera_trading_securitymaster.policy import DEFAULT_POLICY, PolicyError, policy_from
    from tessera_trading_securitymaster.returns import HistoricalDataPrices

    from tessera_control.dated_rows import DatedRowLog

    def log(name: str) -> DatedRowLog | None:
        path = directory / f"{name}.jsonl"
        # use_index=False: an index would be written beside the log.
        return DatedRowLog(path, use_index=False) if path.is_file() else None

    policy = DEFAULT_POLICY
    if (directory / MASTER_POLICY_FILE).exists():
        try:
            policy = policy_from(_read_json(directory / MASTER_POLICY_FILE))
        except PolicyError as error:
            raise _bad_input(str(error)) from error
    try:
        vendor = log("vendor")
        if vendor is None:
            raise _bad_input(f"{directory} has no vendor.jsonl")
        master = SecurityMaster.from_logs(
            vendor=vendor,
            edgar=log("edgar"),
            review=log("review"),
            as_of=build.cuts[0].as_of,
            policy=policy,
            sealed_from=min(spec.sealed_window_start, SEALED_WINDOW_START),
        )
    except (OSError, ValueError) as error:
        raise _bad_input(f"{directory} could not be read: {error}") from error
    entities = {key[0] for key in _latest_closes(build.panel)}
    prices = HistoricalDataPrices(_PanelCloses(build.panel))
    return final_returns_from_master(master, policy, entities, prices=prices)


def _listed_returns(path: Path, build: PanelBuild) -> MasterFinalReturns:
    listed = _read_json(path)
    names = {field.name for field in fields(FinalReturn)}
    if not isinstance(listed, list) or not all(
        isinstance(item, dict)
        and set(item) == names
        and all(isinstance(item[name], str) for name in ("entity", "last_session", "basis"))
        for item in listed
    ):
        raise _bad_input(f"{path} must be a list of objects with exactly {sorted(names)}")
    try:
        returns = tuple(FinalReturn(**item) for item in listed)
    except PanelRefused as error:
        raise _bad_input(f"{path}: {error}") from error
    entities = [item.entity for item in returns]
    if len(set(entities)) != len(entities):
        raise _bad_input(f"{path} gives an entity twice")
    if unknown := sorted(set(entities) - {key[0] for key in _latest_closes(build.panel)}):
        raise _bad_input(f"{path} names {unknown[0]!r}, which the panel does not price")
    return MasterFinalReturns(tuple(sorted(returns, key=lambda item: item.entity)), ())


def security_type_files(root: Path) -> list[Path]:
    top = root / SECURITY_TYPES_FILE
    return [*([top] if top.exists() else []), *sorted(root.glob(f"*/{SECURITY_TYPES_FILE}"))]


def _security_types(root: Path) -> dict[str, str] | None:
    given = security_type_files(root)
    if not given:
        return None
    if len(given) > 1:
        raise _bad_input(f"{SECURITY_TYPES_FILE} is given twice: {given[0]} and {given[1]}")
    try:
        return check_security_types(_read_json(given[0]))
    except PanelRefused as error:
        raise _bad_input(f"{given[0]}: {error}") from error


def _security_type_record(panel: Panel, decisions: tuple[str, ...]) -> dict[str, Any]:
    """What the filter left out of the decisions' universes, in name-sessions by type."""
    counts: Counter[str] = Counter()
    found = build_universes(panel, decisions)
    for universe in found.values():
        counts.update(universe.excluded_by_security_type)
    last = found[decisions[-1]].to_json()
    return {
        "security_type_policy": last["security_type_policy"],
        "security_type_rule": last["security_type_rule"],
        "weighting_policy": last["weighting_policy"],
        "excluded_name_sessions": dict(sorted(counts.items())),
        "excluded_name_sessions_total": counts.total(),
        "excluded_on_last_decision": last["excluded_by_security_type"],
    }


def _final_returns(root: Path, build: PanelBuild, spec: StrategySpec) -> MasterFinalReturns:
    master, top = root / MASTER_DIR, root / FINAL_RETURNS_FILE
    listed = [top] if top.exists() else []
    listed += sorted(root.glob(f"*/{FINAL_RETURNS_FILE}"))
    if master.exists() and listed:
        raise _bad_input(f"give {MASTER_DIR}/ or {FINAL_RETURNS_FILE}, not both")
    if len(listed) > 1:
        raise _bad_input(f"{FINAL_RETURNS_FILE} is given twice: {listed[0]} and {listed[1]}")
    if listed:
        if not spec.synthetic:
            raise _bad_input(f"{FINAL_RETURNS_FILE} is accepted only for synthetic data")
        found = _listed_returns(listed[0], build)
    elif master.exists():
        found = _master_returns(master, build, spec)
    else:
        return MasterFinalReturns((), ())
    for item in found.returns:
        validate_date_not_sealed(item.last_session, spec.sealed_window_start)
    return found


def _decision_sessions(panel: Panel, spec: StrategySpec) -> tuple[str, ...]:
    """Every session of the fold. A label of *t* is known at *t+2*, the label's exit session."""
    sessions = panel.sessions
    ready = FEATURE_HISTORY + WARM_UP_SESSIONS + 1
    first = ready
    if spec.start_date is not None:
        first = bisect_left(sessions, spec.start_date)
        if first < ready:
            possible = sessions[ready] if ready < len(sessions) else "none in the cuts"
            raise StrategyError(
                HISTORY_INSUFFICIENT,
                f"a forecast on {spec.start_date} needs {ready} earlier sessions, the cuts have "
                f"{first}; the first possible decision session is {possible}",
            )
    chosen = tuple(
        session
        for session in sessions[first:-1]
        if spec.end_date is None or session <= spec.end_date
    )
    if not chosen:
        raise StrategyError(
            HISTORY_INSUFFICIENT,
            f"no session can decide: {ready} sessions come before the first decision and one "
            f"after the last, and the cuts have {len(sessions)}",
        )
    check_period_count(len(chosen))
    return chosen


def read_inputs(spec: StrategySpec, inputs_dir: str | Path) -> Inputs:
    """Read and check everything a run needs. Every row of every cut is verified."""
    if spec.target != TARGET:
        raise StrategyError(INVALID_STRATEGY_SPEC, f"target must be {TARGET!r}")
    if spec.horizon != LABEL_HORIZON:
        raise StrategyError(
            HORIZON_UNSUPPORTED,
            f"the labels span {LABEL_HORIZON} session, not the spec's {spec.horizon}",
        )
    if spec.model_kind != RIDGE and spec.forecast_source is None:
        raise StrategyError(
            INVALID_STRATEGY_SPEC,
            f"model_kind must be {RIDGE!r}, or name the producer of a forecast_source",
        )
    root = Path(inputs_dir)
    types = _security_types(root)
    options = {} if types is None else {"security_types": types}
    build = panel_from_cut(find_cuts(root), spec, **options)
    decisions = _decision_sessions(build.panel, spec)
    first_fill = build.panel.sessions[build.panel.index(decisions[0]) + 1]
    if spec.envelope is not None and first_fill < spec.envelope.effective_date:
        raise StrategyError(
            INVALID_STRATEGY_SPEC,
            f"the envelope takes effect {spec.envelope.effective_date}, after the first period "
            f"{first_fill}",
        )
    external = None
    if spec.forecast_source is not None:
        times = {
            session: fixed_utc(
                build.panel.decision_time(session), f"the decision time of {session}"
            )
            for session in decisions
        }
        external = read_external_forecasts(root, spec, times)
    return Inputs(build, _final_returns(root, build, spec), decisions, external)


# -- the run -------------------------------------------------------------------------------


def _check_label_share(table: FeatureTable, spec: StrategySpec) -> dict[str, int]:
    """Every universe member is in exactly one of the table's three lists."""
    pending = set(table.labels_pending)
    # Feature rows carry a time, not a session; none is labelled when its session is pending.
    unlabelled = {(item.session, item.entity) for item in table.label_exclusions}
    labelled_rows = sum(row.label is not None for row in table.rows)
    others = {
        (item.session, item.entity)
        for item in (*table.insufficient_history, *table.refused)
        if item.session not in pending
    }
    total = labelled_rows + len(others | unlabelled)
    check_excluded_label_share(len(unlabelled), total, spec.max_excluded_label_share)
    return {"excluded": len(unlabelled), "total": total}


def _final_prices(
    panel: Panel, tape: OpenTape, finals: MasterFinalReturns
) -> tuple[dict[str, float], list[dict[str, str]]]:
    """What a holder was paid, on the tape's scale, and the final returns that do not fit it.

    A final return is on the last *close*, and the tape's last value is that session's *open*, so
    the session's own open-to-close move comes in between, as in the panel's label. No event falls
    there: an ex-date takes effect before the open."""
    rows = {
        (row.entity, row.field, row.event_time[:10]): row.value
        for row in as_of_view(panel.rows, panel.as_of).values()
        if row.dimension == DAILY and row.field in ("open", "close") and not row.retracted
    }
    prices: dict[str, float] = {}
    unmatched: list[dict[str, str]] = []
    for item in finals.returns:
        opens = tape.opens.get(item.entity, {})
        last = max(opens, default=None)
        close = rows.get((item.entity, "close", item.last_session))
        if last != item.last_session or not close or close <= 0:
            unmatched.append(
                {
                    "entity": item.entity,
                    "last_session": item.last_session,
                    "last_open_session": last or "",
                }
            )
            continue
        at_close = opens[last] * close / rows[(item.entity, "open", last)]
        prices[item.entity] = delisted_final_price(at_close, item.value)
    return prices, unmatched


def _stuck_holdings(
    run: BookRun, tape: OpenTape, last_session: str
) -> list[dict[str, str | float]]:
    """Names still held at the end whose tape ended: carried at their last price, because no
    final return says what became of them."""
    return [
        {"entity": held.symbol, "last_open_session": last, "weight": held.weight}
        for held in run.result.book.holdings
        if (last := max(tape.opens[held.symbol])) < last_session
    ]


def _unresolved_delistings(
    run: BookRun, tape: OpenTape, paid: Collection[str], spec: StrategySpec
) -> dict[str, Any]:
    """How long the book carried ended names at their last price, refused above the spec's cap.

    A name counts in each period it was held into after its last open on the tape, unless its
    final price was paid. The true return there is unknown, often a large loss, and the book
    books 0. The share is of periods, not of weight: such a name can never be sold, so a small
    weight stays wrong to the end of the run, and a weight share would dilute it below any cap.
    A halt that ends is not counted, even when it ends after the book does."""
    last_open = {entity: max(opens) for entity, opens in tape.opens.items() if opens}
    entities: set[str] = set()
    periods = holding_periods = 0
    max_weight = 0.0
    for period, weights in zip(run.periods[1:], run.result.weights, strict=False):
        carried = {
            entity: weight
            for entity, weight in weights.items()
            if weight and entity not in paid and last_open[entity] < period.period
        }
        entities |= carried.keys()
        periods += bool(carried)
        holding_periods += len(carried)
        max_weight = max(max_weight, math.fsum(map(abs, carried.values())))
    share = periods / len(run.periods)
    if share > spec.max_unresolved_delisting_share:
        raise StrategyError(
            UNRESOLVED_DELISTING_SHARE_EXCEEDED,
            f"{len(entities)} ended names without a usable final return, the first being "
            f"{min(entities)}, were carried at their last price in {periods} of "
            f"{len(run.periods)} periods, above the maximum share "
            f"{spec.max_unresolved_delisting_share:g}",
        )
    return {
        "holdings": len(entities),
        "periods": periods,
        "holding_periods": holding_periods,
        "period_share": share,
        "max_period_share": spec.max_unresolved_delisting_share,
        "max_weight": max_weight,
    }


def bundle_forecasts(directory: str | Path) -> bytes:
    """The forecast files of ``directory`` as one file: a line for each, in name order, with its
    name, its sha256 and its text. The same files always give the same bytes."""
    return bundle_files({path.name: path.read_bytes() for path in Path(directory).iterdir()})


def split_forecasts(bundle: bytes) -> dict[str, bytes]:
    """The forecast files of a bundle by name, byte for byte as they were written."""
    files: dict[str, bytes] = {}
    for line in bundle.splitlines():
        item = json.loads(line)
        content = item["content"].encode("utf-8")
        if item["name"] in files or sha256(content).hexdigest() != item["sha256"]:
            raise StrategyError(
                OUTPUT_DIGEST_MISMATCH, f"{item['name']} is not the file that was bundled"
            )
        files[item["name"]] = content
    return files


def _refuse_existing(outputs: Path) -> None:
    for name in (*OUTPUT_FILES, RISK_CONTROLS_FILE, SETTINGS_FILE, FORECASTS_FILE):
        if (outputs / name).exists():
            raise StrategyError(OUTPUTS_EXIST, f"{outputs / name} is already written")


def _envelope_inputs(
    table: FeatureTable, panel: Panel, decisions: tuple[str, ...]
) -> dict[str, dict[str, Any]]:
    """What the envelope observes at each decision: the universe then, and inputs 0 sessions old.
    A session without closes and a forecast of another time are refused before this."""
    sessions = {fixed_utc(panel.decision_time(session)): session for session in decisions}
    members: dict[str, set[str]] = {session: set() for session in decisions}
    # Every universe member is in exactly one of the table's three lists.
    for row in table.rows:
        if row.as_of in sessions:
            members[sessions[row.as_of]].add(row.instrument)
    for item in (*table.insufficient_history, *table.refused):
        if item.session in members:
            members[item.session].add(item.entity)
    return {
        session: {"universe": names, "input_age_sessions": 0} for session, names in members.items()
    }


def _fit_forecasts(
    table: FeatureTable, panel: Panel, decisions: tuple[str, ...], spec: StrategySpec
) -> tuple[tuple[SessionForecast, ...], bytes]:
    """The run's own walk-forward, and its files as one bundle."""
    with tempfile.TemporaryDirectory() as scratch:
        forecasts = walk_forward(
            table.rows,
            {session: panel.decision_time(session) for session in decisions},
            scratch,
            target=spec.target,
            horizon=spec.horizon,
            model=spec.model_kind,
            synthetic=spec.synthetic,
        )
        return forecasts, bundle_forecasts(scratch)


def run_strategy(
    spec: RunSettings | StrategySpec | Mapping[str, Any] | str | Path,
    inputs_dir: str | Path,
    outputs_dir: str | Path,
) -> StrategyRun:
    """Run ``spec`` (or the spec file at a path) on ``inputs_dir`` and write ``outputs_dir``."""
    settings = load_run_settings(spec)
    spec = settings.spec
    outputs = Path(outputs_dir)
    _refuse_existing(outputs)
    inputs = read_inputs(spec, inputs_dir)
    panel, finals, decisions = inputs.build.panel, inputs.finals, inputs.decisions

    tape = build_open_tape(panel)
    # A session before this one cannot have a feature row, whatever its names.
    last = panel.index(decisions[-1])
    table = build_feature_table(
        panel, panel.sessions[FEATURE_HISTORY : last + 1], final_returns=finals.returns
    )
    label_counts = _check_label_share(table, spec)
    volume = trailing_volume(panel, decisions)
    adv = volume.adv_usd
    observed = {} if spec.envelope is None else _envelope_inputs(table, panel, decisions)
    markets = {
        session: MarketInputs(
            dollar_volume=volume.dollar_volume[session],
            adv_usd=adv[session],
            **observed.get(session, {}),
        )
        for session in decisions
    }
    final_prices, unmatched = _final_prices(panel, tape, finals)
    config = planner_config(spec)
    # The book ends at the last decision's fill. Opens after it would be unknown sessions to it.
    calendar = panel.sessions[: last + 2]
    held = set(calendar)
    opens = {
        entity: {session: price for session, price in found.items() if session in held}
        for entity, found in tape.opens.items()
    }
    # A name that ends after the calendar has not ended yet as far as the book goes.
    ended = {e: p for e, p in final_prices.items() if max(tape.opens[e]) in held}

    external = inputs.forecasts
    if external is None:
        forecasts, bundle = _fit_forecasts(table, panel, decisions, spec)
    else:
        check_forecast_names(external, table)
        forecasts, bundle = external.forecasts, external.bundle
    try:
        run = run_book(
            calendar,
            forecasts,
            opens,
            markets,
            config,
            book_limits(spec, settings.capital_usd),
            final_prices=ended,
            envelope=spec.envelope,
            guard_limits=spec.guard,
        )
    except ValueError as error:
        raise StrategyError(BOOK_REFUSED, str(error)) from error
    unresolved = _unresolved_delistings(run, tape, ended, spec)
    trials = settings.trials or TrialCount(
        "strategy_trials", "strategy_trials_v1", "strategy", [_own_configuration(spec, external)]
    )
    exclusions: dict[str, Any] = {
        "labels": table.label_exclusions,
        "insufficient_history": table.insufficient_history,
        "refused_features": table.refused,
        "labels_pending": [{"session": session} for session in table.labels_pending],
        "final_returns": finals.exclusions,
        "final_returns_unmatched": unmatched,
        "held_without_final_return": _stuck_holdings(run, tape, calendar[-1]),
        "tape_issues": tape.issues,
    }
    digests = write_returns(
        run,
        spec,
        outputs,
        panel_digest=inputs.build.panel_digest,
        cut_ids=inputs.build.cut_ids,
        trials=trials,
        exclusions=exclusions,
        unresolved_delistings=unresolved,
        risk_controls=risk_controls_record(run.result, spec, settings.capital_usd),
    )
    (outputs / FORECASTS_FILE).write_bytes(bundle)
    corrections = inputs.build.corrections
    recorded = {
        "format": SETTINGS_FORMAT,
        "run_sha256": digests[RUN_FILE],
        "capital_usd": settings.capital_usd,
        "model": _model(spec),
        "enter_top_fraction": ENTER_TOP_FRACTION,
        "warm_up_sessions": WARM_UP_SESSIONS,
        "decision_sessions": {
            "first": decisions[0],
            "last": decisions[-1],
            "count": len(decisions),
        },
        "labels": label_counts,
        "corrections": {
            "rows": corrections.rows,
            "skipped": corrections.skipped,
            "skipped_symbols": list(corrections.skipped_symbols),
            "outside_lifecycles": corrections.outside_lifecycles,
            "revisions": corrections.revisions,
            "lifecycles_without_symbol": corrections.lifecycles_without_symbol,
        },
        "synthetic": spec.synthetic,
    }
    if panel.security_types is not None:
        recorded["universe"] = _security_type_record(panel, decisions)
    if external is not None:
        recorded["forecast_source"] = external.summary()
    text = json.dumps(recorded, sort_keys=True, separators=(",", ":"), allow_nan=False)
    (outputs / SETTINGS_FILE).write_text(text, "utf-8")
    return StrategyRun(run, decisions, digests)


# -- checking what was written -------------------------------------------------------------


def verify_outputs(outputs_dir: str | Path, spec: StrategySpec | None = None) -> dict[str, str]:
    """The digests of a finished run's files, refused unless they are the ones ``run.json``
    names (and, given ``spec``, unless the run was of that spec and has a risk-control record
    exactly when the spec sets a control). ``run.json`` itself has no
    digest inside the directory: compare the one returned here with the one the run printed."""
    root = Path(outputs_dir)
    run = _read_json(root / RUN_FILE)
    named = run.get("outputs") if isinstance(run, dict) else None
    if not isinstance(named, dict) or run.get("format") != RUN_FORMAT:
        raise StrategyError(OUTPUT_DIGEST_MISMATCH, f"{root / RUN_FILE} is not a {RUN_FORMAT}")
    # Only a run with risk controls names their record; one it does not name is not its own.
    has_record = RISK_CONTROLS_FILE in named or (root / RISK_CONTROLS_FILE).exists()
    names = (*OUTPUT_FILES, RISK_CONTROLS_FILE) if has_record else OUTPUT_FILES
    if set(named) != set(names) - {RUN_FILE}:
        raise StrategyError(OUTPUT_DIGEST_MISMATCH, f"{RUN_FILE} does not name the output files")
    found: dict[str, str] = {}
    for name in names:
        try:
            found[name] = sha256((root / name).read_bytes()).hexdigest()
        except OSError as error:
            raise StrategyError(OUTPUT_DIGEST_MISMATCH, f"{name} could not be read") from error
        if name != RUN_FILE and found[name] != named[name]:
            raise StrategyError(OUTPUT_DIGEST_MISMATCH, f"{name} is not the file the run wrote")
    if spec is not None and run.get("spec_digest") != strategy_spec_digest(spec):
        raise StrategyError(OUTPUT_DIGEST_MISMATCH, "the run was of another spec")
    # Without a spec, a record removed together with its entry in run.json cannot be noticed.
    if spec is not None and has_record != spec.has_risk_controls:
        wanted = "needs" if spec.has_risk_controls else "has no"
        raise StrategyError(
            OUTPUT_DIGEST_MISMATCH, f"a run of this spec {wanted} {RISK_CONTROLS_FILE}"
        )
    return found
