"""A guardian restart closes a claimed post-stop events read that has no result (v0.150.0 R2).

Fakes only: no provider, no network, no credentials."""

import sqlite3
import time

from tessera_control.salad_custody import CustodyBinding, SaladCustody
from tessera_control.salad_guardian import (
    START_EVENTS_ATTEMPT,
    START_EVENTS_PREFIX,
    GuardianAssignment,
    ProviderObservation,
    SaladGuardian,
)

OPERATION = "operation"


def _guardian(tmp_path, custody, clock):
    def observe(a):
        return ProviderObservation(
            a.organization,
            a.provider_project,
            a.group_id,
            a.group_name,
            "unallocated",
            a.image_digest,
            "pending",
            clock[0],
            instance_count=1,
            group_started=True,
            machine_ids=("m1",),
        )

    return SaladGuardian(
        tmp_path / "guardian.db",
        custody=custody,
        observe=observe,
        stop=lambda a: "pending",
        clock=lambda: clock[0],
    )


def _results(guardian):
    return guardian.db.execute(
        "SELECT kind FROM events WHERE operation=? AND substr(kind,1,?)=?",
        (OPERATION, len(START_EVENTS_PREFIX), START_EVENTS_PREFIX),
    ).fetchall()


def _setup(tmp_path):
    tmp_path.chmod(0o700)
    clock = [100.0]
    binding = CustodyBinding("tenant", "project", OPERATION, 1, "artifact")
    custody = SaladCustody(tmp_path / "custody.db", clock=lambda: clock[0])
    custody.register(binding, byte_cap=10, file_cap=1)
    guardian = _guardian(tmp_path, custody, clock)
    guardian.arm(
        GuardianAssignment(
            binding,
            "org",
            "provider-project",
            "group-id",
            "attempt-operation",
            "unallocated",
            "sha256:image",
            100 + 3600,
        )
    )
    return guardian, custody, clock


def test_restart_records_unavailable_once_for_a_marker_without_result(tmp_path):
    guardian, custody, clock = _setup(tmp_path)
    guardian.cancel(OPERATION)
    assert guardian.claim_start_events_read(OPERATION) is True
    assert _results(guardian) == []  # the read was in flight / waiting when the process died
    guardian.close()

    restarted = _guardian(tmp_path, custody, clock)
    (row,) = _results(restarted)
    assert row[0].startswith(START_EVENTS_PREFIX)
    assert '"outcome":"unavailable"' in row[0]
    assert restarted.claim_start_events_read(OPERATION) is False  # never retried
    restarted.close()

    again = _guardian(tmp_path, custody, clock)
    assert len(_results(again)) == 1  # idempotent on a second restart
    markers = again.db.execute(
        "SELECT count(*) FROM events WHERE operation=? AND kind=?",
        (OPERATION, START_EVENTS_ATTEMPT),
    ).fetchone()[0]
    assert markers == 1
    again.close()


def test_restart_keeps_a_recorded_result(tmp_path):
    guardian, custody, clock = _setup(tmp_path)
    guardian.cancel(OPERATION)
    assert guardian.claim_start_events_read(OPERATION) is True
    guardian.record_start_events(
        OPERATION, dict(outcome="empty", events=[], exit_codes=[], machines=0)
    )
    guardian.close()

    restarted = _guardian(tmp_path, custody, clock)
    (row,) = _results(restarted)
    assert '"outcome":"empty"' in row[0]
    restarted.close()


def test_restart_without_a_marker_records_nothing(tmp_path):
    guardian, custody, clock = _setup(tmp_path)
    guardian.cancel(OPERATION)
    guardian.close()
    restarted = _guardian(tmp_path, custody, clock)
    assert _results(restarted) == []
    restarted.close()


def test_restart_sweep_is_one_pass_over_a_large_events_table(tmp_path):
    # The events table is never pruned; the sweep must not scan it once per claimed marker.
    tmp_path.chmod(0o700)
    clock = [100.0]
    custody = SaladCustody(tmp_path / "custody.db", clock=lambda: clock[0])
    _guardian(tmp_path, custody, clock).close()  # the guardian's own schema
    operations = 20_000
    quota = START_EVENTS_PREFIX + '{"outcome":"log_quota_exhausted"}'
    rows = []
    for i in range(operations):
        operation = f"op-{i:06d}"
        rows += [(operation, 1.0, f"poll:{n}") for n in range(20)]
        if i % 4 == 3:
            continue  # no claim: nothing to close
        rows.append((operation, 2.0, START_EVENTS_ATTEMPT))
        if i % 4 == 1:  # a result already recorded: kept as the only one
            rows.append((operation, 3.0, START_EVENTS_PREFIX + '{"outcome":"empty"}'))
        elif i % 4 == 2:  # a result in a row before the claim's row still counts
            rows.insert(-1, (operation, 1.5, quota))
    with sqlite3.connect(tmp_path / "guardian.db") as db:
        db.executemany("INSERT INTO events(operation,at,kind) VALUES(?,?,?)", rows)
    db.close()

    started = time.perf_counter()
    restarted = _guardian(tmp_path, custody, clock)
    elapsed = time.perf_counter() - started
    print(f"guardian start with sweep over {len(rows)} events: {elapsed:.3f}s")
    assert elapsed < 5.0  # quadratic took minutes at this size; one pass takes well under 1 s

    results = dict(
        restarted.db.execute(
            "SELECT operation, group_concat(kind, '|') FROM events "
            "WHERE substr(kind,1,?)=? GROUP BY operation",
            (len(START_EVENTS_PREFIX), START_EVENTS_PREFIX),
        ).fetchall()
    )
    assert len(results) == 15_000
    for i in range(operations):
        result = results.get(f"op-{i:06d}")
        if i % 4 == 0:
            assert result == START_EVENTS_PREFIX + (
                '{"events":[],"exit_codes":[],"machines":0,"outcome":"unavailable"}'
            )
        elif i % 4 == 1:
            assert result == START_EVENTS_PREFIX + '{"outcome":"empty"}'
        elif i % 4 == 2:
            assert result == quota
        else:
            assert result is None
    total = restarted.db.execute("SELECT count(*) FROM events").fetchone()[0]
    restarted.close()

    again = _guardian(tmp_path, custody, clock)
    assert again.db.execute("SELECT count(*) FROM events").fetchone()[0] == total  # idempotent
    again.close()
