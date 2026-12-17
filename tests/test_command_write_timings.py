"""A slow control command write says where its time went: lock wait, body, COMMIT, code site.

The two ``slow_write_transaction`` lines ``_mutate`` writes (``command_write`` from the start,
``command_write_held`` from the lock) carry ``wait_ms``, ``body_ms``, ``commit_ms`` and the
calling code site, never the request path (which names resources) or data. The executor's
live check stderr classifier still reduces the longer line to its closed token.
"""

from __future__ import annotations

import logging
import re

from test_execution import _owner

from tessera_control import sqlite_diagnostics
from tessera_control.campaign_salad_executor import (
    LIVE_CHECK_STDERR_SLOW_WRITE,
    live_check_stderr_class,
    live_check_stderr_tokens,
)
from tessera_control.store import Forbidden, Store, command_write_detail, initialize_state

LINE = re.compile(
    r"slow_write_transaction op=(command_write|command_write_held) held_ms=[0-9]+ "
    r"wait_ms=([0-9]+|-) body_ms=([0-9]+|-) commit_ms=([0-9]+|-) site=(\S+)"
)


def _lines(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("slow_write_transaction op=command_write")
    ]


def test_a_slow_command_write_names_wait_body_commit_and_site(tmp_path, caplog, monkeypatch):
    state = tmp_path / "state"
    initialize_state(state)
    store = Store(state)
    human = _owner(state)
    monkeypatch.setattr(sqlite_diagnostics, "SLOW_WRITE_THRESHOLD_MS", -1.0)
    with caplog.at_level(logging.WARNING, logger="tessera_control.sqlite_diagnostics"):
        store.create_project(human, "key-secret-name", "digest", {"name": "do-not-log-me"})
    lines = _lines(caplog)
    assert sorted(LINE.fullmatch(line).group(1) for line in lines) == [
        "command_write",
        "command_write_held",
    ]
    for line in lines:
        _op, wait, body, commit, site = LINE.fullmatch(line).groups()
        assert "-" not in (wait, body, commit)  # a committed write ran every phase
        assert site.startswith("test_command_write_timings.py:")
        assert site.endswith(":test_a_slow_command_write_names_wait_body_commit_and_site")
        assert "/projects" not in line and "do-not-log-me" not in line
        assert "key-secret-name" not in line


def test_a_refused_command_still_logs_its_timings(tmp_path, caplog, monkeypatch):
    state = tmp_path / "state"
    initialize_state(state)
    store = Store(state)
    human = {**_owner(state), "project_id": "project_x"}  # project-scoped: refused in the body
    monkeypatch.setattr(sqlite_diagnostics, "SLOW_WRITE_THRESHOLD_MS", -1.0)
    with caplog.at_level(logging.WARNING, logger="tessera_control.sqlite_diagnostics"):
        try:
            store.create_project(human, "k", "d", {"name": "n"})
        except Forbidden:
            pass
    lines = _lines(caplog)
    assert lines
    for line in lines:
        _op, wait, body, commit, _site = LINE.fullmatch(line).groups()
        assert wait != "-" and body != "-" and commit is not None


def test_the_detail_marks_phases_that_never_ran():
    # No lock was ever taken: all the time is wait.
    assert command_write_detail(0.0, None, None, None, 3.7).startswith(
        "wait_ms=3700 body_ms=- commit_ms=- site="
    )
    # Lock after 3.733 s, body 0.2 s, commit 0.05 s.
    assert command_write_detail(0.0, 3.733, 3.933, 3.983, 3.99).startswith(
        "wait_ms=3733 body_ms=200 commit_ms=50 site="
    )
    # A COMMIT that raised ends where the write ended.
    assert command_write_detail(0.0, 1.0, 2.0, None, 2.5).startswith(
        "wait_ms=1000 body_ms=1000 commit_ms=500 site="
    )


def test_the_executor_stderr_classifier_accepts_the_longer_line(tmp_path, caplog, monkeypatch):
    state = tmp_path / "state"
    initialize_state(state)
    store = Store(state)
    human = _owner(state)
    monkeypatch.setattr(sqlite_diagnostics, "SLOW_WRITE_THRESHOLD_MS", -1.0)
    with caplog.at_level(logging.WARNING, logger="tessera_control.sqlite_diagnostics"):
        store.create_project(human, "k", "d", {"name": "n"})
    lines = _lines(caplog)
    assert len(lines) == 2
    stderr = ("\n".join(lines) + "\n").encode()
    assert live_check_stderr_tokens(stderr) == {LIVE_CHECK_STDERR_SLOW_WRITE: 2}
    assert live_check_stderr_class(stderr) == LIVE_CHECK_STDERR_SLOW_WRITE
    # The field shape from the Dec 16 smoke, with the new timings appended.
    field = (
        b"slow_write_transaction op=command_write_held held_ms=3685 wait_ms=48 body_ms=3610 "
        b"commit_ms=27 site=salad_server.py:1094:request\n"
    )
    assert live_check_stderr_tokens(field) == {LIVE_CHECK_STDERR_SLOW_WRITE: 1}
