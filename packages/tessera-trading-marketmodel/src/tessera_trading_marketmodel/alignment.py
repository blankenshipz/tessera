"""Panel tokens and labels as one session-by-stock grid that every reader takes the same way.

A batch is ``values[session][stock][field]`` with ``mask[session][stock]``. Sessions are in
calendar order, stocks sorted by name and fields in ``TOKEN_FIELDS`` order, so the order in which
rows arrive cannot matter. It holds plain tuples; the workload turns them into tensors.

Nothing is filled in. A stock that lacks any token on a session is not present on it: its mask is
false, its values are zeros that no reader may use, and ``incomplete`` lists it.

Refused rather than repaired: a field that is not a declared token, such as a price level; a
session that is missing, repeated, out of order or skipped; and any token or label that was not
yet known at ``as_of``.

A batch from a panel carries the panel's admission, and :func:`check_batch` refuses one without.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from typing import Any

from tessera_trading_panel import (
    TOKEN_FIELDS,
    FinalReturn,
    MultiLabelSet,
    Panel,
    build_batch,
    build_multi_labels,
    build_single_date,
    token_definition_digest,
)

from ._common import (
    SYNTHETIC,
    MarketModelRefused,
    check_day,
    digest,
    finite,
    parse_utc,
    peer_refusals,
    utc_text,
)
from .admission import Admission, admit_panel, check_admission
from .spec import HORIZONS

BATCH_VERSION = "tessera-trading-marketmodel-batch-v1"
TARGETS_VERSION = "tessera-trading-marketmodel-targets-v1"
#: What a feature row holds besides tokens. ``weight`` is the universe's, and is not a model input.
ROW_FIELDS = frozenset(
    "session entity decision_time known_at weight events_unsettled refusals data_label".split()
)

Rows = Sequence[Mapping[str, Any]]
Grid = tuple[tuple[float, ...], ...]
Mask = tuple[tuple[bool, ...], ...]


@dataclass(frozen=True)
class TokenBatch:
    """Build one with :func:`align_tokens`, which checks everything it states. ``admission`` is
    None for rows that came without an admitted panel; no model trains on such a batch."""

    sessions: tuple[str, ...]
    entities: tuple[str, ...]
    values: tuple[Grid, ...]
    mask: Mask
    decision_times: tuple[datetime | None, ...]  # None for a session without rows
    incomplete: tuple[tuple[str, str], ...]  # (session, entity) pairs that lack a token
    as_of: datetime
    data_label: str | None
    token_digest: str
    fields: tuple[str, ...] = TOKEN_FIELDS
    admission: Admission | None = None
    _aligned: bool = field(default=False, init=False, repr=False, compare=False)

    @property
    def shape(self) -> tuple[int, int, int]:
        return len(self.sessions), len(self.entities), len(self.fields)

    @cached_property
    def session_index(self) -> dict[str, int]:
        return {session: index for index, session in enumerate(self.sessions)}

    @cached_property
    def entity_index(self) -> dict[str, int]:
        return {entity: index for index, entity in enumerate(self.entities)}

    def to_json(self) -> dict[str, Any]:
        return {
            "version": BATCH_VERSION,
            "as_of": utc_text(self.as_of),
            "data_label": self.data_label,
            "token_digest": self.token_digest,
            "fields": list(self.fields),
            "sessions": list(self.sessions),
            "entities": list(self.entities),
            "decision_times": [
                None if moment is None else utc_text(moment) for moment in self.decision_times
            ],
            "values": [[list(row) for row in day] for day in self.values],
            "mask": [list(day) for day in self.mask],
            "incomplete": [list(pair) for pair in self.incomplete],
        }

    @property
    def digest(self) -> str:
        return digest(self.to_json())


@dataclass(frozen=True)
class TargetBatch:
    """Labels on the grid of a :class:`TokenBatch`, by horizon. ``mask`` is true where a stock has
    both all its tokens and a label. ``not_matured`` lists the sessions without labels yet.
    ``admission`` is the batch's."""

    sessions: tuple[str, ...]
    entities: tuple[str, ...]
    values: Mapping[int, Grid]
    mask: Mapping[int, Mask]
    not_matured: Mapping[int, tuple[str, ...]]
    as_of: datetime
    admission: Admission | None = None
    _aligned: bool = field(default=False, init=False, repr=False, compare=False)

    def count(self, horizon: int) -> int:
        return sum(sum(day) for day in self.mask[horizon])

    def to_json(self) -> dict[str, Any]:
        return {
            "version": TARGETS_VERSION,
            "as_of": utc_text(self.as_of),
            "sessions": list(self.sessions),
            "entities": list(self.entities),
            "horizons": {
                str(horizon): {
                    "values": [list(day) for day in self.values[horizon]],
                    "mask": [list(day) for day in self.mask[horizon]],
                    "not_matured": list(self.not_matured[horizon]),
                }
                for horizon in sorted(self.values)
            },
        }

    @property
    def digest(self) -> str:
        return digest(self.to_json())


# -- admission -------------------------------------------------------------------------------


def _mark_aligned(batch: TokenBatch | TargetBatch) -> None:
    """``dataclasses.replace`` does not keep the mark, so an edited batch is refused."""
    object.__setattr__(batch, "_aligned", True)


def check_batch(batch: TokenBatch, targets: TargetBatch | None = None) -> Admission:
    """The admission of a synthetic batch, and of the ``targets`` made for it.

    Refuses a batch without a valid admission, one with another data label, and one that was
    built by hand or edited after it was aligned."""
    if not isinstance(batch, TokenBatch):
        raise MarketModelRefused("batch_invalid", f"{type(batch).__name__} is not a TokenBatch")
    admission = check_admission(batch.admission)
    if batch.data_label != SYNTHETIC:
        raise MarketModelRefused("data_label_mixed", "the batch is not labelled synthetic")
    if not batch._aligned:
        raise MarketModelRefused("batch_invalid", "the batch did not come from align_tokens")
    if targets is not None:
        if not isinstance(targets, TargetBatch) or not targets._aligned:
            raise MarketModelRefused("batch_invalid", "the targets did not come from align_targets")
        if check_admission(targets.admission) != admission:
            raise MarketModelRefused("admission_required", "the targets are of another panel")
    return admission


# -- tokens ----------------------------------------------------------------------------------


def check_sessions(
    sessions: Iterable[str], calendar: Sequence[str] | None = None
) -> tuple[str, ...]:
    """The sessions, if they are in order and each given once. With a ``calendar`` they must also
    be a run of it without a gap: a skipped session would shift every lag behind it."""
    chosen = tuple(sessions)
    if not chosen:
        raise MarketModelRefused("session_missing", "no sessions")
    with peer_refusals():
        for session in chosen:
            check_day(session)
    if any(after <= before for before, after in zip(chosen, chosen[1:], strict=False)):
        raise MarketModelRefused(
            "session_misaligned", "sessions must be in calendar order, each once"
        )
    if calendar is not None:
        days = tuple(calendar)
        if chosen[0] not in days:
            raise MarketModelRefused("session_misaligned", f"{chosen[0]} is not in the calendar")
        start = days.index(chosen[0])
        if days[start : start + len(chosen)] != chosen:
            raise MarketModelRefused(
                "session_misaligned", "the sessions skip or add a day of the calendar"
            )
    return chosen


def _check_row(row: Mapping[str, Any], session: str, cut: datetime) -> datetime:
    """The row's decision time, if everything in it may be read at ``cut``."""
    unknown = sorted(str(name) for name in set(row) - ROW_FIELDS - set(TOKEN_FIELDS))
    if unknown:
        raise MarketModelRefused(
            "token_not_invariant",
            f"{', '.join(unknown)}: only the ratios and ranks {', '.join(TOKEN_FIELDS)} are read, "
            "never a price level",
        )
    entity = row.get("entity")
    if not isinstance(entity, str) or not entity:
        raise MarketModelRefused("row_invalid", f"{session}: a row has no entity")
    if row.get("session") != session:
        raise MarketModelRefused(
            "session_misaligned", f"{entity}: a row of {row.get('session')} is under {session}"
        )
    if "decision_time" not in row:
        raise MarketModelRefused("row_invalid", f"{entity} {session} has no decision_time")
    decided = parse_utc(row["decision_time"], "decision_time")
    known = parse_utc(row.get("known_at", decided), "known_at")
    if known > decided:
        raise MarketModelRefused(
            "token_lookahead", f"{entity} {session} was known only after its decision time"
        )
    if decided > cut:
        raise MarketModelRefused(
            "token_lookahead", f"{session} is decided at {utc_text(decided)}, after as_of"
        )
    return decided


def align_tokens(
    rows: Mapping[str, Rows],
    sessions: Iterable[str],
    *,
    as_of: str | datetime,
    calendar: Sequence[str] | None = None,
    token_digest: str | None = None,
    admission: Admission | None = None,
) -> TokenBatch:
    """Feature rows, as ``build_batch`` or ``build_single_date`` give them, on one grid.

    ``rows`` must hold exactly ``sessions``; one without stocks is an empty list, not left out.
    ``token_digest`` states which token definitions the rows were built with, and any other than
    the installed ones is refused. ``admission`` is that of the panel the rows were built from;
    rows without the synthetic label are refused under it. Without one the batch can be looked
    at, but neither trained on nor given labels."""
    if admission is not None:
        check_admission(admission)
    installed = token_definition_digest()
    if token_digest not in (None, installed):
        raise MarketModelRefused("token_digest_mismatch", f"the installed tokens are {installed}")
    chosen = check_sessions(sessions, calendar)
    missing, extra = sorted(set(chosen) - set(rows)), sorted(set(rows) - set(chosen))
    if missing:
        raise MarketModelRefused("session_missing", f"no rows were given for {', '.join(missing)}")
    if extra:
        raise MarketModelRefused("session_misaligned", f"not asked for: {', '.join(extra)}")

    found: list[dict[str, tuple[float, ...] | None]] = []
    times: list[datetime | None] = []
    labels: set[str | None] = set()
    with peer_refusals():
        cut = parse_utc(as_of, "as_of")
        for session in chosen:
            day: dict[str, tuple[float, ...] | None] = {}
            decided: set[datetime] = set()
            for row in rows[session]:
                decided.add(_check_row(row, session, cut))
                entity = row["entity"]
                if entity in day:
                    raise MarketModelRefused("row_repeated", f"{entity} is on {session} twice")
                held = {
                    name: finite(row[name], f"{entity} {name} {session}")
                    for name in TOKEN_FIELDS
                    if name in row
                }
                complete = len(held) == len(TOKEN_FIELDS)
                day[entity] = tuple(held[name] for name in TOKEN_FIELDS) if complete else None
                labels.add(row.get("data_label"))
            if len(decided) > 1:
                raise MarketModelRefused(
                    "session_misaligned", f"the rows of {session} have different decision times"
                )
            found.append(day)
            times.append(next(iter(decided), None))
    known_times = [moment for moment in times if moment is not None]
    if any(b <= a for a, b in zip(known_times, known_times[1:], strict=False)):
        raise MarketModelRefused("session_misaligned", "decision times do not increase")
    if len(labels) > 1:
        raise MarketModelRefused("data_label_mixed", "the rows carry different data labels")
    if admission is not None:
        if labels - {admission.data_label}:
            raise MarketModelRefused("data_label_mixed", "the rows are not of the admitted panel")
        labels = {admission.data_label}  # also when there is no row to say so

    entities = tuple(sorted({entity for day in found for entity in day}))
    blank = (0.0,) * len(TOKEN_FIELDS)
    batch = TokenBatch(
        sessions=chosen,
        entities=entities,
        values=tuple(tuple(day.get(entity) or blank for entity in entities) for day in found),
        mask=tuple(tuple(day.get(entity) is not None for entity in entities) for day in found),
        decision_times=tuple(times),
        incomplete=tuple(
            (session, entity)
            for session, day in zip(chosen, found, strict=True)
            for entity in sorted(day)
            if day[entity] is None
        ),
        as_of=cut,
        data_label=next(iter(labels), None),
        token_digest=installed,
        admission=admission,
    )
    _mark_aligned(batch)
    return batch


def align_day(
    session: str,
    rows: Rows,
    *,
    as_of: str | datetime | None = None,
    admission: Admission | None = None,
) -> TokenBatch:
    """One served session, read at ``as_of``; rows decided after it are refused.

    Without ``as_of`` the cut is the decision time the rows themselves state, which cannot show
    that they came too early: that then rests on the point-in-time view they were built from. A
    day without rows has nothing to cut."""
    if as_of is None:
        if rows and "decision_time" not in rows[0]:
            raise MarketModelRefused("row_invalid", f"{session}: a row has no decision_time")
        as_of = rows[0]["decision_time"] if rows else f"{session}T00:00:00Z"
    return align_tokens({session: rows}, (session,), as_of=as_of, admission=admission)


def token_batch(
    panel: Panel, sessions: Iterable[str] | None = None, *, as_of: str | datetime | None = None
) -> TokenBatch:
    """The batch of an admitted panel's ``sessions`` (default: all), read at ``as_of`` (default:
    its cut). The panel passes the data gate first, so real data gives no batch."""
    admission = admit_panel(panel, purpose="training")
    chosen = check_sessions(panel.sessions if sessions is None else sessions, panel.sessions)
    with peer_refusals():
        rows = build_batch(panel, chosen)
    return align_tokens(
        rows,
        chosen,
        as_of=panel.as_of if as_of is None else as_of,
        calendar=panel.sessions,
        admission=admission,
    )


def day_batch(panel: Panel, session: str) -> TokenBatch:
    """One session of an admitted panel, built as a serving path would build it."""
    admission = admit_panel(panel, purpose="evaluation")
    with peer_refusals():
        rows = build_single_date(panel, session)
    return align_day(session, rows, admission=admission)


# -- labels ----------------------------------------------------------------------------------


def align_targets(
    batch: TokenBatch,
    labels: Mapping[int, Mapping[str, MultiLabelSet]],
    *,
    calendar: Sequence[str],
    as_of: str | datetime | None = None,
    not_matured: Mapping[int, Iterable[str]] | None = None,
) -> TargetBatch:
    """Labels for both horizons on the grid of ``batch``, which must pass :func:`check_batch`.

    Every session needs a label set, or must be named in ``not_matured``: one that is simply
    absent is refused. ``as_of`` (default: the batch's) may not be before the batch's. A label
    counts from its ``available_at``, and one after ``as_of`` is refused."""
    admission = check_batch(batch)
    if set(labels) != set(HORIZONS):
        raise MarketModelRefused(
            "horizon_unsupported", f"labels are needed for exactly {list(HORIZONS)} sessions"
        )
    with peer_refusals():
        cut = batch.as_of if as_of is None else parse_utc(as_of, "as_of")
    if cut < batch.as_of:
        raise MarketModelRefused("token_lookahead", "the tokens were read after the labels' as_of")
    days = tuple(calendar)
    check_sessions(batch.sessions, days)
    position = {day: index for index, day in enumerate(days)}
    waiting = {h: tuple(sorted((not_matured or {}).get(h, ()))) for h in HORIZONS}

    values: dict[int, Grid] = {}
    masks: dict[int, Mask] = {}
    for horizon in HORIZONS:
        given = labels[horizon]
        if set(given) & set(waiting[horizon]):
            raise MarketModelRefused("label_misaligned", "a session is both labelled and waiting")
        stated = set(given) | set(waiting[horizon])
        absent = sorted(set(batch.sessions) - stated)
        if absent:
            raise MarketModelRefused(
                "label_session_missing", f"no {horizon}-session labels for {', '.join(absent)}"
            )
        if stated - set(batch.sessions):
            raise MarketModelRefused("label_misaligned", "a labelled session is not in the batch")
        grid = [[0.0] * len(batch.entities) for _ in batch.sessions]
        mask = [[False] * len(batch.entities) for _ in batch.sessions]
        for session, item in given.items():
            if item.session != session or item.horizon != horizon:
                raise MarketModelRefused(
                    "label_misaligned", f"{session} holds {item.horizon}-session {item.session}"
                )
            row = batch.session_index[session]
            seen: set[str] = set()
            for label in item.labels:
                name = f"{label.entity} {session}"
                exit_ = position.get(label.exit_session)
                if (label.session, label.horizon) != (session, horizon) or (
                    exit_ != position[session] + 1 + horizon
                ):
                    raise MarketModelRefused(
                        "label_misaligned", f"{name} is not a {horizon}-session label here"
                    )
                if label.available_at > cut:
                    raise MarketModelRefused(
                        "label_lookahead",
                        f"{name} matures at {utc_text(label.available_at)}, after as_of",
                    )
                if label.data_label != batch.data_label:
                    raise MarketModelRefused("data_label_mixed", f"{name} has another data label")
                column = batch.entity_index.get(label.entity)
                if column is None or label.entity in seen:
                    raise MarketModelRefused("label_misaligned", f"{name} is unknown or repeated")
                seen.add(label.entity)
                with peer_refusals():
                    grid[row][column] = finite(label.value, name)
                if batch.mask[row][column]:
                    mask[row][column] = True
                else:
                    grid[row][column] = 0.0
        values[horizon] = tuple(map(tuple, grid))
        masks[horizon] = tuple(map(tuple, mask))
    targets = TargetBatch(batch.sessions, batch.entities, values, masks, waiting, cut, admission)
    _mark_aligned(targets)
    return targets


def training_batch(
    panel: Panel,
    sessions: Iterable[str] | None = None,
    *,
    as_of: str | datetime | None = None,
    final_returns: Iterable[FinalReturn] = (),
) -> tuple[TokenBatch, TargetBatch]:
    """Tokens and both horizons' labels of an admitted panel, all known by ``as_of``.

    :func:`token_batch` passes the panel through the data gate before anything is read.
    Sessions whose labels have not matured stay in the batch without labels and are listed."""
    batch = token_batch(panel, sessions, as_of=as_of)
    finals = tuple(final_returns)
    labels: dict[int, dict[str, MultiLabelSet]] = {horizon: {} for horizon in HORIZONS}
    waiting: dict[int, list[str]] = {horizon: [] for horizon in HORIZONS}
    for horizon in HORIZONS:
        for session in batch.sessions:
            # Asked first: before its window closes, even which stocks are excluded is unknown.
            closes = panel.index(session) + 1 + horizon
            if closes >= len(panel.stamps) or panel.stamps[closes].decision_time > batch.as_of:
                waiting[horizon].append(session)
                continue
            try:
                with peer_refusals():
                    found = build_multi_labels(panel, session, horizon, final_returns=finals)
            except MarketModelRefused as error:
                if error.reason != "label_events_unsettled":
                    raise
                waiting[horizon].append(session)
                continue
            if any(label.available_at > batch.as_of for label in found.labels):
                waiting[horizon].append(session)
            else:
                labels[horizon][session] = found
    targets = align_targets(batch, labels, calendar=panel.sessions, not_matured=waiting)
    return batch, targets
