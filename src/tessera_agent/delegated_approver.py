"""The delegated approver: a separate service that asks for in-delegation approvals (ADR 0353).

A hosted agent never approves its own campaign, and the server refuses its principal and its run
tree (``self_approval``). This process (``tessera-approver.service``) is the other party: it has
its own non-owner, non-human credential and its own run tree, lists the campaigns waiting under
the configured owner-signed delegations and asks for each one's delegated approval
(``POST /campaigns/{id}/delegated-approval``).

It decides nothing. The control plane evaluates the delegation's written terms under its write
lock and answers approved or ``outside_delegation``; the filters here (re-runs, campaigns not
routed to the delegation) can only ask for less.

One tick: read the pause and kill flags (unreadable: ask for nothing), read each delegation's
waiting campaigns, ask for those not yet answered (the flags are read again before each request),
record, report health.

Health has two parts. ``state`` is the operator's signal: anything but ``ok`` needs a look.
``serving`` says, for each configured delegation, whether campaigns under it are being asked for
(``ok``) or why not; one ended delegation or one refused campaign does not stop the others.

Local record. ``decisions.jsonl`` in the state directory is append-only and flushed to disk. An
``attempt`` line is written before each request and an ``outcome`` line after it. The idempotency
key is derived from the delegation, campaign, revision and spec digest, so a request repeated
after a crash replays the server's stored answer and never approves twice. An escalated or
refused campaign is not asked about again until its revision or digest changes, an operator runs
``recheck``, or (when the ceiling was the only reason) what the delegation has committed changes.

Exit codes: 78 for a configuration or credential error (never restarted), 75 when the control
plane cannot be reached at start (restarted by systemd), 0 for an orderly stop.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import signal
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from tessera_control.delegation_guidance import explain, explain_reasons
from tessera_control.self_approval import (
    RUN_HEADER,
    RUN_ROOT_HEADER,
    SELF_APPROVAL,
    SELF_APPROVAL_UNDETERMINABLE,
)

from .agent_proposals import valid_agent_name
from .agent_run_log import digest
from .agent_supervisor import HostChannel, HttpControlTransport, ProfileError, _owner_only_file
from .remote_reasoning_store import private_file
from .service_startup import (
    StartupBlocked,
    credential_root,
    refuse_forbidden_environment,
    token_reference,
)
from .standing_loop import KillSwitch

EXIT_CONFIG, EXIT_UNREACHABLE = 78, 75
APPROVER_KIND = "delegated_approver"
TOKEN_CREDENTIAL = "approver-token"
KILL_MARKER = "delegated-approver.kill"
LEDGER_FILE, HEALTH_FILE, LOCK_FILE = "decisions.jsonl", "health.json", "approver.lock"
DECIDE_SCOPE, REPORT_SCOPE = "campaign:decide_delegated", "loop:pause"
# A credential that can submit is an agent host's, not an approver's.
SUBMIT_SCOPES = frozenset({"campaign:submit", "campaign:submit_cleared"})
PAGE, MAX_PAGES = 200, 50
BACKOFF_BASE, BACKOFF_CAP = 30.0, 3600.0
RECHECK_REASONS = frozenset({"ceiling_exceeded", "delegation_budget_reached"})
_NOT_SEPARATE = frozenset({SELF_APPROVAL, SELF_APPROVAL_UNDETERMINABLE})
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_DELEGATION = re.compile(r"deleg_[A-Za-z0-9]{1,64}\Z")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
# A secret in the environment is readable by every child and in /proc: refused by name.
_SECRET_ENV = re.compile(r"TESSERA_[A-Z0-9_]*(TOKEN|SECRET|PASSWORD|API_KEY|CREDENTIAL)\Z")
_CONFIG_FIELDS = frozenset(
    {
        "version",
        "name",
        "project_id",
        "delegation_ids",
        "approve_reruns",
        "approve_unrouted",
        "heartbeat_seconds",
        "max_requests_per_tick",
    }
)


class ControlUnavailable(RuntimeError):
    """The control plane did not answer usefully; ``code`` is a fixed reason code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _Halt(Exception):
    """A stop, or flags that cannot be read, in the middle of a tick: nothing more is asked."""

    def __init__(self, state: str, code: str | None):
        super().__init__(state)
        self.state, self.code = state, code


# -- configuration ----------------------------------------------------------------------------


@dataclass(frozen=True)
class ApproverConfig:
    """One project (an agent credential is bound to one) and the delegations to act under."""

    project_id: str
    delegation_ids: tuple[str, ...]
    name: str = "delegated-approver"
    # Off unless the operator says so: a re-run spends again on work that already failed once.
    approve_reruns: bool = False
    # Off: a campaign that no agent host reported a route for waits for the owner. A campaign
    # routed to the owner or to another delegation is never asked for, whatever this says.
    approve_unrouted: bool = False
    heartbeat_seconds: int = 300
    max_requests_per_tick: int = 20

    @classmethod
    def from_dict(cls, raw: Any) -> ApproverConfig:
        if (
            not isinstance(raw, Mapping)
            or type(raw.get("version")) is not int
            or raw["version"] != 1
        ):
            raise StartupBlocked("config_version_invalid")
        if set(raw) - _CONFIG_FIELDS:
            raise StartupBlocked("config_unknown_field")
        name = raw.get("name", cls.name)
        if not valid_agent_name(name):
            raise StartupBlocked("config_name_invalid")
        project = raw.get("project_id")
        if not isinstance(project, str) or not _ID.match(project):
            raise StartupBlocked("config_project_invalid")
        ids = raw.get("delegation_ids")
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 16
            or not all(isinstance(i, str) and _DELEGATION.match(i) for i in ids)
            or len(set(ids)) != len(ids)
        ):
            raise StartupBlocked("config_delegations_invalid")
        flags = {}
        for field in ("approve_reruns", "approve_unrouted"):
            flags[field] = raw.get(field, False)
            if type(flags[field]) is not bool:
                raise StartupBlocked(f"config_{field}_invalid")
        numbers = {}
        for field, low, high in (
            # The control plane reads no heartbeat above 300 s (``unattended_authority``).
            ("heartbeat_seconds", 10, 300),
            ("max_requests_per_tick", 1, 200),
        ):
            numbers[field] = raw.get(field, getattr(cls, field))
            if type(numbers[field]) is not int or not low <= numbers[field] <= high:
                raise StartupBlocked(f"config_{field}_invalid")
        return cls(project_id=project, delegation_ids=tuple(ids), name=name, **flags, **numbers)


def load_config(path: Path, *, trusted_uids: Iterable[int] = (0,)) -> ApproverConfig:
    """The operator's file: root-owned, no link, not writable by group or others."""
    try:
        raw = _owner_only_file(path, frozenset(trusted_uids), "approver config")
    except ProfileError:
        raise StartupBlocked("config_unreadable_or_untrusted") from None
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):
        raise StartupBlocked("config_not_json") from None
    return ApproverConfig.from_dict(document)


# -- the local record -------------------------------------------------------------------------


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


Ident = tuple[str, str, int, str]


def ident_of(record: Mapping[str, Any]) -> Ident:
    return (
        record["delegation_id"],
        record["campaign_id"],
        record["revision"],
        record["spec_digest"],
    )


class DecisionLedger:
    """Append-only JSON lines with one writer (a lock file). Each line reaches the disk before
    the caller goes on. A torn last line (a crash during an append) is cut on open; any other
    unreadable line refuses the start: a damaged record is never guessed at."""

    def __init__(self, state_dir: Path):
        try:
            state_dir.mkdir(mode=0o700, exist_ok=True)
            info = os.lstat(state_dir)
        except OSError:
            raise StartupBlocked("state_dir_unusable") from None
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise StartupBlocked("state_dir_not_private")
        self.path = state_dir / LEDGER_FILE
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        self._lock = self._fd = -1
        self.last: dict[Ident, dict[str, Any]] = {}
        self.counts = {"approved": 0, "escalated": 0, "refused": 0, "skipped": 0}
        try:
            self._lock = os.open(state_dir / LOCK_FILE, flags, 0o600)
            try:
                fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise StartupBlocked("state_dir_in_use") from None
            self._fd = os.open(self.path, flags | os.O_APPEND, 0o600)
            _fsync_directory(state_dir)
            self._load()
        except OSError:
            self.close()
            raise StartupBlocked("ledger_unusable") from None
        except StartupBlocked:
            self.close()
            raise

    def _load(self) -> None:
        data = self.path.read_bytes()
        whole = data.rfind(b"\n") + 1
        if whole != len(data):
            os.ftruncate(self._fd, whole)
            os.fsync(self._fd)
        for line in data[:whole].splitlines():
            try:
                self._apply(json.loads(line))
            except (ValueError, KeyError, TypeError):
                raise StartupBlocked("ledger_corrupt") from None

    def _apply(self, record: dict[str, Any]) -> None:
        ident, event = ident_of(record), record["event"]
        tries = self.last.get(ident, {}).get("tries", 0)
        if event == "attempt":
            tries += 1
        elif event == "recheck":
            tries = 0
        elif event not in ("outcome", "skipped"):
            raise ValueError("unknown event")
        if event != "recheck":
            result = record.get("result")
            if event == "skipped":
                self.counts["skipped"] += 1
            elif result in self.counts:
                self.counts[result] += 1
        self.last[ident] = {**record, "tries": tries}

    def append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)
        data = line.encode() + b"\n"
        if os.write(self._fd, data) != len(data):
            raise OSError("short ledger write")  # the torn tail is cut at the next start
        os.fsync(self._fd)
        self._apply(record)

    def open_requests(self) -> list[dict[str, Any]]:
        """Requests whose answer was never recorded (a crash or an unclear transport failure)."""
        return [
            r
            for r in self.last.values()
            if r["event"] == "attempt" or r.get("result") == "unavailable"
        ]

    def close(self) -> None:
        for name in ("_fd", "_lock"):
            fd = getattr(self, name)
            if fd >= 0:
                os.close(fd)
                setattr(self, name, -1)


def write_health(state_dir: Path, body: Mapping[str, Any]) -> None:
    """Replace ``health.json`` in one step, so a reader never sees half of it."""
    fd, name = tempfile.mkstemp(prefix=".health-", dir=state_dir)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(body, handle, sort_keys=True)
        os.replace(name, state_dir / HEALTH_FILE)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


# -- the service ------------------------------------------------------------------------------


def idempotency_key(ident: Ident) -> str:
    return "delegated-approval:" + digest(list(ident))[:48]


def _code(value: Any, default: str) -> str:
    return value if isinstance(value, str) and _CODE.match(value) else default


def read_answer(status: int, body: Any, delegation_id: str) -> dict[str, Any]:
    """The control plane's answer as a ledger result. Only a 200 that names an approval under
    this very delegation is ``approved``; anything unclear is ``unavailable`` (asked again with
    the same key)."""
    body = body if isinstance(body, Mapping) else {}
    if status == 200:
        approval = body.get("approval")
        if isinstance(approval, Mapping) and approval.get("delegation_id") == delegation_id:
            return {
                "result": "approved",
                "approval_id": approval.get("id"),
                "delegated_decision_id": body.get("delegated_decision_id"),
            }
        return {"result": "unavailable", "code": "unexpected_answer"}
    if status == 409 and body.get("outside_delegation") is True:
        found = body.get("reasons")
        reasons = [_code(r, "unreadable_reason") for r in found] if isinstance(found, list) else []
        return {"result": "escalated", "code": "outside_delegation", "reasons": sorted(reasons)}
    if status == 409 and body.get("code") in _NOT_SEPARATE:
        return {"result": "refused", "code": body["code"]}
    if status in (401, 403):
        return {"result": "unavailable", "code": "credential_refused"}
    if status in (404, 409):
        # Stale revision or digest, or no longer there: the next list says what is true now.
        return {"result": "conflict", "code": _code(body.get("code"), f"http_{status}")}
    if status in (408, 429) or status >= 500 or status < 400:
        return {"result": "unavailable", "code": f"http_{status}"}
    return {"result": "refused", "code": _code(body.get("code"), f"http_{status}")}


class DelegatedApprover:
    def __init__(
        self,
        config: ApproverConfig,
        transport: Any,
        ledger: Any,
        state_dir: Path,
        *,
        clock: Callable[[], float] = time.time,
        out: Callable[[str], Any] | None = None,
    ):
        self.config, self.transport, self.ledger = config, transport, ledger
        self.state_dir, self.clock = state_dir, clock
        self.kill = KillSwitch(state_dir / KILL_MARKER)
        self.channel = HostChannel(transport, config.project_id)
        self.out = out or (lambda line: print(f"tessera-approver: {line}", file=sys.stderr))
        # This process's own run tree. The random part is why no submitting run can share it.
        stamp = datetime.fromtimestamp(clock(), UTC).strftime("%Y%m%dT%H%M%SZ")
        self.root_run_id = f"{config.name}.{stamp}.{secrets.token_hex(8)}"
        self.ticks = 0
        self.run_id = self.root_run_id
        self._inbox_cursor = 0
        self._reported: tuple[Any, float] | None = None
        self._stopping = False
        self._not_separate = False
        self._serving: dict[str, str] = {}  # what the last tick found, per delegation

    # -- reads --------------------------------------------------------------------------------
    def _get(self, path: str) -> dict[str, Any]:
        try:
            status, _, body = self.transport.request("GET", path, None, None)
        except Exception:  # noqa: BLE001 - never a trace or an address in the log
            raise ControlUnavailable("control_unreachable") from None
        if status in (401, 403):
            raise ControlUnavailable("credential_refused")
        if status == 404:
            raise ControlUnavailable("not_found")
        if status != 200 or not isinstance(body, dict):
            raise ControlUnavailable("control_unreachable")
        return body

    def _flags(self) -> str | None:
        """``killed``, ``paused`` or None. Unreadable raises: then nothing is asked for."""
        if self.kill.engaged():
            return "killed"
        name = quote(self.config.name, safe="")
        inbox = self._get(
            f"{self.channel.base}/agents/{name}/inbox?{urlencode({'after': self._inbox_cursor})}"
        )
        if type(inbox.get("killed")) is not bool or type(inbox.get("paused")) is not bool:
            raise ControlUnavailable("control_unreachable")
        if type(inbox.get("head")) is int:
            self._inbox_cursor = max(self._inbox_cursor, inbox["head"])
        return "killed" if inbox["killed"] else "paused" if inbox["paused"] else None

    def pending(self, delegation_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """(the delegation's state, every campaign waiting under it)."""
        rows: dict[str, dict[str, Any]] = {}
        first: dict[str, Any] = {}
        for page in range(MAX_PAGES):
            query = urlencode({"offset": page * PAGE, "limit": PAGE})
            body = self._get(
                f"/approval-delegations/{quote(delegation_id, safe='')}/pending-campaigns?{query}"
            )
            found = body.get("campaigns")
            if (
                not isinstance(found, list)
                or body.get("delegation_id") != delegation_id
                or body.get("project_id") != self.config.project_id
            ):
                raise ControlUnavailable("unexpected_answer")
            first = first or body
            for row in found:
                if (
                    not isinstance(row, dict)
                    or not isinstance(row.get("campaign_id"), str)
                    or not _ID.match(row["campaign_id"])
                    or type(row.get("revision")) is not int
                    or not isinstance(row.get("spec_digest"), str)
                ):
                    raise ControlUnavailable("unexpected_answer")
                rows[row["campaign_id"]] = row
            if len(found) < PAGE:
                break
        return first, list(rows.values())

    # -- choosing -----------------------------------------------------------------------------
    def _filtered(self, row: Mapping[str, Any]) -> str | None:
        """Why this approver's own settings leave the campaign to the owner (fail closed)."""
        if row.get("is_rerun") is not False and not self.config.approve_reruns:
            return "rerun_not_enabled"
        route = row.get("route")
        if route == "this_delegation":
            return None
        if route in ("owner", "other_delegation"):
            return f"routed_to_{route}"  # the agent's policy decided: no setting overrides it
        if route == "unreported" and self.config.approve_unrouted:
            return None
        return "not_routed_to_delegation"

    def _due(self, last: Mapping[str, Any] | None, token: Any) -> bool:
        if last is None or last["event"] in ("attempt", "recheck", "skipped"):
            return True
        result = last["result"]
        if result == "escalated":
            reasons = set(last.get("reasons") or ())
            return bool(reasons) and reasons <= RECHECK_REASONS and last.get("token") != token
        if result in ("conflict", "unavailable"):
            wait = min(BACKOFF_BASE * 2 ** min(last["tries"] - 1, 10), BACKOFF_CAP)
            return self.clock() >= last["at"] + wait
        return False  # approved or refused: answered

    # -- asking -------------------------------------------------------------------------------
    def _record(self, ident: Ident, event: str, **fields: Any) -> None:
        delegation, campaign, revision, spec = ident
        self.ledger.append(
            {
                "v": 1,
                "at": self.clock(),
                "event": event,
                "delegation_id": delegation,
                "campaign_id": campaign,
                "revision": revision,
                "spec_digest": spec,
                "run_id": self.run_id,
                **fields,
            }
        )

    def _ask(self, ident: Ident, token: Any = None, *, gone: bool = False) -> str:
        delegation, campaign, revision, spec = ident
        key = idempotency_key(ident)
        self._record(ident, "attempt", key=key)
        try:
            status, _, body = self.transport.request(
                "POST",
                f"/campaigns/{quote(campaign, safe='')}/delegated-approval",
                {
                    "delegation_id": delegation,
                    "expected_revision": revision,
                    "expected_spec_digest": spec,
                },
                key,
                headers={RUN_HEADER: self.run_id, RUN_ROOT_HEADER: self.root_run_id},
            )
            answer = read_answer(status, body, delegation)
        except Exception:  # noqa: BLE001 - it may or may not have landed: the same key decides
            answer = {"result": "unavailable", "code": "transport_failed"}
        if gone and answer["result"] == "conflict":
            # Not waiting any more and not approved by us: someone else moved it on.
            answer = {"result": "refused", "code": "superseded"}
        self._record(ident, "outcome", token=token, **answer)
        if answer.get("code") in _NOT_SEPARATE:
            self._not_separate = True
        detail = ",".join(answer.get("reasons") or ()) or answer.get("code") or ""
        self.out(f"{campaign}: {answer['result']}{' ' + detail if detail else ''}")
        if answer["result"] == "unavailable":
            raise ControlUnavailable(answer["code"])
        return answer["result"]

    def _halt_if_stopped(self) -> None:
        try:
            stopped = self._flags()
        except ControlUnavailable as error:
            raise _Halt("degraded", error.code) from None
        if stopped is not None:
            raise _Halt(stopped, None)

    def _delegation_pass(self, delegation_id: str, acted: list[dict], dry_run: bool) -> None:
        """Ask for what is due under one delegation. ``acted`` is the whole tick's list, so what
        was already done survives an exception here."""
        state, rows = self.pending(delegation_id)
        token = state.get("state_token")
        if state.get("state") != "active":
            raise ControlUnavailable("delegation_not_active")
        waiting = {(delegation_id, r["campaign_id"], r["revision"], r["spec_digest"]) for r in rows}
        work: list[tuple[Ident, bool]] = [
            (ident_of(r), True)
            for r in self.ledger.open_requests()
            if r["delegation_id"] == delegation_id
            and ident_of(r) not in waiting
            and self._due(r, token)
        ]
        for row in rows:
            ident = (delegation_id, row["campaign_id"], row["revision"], row["spec_digest"])
            reason = self._filtered(row)
            last = self.ledger.last.get(ident)
            if last is not None and last.get("code") in _NOT_SEPARATE:
                self._not_separate = True
            if reason is None:
                if self._due(last, token):
                    work.append((ident, False))
            elif last is None or last["event"] in ("skipped", "recheck"):
                if dry_run:
                    acted.append({"campaign_id": ident[1], "would": "skip", "reason": reason})
                elif last is None or last.get("reason") != reason:
                    self._record(ident, "skipped", reason=reason)
                    self.out(f"{ident[1]}: left to the owner ({reason})")
        done = sum(1 for a in acted if a.get("would") != "skip")
        for ident, gone in work[: max(self.config.max_requests_per_tick - done, 0)]:
            if dry_run:
                acted.append({"campaign_id": ident[1], "would": "resolve" if gone else "ask"})
                continue
            self._halt_if_stopped()
            if self._stopping:
                break
            acted.append({"campaign_id": ident[1], "result": self._ask(ident, token, gone=gone)})

    # -- one pass -----------------------------------------------------------------------------
    def tick(self, *, dry_run: bool = False) -> dict[str, Any]:
        self.ticks += 1
        self.run_id = f"{self.root_run_id}.t{self.ticks}"
        acted: list[dict] = []
        state, code = "ok", None
        self._not_separate = False
        self._serving = {}
        if self._reported is None and not dry_run:
            self._report("starting", None)  # the name is held before its inbox is read
        try:
            stopped = self._flags()
        except ControlUnavailable as error:
            if dry_run:
                # It asks for nothing, so it may list without the flags. Before the first report
                # there is no inbox to read them from: that is not a bad credential.
                stopped, code = None, "flags_unread"
            else:
                stopped, state, code = "unknown", "degraded", error.code
        if stopped in ("killed", "paused"):
            state = stopped
        elif stopped is None:
            for delegation_id in self.config.delegation_ids:
                try:
                    self._delegation_pass(delegation_id, acted, dry_run)
                    self._serving[delegation_id] = "ok"
                except _Halt as halt:
                    state, code = halt.state, halt.code
                    self._serving = {}  # a stop covers every delegation
                    break
                except ControlUnavailable as error:
                    state, code = "degraded", error.code
                    self._serving[delegation_id] = error.code
                    if error.code not in ("delegation_not_active", "not_found"):
                        break  # the control plane or the credential, not this delegation
        if (
            self._not_separate
            and "ok" in self._serving.values()
            and (state == "ok" or code in ("delegation_not_active", "not_found"))
        ):
            # A waiting campaign was refused to us as its submitter (or as indistinguishable from
            # it). The owner has to look; the other campaigns are still asked for. ``serving``
            # already names an ended delegation, so this code is the one to show.
            state, code = "degraded", SELF_APPROVAL
        summary = {"state": state, "code": code, "acted": acted}
        if not dry_run:
            self._publish(state, code)
        return summary

    # -- health -------------------------------------------------------------------------------
    def _serving_now(self, state: str, code: str | None) -> dict[str, str]:
        """Per delegation ``ok`` (its campaigns are asked for) or a code for why not."""
        if state not in ("ok", "degraded"):  # starting, paused, killed, stopped: none is
            return dict.fromkeys(self.config.delegation_ids, state)
        return {d: self._serving.get(d, code or "unchecked") for d in self.config.delegation_ids}

    def status(self, state: str, code: str | None) -> dict[str, Any]:
        return {
            "kind": APPROVER_KIND,
            "state": state,
            "code": code,
            "delegations": list(self.config.delegation_ids),
            "serving": self._serving_now(state, code),
            "approve_reruns": self.config.approve_reruns,
            "approve_unrouted": self.config.approve_unrouted,
            "heartbeat_seconds": self.config.heartbeat_seconds,
            "counts": {
                **self.ledger.counts,
                "open_requests": len(self.ledger.open_requests()),
            },
            "root_run_id": self.root_run_id,
            "inbox_cursor": self._inbox_cursor,
        }

    def _report(self, state: str, code: str | None) -> bool:
        """Post health on the agent-host report channel (an event, no new table) when it changed
        or the heartbeat is due. A failed report is tried again next tick."""
        body, now = self.status(state, code), self.clock()
        if self._reported is not None:
            sent, at = self._reported
            if sent == body and now - at < self.config.heartbeat_seconds:
                return True
        try:
            # ``at`` makes each heartbeat its own request, not a replay of the last one.
            ok = self.channel.report(
                self.config.name, {"status": {**body, "at": now}, "log": [], "proposals": []}
            ) in (200, 201)
        except Exception:  # noqa: BLE001 - retried next tick
            ok = False
        if ok:
            self._reported = (body, now)
        else:
            self.out("health report not accepted; will retry")
        return ok

    def _publish(self, state: str, code: str | None) -> None:
        reported = self._report(state, code)
        write_health(
            self.state_dir,
            {**self.status(state, code), "tick_at": self.clock(), "control_reported": reported},
        )

    # -- the loop -----------------------------------------------------------------------------
    def stop(self, *_: Any) -> None:
        """A request in flight finishes and is recorded; no new one starts."""
        self._stopping = True

    def serve(self, poll_seconds: float) -> int:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, self.stop)
        while not self._stopping:
            self.tick()
            waited = 0.0
            while waited < poll_seconds and not self._stopping:
                time.sleep(0.5)
                waited += 0.5
        self._publish("stopped", None)
        return 0


# -- start-up ---------------------------------------------------------------------------------


def refuse_secret_environment(environment: Mapping[str, str]) -> None:
    refuse_forbidden_environment(dict(environment))
    if any(_SECRET_ENV.match(name) for name in environment):
        raise StartupBlocked("credential_in_environment")


def load_token(environment: Mapping[str, str], token_file: Path | None) -> str:
    """The approver's own token: the manager's ``approver-token`` credential, or an explicit
    private file. Never the agent host's ``agent-token``, never an environment value."""
    try:
        if token_file is None:
            return token_reference(credential_root(dict(environment)), TOKEN_CREDENTIAL)
        if not token_file.is_absolute():
            raise StartupBlocked("absolute_paths_required")
        token = private_file(token_file).decode("ascii").rstrip("\n")
    except StartupBlocked:
        raise
    except (OSError, ValueError):
        raise StartupBlocked("approver_credential_missing_or_invalid") from None
    if not token or len(token) > 4096 or any(ord(c) <= 32 or ord(c) >= 127 for c in token):
        raise StartupBlocked("approver_credential_missing_or_invalid")
    return token


def check_credential(transport: Any, config: ApproverConfig) -> dict[str, Any]:
    """Refuse a credential that is not an approver's: an owner's or a person's, one without the
    scopes, one of another project, or one that can also submit campaigns (an agent host's)."""
    from .agent_credential_guard import AgentCredentialRefused, check_agent_credential

    try:
        status, _, found = transport.request("GET", "/external-agent/status", None, None)
    except Exception:  # noqa: BLE001 - not a verdict on the credential
        raise ControlUnavailable("control_unreachable") from None
    if status >= 500 or status in (408, 429):
        raise ControlUnavailable("control_unreachable")
    if status != 200 or not isinstance(found, dict):
        try:
            check_agent_credential(transport)
        except AgentCredentialRefused as refused:
            raise StartupBlocked(refused.code) from None
        raise StartupBlocked("approver_scope_missing")
    actions = set(found.get("actions") or ())
    if not {DECIDE_SCOPE, REPORT_SCOPE} <= actions:
        raise StartupBlocked("approver_scope_missing")
    if actions & SUBMIT_SCOPES:
        raise StartupBlocked("approver_credential_can_submit")
    if found.get("project_id") != config.project_id:
        raise StartupBlocked("approver_credential_wrong_project")
    return found


def _delegation_state(approver: DelegatedApprover, delegation_id: str) -> Any:
    try:
        return approver.pending(delegation_id)[0].get("state")
    except ControlUnavailable as error:
        if error.code != "not_found":
            raise
        return "not_found"


def _recheck(state_dir: Path, campaign_id: str) -> int:
    ledger = DecisionLedger(state_dir)
    try:
        found = [r for i, r in ledger.last.items() if i[1] == campaign_id]
        closed = [r for r in found if r.get("result") in ("escalated", "refused")]
        for record in closed:
            keys = ("v", "delegation_id", "campaign_id", "revision", "spec_digest")
            ledger.append({**{k: record[k] for k in keys}, "at": time.time(), "event": "recheck"})
    finally:
        ledger.close()
    print(json.dumps({"campaign_id": campaign_id, "recheck": len(closed)}))
    return 0 if closed else 1


# For a code the catalog does not know, such as ``http_503``. The catalog's own fallback speaks of
# a request that waits for the owner; here nothing was refused.
_LOCAL_FALLBACK = {
    "who": "operator",
    "meaning": "No specific guidance is recorded for this code.",
    "next_step": "Check the service's journal and the control service. The service asks again by "
    "itself after a request that got no usable answer.",
}


def _local_guidance(codes: list[Any]) -> list[dict[str, Any]]:
    return [g if g["known"] else {**g, **_LOCAL_FALLBACK} for g in explain_reasons(codes)]


def _show_status(state_dir: Path, poll_seconds: float) -> int:
    try:
        health = json.loads((state_dir / HEALTH_FILE).read_bytes())
        fresh = time.time() - health["tick_at"] <= max(3 * poll_seconds, 60)
    except (OSError, ValueError, KeyError, TypeError):
        print(json.dumps({"state": "unknown", "guidance": [explain("health_missing")]}))
        return 1
    serving = health.get("serving")
    codes = [health.get("code"), *(serving.values() if isinstance(serving, dict) else ())]
    codes = [code for code in codes if code not in (None, "ok")]
    if not fresh:
        codes.append("health_stale")
    shown = {**health, "fresh": fresh, "guidance": _local_guidance(codes)}
    print(json.dumps(shown, sort_keys=True))
    return 0 if fresh and health.get("state") == "ok" else 1


def _check_guidance(states: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What to do about each configured delegation that is not active."""
    codes = {
        "revoked": "delegation_revoked",
        "expired": "delegation_expired",
        "not_found": "not_found",
    }
    return _local_guidance(
        [codes.get(s, "delegation_not_active") for s in states.values() if s != "active"]
    )


def _print_next_step(code: str) -> None:
    """A second stderr line, only for a code the catalog knows."""
    found = explain(code)
    if found["known"]:
        print(f"tessera-approver: next step: {found['next_step']}", file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ask for in-delegation approvals (ADR 0353).")
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode, text in (
        ("serve", "run until SIGTERM"),
        ("once", "one tick"),
        ("check", "check the configuration, credential and delegations; ask for nothing"),
        ("status", "print the last local health; exit 1 unless it is ok and fresh"),
        ("recheck", "ask again about an escalated or refused campaign (stop the service first)"),
    ):
        sub = modes.add_parser(mode, help=text)
        sub.add_argument("--state-dir", type=Path, required=True)
        if mode in ("serve", "status"):
            sub.add_argument("--poll-seconds", "--interval-seconds", type=float, default=15.0)
        if mode == "serve":
            sub.add_argument("--once", action="store_true", help="one tick, then exit (as `once`)")
        if mode == "recheck":
            sub.add_argument("campaign_id")
        if mode in ("serve", "once", "check"):
            sub.add_argument("--config", type=Path, required=True)
            sub.add_argument("--control-url", required=True)
            sub.add_argument("--destination", required=True)
            sub.add_argument("--token-file", type=Path, default=None)
        if mode == "once":
            sub.add_argument("--dry-run", action="store_true", help="list; ask for nothing")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    environment: Mapping[str, str] | None = None,
    transport_factory: Callable[..., Any] = HttpControlTransport,
    trusted_uids: Iterable[int] = (0,),
) -> int:
    args = _parser().parse_args(argv)
    environment = dict(os.environ if environment is None else environment)
    ledger = None
    try:
        # Before any file is read: a secret in the environment is a misconfiguration.
        refuse_secret_environment(environment)
        if not args.state_dir.is_absolute():
            raise StartupBlocked("absolute_paths_required")
        if not 1 <= getattr(args, "poll_seconds", 1.0) <= 3600:
            raise StartupBlocked("poll_seconds_invalid")
        if args.mode == "status":
            return _show_status(args.state_dir, args.poll_seconds)
        if args.mode == "recheck":
            return _recheck(args.state_dir, args.campaign_id)
        if not args.config.is_absolute():
            raise StartupBlocked("absolute_paths_required")
        config = load_config(args.config, trusted_uids=trusted_uids)
        token = load_token(environment, args.token_file)
        try:
            transport = transport_factory(args.control_url, token, args.destination)
        except ValueError:
            raise StartupBlocked("control_url_invalid") from None
        check_credential(transport, config)
        if args.mode == "check":
            # No ledger, so no lock: it can run beside the service.
            reader = DelegatedApprover(config, transport, None, args.state_dir)
            states = {d: _delegation_state(reader, d) for d in config.delegation_ids}
            shown = {
                "credential": "ok",
                "delegations": states,
                "guidance": _check_guidance(states),
            }
            print(json.dumps(shown, sort_keys=True))
            return 0 if set(states.values()) == {"active"} else 1
        ledger = DecisionLedger(args.state_dir)
        approver = DelegatedApprover(config, transport, ledger, args.state_dir)
        if args.mode == "once" or args.once:
            result = approver.tick(dry_run=getattr(args, "dry_run", False))
            print(json.dumps(result, sort_keys=True))
            return 0 if result["state"] == "ok" else 1
        return approver.serve(args.poll_seconds)
    except ControlUnavailable as error:
        print(f"tessera-approver: {error.code}", file=sys.stderr)
        _print_next_step(error.code)
        return EXIT_UNREACHABLE
    except StartupBlocked as error:
        code = str(error) if _CODE.match(str(error)) else "refused"
        print(f"tessera-approver: start refused ({code})", file=sys.stderr)
        _print_next_step(code)
        return EXIT_CONFIG
    finally:
        if ledger is not None:
            ledger.close()


__all__ = [
    "ApproverConfig",
    "DecisionLedger",
    "DelegatedApprover",
    "check_credential",
    "load_config",
    "load_token",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
