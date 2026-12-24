"""The panel-scale acceptance of segmented cuts, on synthetic rows only. Opt-in: ``-m panel_scale``
or ``TESSERA_PANEL_SCALE=1``; skipped otherwise.

1,000 names x 4,536 sessions x 5 fields (22.7 million rows, plus a restatement a session) go
through the real log, segment store and adoption. The names are split over eight connectors, the
most one adoption takes, so each connector has a log of its own and can be built by a process of
its own: ``TESSERA_PANEL_SCALE_PROCESSES`` (default 1) says how many run at a time. It needs about
35 GB under pytest's base directory and takes hours in one process on a busy machine: raise the
run's timeout with it.

The walk-forward set has 15 folds with a year of test sessions and two rolling years of training
sessions, each cut separately. Expanding training windows would write ten copies of the panel, not
three and a half, to measure the same reuse. One more cut holds the full history: it is the "one
full copy" that the folds' segments are compared with, and it is adopted beside a fold's stage so
that verification and admission are measured on every row."""

from __future__ import annotations

import json
import multiprocessing
import os
import resource
import shutil
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from provider_trust_fixture import DERIVED, install_trust
from test_compose_zero_byte_files import _compose, _source
from test_cut_adoption import World
from test_execution import _grant_payload, _task, _worker
from test_runtime import ApiChannel
from test_supervisor import FakeAdapter

from tessera_control.availability import snapshot_available_at
from tessera_control.dated_rows import CUT_MANIFEST, CutSource, DatedRowLog, NewObservation
from tessera_control.dated_rows_segments import write_segmented_cut
from tessera_control.execution import ExecutionStore
from tessera_control.segment_store import SegmentStore
from tessera_control.snapshot_composition import SnapshotCompositionStore
from tessera_control.snapshot_releases import SnapshotReleaseStore
from tessera_control.store import _connect, canonical_digest
from tessera_worker.runtime import CpuRuntime

ENV_OPT_IN = "TESSERA_PANEL_SCALE"
ENV_PROCESSES = "TESSERA_PANEL_SCALE_PROCESSES"
MIB = 1024 * 1024
MAX_RSS_GROWTH_MIB = 512
MAX_ADMISSION_SECONDS = 2.0
MAX_UNIQUE_COPIES = 1.2
FIELDS = ("close", "high", "low", "open", "volume")
RECORDED = "2030-01-01T00:00:00Z"
SHARDS = 8  # connectors; ``research_cut_adoption.MAX_MEMBER_CUTS``
RESTATED_AFTER = 5  # sessions
FULL = "full"

pytestmark = pytest.mark.panel_scale


@pytest.fixture(autouse=True)
def _opted_in(request):
    selected = request.config.getoption("markexpr", "") or ""
    named = "panel_scale" in selected and "not panel_scale" not in selected
    if not named and os.environ.get(ENV_OPT_IN) != "1":
        pytest.skip(f"opt-in: run with -m panel_scale or {ENV_OPT_IN}=1")


@dataclass(frozen=True)
class Scale:
    names: int = 1000
    sessions: int = 4536
    folds: int = 15
    train: int = 504
    test: int = 252
    purged: int = 21
    batch: int = 40  # sessions in one append


@dataclass(frozen=True)
class Window:
    """One cut of every connector: rows of ``first`` to ``last``, as known the next midnight."""

    name: str
    first: str
    last: str

    @property
    def shape(self) -> dict[str, str]:
        after = date.fromisoformat(self.last) + timedelta(days=1)
        return {
            "as_of": f"{after}T00:00:00Z",
            "mode": "vintages",
            "event_floor": self.first,
            "event_bound": self.last,
        }


def connector(shard: int) -> str:
    return f"tests.panel{shard}"


def session_days(count: int) -> list[str]:
    days, day = [], date(2007, 1, 1)
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day += timedelta(days=1)
    return days


def fold_windows(days: list[str], scale: Scale) -> list[Window]:
    """The full history, then each fold's train and test window; the last test ends the panel."""
    found = [Window(FULL, days[0], days[-1])]
    for fold in range(1, scale.folds + 1):
        start = len(days) - scale.test * (scale.folds - fold + 1)
        end = start - scale.purged
        assert end > 0, "the first fold has no training sessions"
        train = days[max(0, end - scale.train) : end]
        test = days[start : start + scale.test]
        found.append(Window(f"train-{fold:02d}", train[0], train[-1]))
        found.append(Window(f"test-{fold:02d}", test[0], test[-1]))
    return found


def _observation(shard, name, field, session, day, known_at, change=0):
    return NewObservation(
        entity=f"N{name:04d}",
        field=field,
        event_time=f"{day}T21:00:00Z",
        known_at=known_at,
        source=connector(shard),
        payload_sha256="a" * 64,
        value=(name * 7919 + session * 104729 + len(field) * 31) % 1_000_003 + change,
    )


def session_rows(days, session, shard, names):
    """One connector's rows of one session, and one close restated after ``RESTATED_AFTER``."""
    day = days[session]
    for name in names:
        for field in FIELDS:
            yield _observation(shard, name, field, session, day, f"{day}T22:00:00Z")
    if (earlier := session - RESTATED_AFTER) >= 0:
        name = names[session % len(names)]
        yield _observation(
            shard, name, "close", earlier, days[earlier], f"{day}T22:30:00Z", change=1
        )


class RssGrowth:
    """How far this process's peak rose above what it held at the start.

    The start is the current size, not the peak so far: Linux hands a parent's peak to the
    process it starts, and measuring from that would hide growth below it."""

    def __init__(self):
        pages = int(Path("/proc/self/statm").read_text().split()[1])
        self.start = pages * os.sysconf("SC_PAGE_SIZE")

    def mib(self) -> float:
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        return (peak - self.start) / MIB


def build_shard(root: Path, shard: int, scale: Scale, targets: list[tuple[Window, Path]]) -> dict:
    """Append one connector's log, write each of its cuts, and remove the log."""
    rss, days = RssGrowth(), session_days(scale.sessions)
    names = range(shard, scale.names, SHARDS)
    directory = root / "logs" / connector(shard)
    log = DatedRowLog(directory / "rows.jsonl", use_index=True)
    started = time.monotonic()
    for first in range(0, len(days), scale.batch):
        sessions = range(first, min(first + scale.batch, len(days)))
        log.append(
            [row for session in sessions for row in session_rows(days, session, shard, names)],
            recorded_at=RECORDED,
        )
    appended = time.monotonic()
    store, cut_rows = SegmentStore(root), 0
    for window, path in targets:
        manifest = write_segmented_cut(
            log,
            path,
            store=store,
            sources=[CutSource(connector(shard), "synthetic", "source")],
            **window.shape,
        )
        cut_rows += manifest["row_count"]
    rows = len(log)
    log.close()
    shutil.rmtree(directory)  # made above; the disk holds the logs of the running shards only
    return {
        "shard": shard,
        "rows": rows,
        "cut_rows": cut_rows,
        "append_seconds": round(appended - started, 1),
        "cut_seconds": round(time.monotonic() - appended, 1),
        "rss_growth_mib": round(rss.mib(), 1),
    }


def request_cut(world: World, shard: int, shape: dict) -> str:
    """A cut request of one connector, not executed yet."""
    stored = {"connector_id": connector(shard), "kind": "as_of_cut", **shape}
    with _connect(world.state / "tessera.sqlite3") as db:
        return world.store._insert(db, world.owner, "cut", stored)["id"]


def adopt_stage(world: World, request_ids: list[str]) -> dict:
    """Adopt executed cuts as one snapshot, then time its admission on a new connection."""
    for request_id in request_ids:
        world.finish(request_id, json.loads(world.path(request_id).read_bytes()))
    started = time.monotonic()
    prepared = world.prepare(*request_ids)  # reads every row, outside the write transaction
    verified = time.monotonic()
    snapshot = world.adopt(*request_ids, prepared=prepared)
    adopted = time.monotonic()
    with _connect(world.state / "tessera.sqlite3") as db:
        available = snapshot_available_at(db, snapshot["id"])
    return {
        "snapshot": snapshot,
        "available_at": available,
        "verify_seconds": round(verified - started, 1),
        "adopt_seconds": round(adopted - verified, 2),
        "admission_seconds": round(time.monotonic() - adopted, 3),
    }


def run_panel(tmp_path: Path, scale: Scale, processes: int) -> dict:
    """Logs, cuts and adoptions of a whole panel; what was measured on the way."""
    rss, world = RssGrowth(), World(tmp_path)
    windows = fold_windows(session_days(scale.sessions), scale)
    stages = {FULL: [], f"train-{scale.folds:02d}": []}
    targets: dict[int, list[tuple[Window, Path]]] = {shard: [] for shard in range(SHARDS)}
    for window in windows:
        for shard in range(SHARDS):
            path = world.root / "folds" / window.name / connector(shard)
            if window.name in stages:
                stages[window.name].append(request_cut(world, shard, window.shape))
                path = world.path(stages[window.name][-1]).parent
            targets[shard].append((window, path))

    # Spawned and used once, so that each process's memory is that of one connector.
    pool = ProcessPoolExecutor(
        processes, mp_context=multiprocessing.get_context("spawn"), max_tasks_per_child=1
    )
    with pool:
        built = [
            pool.submit(build_shard, world.root, shard, scale, targets[shard])
            for shard in range(SHARDS)
        ]
        shards = [future.result() for future in built]

    unique: dict[str, int] = {}
    full_bytes = listed_bytes = 0
    for shard in range(SHARDS):
        for window, path in targets[shard]:
            segments = json.loads((path / CUT_MANIFEST).read_bytes())["segments"]
            size = sum(segment["size"] for segment in segments)
            # The full copy counts as stored too: the folds may add a fifth of it, no more.
            unique.update((segment["sha256"], segment["size"]) for segment in segments)
            if window.name == FULL:
                full_bytes += size
            else:
                listed_bytes += size
    return {
        "shards": shards,
        "full_bytes": full_bytes,
        "unique_copies": sum(unique.values()) / full_bytes,
        "listed_copies": listed_bytes / full_bytes,
        "stages": {name: adopt_stage(world, members) for name, members in stages.items()},
        "rss_growth_mib": round(rss.mib(), 1),
    }


def panel_rows(scale: Scale) -> int:
    restated = SHARDS * (scale.sessions - RESTATED_AFTER)
    return scale.names * scale.sessions * len(FIELDS) + restated


def check_panel(found: dict, scale: Scale) -> None:
    assert sum(shard["rows"] for shard in found["shards"]) == panel_rows(scale)
    full = found["stages"][FULL]
    assert full["snapshot"]["row_count"] == panel_rows(scale)
    for name, stage in found["stages"].items():
        assert stage["snapshot"]["created"] is True, name
        assert stage["available_at"] == stage["snapshot"]["available_at"], name
        assert stage["admission_seconds"] <= MAX_ADMISSION_SECONDS, name
    growth = [found["rss_growth_mib"], *(shard["rss_growth_mib"] for shard in found["shards"])]
    assert max(growth) <= MAX_RSS_GROWTH_MIB
    assert found["unique_copies"] <= MAX_UNIQUE_COPIES < found["listed_copies"]


def test_a_full_panel_goes_from_its_logs_to_admitted_stages(tmp_path, capsys):
    scale, processes = Scale(), int(os.environ.get(ENV_PROCESSES, "1"))
    try:
        found = run_panel(tmp_path, scale, processes)
    finally:
        shutil.rmtree(tmp_path / "data", ignore_errors=True)  # gigabytes, even after a failure
    with capsys.disabled():
        print("\n" + json.dumps(found, indent=1))
    check_panel(found, scale)


# -- the worker ----------------------------------------------------------------------------------

WORKER_MONTHS = 188  # of eight connectors: 1,504 segments


def many_segments(world: World) -> tuple[dict, dict[str, bytes]]:
    """An adopted cut of one row a month and connector, and its files' bytes."""
    months = [f"{2005 + n // 12}-{n % 12 + 1:02d}-03" for n in range(WORKER_MONTHS)]
    window = Window("worker", months[0], months[-1])
    request_ids = []
    for shard in range(SHARDS):
        log = DatedRowLog(world.root / "logs" / connector(shard) / "rows.jsonl")
        log.append(
            [
                _observation(shard, shard, "close", number, day, f"{day}T22:00:00Z")
                for number, day in enumerate(months)
            ],
            recorded_at=RECORDED,
        )
        request_ids.append(request_cut(world, shard, window.shape))
        write_segmented_cut(
            log,
            world.path(request_ids[-1]).parent,
            store=world.segments,
            sources=[CutSource(connector(shard), "synthetic", "source")],
            **window.shape,
        )
    snapshot = adopt_stage(world, request_ids)["snapshot"]
    with _connect(world.state / "tessera.sqlite3") as db:
        [(manifest,)] = db.execute(
            "SELECT content FROM snapshot_chunks WHERE owner_id=? AND relative_path=?",
            (snapshot["id"], CUT_MANIFEST),
        ).fetchall()
    files = {CUT_MANIFEST: manifest}
    for segment in json.loads(manifest)["segments"]:
        files[segment["path"]] = world.segments.path(segment["sha256"]).read_bytes()
    return snapshot, files


def lease_snapshot(world: World, snapshot: dict) -> tuple[dict, dict]:
    """Release a snapshot to a self-hosted worker and lease it a task that reads it."""
    state, owner, project_id = world.state, world.owner, world.project["id"]
    worker = _worker(state, owner, project_id, "worker-token")
    install_trust({"local-docker": (DERIVED, [worker["id"]])})  # conftest resets it
    release = {
        "expected_digest": snapshot["digest"],
        "worker_principal_id": worker["id"],
        "classification": "private_derived",
        "permits_worker_transfer": True,
        "rationale": "Synthetic panel release.",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
    }
    SnapshotReleaseStore(state).release_snapshot(
        owner, snapshot["id"], "release", canonical_digest(release), release
    )
    task = _task(state, owner, project_id, snapshot["digest"], "First")
    execution = ExecutionStore(state)
    limits = {
        "expected_revision": 0,
        "currency": "USD",
        "monetary_limit_cents": 100,
        "max_concurrency": 1,
    }
    execution.configure_project_execution(
        owner, project_id, "limits", canonical_digest(limits), limits
    )
    payload = _grant_payload(task, worker, snapshot)
    _, grant = execution.issue_execution_grant(
        owner, project_id, "grant", canonical_digest(payload), payload
    )
    _, lease = execution.acquire_execution_lease(worker, grant["id"], "lease", "lease")
    return worker, lease


def test_a_composed_input_of_1500_segments_starts_on_the_self_hosted_worker(tmp_path):
    """The real control API and worker runtime; only the container driver is a fake.

    No heartbeat is sent while the input is staged, as the worker service sends none then: it
    must be staged before control takes the worker for disconnected (``HEARTBEAT_MAX_AGE``)."""
    world = World(tmp_path)
    adopted, files = many_segments(world)
    assert len(files) - 1 == SHARDS * WORKER_MONTHS >= 1500
    composed = _compose(
        SnapshotCompositionStore(world.state),
        world.owner,
        world.project["id"],
        "panel",
        [_source("cut", adopted)],
        [("cut", files)],
    )[1]
    worker, lease = lease_snapshot(world, composed)
    inputs = tmp_path / "private-inputs"
    inputs.mkdir(mode=0o700)
    adapter = FakeAdapter()
    with CpuRuntime(
        tmp_path / "runtime", inputs, ApiChannel(world.state), adapter, worker_id=worker["id"]
    ) as runtime:
        runtime.start(lease["id"], lease["epoch"])
        staged = Path(runtime.operation.input_directory)
        delivered = {
            path.relative_to(staged).as_posix(): path.read_bytes()
            for path in staged.rglob("*")
            if path.is_file()
        }
    assert delivered == {f"cut/{path}": content for path, content in files.items()}
    assert "start" in adapter.calls and adapter.state == "running"
