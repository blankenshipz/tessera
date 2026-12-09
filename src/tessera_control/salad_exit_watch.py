"""Stop a Salad group whose container process exited non-zero, instead of letting it crash-loop.

A one-shot container that exits with a failing code is restarted by Salad, then moved to a second
machine minutes later; each replacement is billed and the real cause is lost behind an
``allocation_changed`` stop. The system-events read (the one trusted, org-scoped read the service
already makes after a stop) names ``Instance Exited: <code>``. This module watches for that, in a
bounded way, while the frame is still armed, and the service then puts the frame into stop-only
recovery with the closed cause ``container_exited_nonzero`` (the ordinary exact-stop path: the
provider's own read still has to confirm the stop; nothing is inferred).

Only closed tokens are kept: exit codes (integers 0-255) and event names. The container's own
stderr is not in that read (system events carry no process output), so the receipt says so with a
closed token rather than a tail.

After the stop, one container-log read (``_read_container_log``) keeps two things: the closed
20-line tail the receipt carries (``salad_container_log``), and a redacted, 64 KiB-bounded
diagnostic record of the same log (``stage_output_diagnostic``) written to the guardian's own
private ``diagnostics`` directory. The diagnostic is never evidence, never on a receipt and never
an output. A failed read names its closed reason in that record and in the guardian's log line
(ADR 0262), and a read that failed on a transient provider fault, or answered empty because the
provider had not yet ingested the stopped container's last lines, is retried once after
:data:`CONTAINER_LOG_RETRY_SECONDS`.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import UTC, datetime
from typing import Any

from .salad_custody import CustodyBinding
from .salad_events import closed_record, empty_record

NONZERO_EXIT_CAUSE = "container_exited_nonzero"
FAILURE_CLASS = "salad_container_exited_nonzero"
# 137 (SIGKILL, the out-of-memory / platform kill) and 143 (SIGTERM, a platform stop) keep today's
# handling when they come first: they are not an entry failure of the workload. After an earlier
# non-zero exit they are the stop that ended the crash loop.
PLATFORM_EXIT_CODES = frozenset({137, 143})
# Bounded and backing off: reads start 30 s apart and the gap doubles every 4 reads (30, 60,
# 120 s), at most 12 per frame (about 14 minutes), so a healthy long run costs a dozen log
# queries and a crash loop (Salad replaces the machine after minutes) is seen early. A failed
# read doubles the next gap again (capped at 240 s).
WATCH_INTERVAL_SECONDS = 30
WATCH_MAX_INTERVAL_SECONDS = 240
WATCH_MAX_READS = 12
# Every frame's watch reads together, per UTC day: Salad's log query limit is daily (a 429 lasts
# until 00:00 UTC), and the one post-stop read that tells a failed start from a pre-custody
# reallocation (ADR 0196) must still find quota. Past this budget the watch reads nothing more
# that day; a rate-limited answer ends every watch read until the next UTC midnight.
WATCH_DAILY_READ_BUDGET = 240
# Receipt token when no container-log tail is recorded (yet) for a recorded non-zero exit: the
# guardian's one log read has not finished or not been recorded when the receipt is built
# (q-2716 review F4; not ``no_trusted_log_source``, since the read path exists).
STDERR_UNAVAILABLE = {"outcome": "unavailable", "reason": "not_read"}
# ADR 0262: the one container-log read is retried once, this long after a transient provider
# failure or an empty answer (the provider's log ingestion lags the stop it was read after). The
# durable claim still covers both tries: a restart never sends a third.
CONTAINER_LOG_RETRY_SECONDS = 60.0
# Diagnostic reasons the single retry is spent on; a quota, credential or gone group is final.
_RETRY_REASONS = frozenset({"provider_unavailable", "empty"})
_LOG = logging.getLogger(__name__)


def container_log_failure_reason(error: BaseException) -> str:
    """The closed ``stage_output_diagnostic`` reason a failed container-log read names.

    Read only from the transport's closed diagnostics (``ProviderUnknown`` reason/detail) and
    the exception type; never from a message, body or path."""
    reason = getattr(error, "reason", None)
    detail = getattr(error, "detail", None)
    if detail == "rate_limited":
        return "log_quota_exhausted"
    if isinstance(error, TimeoutError) or detail == "timeout":
        return "provider_unavailable"
    if reason in {"credential_unavailable", "credential_rejected"} or (
        type(error) is ValueError and error.args == ("credential_unavailable",)
    ):
        return "credential_unavailable"
    if reason == "malformed_response":
        return "malformed_response"
    if reason == "group_gone":
        return "container_gone"
    if reason == "provider_unavailable":
        return "provider_unavailable"
    return "read_failed"


def _failure_tokens(error: BaseException) -> str:
    """Closed ``key=token`` pairs of a failed read for the guardian's log; never a value."""
    import re

    shape = re.compile(r"[a-z][a-z0-9_]{0,63}")
    parts = [f"error_type={type(error).__name__[:64]}"]
    for key in ("reason", "detail", "field", "request_kind"):
        value = getattr(error, key, None)
        if type(value) is str and shape.fullmatch(value):
            parts.append(f"{key}={value}")
    return " ".join(parts)


def _utc_day() -> str:
    """Salad's log limit resets at 00:00 UTC: the wall-clock UTC date, never a monotonic clock."""
    return datetime.now(UTC).date().isoformat()


def nonzero_exit_codes(record: Any) -> list[int]:
    """The non-zero, non-platform exit codes of a closed start-events record that names an exit,
    when the earliest non-zero exit is the workload's own.

    Codes are in first-seen order (``salad_events``). A crash loop the guardian stopped first
    reads ``[1, 137]``: the entry failed (1) before the stop's kill (137), so it is the
    workload's failure. A kill or platform stop that came first (``[137, ...]``, ``[143, ...]``)
    keeps today's handling: it is not an entry failure."""
    closed = closed_record(record)
    if closed is None or closed["outcome"] != "read" or "instance_exited" not in closed["events"]:
        return []
    nonzero = [code for code in closed["exit_codes"] if code != 0]
    if not nonzero or nonzero[0] in PLATFORM_EXIT_CODES:
        return []
    return [code for code in nonzero if code not in PLATFORM_EXIT_CODES]


def container_exit_receipt(record: Any, container_log: Any = None) -> dict[str, Any] | None:
    """Receipt evidence for a recorded non-zero exit, or None (every other receipt is unchanged).

    ``stderr_tail`` is the guardian's one bounded, sanitized container-log tail
    (``salad_container_log``: untrusted text, marked so) when it recorded one, else a closed
    ``unavailable`` token."""
    from .salad_container_log import closed_container_log

    codes = nonzero_exit_codes(record)
    if not codes:
        return None
    tail = closed_container_log(container_log)
    return {
        "exit_codes": codes,
        "stderr_tail": tail if tail is not None else dict(STDERR_UNAVAILABLE),
    }


def failure_detail(record: Any) -> str | None:
    codes = nonzero_exit_codes(record)
    if not codes:
        return None
    return (
        f"{FAILURE_CLASS}: the container process exited with code {codes[0]}; the group was "
        "stopped instead of letting the provider restart it (log tail: receipt "
        "guardian_container_exit)"
    )[:500]


class ContainerExitWatch:
    """Mixin for ``SaladSafetyService``: a throttled, off-thread events read while armed."""

    def _init_exit_watch(self):
        self._exit_watch = {}
        # Watch reads per UTC day, and the UTC day until which a rate limit stops every watch.
        self._exit_watch_day = dict(day=None, reads=0, quota_day=None)
        # Finished container-log reads, (operation, closed value[, diagnostic, tokens]),
        # recorded on the loop thread.
        self._container_log_done = []
        # ADR 0262: one delayed retry of a transient or empty log read (tests set 0 or a fake).
        self._container_log_retry_seconds = CONTAINER_LOG_RETRY_SECONDS
        self._container_log_sleep = time.sleep
        # The guardian's private diagnostics directory (set by the service); None: log only.
        self._diagnostics_dir = getattr(self, "_diagnostics_dir", None)

    def _read_container_log(self, row):
        """After a recorded non-zero exit: one durable-claimed ``read_logs`` of the exact group,
        off the loop thread; the bounded, sanitized tail is recorded by a later pass
        (``_drain_container_logs``). A failed or rate-limited read records a closed token and
        is never repeated past its one delayed retry (ADR 0262). A sealed run
        (``data_class_sealed``, told by control at reserve) is never read: the claim records the
        closed ``data_class_sealed`` token instead. Nothing here raises."""
        from .salad_container_log import summarize_container_log, unavailable
        from .stage_output_diagnostic import unavailable_record

        source = "salad_container_log"
        try:
            if row.get("data_class_sealed"):
                if self.guardian.claim_container_log_read(row["operation"]):
                    self._container_log_done.append(
                        (row["operation"], unavailable("data_class_sealed"))
                    )
                return
            if not row["provider_id"] or not self.guardian.claim_container_log_read(
                row["operation"]
            ):
                return
            operation, provider_id = row["operation"], row["provider_id"]
            done = self._container_log_done
            if self._exit_watch_day.get("quota_day") == _utc_day():
                done.append(
                    (
                        operation,
                        unavailable("log_quota_exhausted"),
                        unavailable_record(source, "combined", "log_quota_exhausted"),
                        "",
                    )
                )
                return
            retry_seconds = getattr(self, "_container_log_retry_seconds", 0.0)
            sleep = getattr(self, "_container_log_sleep", time.sleep)

            def attempt():
                try:
                    observation = self._bounded_send(row, "read_logs", provider_id).observation
                    value = observation["container_log"]
                    if type(value) is not dict:
                        value = summarize_container_log(None)
                    output = observation.get("container_output")
                    if output is None:
                        output = unavailable_record(source, "combined", "read_failed")
                    return value, output, ("empty" if value.get("outcome") == "empty" else None), ""
                except Exception as error:
                    reason = container_log_failure_reason(error)
                    limited = reason == "log_quota_exhausted"
                    value = unavailable("log_quota_exhausted" if limited else "read_failed")
                    output = unavailable_record(source, "combined", reason)
                    return value, output, reason, _failure_tokens(error)

            def read():
                value, output, why, tokens = attempt()
                if why in _RETRY_REASONS and retry_seconds > 0:
                    sleep(retry_seconds)
                    if self._exit_watch_day.get("quota_day") != _utc_day():
                        retried = attempt()
                        # An empty retry keeps an earlier failure's reason; anything else wins.
                        if retried[2] != "empty" or why == "empty":
                            value, output, why, tokens = retried
                done.append((operation, value, output, tokens))

            threading.Thread(target=read, name="container-log-read", daemon=True).start()
        except Exception:
            self.diagnostic_write_failures += 1

    def _drain_container_logs(self):
        """Record finished container-log reads (loop thread only). Nothing here raises.

        Each entry is ``(operation, tail)`` or ``(operation, tail, diagnostic, tokens)``: the
        closed tail goes to the guardian's record (and so the receipt); the diagnostic record is
        written to the guardian's private diagnostics directory and summarized in its log, and
        is never recorded anywhere a receipt or output reads (ADR 0262)."""
        from .salad_container_log import unavailable
        from .stage_output_diagnostic import summary, unavailable_record, write_diagnostic

        while self._container_log_done:
            entry = self._container_log_done.pop(0)
            operation, value = entry[0], entry[1]
            output = entry[2] if len(entry) > 2 else None
            tokens = entry[3] if len(entry) > 3 else ""
            try:
                if self._operation_sealed(operation):
                    # Sealed after the read began (a later reserve): the tail is never stored.
                    value = unavailable("data_class_sealed")
                    output = unavailable_record("salad_container_log", "combined", value["reason"])
                self.guardian.record_container_log(operation, value)
            except Exception:
                self.diagnostic_write_failures += 1
            if output is None:
                continue
            try:
                line = summary(output)
                _LOG.warning(
                    "salad container log for operation %s: %s%s",
                    operation if type(operation) is str and operation.isalnum() else "?",
                    line,
                    f" ({tokens})" if tokens else "",
                )
                directory = getattr(self, "_diagnostics_dir", None)
                if directory is not None and type(operation) is str and operation.isalnum():
                    if write_diagnostic(directory, f"{operation}.container_output", [output]):
                        continue
                    self.diagnostic_write_failures += 1
            except Exception:
                self.diagnostic_write_failures += 1

    def _operation_sealed(self, operation):
        """True when the operation's reservation is recorded sealed; False when unknown (the
        read-time gate in ``_read_container_log`` already refused every sealed row)."""
        try:
            found = self.db.execute(
                "SELECT data_class_sealed FROM reservations WHERE operation=?", (operation,)
            ).fetchone()
        except Exception:
            return False
        return bool(found is not None and found[0])

    def _watch_budget_open(self):
        """True while today's watch budget has room and no rate limit was seen today."""
        today = _utc_day()
        budget = self._exit_watch_day
        if budget["day"] != today:
            budget.update(day=today, reads=0)
        if budget["quota_day"] == today:
            return False
        return budget["reads"] < WATCH_DAILY_READ_BUDGET

    def _watch_container_exit(self, reservation):
        """Nothing here raises. Loop thread only (the read itself runs on a daemon thread)."""
        self._drain_container_logs()
        try:
            state = self._exit_watch.setdefault(
                reservation,
                dict(reads=0, failures=0, next=0.0, thread=None, result=None, stopped=False),
            )
            if state["stopped"]:
                return
            if state["result"] is not None:
                result, state["result"] = state["result"], None
                outcome = result[1].get("outcome")
                if outcome == "log_quota_exhausted":
                    # Salad's daily log limit: no watch reads again until 00:00 UTC.
                    self._exit_watch_day["quota_day"] = _utc_day()
                if outcome in {"log_quota_exhausted", "unavailable"}:
                    state["failures"] += 1
                    state["next"] = max(
                        state["next"], self.clock() + self._watch_gap(state, failed=True)
                    )
                    return
                state["failures"] = 0
                self._act_on_exit_read(reservation, state, result)
                return
            thread = state["thread"]
            if thread is not None and thread.is_alive():
                return
            now = self.clock()
            row = self._row(reservation)
            if (
                now < state["next"]
                or state["reads"] >= WATCH_MAX_READS
                or not row["provider_id"]
                or row["recovery"]
                or row["output"]
                or not row["seen_running"]
            ):
                return
            guardian = self.guardian.status(row["operation"])
            if guardian["status"] != "armed" or guardian["reason"] != "armed":
                return  # already stopping (any cause): the one post-stop read covers it
            if not self._watch_budget_open():
                return
            self._exit_watch_day["reads"] += 1
            state["reads"] += 1
            state["next"] = now + self._watch_gap(state)
            operation, provider_id = row["operation"], row["provider_id"]

            def read():
                try:
                    observation = self._bounded_send(row, "read_events", provider_id).observation
                    record = dict(
                        outcome="empty" if observation.get("empty") else "read",
                        events=observation["events"],
                        exit_codes=observation["exit_codes"],
                        machines=observation["machines"],
                    )
                except Exception as error:
                    limited = getattr(error, "detail", None) == "rate_limited"
                    record = empty_record("log_quota_exhausted" if limited else "unavailable")
                state["result"] = (operation, record)

            thread = threading.Thread(target=read, name="exit-watch-read", daemon=True)
            state["thread"] = thread
            thread.start()
        except Exception:
            self.diagnostic_write_failures += 1

    @staticmethod
    def _watch_gap(state, *, failed=False):
        """Seconds to the next read: doubling every 4 reads, doubling again per failed read."""
        gap = WATCH_INTERVAL_SECONDS * 2 ** (max(state["reads"] - 1, 0) // 4)
        if failed:
            gap *= 2 ** min(state["failures"], 4)
        return min(gap, WATCH_MAX_INTERVAL_SECONDS)

    def _act_on_exit_read(self, reservation, state, result):
        operation, record = result
        if not nonzero_exit_codes(record):
            return
        row = self._row(reservation)
        if row["recovery"] or row["output"]:
            return
        # Keep the evidence first (the later post-stop read is then a no-op), then fence.
        self.guardian.record_start_events(operation, record)
        with self.db:
            self._first_recovery_cause(reservation, NONZERO_EXIT_CAUSE)
            self.db.execute(
                "UPDATE reservations SET recovery=1 WHERE reservation=?", (reservation,)
            )
            self._frame_note(
                reservation,
                "container_exited_nonzero",
                {"exit_codes": nonzero_exit_codes(record)},
                once=True,
            )
        state["stopped"] = True
        if self.inputs:
            self.inputs.drop(operation)
        try:
            self.custody.close_writers(CustodyBinding(**json.loads(row["binding"])))
        finally:
            self.guardian.arm(self._assignment(self._row(reservation)), stop_only=True)
            self._cancel(operation)
            # Why it exited: one bounded container-log tail for the receipt (after the stop).
            self._read_container_log(row)
