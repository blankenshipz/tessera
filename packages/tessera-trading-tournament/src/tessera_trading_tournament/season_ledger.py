"""The season ledger: one append-only, hash-chained SQLite file per paper season.

``<data_root>/tournament/<season_id>/ledger.sqlite`` is owned by this package and versioned with
``PRAGMA user_version``; it needs no control schema. Every row of the seven tables carries one
season-wide sequence number and a SHA-256 over the previous row's hash and its own canonical
JSON, so :meth:`SeasonLedger.verify_chain` finds an edited, removed or reordered row. A chain
cannot show that its newest rows were cut off, so record ``head()`` elsewhere and pass it back
as ``expected_head``.

All times come from the ledger's own clock. No method accepts a time for an event it records.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tessera_trading_tournament.commitments import ForecastFormat
from tessera_trading_tournament.daily_scores import OutcomeCheck, season_outcome_check
from tessera_trading_tournament.gate_card import GateCard
from tessera_trading_tournament.records import (
    TournamentRefused,
    canonical_json,
    check_day,
    check_digest,
    check_names,
    check_time,
    digest_of,
    labelled,
    omit_unset,
    sha256_hex,
    utc_text,
)

SCHEMA_VERSION = 1
GENESIS = "0" * 64
_SEASON_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

# table -> (key columns copied from the payload, unique keys, whether raw bytes are kept)
_TABLES: dict[str, tuple[tuple[str, ...], tuple[tuple[str, ...], ...], bool]] = {
    "seasons": (("event",), (("event",),), False),
    "contestants": (("contestant_id",), (("contestant_id",),), False),
    "commitments": (
        ("contestant_id", "trading_date", "status"),
        (("contestant_id", "trading_date"),),
        True,
    ),
    "outcomes": (("trading_date",), (("trading_date",),), True),
    "daily_scores": (
        ("contestant_id", "trading_date"),
        (("contestant_id", "trading_date"),),
        False,
    ),
    "void_days": (("trading_date",), (("trading_date",),), False),
    "interventions": (("kind", "contestant_id", "trading_date"), (), False),
}
TABLES = tuple(_TABLES)


def _schema() -> Iterator[str]:
    for table, (columns, unique, content) in _TABLES.items():
        lines = ["seq INTEGER PRIMARY KEY", "recorded_at TEXT NOT NULL"]
        optional = table == "interventions"
        lines += [f"{c} TEXT" + ("" if optional and c != "kind" else " NOT NULL") for c in columns]
        lines += ["payload_json TEXT NOT NULL", *(["content BLOB"] if content else [])]
        lines += ["prev_hash TEXT NOT NULL", "entry_hash TEXT NOT NULL UNIQUE"]
        lines += [f"UNIQUE ({', '.join(key)})" for key in unique]
        yield f"CREATE TABLE {table} ({', '.join(lines)})"
        for verb in ("UPDATE", "DELETE"):
            yield (
                f"CREATE TRIGGER {table}_no_{verb.lower()} BEFORE {verb} ON {table} "
                f"BEGIN SELECT RAISE(ABORT, 'the season ledger is append-only'); END"
            )
        # INSERT OR REPLACE deletes the old row without firing a delete trigger.
        clashes = ["seq = NEW.seq", "entry_hash = NEW.entry_hash"]
        clashes += ["(" + " AND ".join(f"{c} = NEW.{c}" for c in key) + ")" for key in unique]
        yield (
            f"CREATE TRIGGER {table}_no_replace BEFORE INSERT ON {table} "
            f"WHEN EXISTS (SELECT 1 FROM {table} WHERE {' OR '.join(clashes)}) "
            f"BEGIN SELECT RAISE(ABORT, 'the season ledger is append-only'); END"
        )
    for table, other, why in (
        ("void_days", "daily_scores", "a scored day cannot be voided"),
        ("daily_scores", "void_days", "a voided day cannot be scored"),
    ):
        yield (
            f"CREATE TRIGGER {table}_order BEFORE INSERT ON {table} "
            f"WHEN EXISTS (SELECT 1 FROM {other} WHERE trading_date = NEW.trading_date) "
            f"BEGIN SELECT RAISE(ABORT, '{why}'); END"
        )


def ledger_path(data_root: str | Path, season_id: str) -> Path:
    if not isinstance(season_id, str) or not _SEASON_ID.fullmatch(season_id):
        raise TournamentRefused(
            "season_id_invalid", "use 1 to 64 lowercase letters, digits, '-' or '_'"
        )
    return Path(data_root) / "tournament" / season_id / "ledger.sqlite"


def _entry_hash(prev_hash: str, seq: int, table: str, recorded_at: str, payload: str) -> str:
    entry = {"seq": seq, "table": table, "recorded_at": recorded_at, "payload": payload}
    return sha256_hex((prev_hash + canonical_json(entry)).encode("ascii"))


def _schedule(raw: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """The season's trading days and cutoffs, both strictly increasing."""
    if isinstance(raw, str | bytes | Mapping) or not raw:
        raise TournamentRefused("schedule_invalid", "a schedule lists the season's trading days")
    days = []
    for item in raw:
        if not isinstance(item, Mapping) or set(item) != {"trading_date", "cutoff"}:
            raise TournamentRefused("schedule_invalid", "each day has a trading_date and a cutoff")
        cutoff = check_time(item["cutoff"], "cutoff")
        days.append({"trading_date": check_day(item["trading_date"]), "cutoff": cutoff})
    for earlier, later in zip(days, days[1:], strict=False):
        if any(later[key] <= earlier[key] for key in ("trading_date", "cutoff")):
            raise TournamentRefused("schedule_invalid", "days and cutoffs must both increase")
    return days


class SeasonLedger:
    """One season's record. Open it with :meth:`create` or :meth:`open`."""

    def __init__(self, path: Path, clock: Callable[[], datetime] | None = None) -> None:
        self.path = Path(path)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._connection = sqlite3.connect(self.path, isolation_level=None, timeout=30)
        self._connection.row_factory = sqlite3.Row

    # -- opening -------------------------------------------------------------------------------

    @classmethod
    def create(
        cls,
        data_root: str | Path,
        season_id: str,
        *,
        gate_card: GateCard | None,
        universe: Sequence[str],
        schedule: Sequence[Mapping[str, Any]],
        forecast_format: ForecastFormat | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> SeasonLedger:
        """Register a season before the first cutoff: its gate card is pinned by digest, and
        its universe by the full list of names that coverage is measured on. So is the format
        of its forecast files; without one they are ``rows``."""
        path = ledger_path(data_root, season_id)
        if not isinstance(gate_card, GateCard):
            raise TournamentRefused("gate_card_missing", "a season needs a gate card")
        gate_card.require_pre_registerable()
        members = check_names(universe, "universe")
        season_format = ForecastFormat() if forecast_format is None else forecast_format
        if not isinstance(season_format, ForecastFormat):
            raise TournamentRefused("forecast_format_invalid", "pass a ForecastFormat")
        pinned = season_format.to_dict() if season_format != ForecastFormat() else None
        days = _schedule(schedule)
        now = utc_text((clock or (lambda: datetime.now(UTC)))())
        if now >= days[0]["cutoff"]:
            raise TournamentRefused(
                "gate_card_after_day_one", "the card must be pinned before the first cutoff"
            )
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            path.open("xb").close()
        except FileExistsError:
            raise TournamentRefused("season_exists", f"season {season_id} exists") from None
        ledger = cls(path, clock)
        try:
            with ledger._transaction() as connection:
                for statement in _schema():
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                ledger._append(
                    "seasons",
                    omit_unset(
                        {
                            "event": "registered",
                            "season_id": season_id,
                            "gate_card": gate_card.to_dict(),
                            "gate_card_digest": gate_card.digest,
                            "universe": list(members),
                            "schedule": days,
                            "forecast_format": pinned,
                        },
                        "forecast_format",
                    ),
                )
        except BaseException:
            ledger.close()
            path.unlink(missing_ok=True)  # this call created it, and nothing was committed
            raise
        return ledger

    @classmethod
    def open(
        cls,
        data_root: str | Path,
        season_id: str,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> SeasonLedger:
        path = ledger_path(data_root, season_id)
        if not path.is_file():
            raise TournamentRefused("season_not_found", f"season {season_id} has no ledger")
        ledger = cls(path, clock)
        version = ledger._connection.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            ledger.close()
            raise TournamentRefused(
                "ledger_version_unsupported", f"ledger version {version}, expected {SCHEMA_VERSION}"
            )
        return ledger

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> SeasonLedger:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- writing -------------------------------------------------------------------------------

    def now(self) -> str:
        return utc_text(self._clock())

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield self._connection
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        self._connection.execute("COMMIT")

    def _last(self) -> sqlite3.Row | None:
        union = " UNION ALL ".join(f"SELECT seq, entry_hash, recorded_at FROM {t}" for t in TABLES)
        return self._connection.execute(f"{union} ORDER BY seq DESC LIMIT 1").fetchone()

    def _append(
        self, table: str, payload: Mapping[str, Any], content: bytes | None = None
    ) -> dict[str, Any]:
        """Add one row inside the caller's transaction."""
        columns, _unique, keeps_content = _TABLES[table]
        last = self._last()
        seq, prev = (1, GENESIS) if last is None else (last["seq"] + 1, last["entry_hash"])
        now = self.now()
        if last is not None and now < last["recorded_at"]:
            raise TournamentRefused(
                "clock_went_backwards", f"the clock reads {now}, before the last recorded row"
            )
        text = canonical_json(payload)
        row = {
            "seq": seq,
            "recorded_at": now,
            **{column: payload.get(column) for column in columns},
            "payload_json": text,
            **({"content": content} if keeps_content else {}),
            "prev_hash": prev,
            "entry_hash": _entry_hash(prev, seq, table, now, text),
        }
        try:
            self._connection.execute(
                f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                tuple(row.values()),
            )
        except sqlite3.IntegrityError as error:
            raise TournamentRefused("ledger_refused", str(error)) from None
        return {**json.loads(text), "seq": seq, "recorded_at": now, "entry_hash": row["entry_hash"]}

    def _require(self, *, started: bool = True) -> None:
        if started and not self.started:
            raise TournamentRefused("season_not_started", "the season has not been started")

    def _day(self, trading_date: str) -> dict[str, str]:
        check_day(trading_date)
        for day in self.schedule:
            if day["trading_date"] == trading_date:
                return day
        raise TournamentRefused("not_a_season_day", f"{trading_date} is not in the schedule")

    def start(self, gate_card: GateCard | None) -> dict[str, Any]:
        """Start the season under the pinned card, before the first cutoff."""
        self.check_card(gate_card)
        with self._transaction():
            if self.started:
                raise TournamentRefused("season_already_started", "the season has started")
            if self.now() >= self.schedule[0]["cutoff"]:
                raise TournamentRefused(
                    "season_start_after_day_one", "a season starts before its first cutoff"
                )
            return labelled(
                self._append(
                    "seasons", {"event": "started", "gate_card_digest": self.gate_card_digest}
                )
            )

    def add_contestant(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        with self._transaction():
            if self.rows("contestants", contestant_id=payload["contestant_id"]):
                raise TournamentRefused(
                    "contestant_exists", "these exact settings are already a contestant"
                )
            return labelled(self._append("contestants", payload))

    def add_commitment(
        self,
        contestant_id: str,
        trading_date: str,
        content: bytes,
        universe: Sequence[str],
        prepare: Callable[[], Mapping[str, Any]],
        *,
        record_missed: bool = True,
    ) -> dict[str, Any]:
        """Record one file. The lateness test and the recorded time use this ledger's clock.

        A ``universe`` other than the season's pinned one is refused, whoever commits first.
        ``prepare`` validates the file and returns its row fields. A late file is recorded as
        ``missed_cutoff`` without being validated or kept, or, with ``record_missed`` false,
        refused with that code and no row."""
        members = check_names(universe, "universe")
        with self._transaction():
            self._require()
            self.contestant(contestant_id)
            day = self._day(trading_date)
            if members != self.universe:
                raise TournamentRefused(
                    "universe_mismatch", "the names are not the universe pinned for this season"
                )
            if self.rows("commitments", contestant_id=contestant_id, trading_date=trading_date):
                raise TournamentRefused(
                    "already_committed", f"{trading_date} already has a record for this contestant"
                )
            payload = {
                "contestant_id": contestant_id,
                "trading_date": trading_date,
                "cutoff": day["cutoff"],
                "sha256": sha256_hex(content),
            }
            if self.now() >= day["cutoff"]:
                if not record_missed:
                    raise TournamentRefused("missed_cutoff", f"the cutoff was {day['cutoff']}")
                return labelled(self._append("commitments", {**payload, "status": "missed_cutoff"}))
            fields = {
                **prepare(),
                "universe_count": len(members),
                "universe_digest": digest_of(members),
            }
            row = self._append("commitments", {**payload, **fields, "status": "committed"}, content)
            if row["recorded_at"] >= day["cutoff"]:  # validation ran past the cutoff
                raise TournamentRefused("missed_cutoff", "the cutoff passed during validation")
            return labelled(row)

    def add_outcome(
        self,
        trading_date: str,
        content: bytes,
        *,
        check: OutcomeCheck | None = None,
    ) -> dict[str, Any]:
        """Record a day's realised outcomes, after its cutoff.

        ``check`` takes the bytes and the pinned universe and raises ``ValueError`` when they
        cannot be scored. A refused file leaves no row, so the right one can still be recorded.
        The season's format gives the check. Pass another only with a scorer that reads another
        format."""
        if not isinstance(content, bytes) or not content:
            raise TournamentRefused("outcome_invalid", "outcomes are non-empty bytes")
        with self._transaction():
            self._require()
            now, cutoff = self.now(), self._day(trading_date)["cutoff"]
            if now < cutoff:
                raise TournamentRefused(
                    "outcome_before_cutoff", "outcomes cannot be recorded before the cutoff"
                )
            if self.rows("outcomes", trading_date=trading_date):
                raise TournamentRefused("outcome_exists", f"{trading_date} has outcomes")
            if check is None:
                entries = self.rows("commitments", trading_date=trading_date, status="committed")
                as_ofs = {entry["as_of"] for entry in entries if "as_of" in entry}
                check = season_outcome_check(
                    self.forecast_format, cutoff=cutoff, now=now, as_ofs=as_ofs
                )
            try:
                check(content, self.universe)
            except ValueError as error:
                raise TournamentRefused("outcome_invalid", str(error)) from error
            payload = {"trading_date": trading_date, "sha256": sha256_hex(content)}
            return labelled(self._append("outcomes", payload, content))

    def add_daily_scores(
        self, trading_date: str, scores: Mapping[str, float], *, scorer: str
    ) -> list[dict[str, Any]]:
        """Record one day's statistics for every scored contestant in one transaction."""
        with self._transaction():
            self._require()
            self._day(trading_date)
            if self.rows("void_days", trading_date=trading_date):
                raise TournamentRefused("day_is_void", f"{trading_date} was voided")
            outcome = self.rows("outcomes", trading_date=trading_date)
            if not outcome:
                raise TournamentRefused("outcome_missing", f"{trading_date} has no outcomes")
            if self.rows("daily_scores", trading_date=trading_date):
                raise TournamentRefused("day_already_scored", f"{trading_date} is scored")
            if not scores:
                raise TournamentRefused("no_valid_entry", "no contestant can be scored")
            found = []
            for contestant_id, value in sorted(scores.items()):
                entry = self.rows(
                    "commitments",
                    contestant_id=contestant_id,
                    trading_date=trading_date,
                    status="committed",
                )
                if not entry:
                    raise TournamentRefused(
                        "no_valid_entry", f"{contestant_id} has no entry for {trading_date}"
                    )
                payload = {
                    "contestant_id": contestant_id,
                    "trading_date": trading_date,
                    "statistic": self.gate_card.daily_statistic,
                    "scorer": scorer,
                    "value": value,
                    "commitment_sha256": entry[0]["sha256"],
                    "outcome_sha256": outcome[0]["sha256"],
                }
                found.append(labelled(self._append("daily_scores", payload)))
            return found

    def add_void_day(self, trading_date: str, checks: Sequence[Mapping[str, Any]]) -> dict:
        with self._transaction():
            self._require()
            self._day(trading_date)
            if self.rows("daily_scores", trading_date=trading_date):
                raise TournamentRefused(
                    "void_after_scores", f"{trading_date} is already scored and cannot be voided"
                )
            if self.rows("void_days", trading_date=trading_date):
                raise TournamentRefused("day_is_void", f"{trading_date} was voided")
            payload = {"trading_date": trading_date, "checks": [dict(c) for c in checks]}
            return labelled(self._append("void_days", payload))

    def add_intervention(
        self,
        kind: str,
        body: Mapping[str, Any],
        *,
        check: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Record an intervention. ``check`` runs inside the transaction and may refuse."""
        with self._transaction():
            self._require()
            if check is not None:
                check()
            return labelled(self._append("interventions", {**body, "kind": kind}))

    # -- reading -------------------------------------------------------------------------------

    def rows(self, table: str, **where: str) -> list[dict[str, Any]]:
        """A table's payloads in recorded order, each with its sequence number and time."""
        columns = _TABLES[table][0]
        if set(where) - set(columns):
            raise ValueError(f"{table} has key columns {columns}")
        clause = " AND ".join(f"{column} = ?" for column in where) or "1"
        found = self._connection.execute(
            f"SELECT seq, recorded_at, payload_json FROM {table} WHERE {clause} ORDER BY seq",
            tuple(where.values()),
        )
        return [
            {**json.loads(r["payload_json"]), "seq": r["seq"], "recorded_at": r["recorded_at"]}
            for r in found
        ]

    def content(self, table: str, seq: int) -> bytes:
        """The kept bytes of a commitment or an outcome, checked against their digest."""
        row = self._connection.execute(
            f"SELECT payload_json, content FROM {table} WHERE seq = ?", (seq,)
        ).fetchone()
        if row is None or row["content"] is None:
            raise TournamentRefused("content_missing", f"{table} row {seq} keeps no bytes")
        content = bytes(row["content"])
        if sha256_hex(content) != json.loads(row["payload_json"])["sha256"]:
            raise TournamentRefused("ledger_tampered", f"{table} row {seq}: its bytes changed")
        return content

    @property
    def _registration(self) -> dict[str, Any]:
        return self.rows("seasons", event="registered")[0]

    @property
    def season_id(self) -> str:
        return self._registration["season_id"]

    @property
    def schedule(self) -> list[dict[str, str]]:
        return self._registration["schedule"]

    @property
    def universe(self) -> tuple[str, ...]:
        """The names pinned at registration, sorted."""
        return tuple(self._registration["universe"])

    @property
    def forecast_format(self) -> ForecastFormat:
        """The format pinned at registration."""
        return ForecastFormat(**self._registration.get("forecast_format", {}))

    @property
    def gate_card(self) -> GateCard:
        registration = self._registration
        card = GateCard.from_mapping(registration["gate_card"])
        if card.digest != registration["gate_card_digest"]:
            raise TournamentRefused("gate_card_edited", "the stored card is not the pinned one")
        return card

    @property
    def gate_card_digest(self) -> str:
        return self._registration["gate_card_digest"]

    @property
    def started(self) -> bool:
        return bool(self.rows("seasons", event="started"))

    def check_card(self, gate_card: GateCard | None) -> None:
        """Refuse a missing card, or one that is not the pinned card."""
        if not isinstance(gate_card, GateCard):
            raise TournamentRefused("gate_card_missing", "a season needs its gate card")
        if gate_card.digest != self.gate_card_digest:
            raise TournamentRefused(
                "gate_card_edited", "the card does not match the digest pinned for this season"
            )

    def contestant(self, contestant_id: str) -> dict[str, Any]:
        found = self.rows("contestants", contestant_id=contestant_id)
        if not found:
            raise TournamentRefused("contestant_not_found", f"no contestant {contestant_id}")
        return found[0]

    def head(self) -> dict[str, Any]:
        last = self._last()
        return {"seq": last["seq"], "entry_hash": last["entry_hash"]}

    def verify_chain(self, expected_head: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Recompute every hash. Raises ``ledger_tampered`` at the first row that is wrong.

        ``expected_head`` is an earlier :meth:`head`; a ledger that lost it was cut off."""
        if expected_head is not None:
            seq = expected_head.get("seq")
            if set(expected_head) != {"seq", "entry_hash"} or type(seq) is not int:
                raise TournamentRefused(
                    "expected_head_invalid", "a head has exactly an integer seq and an entry_hash"
                )
            check_digest(expected_head["entry_hash"], "entry_hash")
        entries: list[tuple[str, sqlite3.Row]] = []
        for table in TABLES:
            entries += [(table, row) for row in self._connection.execute(f"SELECT * FROM {table}")]
        entries.sort(key=lambda item: item[1]["seq"])
        prev, hashes = GENESIS, {}
        for index, (table, row) in enumerate(entries, start=1):
            seq, text = row["seq"], row["payload_json"]
            where = f"{table} row {seq}"
            if seq != index:
                raise TournamentRefused("ledger_tampered", f"row {index} is missing or repeated")
            if row["prev_hash"] != prev or row["entry_hash"] != _entry_hash(
                prev, seq, table, row["recorded_at"], text
            ):
                raise TournamentRefused("ledger_tampered", f"{where}: the hash does not match")
            payload = json.loads(text)
            columns, _unique, keeps_content = _TABLES[table]
            if any(row[column] != payload.get(column) for column in columns):
                raise TournamentRefused("ledger_tampered", f"{where}: a key column changed")
            if keeps_content:
                kept = payload.get("status") != "missed_cutoff"
                if (row["content"] is not None) != kept or (
                    kept and sha256_hex(bytes(row["content"])) != payload["sha256"]
                ):
                    raise TournamentRefused("ledger_tampered", f"{where}: its bytes changed")
            prev = hashes[seq] = row["entry_hash"]
        if not entries:
            raise TournamentRefused("ledger_tampered", "the ledger has no rows")
        if (
            expected_head is not None
            and hashes.get(expected_head["seq"]) != (expected_head["entry_hash"])
        ):
            raise TournamentRefused("ledger_tampered", "the recorded head is not in this ledger")
        return labelled({"verified": True, "rows": len(entries), "head": self.head()})

    def summary(self) -> dict[str, Any]:
        card, universe = self.gate_card, self.universe
        return labelled(
            {
                "season_id": self.season_id,
                "started": self.started,
                "gate_card_digest": card.digest,
                "universe_count": len(universe),
                "universe_digest": digest_of(universe),
                "forecast_format": self.forecast_format.to_dict(),
                "promotable": card.promotable,
                "alpha_spent": card.alpha_spent if self.started else 0.0,
                "ledger_version": SCHEMA_VERSION,
                "rows": {table: len(self.rows(table)) for table in TABLES},
                "head": self.head(),
            }
        )
