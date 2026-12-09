"""Measure control-database lock contention under a given SQLite journal mode.

Four kinds of actor run at the same time against one control database. Every one connects
with the platform's own connection factory (``tessera_control.store._connect``), so
``busy_timeout`` and the other pragmas match production.

* ``runner``: a short write transaction every ``--runner-interval`` seconds, modelled on a
  runner tick. It inserts an event row and bumps a campaign row. Like production's
  ``runner_connection``, it opens a new connection on every tick. With ``--runner-hold S``,
  every ``--runner-hold-period P`` seconds one tick sleeps ``S`` seconds inside its
  ``BEGIN IMMEDIATE`` transaction, modelling a long runner or cancel write hold.
* ``heartbeat``: a tiny write every ``--heartbeat-interval`` seconds. Its lock wait is
  bounded with ``bounded_lock_wait(--heartbeat-bound)``, as an executor heartbeat is.
* ``reader-N``: grant-poll style reads. Each reads a route's latest ``remote_execution.state``
  and a campaign row in one read snapshot.
* ``slow-read``: every ``--slow-period`` seconds it opens a read transaction and holds it for
  ``--slow-hold`` seconds while it scans events with ``json_extract``.
* ``finish`` (only with ``--finish-period``): a simulated campaign finish. Every
  ``--finish-period`` seconds, starting at ``--finish-offset``, one write transaction settles
  ``--finish-stages`` stages, inserting ``--finish-rows-per-stage`` event rows for each and
  bumping the campaign row, so its work grows with the number of succeeded stages.
* ``wal-sampler``: every 0.5 s it records the size of the ``-wal`` file.

The journal mode is persistent in the database file. The harness sets ``--journal-mode`` once
before the actors start and restores the original mode afterwards; the connection factory
itself is not changed. For a marked lab state directory it switches through the platform's own
offline switch (``tessera_control.db_journal``), so every run also exercises that command and
reports whether each switch left the directory without sidecar files. The harness writes rows
(events and campaign timestamps), so it refuses a state directory that has no
``.contention-lab`` marker unless ``--allow-unmarked`` is given. Use that flag only for a
disposable copy, such as a restored backup. Never point the harness at a live control database.

Busy counts are *attempts*. Each heartbeat makes one attempt bounded at
``--heartbeat-bound`` seconds; production ``retry_control_write`` retries inside a longer
budget, so a busy attempt here is a stress signal, not a production give-up.

The report is JSON. ``scope`` lists what the run measured:

* ``reader_vs_writer`` (always): does a held read snapshot stall writers? Its verdict passes
  only when the reported journal mode is the requested one, every writer thread ran to the
  end, the writers saw no busy attempts or other errors, at least one slow-read window ran,
  each writer completed at least ``--min-writer-overlap`` operations overlapping the
  slow-read windows, and the longest such writer wait was under ``--pass-max-wait`` seconds.
  Heartbeat operations that overlap a runner hold (their busy attempts, errors and waits)
  are left out of this block; they count only in the next one. A held runner tick's wait
  excludes its own deliberate sleep.
* ``writer_vs_writer`` (only with ``--runner-hold``): does a long runner write hold stall
  the heartbeat? Its own verdict needs at least ``--min-writer-overlap`` heartbeat attempts
  overlapping the hold windows, none of them busy and the longest under ``--pass-max-wait``.
  WAL does not remove this kind of wait, so expect it to fail in both modes.

* ``campaign_finish`` (only with ``--finish-period``): does a campaign finish stall the other
  writers? It needs at least one finish, every finish under ``--finish-max-s`` (its own work
  plus any lock wait), and no busy heartbeat attempt overlapping a finish. Runner and
  heartbeat operations that overlap a finish count only here, not in ``reader_vs_writer``.
* ``wal_bounded`` (only in ``wal`` mode): the sampled WAL never exceeded ``--wal-max-bytes``
  (default 2 GiB, the WAL rollback trigger), and after the actors stop and one more commit
  runs, the WAL is back within the journal size limit plus one auto-checkpoint's pages.

``pass`` is true only when every verdict in scope passes. The harness always exits 0 after
it has written a report.
"""

from __future__ import annotations

import argparse
import functools
import json
import random
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from tessera_control import store as control_store
from tessera_control.db_journal import sidecar_sizes, switch_journal_mode
from tessera_control.route_state_lookup import ROUTE_LATEST_STATE_SQL
from tessera_control.sqlite_diagnostics import wal_bytes
from tessera_control.store import (
    DATABASE_NAME,
    _connect,
    _read_snapshot,
    bounded_lock_wait,
    utc_now,
)

LAB_MARKER = ".contention-lab"
WRITERS = ("runner", "heartbeat")


def _is_busy(error: sqlite3.OperationalError) -> bool:
    text = str(error).lower()
    return "locked" in text or "busy" in text


@dataclass
class Op:
    start: float
    end: float
    outcome: str  # ok, busy or error
    wait: float  # end - start, less any deliberate hold inside the operation


@dataclass
class Actor:
    name: str
    ops: list[Op] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    exited_early: str | None = None  # why the thread ended before the run's stop

    def record(self, start: float, end: float, outcome: str, held: float = 0.0) -> None:
        with self.lock:
            self.ops.append(Op(start, end, outcome, max(0.0, end - start - held)))

    def timed(self, operation) -> None:
        """Run one operation and record it. ``operation`` may return seconds it held on purpose."""
        start = time.monotonic()
        try:
            held = operation() or 0.0
        except sqlite3.OperationalError as error:
            self.record(start, time.monotonic(), "busy" if _is_busy(error) else "error")
        except Exception:  # any failure is a recorded error, never a silently lost op
            self.record(start, time.monotonic(), "error")
        else:
            self.record(start, time.monotonic(), "ok", held)


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(fraction * len(ordered) + 0.5)) - 1))
    return round(ordered[index], 4)


def _overlaps(op: Op, windows: list[tuple[float, float]]) -> bool:
    return any(op.start < w_end and op.end > w_start for w_start, w_end in windows)


def _transaction(connection: sqlite3.Connection, statements, hold=None) -> float:
    """Run ``statements`` in one IMMEDIATE transaction; ``hold()`` runs before COMMIT."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        for sql, params in statements:
            connection.execute(sql, params)
        held = hold() if hold else 0.0
        connection.execute("COMMIT")
        return held
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


class Harness:
    def __init__(self, database_path: Path, args: argparse.Namespace) -> None:
        self.path = database_path
        self.args = args
        self.stop = threading.Event()
        self.slow_windows: list[tuple[float, float]] = []
        self.hold_windows: list[tuple[float, float]] = []
        self.finish_windows: list[tuple[float, float]] = []
        self.wal_samples: list[int] = []
        self.actors: dict[str, Actor] = {}
        self.journal_mode: str | None = None
        connection = _connect(self.path)
        try:
            self.org_id, self.project_id, self.principal_id = connection.execute(
                "SELECT org_id, project_id, submitted_by_principal_id FROM campaigns "
                "ORDER BY created_at, id LIMIT 1"
            ).fetchone() or (None, None, None)
            if self.org_id is None:
                raise SystemExit("The database has no campaign row to use; build a lab DB first.")
            self.campaigns = [
                row[0]
                for row in connection.execute(
                    "SELECT id FROM campaigns WHERE project_id=? ORDER BY id LIMIT 50",
                    (self.project_id,),
                )
            ]
            self.routes = [
                row[0]
                for row in connection.execute(
                    "SELECT json_extract(payload_json,'$.id') FROM events "
                    "WHERE event_type='remote_execution.state' ORDER BY cursor DESC LIMIT 500"
                )
                if row[0]
            ] or ["route_missing"]
        finally:
            connection.close()

    def _actor(self, name: str) -> Actor:
        if name not in self.actors:
            self.actors[name] = Actor(name)
        return self.actors[name]

    def _sleep_until(self, deadline: float) -> bool:
        return not self.stop.wait(max(0.0, deadline - time.monotonic()))

    def runner(self) -> None:
        actor = self._actor("runner")
        rng = random.Random(1)
        hold_s = self.args.runner_hold
        next_hold_at = time.monotonic() + self.args.runner_hold_period if hold_s > 0 else None

        def hold() -> float:
            started = time.monotonic()
            try:
                self.stop.wait(max(0.0, min(hold_s, self.deadline - started)))
            finally:
                self.hold_windows.append((started, time.monotonic()))
            return time.monotonic() - started

        def tick(payload: str, campaign: str, now: str, holding: bool) -> float:
            connection = _connect(self.path)  # production opens a connection per tick
            try:
                return _transaction(
                    connection,
                    [
                        (
                            """INSERT INTO events (org_id, project_id, task_id, event_type,
                            resource_revision, actor_principal_id, created_at, correlation_id,
                            causation_id, payload_json)
                            VALUES (?, ?, NULL, 'remote_execution.state', 1, ?, ?,
                                    NULL, NULL, ?)""",
                            (self.org_id, self.project_id, self.principal_id, now, payload),
                        ),
                        (
                            "UPDATE campaigns SET revision=revision+1, updated_at=? WHERE id=?",
                            (now, campaign),
                        ),
                    ],
                    hold if holding else None,
                )
            finally:
                connection.close()

        next_at = time.monotonic()
        while self._sleep_until(next_at):
            route = rng.choice(self.routes)
            campaign = rng.choice(self.campaigns)
            payload = json.dumps(
                {
                    "id": route,
                    "project_id": self.project_id,
                    "task_id": None,
                    "revision": 1,
                    "state": "running",
                    "campaign_id": campaign,
                    "harness": True,
                },
                separators=(",", ":"),
            )
            holding = next_hold_at is not None and time.monotonic() >= next_hold_at
            if holding:
                next_hold_at += self.args.runner_hold_period
            actor.timed(functools.partial(tick, payload, campaign, utc_now(), holding))
            next_at += self.args.runner_interval

    def heartbeat(self) -> None:
        actor = self._actor("heartbeat")
        campaign = self.campaigns[-1]

        def beat() -> None:
            with bounded_lock_wait(self.args.heartbeat_bound):
                connection = _connect(self.path)
            try:
                _transaction(
                    connection,
                    [("UPDATE campaigns SET updated_at=? WHERE id=?", (utc_now(), campaign))],
                )
            finally:
                connection.close()

        next_at = time.monotonic()
        while self._sleep_until(next_at):
            actor.timed(beat)
            next_at += self.args.heartbeat_interval

    def reader(self, index: int) -> None:
        actor = self._actor(f"reader-{index}")
        rng = random.Random(100 + index)

        def poll() -> None:
            connection = _connect(self.path)  # one connection per request, like the API
            try:
                with _read_snapshot(connection):
                    connection.execute(
                        ROUTE_LATEST_STATE_SQL, (rng.choice(self.routes),)
                    ).fetchone()
                    connection.execute(
                        "SELECT * FROM campaigns WHERE id=?", (rng.choice(self.campaigns),)
                    ).fetchone()
            finally:
                connection.close()

        next_at = time.monotonic() + index * self.args.reader_interval / max(1, self.args.readers)
        while self._sleep_until(next_at):
            actor.timed(poll)
            next_at += self.args.reader_interval

    def slow_read(self) -> None:
        actor = self._actor("slow-read")
        next_at = time.monotonic() + self.args.slow_offset

        def hold() -> None:
            connection = _connect(self.path)
            started = None
            try:
                connection.execute("BEGIN")
                cursor = 0
                started = time.monotonic()
                end = min(started + self.args.slow_hold, self.deadline)
                while time.monotonic() < end and not self.stop.is_set():
                    # One page of a full events scan by JSON path, inside the same snapshot.
                    last, _count = connection.execute(
                        """SELECT max(cursor), coalesce(sum(
                            json_extract(payload_json,'$.state') IS NOT NULL
                            OR json_extract(payload_json,'$.campaign_id') IS NOT NULL), 0)
                        FROM (SELECT cursor, payload_json FROM events WHERE cursor > ?
                              ORDER BY cursor LIMIT 5000)""",
                        (cursor,),
                    ).fetchone()
                    if last is None:
                        cursor = 0  # wrapped: keep holding the snapshot until the window ends
                        time.sleep(0.05)
                    else:
                        cursor = last
                connection.execute("COMMIT")
            finally:
                if started is not None:
                    self.slow_windows.append((started, time.monotonic()))
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                connection.close()

        while self._sleep_until(next_at):
            actor.timed(hold)
            next_at += self.args.slow_period

    def finish(self) -> None:
        """A campaign finish: one write transaction whose work grows with its stages."""
        actor = self._actor("finish")
        rng = random.Random(7)
        campaign = self.campaigns[0]
        next_at = time.monotonic() + self.args.finish_offset

        def settle() -> None:
            now = utc_now()
            rows = [
                (
                    self.org_id,
                    self.project_id,
                    self.principal_id,
                    now,
                    json.dumps(
                        {
                            "campaign_id": campaign,
                            "stage": f"stage_{stage}",
                            "row": row,
                            "state": "succeeded",
                            "harness": True,
                            "note": "".join(rng.choices("abcdef0123456789", k=600)),
                        },
                        separators=(",", ":"),
                    ),
                )
                for stage in range(self.args.finish_stages)
                for row in range(self.args.finish_rows_per_stage)
            ]
            connection = _connect(self.path)
            started = time.monotonic()
            try:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.executemany(
                        """INSERT INTO events (org_id, project_id, task_id, event_type,
                        resource_revision, actor_principal_id, created_at, correlation_id,
                        causation_id, payload_json)
                        VALUES (?, ?, NULL, 'campaign.stage_settled', 1, ?, ?, NULL, NULL, ?)""",
                        rows,
                    )
                    connection.execute(
                        "UPDATE campaigns SET revision=revision+1, updated_at=? WHERE id=?",
                        (now, campaign),
                    )
                    connection.execute("COMMIT")
                except BaseException:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                    raise
            finally:
                self.finish_windows.append((started, time.monotonic()))
                connection.close()

        while self._sleep_until(next_at):
            actor.timed(settle)
            next_at += self.args.finish_period

    def wal_sampler(self) -> None:
        while self._sleep_until(time.monotonic() + 0.5):
            self.wal_samples.append(wal_bytes(self.path) or 0)

    def _guarded(self, name: str, target, *args) -> None:
        """Run an actor loop; an exception that escapes it marks the actor as exited early."""
        try:
            target(*args)
        except BaseException as error:  # noqa: BLE001 - recorded, then the run fails
            self._actor(name).exited_early = f"{type(error).__name__}: {error}"
            return
        if not self.stop.is_set():
            self._actor(name).exited_early = "returned before stop"

    def run(self) -> dict:
        self.started = time.monotonic()
        self.deadline = self.started + self.args.duration
        specs = [("runner", self.runner, ()), ("heartbeat", self.heartbeat, ())]
        specs += [("slow-read", self.slow_read, ())]
        if self.args.finish_period > 0:
            specs += [("finish", self.finish, ())]
        specs += [("wal-sampler", self.wal_sampler, ())]
        specs += [(f"reader-{i}", self.reader, (i,)) for i in range(self.args.readers)]
        threads = [
            threading.Thread(target=self._guarded, args=(name, target, *extra), name=name)
            for name, target, extra in specs
        ]
        for thread in threads:
            thread.start()
        while time.monotonic() < self.deadline:
            time.sleep(0.1)
        for thread in threads:  # checked before stop, so an early exit cannot hide
            if not thread.is_alive() and self._actor(thread.name).exited_early is None:
                self._actor(thread.name).exited_early = "thread ended before stop"
        self.stop.set()
        for thread in threads:
            thread.join()
        # One more commit with no reader left lets a WAL restart and be truncated.
        connection = _connect(self.path)
        try:
            self.page_size = connection.execute("PRAGMA page_size").fetchone()[0]
            _transaction(connection, [("UPDATE campaigns SET updated_at=updated_at", ())])
        finally:
            connection.close()
        # No file at all means the last connection folded the WAL in and removed it.
        self.wal_after_stop = (wal_bytes(self.path) or 0) if self.journal_mode == "wal" else None
        return self.report()

    def _rel(self, windows: list[tuple[float, float]]) -> list[list[float]]:
        return [[round(a - self.started, 2), round(b - self.started, 2)] for a, b in windows]

    def report(self) -> dict:
        args = self.args
        holding = args.runner_hold > 0
        actors = {}
        for name, actor in sorted(self.actors.items()):
            waits = [op.wait for op in actor.ops]
            outcomes = [op.outcome for op in actor.ops]
            slow_waits = [op.wait for op in actor.ops if _overlaps(op, self.slow_windows)]
            actors[name] = {
                "ok": outcomes.count("ok"),
                "busy_attempts": outcomes.count("busy"),
                "other_errors": outcomes.count("error"),
                "exited_early": actor.exited_early,
                "wait_p50_s": _percentile(waits, 0.50),
                "wait_p95_s": _percentile(waits, 0.95),
                "wait_max_s": round(max(waits), 4) if waits else None,
                "max_wait_during_slow_read_s": round(max(slow_waits), 4) if slow_waits else None,
            }

        # Reader vs writer: every writer op except a heartbeat op that a runner hold explains
        # (that busy attempt or wait belongs to the writer-vs-writer block only). Busy attempts
        # and errors count over all of these; overlap and max wait over those in a slow read.
        def reader_scope(name: str) -> list[Op]:
            ops = self.actors[name].ops if name in self.actors else []
            ops = [op for op in ops if not _overlaps(op, self.finish_windows)]
            if name != "heartbeat":
                return list(ops)
            return [op for op in ops if not _overlaps(op, self.hold_windows)]

        scoped = {n: reader_scope(n) for n in WRITERS}
        writer_busy = sum(op.outcome == "busy" for ops in scoped.values() for op in ops)
        writer_errors = sum(op.outcome == "error" for ops in scoped.values() for op in ops)
        exited = sorted(n for n, a in self.actors.items() if a.exited_early)
        overlap_ops = {
            n: [op for op in ops if _overlaps(op, self.slow_windows)] for n, ops in scoped.items()
        }
        max_writer_wait_slow = max(
            (op.wait for ops in overlap_ops.values() for op in ops), default=None
        )
        reasons = []
        if self.journal_mode != args.journal_mode:
            reasons.append(f"journal mode is {self.journal_mode}, not {args.journal_mode}")
        if exited:
            reasons.append(f"actors exited early: {', '.join(exited)}")
        if writer_busy or writer_errors:
            reasons.append("writers saw busy attempts or errors")
        if not self.slow_windows:
            reasons.append("no slow-read window ran")
        short = [n for n, ops in overlap_ops.items() if len(ops) < args.min_writer_overlap]
        if short:
            reasons.append(
                f"fewer than {args.min_writer_overlap} ops overlapping slow reads: "
                + ", ".join(short)
            )
        if max_writer_wait_slow is not None and max_writer_wait_slow >= args.pass_max_wait:
            reasons.append("a writer waited too long during a slow read")
        reader_vs_writer = {
            "pass": not reasons,
            "fail_reasons": reasons,
            "writer_busy_attempts": writer_busy,
            "writer_other_errors": writer_errors,
            "writer_ops_overlapping_slow_read": {n: len(ops) for n, ops in overlap_ops.items()},
            "max_writer_wait_during_slow_read_s": (
                round(max_writer_wait_slow, 4) if max_writer_wait_slow is not None else None
            ),
        }

        readers = [v for k, v in actors.items() if k.startswith("reader-")]
        summary = {
            **{k: v for k, v in reader_vs_writer.items() if k not in ("pass", "fail_reasons")},
            "reader_busy_attempts": sum(r["busy_attempts"] for r in readers),
            "reader_wait_max_s": max(
                (r["wait_max_s"] for r in readers if r["wait_max_s"] is not None), default=None
            ),
        }
        scope = ["reader_vs_writer"]
        verdicts = {"reader_vs_writer": reader_vs_writer}
        if holding:
            scope.append("writer_vs_writer")
            beats = [
                op
                for op in (self.actors["heartbeat"].ops if "heartbeat" in self.actors else [])
                if _overlaps(op, self.hold_windows)
            ]
            busy = sum(op.outcome == "busy" for op in beats)
            max_wait = max((op.wait for op in beats), default=None)
            hold_reasons = []
            if "heartbeat" in exited or "runner" in exited:
                hold_reasons.append("a writer exited early")
            if not self.hold_windows:
                hold_reasons.append("no runner hold window ran")
            if len(beats) < args.min_writer_overlap:
                hold_reasons.append(
                    f"fewer than {args.min_writer_overlap} heartbeat attempts overlapping holds"
                )
            if busy:
                hold_reasons.append("heartbeat attempts were busy during runner holds")
            if max_wait is not None and max_wait >= args.pass_max_wait:
                hold_reasons.append("a heartbeat waited too long during a runner hold")
            verdicts["writer_vs_writer"] = {
                "pass": not hold_reasons,
                "fail_reasons": hold_reasons,
                "runner_hold_windows": self._rel(self.hold_windows),
                "heartbeat_attempts_during_hold": len(beats),
                "heartbeat_busy_attempts_during_hold": busy,
                "heartbeat_other_errors_during_hold": sum(op.outcome == "error" for op in beats),
                "heartbeat_max_wait_during_hold_s": (
                    round(max_wait, 4) if max_wait is not None else None
                ),
            }
        if args.finish_period > 0:
            scope.append("campaign_finish")
            finishes = self.actors["finish"].ops if "finish" in self.actors else []
            beats = [
                op
                for op in (self.actors["heartbeat"].ops if "heartbeat" in self.actors else [])
                if _overlaps(op, self.finish_windows)
            ]
            longest = max((op.wait for op in finishes), default=None)
            finish_reasons = []
            if "finish" in exited:
                finish_reasons.append("the finish actor exited early")
            if not finishes:
                finish_reasons.append("no campaign finish ran")
            if any(op.outcome != "ok" for op in finishes):
                finish_reasons.append("a campaign finish failed")
            if longest is not None and longest >= args.finish_max_s:
                finish_reasons.append("a campaign finish took too long")
            busy_beats = sum(op.outcome == "busy" for op in beats)
            if busy_beats:
                finish_reasons.append("heartbeat attempts were busy during a campaign finish")
            verdicts["campaign_finish"] = {
                "pass": not finish_reasons,
                "fail_reasons": finish_reasons,
                "finish_windows": self._rel(self.finish_windows),
                "finishes": len(finishes),
                "rows_per_finish": args.finish_stages * args.finish_rows_per_stage,
                "finish_max_s": round(longest, 4) if longest is not None else None,
                "heartbeat_attempts_during_finish": len(beats),
                "heartbeat_busy_attempts_during_finish": busy_beats,
                "heartbeat_max_wait_during_finish_s": (
                    round(max(op.wait for op in beats), 4) if beats else None
                ),
            }
        if self.journal_mode == "wal":
            scope.append("wal_bounded")
            peak = max(self.wal_samples, default=0)
            settled = self.wal_after_stop
            allowance = control_store.CONTROL_JOURNAL_SIZE_LIMIT_BYTES + (
                control_store.CONTROL_WAL_AUTOCHECKPOINT_PAGES * self.page_size
            )
            wal_reasons = []
            if not self.wal_samples:
                wal_reasons.append("the WAL was never sampled")
            if peak > args.wal_max_bytes:
                wal_reasons.append("the WAL exceeded --wal-max-bytes")
            if settled is None or settled > allowance:
                wal_reasons.append("the WAL was not truncated back after the readers stopped")
            verdicts["wal_bounded"] = {
                "pass": not wal_reasons,
                "fail_reasons": wal_reasons,
                "wal_max_bytes_sampled": peak,
                "wal_bytes_after_stop": settled,
                "wal_bytes_allowed_after_stop": allowance,
                "samples": len(self.wal_samples),
            }
        return {
            "database": str(self.path),
            "journal_mode": self.journal_mode,
            "journal_mode_requested": args.journal_mode,
            "database_bytes": self.path.stat().st_size,
            "duration_s": args.duration,
            "scope": scope,
            "config": {
                key: getattr(args, key)
                for key in (
                    "runner_interval",
                    "runner_hold",
                    "runner_hold_period",
                    "heartbeat_interval",
                    "heartbeat_bound",
                    "readers",
                    "reader_interval",
                    "slow_period",
                    "slow_hold",
                    "slow_offset",
                    "pass_max_wait",
                    "min_writer_overlap",
                    "finish_period",
                    "finish_offset",
                    "finish_stages",
                    "finish_rows_per_stage",
                    "finish_max_s",
                    "wal_max_bytes",
                )
            },
            "slow_read_windows": self._rel(self.slow_windows),
            "actors": actors,
            "summary": summary,
            "verdicts": verdicts,
            "pass": all(verdict["pass"] for verdict in verdicts.values()),
        }


def _set_journal_mode(path: Path, mode: str, receipts: list | None = None) -> str:
    """Switch through the offline switch for a marked lab state directory; otherwise directly
    (a disposable copy under another name, or a held restore the switch refuses)."""
    if path.name == DATABASE_NAME and (path.parent / LAB_MARKER).is_file():
        receipt = switch_journal_mode(path.parent, mode)
        if receipts is not None:
            receipts.append(
                {k: receipt[k] for k in ("status", "clean", "journal_mode_after", "sidecars_after")}
            )
        return receipt["journal_mode_after"]
    connection = _connect(path)
    try:
        if mode != "wal":
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return connection.execute(f"PRAGMA journal_mode={mode}").fetchone()[0].lower()
    finally:
        connection.close()


def _current_journal_mode(path: Path) -> str:
    connection = _connect(path)
    try:
        return connection.execute("PRAGMA journal_mode").fetchone()[0].lower()
    finally:
        connection.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--state-dir", type=Path)
    target.add_argument("--db", type=Path)
    parser.add_argument("--journal-mode", choices=("delete", "wal"), required=True)
    parser.add_argument("--duration", type=float, default=900.0)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--runner-interval", type=float, default=2.0)
    parser.add_argument(
        "--runner-hold",
        type=float,
        default=0.0,
        help="seconds a runner tick sleeps inside its write transaction (0: no holds)",
    )
    parser.add_argument(
        "--runner-hold-period",
        type=float,
        default=60.0,
        help="seconds between held runner ticks; the first comes one period after start",
    )
    parser.add_argument("--heartbeat-interval", type=float, default=1.0)
    parser.add_argument("--heartbeat-bound", type=float, default=2.0)
    parser.add_argument("--readers", type=int, default=3)
    parser.add_argument("--reader-interval", type=float, default=0.5)
    parser.add_argument("--slow-period", type=float, default=60.0)
    parser.add_argument("--slow-hold", type=float, default=30.0)
    parser.add_argument("--slow-offset", type=float, default=10.0)
    parser.add_argument("--pass-max-wait", type=float, default=1.0)
    parser.add_argument(
        "--min-writer-overlap",
        type=int,
        default=3,
        help="operations each writer must complete overlapping the measured windows",
    )
    parser.add_argument(
        "--finish-period",
        type=float,
        default=0.0,
        help="seconds between simulated campaign finishes (0: none)",
    )
    parser.add_argument("--finish-offset", type=float, default=20.0)
    parser.add_argument("--finish-stages", type=int, default=13)
    parser.add_argument("--finish-rows-per-stage", type=int, default=200)
    parser.add_argument(
        "--finish-max-s",
        type=float,
        default=10.0,
        help="longest a campaign finish may take, lock wait included",
    )
    parser.add_argument(
        "--wal-max-bytes",
        type=int,
        default=2 << 30,
        help="largest WAL the run may sample in wal mode",
    )
    parser.add_argument(
        "--allow-unmarked",
        action="store_true",
        help="run against a database without the lab marker (a disposable copy only)",
    )
    args = parser.parse_args(argv)
    if args.runner_hold < 0 or args.runner_hold_period <= 0 or args.min_writer_overlap < 1:
        parser.error("--runner-hold >= 0, --runner-hold-period > 0, --min-writer-overlap >= 1")
    if args.finish_period < 0 or args.finish_stages < 1 or args.finish_rows_per_stage < 1:
        parser.error("--finish-period >= 0, --finish-stages >= 1, --finish-rows-per-stage >= 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    path = (args.db or args.state_dir / DATABASE_NAME).expanduser().resolve()
    if not path.is_file():
        raise SystemExit(f"No database at {path}")
    if not (path.parent / LAB_MARKER).is_file() and not args.allow_unmarked:
        raise SystemExit(
            f"{path.parent} has no {LAB_MARKER} marker. The harness writes rows; pass "
            "--allow-unmarked only for a disposable copy."
        )
    original = _current_journal_mode(path)
    harness = Harness(path, args)
    receipts: list = []
    harness.journal_mode = _set_journal_mode(path, args.journal_mode, receipts)
    try:
        report = harness.run()
    finally:
        restored = _set_journal_mode(path, original, receipts)
    report["journal_mode_restored_to"] = restored
    report["switch_receipts"] = receipts
    report["sidecars_after_restore"] = sidecar_sizes(path)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    summary = report["summary"]
    line = (
        f"{report['journal_mode']}: pass={report['pass']} scope={','.join(report['scope'])} "
        f"writer_busy_attempts={summary['writer_busy_attempts']} "
        f"max_writer_wait_slow={summary['max_writer_wait_during_slow_read_s']}s "
        f"reader_busy_attempts={summary['reader_busy_attempts']}"
    )
    hold = report["verdicts"].get("writer_vs_writer")
    if hold:
        line += (
            f" hold_pass={hold['pass']} "
            f"hb_busy_in_hold={hold['heartbeat_busy_attempts_during_hold']} "
            f"hb_max_wait_in_hold={hold['heartbeat_max_wait_during_hold_s']}s"
        )
    finish = report["verdicts"].get("campaign_finish")
    if finish:
        line += f" finish_pass={finish['pass']} finish_max={finish['finish_max_s']}s"
    wal = report["verdicts"].get("wal_bounded")
    if wal:
        line += (
            f" wal_pass={wal['pass']} wal_max={wal['wal_max_bytes_sampled']}"
            f" wal_after_stop={wal['wal_bytes_after_stop']}"
        )
    print(f"{line} report={args.report}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
