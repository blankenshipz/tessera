"""The threads of the agent host: one worker per agent, beside the supervisor's control thread.

A worker drives one agent's runs and nothing else, so a long run holds up only its own agent. The
control thread reads every agent's inbox, reports for it and tells its worker what it may do. An
SQLite connection belongs to the thread that opened it, so each worker opens the store itself; the
store's transactions are what the threads agree through. ``HostShared`` holds the little that is
only in memory.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Orders:
    """What the control thread last read for an agent: whether it is held, and the runs the owner
    stopped. A worker makes one pass for each; with none it starts and resumes nothing."""

    paused: bool = False
    killed: bool = False
    stopped: set[str] = field(default_factory=set)


@dataclass
class HostShared:
    """What the control thread and the workers both use to report. Each entry is one agent's."""

    directives: dict[str, dict[str, Any]] = field(default_factory=dict)
    watchdog_state: dict[str, str] = field(default_factory=dict)
    reported: dict[str, Any] = field(default_factory=dict)
    report_backoff: dict[str, Any] = field(default_factory=dict)
    legacy_health: set[str] = field(default_factory=set)
    # The state and run a worker last reported by name; the control thread's reports keep them.
    said: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    # The loop that drives the agent's runs: it holds the involvement level it last read.
    loops: dict[str, Any] = field(default_factory=dict)
    _locks: dict[str, Any] = field(default_factory=dict)

    def lock(self, agent: str) -> Any:
        """Held while the agent's report is built and sent, so no log line is sent twice."""
        return self._locks.setdefault(agent, threading.RLock())


class AgentWorker(threading.Thread):
    """One agent's thread. ``body`` opens what it needs, then takes ``next_orders`` until None.

    Whatever ends ``body`` ends only this thread; ``error`` names it for the control thread. The
    thread is a daemon: a process that must exit does not wait for a model call, and the run
    resumes from its log at the next start."""

    def __init__(self, agent: str, body: Callable[[AgentWorker], None]):
        super().__init__(name=f"agent-{agent}", daemon=True)
        self.agent, self._body = agent, body
        self._changed = threading.Condition()
        self._orders: Orders | None = None
        self._stopped: set[str] = set()  # kept until a pass takes them, whatever comes between
        self.stopping = False
        self.passes = 0
        self.error: str | None = None

    def run(self) -> None:
        try:
            self._body(self)
        except BaseException as error:  # noqa: BLE001 - this agent's thread only
            self.error = type(error).__name__

    def give(self, orders: Orders) -> None:
        """Allow one pass under ``orders``. A busy worker makes it next, with the newest ones."""
        with self._changed:
            self._stopped |= orders.stopped
            self._orders = orders
            self._changed.notify_all()

    def withdraw(self) -> None:
        """The agent's inbox could not be read: a pass not begun yet is not allowed any more."""
        with self._changed:
            self._orders = None

    def stop(self) -> None:
        """End the thread after the pass it is in."""
        with self._changed:
            self.stopping = True
            self._changed.notify_all()

    def next_orders(self) -> Orders | None:
        with self._changed:
            self._changed.wait_for(lambda: self.stopping or self._orders is not None)
            if self.stopping or self._orders is None:
                return None
            found = Orders(self._orders.paused, self._orders.killed, self._stopped)
            self._orders, self._stopped = None, set()
            return found


@contextmanager
def snapshot(db: sqlite3.Connection) -> Iterator[None]:
    """Reads that all see the store at one moment, while other threads write to it."""
    db.execute("BEGIN")
    try:
        yield
    finally:
        db.rollback()


__all__ = ["AgentWorker", "HostShared", "Orders", "snapshot"]
