"""Record a worker's egress journal summary as one append-only event (ADR 0034 s3).

The journal bytes stay in worker custody. The control plane records only the
digest and a bounded summary, and refuses summaries that contradict the frozen
plan allowlist. No table is added: the record is an event.

A summary is the worker's word until it is checked. Where the control plane holds the journal
rows themselves, ``reconcile_egress_summary`` recomputes the summary from them, and a difference
is recorded as its own event. The recorded summary is never changed.

Nothing in the product calls the reconciliation yet. Wiring still to do: an API route
that calls ``EgressJournalStore.reconcile_egress_journal`` with the retained journal bytes, or
the Sandbox caller passing the proxy log it read to ``record_egress_journal(journal_rows=...)``.
``docs/sandbox-egress.md`` should then list ``execution.egress_journal_mismatch_detected``.

``reconcile_mcp_egress`` is separate: it compares the journal of the MCP broker's own proxy with
the calls and handshakes the control plane recorded. Nothing calls it yet either.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import ValidationError

from .egress_models import EgressPolicy, ReportEgressJournal
from .execution import ExecutionStore
from .migrations import plan_payload
from .store import Conflict, NotFound, StoreError, _parse_utc, canonical_digest

EVENT_TYPE = "execution.egress_journal_recorded"
MISMATCH_EVENT_TYPE = "execution.egress_journal_mismatch_detected"
# Bounds: the journal bytes accepted (as for a Sandbox proxy log) and the differences listed in
# one event. The count of differences is always complete.
MAX_JOURNAL_BYTES = 2 * 1024 * 1024
MAX_LISTED_MISMATCHES = 64
TOTAL_FIELDS = (
    "connections_allowed",
    "connections_denied",
    "bytes_up",
    "bytes_down",
    "connections_unclosed",
)
_GROUP_FIELDS = ("connections", "bytes_up", "bytes_down", "unclosed")
JournalRows = bytes | Iterable[Mapping[str, Any]]
LOCAL_CPU_ADAPTER = "docker-local-cpu-v1"
SANDBOX_ADAPTER = "agent-sandbox-v1"


def egress_journal_for_operation(
    connection: sqlite3.Connection, operation_id: str
) -> dict[str, Any] | None:
    """Return the recorded event payload for an operation, if any."""
    row = connection.execute(
        """SELECT payload_json FROM events WHERE event_type = ?
        AND json_extract(payload_json, '$.operation_id') = ? ORDER BY rowid LIMIT 1""",
        (EVENT_TYPE, operation_id),
    ).fetchone()
    return None if row is None else json.loads(row["payload_json"])


def frozen_egress(
    store: ExecutionStore,
    connection: sqlite3.Connection,
    worker: dict[str, Any],
    operation: sqlite3.Row | dict[str, Any],
) -> tuple[str, dict[str, Any] | None]:
    """Derive the network profile from the digest-bound approved plan.

    Packages are recomputed, not trusted, so the approved plan is the record.
    """
    grant = store._grant(connection, worker, operation["grant_id"])
    revision = connection.execute(
        """SELECT * FROM task_revisions WHERE task_id = ? AND plan_digest = ?
        AND revision < ? ORDER BY revision DESC LIMIT 1""",
        (grant["task_id"], grant["plan_digest"], grant["task_revision"]),
    ).fetchone()
    if revision is None:
        raise Conflict("Approved execution plan is missing.")
    try:
        spec = json.loads(revision["execution_spec_json"])
        plan = plan_payload(
            revision["title"],
            revision["purpose"],
            revision["budget_cents"],
            revision["max_duration_seconds"],
            spec,
        )
    except (ValueError, TypeError) as error:
        raise Conflict("Approved execution plan is invalid.") from error
    if canonical_digest(plan) != grant["plan_digest"]:
        raise Conflict("Approved execution plan checksum is invalid.")
    if spec.get("egress") is None:
        return "none", None
    try:
        return "allowlist-proxy-v1", EgressPolicy.model_validate(spec["egress"]).model_dump(
            mode="json"
        )
    except ValidationError as error:
        raise Conflict("Approved egress policy is invalid.") from error


def check_summary_totals(summary: dict[str, Any]) -> None:
    totals = {
        "connections_allowed": sum(
            d["connections"] for d in summary["destinations"] if d["decision"] == "allow"
        ),
        "connections_denied": sum(
            d["connections"] for d in summary["destinations"] if d["decision"] == "deny"
        ),
        "bytes_up": sum(d["bytes_up"] for d in summary["destinations"]),
        "bytes_down": sum(d["bytes_down"] for d in summary["destinations"]),
        "connections_unclosed": sum(d.get("unclosed", 0) for d in summary["destinations"]),
    }
    if any(summary.get(name, 0) != value for name, value in totals.items()):
        raise StoreError("Egress journal totals must equal the sums over its destinations.")


def _mismatch_recorded(
    connection: sqlite3.Connection, operation_id: str, evidence_sha256: str
) -> bool:
    return (
        connection.execute(
            """SELECT 1 FROM events WHERE event_type = ?
            AND json_extract(payload_json, '$.operation_id') = ?
            AND json_extract(payload_json, '$.evidence_sha256') = ? LIMIT 1""",
            (MISMATCH_EVENT_TYPE, operation_id, evidence_sha256),
        ).fetchone()
        is not None
    )


def _journal_bytes(rows: JournalRows) -> bytes:
    if not isinstance(rows, bytes):
        try:
            rows = b"".join(
                json.dumps(dict(row), sort_keys=True, separators=(",", ":")).encode() + b"\n"
                for row in rows
            )
        except (AttributeError, TypeError, ValueError, OverflowError, RecursionError) as error:
            raise StoreError("Egress journal rows are not a proxy journal.") from error
    if len(rows) > MAX_JOURNAL_BYTES:
        raise StoreError("Egress journal exceeds the reconcilable bound.")
    return rows


def expected_egress_summary(rows: JournalRows) -> dict[str, Any]:
    """The summary the journal rows themselves give, by the same aggregation the proxy uses.

    Unlike the proxy's own summary, it lists every destination, however many there are.
    """
    from tessera_worker.egress_proxy import MAX_SUMMARY_DESTINATIONS, summarize_journal_bytes

    journal = _journal_bytes(rows)
    try:
        summary = summarize_journal_bytes(journal)
        if len(summary["destinations"]) < MAX_SUMMARY_DESTINATIONS:
            return summary
        # The list may be cut. Summarize parts that are each within the bound and add them up;
        # the rows of one tunnel stay together because its closing row settles its opening one.
        parts: dict[Any, list[str]] = {}
        for line in journal.decode("utf-8", errors="replace").splitlines():
            try:
                entry = json.loads(line)
                tunnel = entry.get("tunnel")
                part = (entry["host"], entry["port"]) if tunnel is None else tunnel
                parts.setdefault(part, []).append(line)
            except (KeyError, TypeError, ValueError, AttributeError):
                continue  # not a journal row; the summary above skipped it too
        destinations: list[dict[str, Any]] = []
        for lines in parts.values():
            destinations += summarize_journal_bytes("\n".join(lines).encode())["destinations"]
    except (TypeError, ValueError, OverflowError, RecursionError) as error:
        raise StoreError("Egress journal rows are not a proxy journal.") from error
    summary["destinations"] = [
        {"host": host, "port": port, "decision": decision, **group}
        for (host, port, decision), group in _groups({"destinations": destinations}).items()
    ]
    check_summary_totals(summary)  # refuse, rather than compare, a list that is still cut
    return summary


def _groups(summary: dict[str, Any]) -> dict[tuple[str, int, str], dict[str, int]]:
    groups: dict[tuple[str, int, str], dict[str, int]] = {}
    for item in summary["destinations"]:
        group = groups.setdefault(
            (item["host"], item["port"], item["decision"]), dict.fromkeys(_GROUP_FIELDS, 0)
        )
        for field in _GROUP_FIELDS:
            group[field] += item.get(field, 0)
    return groups


def reconcile_egress_summary(
    summary: dict[str, Any], rows: JournalRows, policy: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Compare a reported summary with the journal rows control holds; writes nothing.

    ``kind`` of each listed difference:

    * ``total``: an aggregate differs;
    * ``destination_missing``: the journal has a destination the summary does not declare;
    * ``destination_extra``: the summary declares a destination the journal does not have;
    * ``decision``: both have the destination, one as allowed and the other as denied;
    * ``destination_counts``: the counts for a destination differ;
    * ``outside_allowlist`` (with ``policy``): the journal allowed a destination the approved
      plan does not.
    """
    expected = expected_egress_summary(rows)
    differences: list[dict[str, Any]] = []
    for field in TOTAL_FIELDS:
        if summary.get(field, 0) != expected[field]:
            differences.append(
                {
                    "kind": "total",
                    "field": field,
                    "reported": summary.get(field, 0),
                    "expected": expected[field],
                }
            )
    reported_groups, expected_groups = _groups(summary), _groups(expected)
    try:
        keys = sorted(reported_groups.keys() | expected_groups.keys())
    except TypeError as error:  # a journal host or port of the wrong type
        raise StoreError("Egress journal rows are not a proxy journal.") from error
    for key in keys:
        host, port, decision = key
        reported, wanted = reported_groups.get(key), expected_groups.get(key)
        if reported == wanted:
            continue
        opposite = (host, port, "deny" if decision == "allow" else "allow")
        if wanted is None and opposite in expected_groups and opposite not in reported_groups:
            # Listed once, from the reported side: the other half is the same disagreement.
            kind, wanted = "decision", expected_groups[opposite]
        elif reported is None and opposite in reported_groups and opposite not in expected_groups:
            continue
        elif reported is None:
            kind = "destination_missing"
        elif wanted is None:
            kind = "destination_extra"
        else:
            kind = "destination_counts"
        entry: dict[str, Any] = {"kind": kind, "host": host, "port": port, "decision": decision}
        if kind == "decision":
            entry["expected_decision"] = opposite[2]
        if reported is not None:
            entry["reported"] = reported
        if wanted is not None:
            entry["expected"] = wanted
        differences.append(entry)
    if policy is not None:
        allowed = {(item["host"], item["port"]) for item in policy["destinations"]}
        differences.extend(
            {"kind": "outside_allowlist", "host": host, "port": port, "expected": group}
            for (host, port, decision), group in sorted(expected_groups.items())
            if decision == "allow" and (host, port) not in allowed
        )
    return {
        "status": "mismatched" if differences else "matched",
        "reported_totals": {field: summary.get(field, 0) for field in TOTAL_FIELDS},
        "expected_totals": {field: expected[field] for field in TOTAL_FIELDS},
        "mismatch_count": len(differences),
        "mismatches": differences[:MAX_LISTED_MISMATCHES],
    }


# The proxy writes whole seconds, and its clock is read a moment before or after the ledger's.
MCP_CLOCK_TOLERANCE = timedelta(seconds=2)


def reconcile_mcp_egress(
    rows: JournalRows,
    sessions: Iterable[Mapping[str, Any]],
    *,
    allowlist: Iterable[tuple[str, int]] | None = None,
    tolerance: timedelta = MCP_CLOCK_TOLERANCE,
) -> dict[str, Any]:
    """Compare the MCP broker's proxy journal with what the ledger says; writes nothing.

    ``sessions`` is ``McpConnectorStore.egress_sessions`` for the period the journal covers. Both
    must be of the same organization and the proxy must serve only the broker. ``kind`` of each
    listed difference:

    * ``connection_without_call``: the proxy opened a connection while no recorded call or
      handshake was at work with that host;
    * ``call_without_connection``: a recorded call or handshake had an answer from its server, but
      the proxy opened no connection to it in that time, so it went around the proxy;
    * ``outside_allowlist`` (with ``allowlist``): the proxy opened a connection to a destination
      that no connector has.

    Times are matched, not counts: one session may open several connections. A match is therefore
    no proof that a given call caused a given connection.
    """
    from tessera_worker.egress_proxy import OPENED

    opened: list[tuple[str, int, datetime]] = []
    for line in _journal_bytes(rows).splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if (row["decision"], row["reason"]) == ("allow", OPENED):
                opened.append((str(row["host"]).lower(), int(row["port"]), _parse_utc(row["ts"])))
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            # A row that cannot be read may be the one that matters.
            raise StoreError("Egress journal rows are not a proxy journal.") from error
    windows: dict[tuple[str, int], list[tuple[datetime, datetime, Mapping[str, Any]]]] = {}
    for item in sessions:
        ended = item["finished_at"]
        end = datetime.max.replace(tzinfo=UTC) if ended is None else _parse_utc(ended) + tolerance
        windows.setdefault((item["host"].lower(), item["port"]), []).append(
            (_parse_utc(item["started_at"]) - tolerance, end, item)
        )
    allowed = None if allowlist is None else {(host.lower(), port) for host, port in allowlist}
    differences: list[dict[str, Any]] = []
    seen: set[int] = set()
    for host, port, at in opened:
        about = {"host": host, "port": port, "at": at.isoformat()}
        if allowed is not None and (host, port) not in allowed:
            differences.append({"kind": "outside_allowlist", **about})
            continue
        found = [item for begin, end, item in windows.get((host, port), []) if begin <= at <= end]
        seen.update(map(id, found))
        if not found:
            differences.append({"kind": "connection_without_call", **about})
    for (host, port), group in windows.items():
        differences.extend(
            {
                "kind": "call_without_connection",
                "host": host,
                "port": port,
                "at": item["started_at"],
                "session": f"{item['kind']}:{item['id']}",
                "connector_id": item["connector_id"],
            }
            for _, _, item in group
            if item["connected"] and id(item) not in seen
        )
    return {
        "status": "mismatched" if differences else "matched",
        "connections": len(opened),
        "sessions": sum(map(len, windows.values())),
        "mismatch_count": len(differences),
        "mismatches": differences[:MAX_LISTED_MISMATCHES],
    }


def record_reconciliation(
    store: ExecutionStore,
    connection: sqlite3.Connection,
    actor: dict[str, Any],
    operation: sqlite3.Row | dict[str, Any],
    recorded: dict[str, Any],
    rows: JournalRows,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Reconcile a recorded summary; a mismatch becomes one append-only event.

    Runs in the caller's transaction. The same evidence is never recorded twice for an
    operation. A match writes nothing. ``evidence_digest_bound`` says whether the evidence is
    the journal the worker committed to: bytes must be, while parsed rows are hashed in a
    canonical form that normally differs from the journal's, so they rest on the caller's word.
    """
    evidence = _journal_bytes(rows)
    evidence_sha256 = hashlib.sha256(evidence).hexdigest()
    bound = evidence_sha256 == recorded["journal_sha256"]
    if isinstance(rows, bytes) and not bound:
        raise Conflict("The journal does not match the recorded journal digest.")
    result = {
        "operation_id": operation["operation_id"],
        "journal_sha256": recorded["journal_sha256"],
        "evidence_sha256": evidence_sha256,
        "evidence_digest_bound": bound,
        **reconcile_egress_summary(recorded["summary"], evidence, policy),
    }
    if result["status"] == "mismatched" and not _mismatch_recorded(
        connection, result["operation_id"], result["evidence_sha256"]
    ):
        store._event(
            connection,
            actor,
            operation["project_id"],
            operation["task_id"],
            MISMATCH_EVENT_TYPE,
            operation["epoch"],
            result,
        )
    return result


def record_egress_journal(
    store: ExecutionStore,
    connection: sqlite3.Connection,
    actor: dict[str, Any],
    operation: sqlite3.Row | dict[str, Any],
    journal_sha256: str,
    summary: dict[str, Any],
    policy: dict[str, Any],
    journal_rows: JournalRows | None = None,
) -> dict[str, Any]:
    """Shared recorder: allowlist check, once per operation, cap flag, one event.

    A caller that holds the journal rows passes them as ``journal_rows``: the summary is then
    reconciled in the same transaction and the result returned as ``reconciliation``. Without
    them the event and the return value are unchanged. Journal bytes must hash to
    ``journal_sha256`` or nothing is recorded; for parsed rows the result says
    ``evidence_digest_bound: false``. No caller passes rows yet: see the module docstring.
    """
    if (
        isinstance(journal_rows, bytes)
        and hashlib.sha256(journal_rows).hexdigest() != journal_sha256
    ):
        raise Conflict("The journal does not match the recorded journal digest.")
    check_summary_totals(summary)
    if operation["adapter_version"] not in {LOCAL_CPU_ADAPTER, SANDBOX_ADAPTER}:
        raise Conflict("Egress journals are accepted only for local-cpu and Sandbox operations.")
    allowed = {(item["host"], item["port"]) for item in policy["destinations"]}
    for item in summary["destinations"]:
        if item["decision"] == "allow" and (item["host"], item["port"]) not in allowed:
            raise Conflict("Egress journal allowed a destination outside the frozen allowlist.")
    operation_id = operation["operation_id"]
    if egress_journal_for_operation(connection, operation_id) is not None:
        raise Conflict("An egress journal was already recorded for this operation.")
    event = {
        "operation_id": operation_id,
        "network_profile": "allowlist-proxy-v1",
        "journal_sha256": journal_sha256,
        "summary": summary,
        "cap_exceeded": summary["bytes_up"] + summary["bytes_down"] > policy["max_egress_bytes"],
    }
    store._event(
        connection,
        actor,
        operation["project_id"],
        operation["task_id"],
        EVENT_TYPE,
        operation["epoch"],
        event,
    )
    if journal_rows is None:
        return event
    return event | {
        "reconciliation": record_reconciliation(
            store, connection, actor, operation, event, journal_rows, policy
        )
    }


class EgressJournalStore(ExecutionStore):
    def _frozen_egress(
        self, connection: sqlite3.Connection, worker: dict[str, Any], operation: sqlite3.Row
    ) -> tuple[str, dict[str, Any] | None]:
        return frozen_egress(self, connection, worker, operation)

    def report_egress_journal(
        self,
        principal: dict[str, Any],
        operation_id: str,
        key: str,
        digest: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        payload = self._body(ReportEgressJournal, payload)
        summary = payload["summary"]
        check_summary_totals(summary)
        path = f"/worker/operations/{operation_id}/egress-journal"

        def command(
            connection: sqlite3.Connection, worker: dict[str, Any]
        ) -> tuple[int, dict[str, Any]]:
            operation = connection.execute(
                "SELECT * FROM external_operations WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if (
                operation is None
                or operation["worker_principal_id"] != worker["id"]
                or operation["org_id"] != worker["org_id"]
            ):
                raise NotFound("External operation was not found.")
            self._fence_recovered_operation(connection, operation_id)
            if operation["lease_id"] != payload["lease_id"]:
                raise Conflict("Egress journal does not match the external operation.")
            lease = connection.execute(
                "SELECT * FROM execution_leases WHERE id=?", (operation["lease_id"],)
            ).fetchone()
            if (
                lease is None
                or lease["epoch"] != payload["expected_epoch"]
                or operation["epoch"] != lease["epoch"]
            ):
                raise Conflict("Egress journal epoch is no longer current.")
            if operation["adapter_version"] != LOCAL_CPU_ADAPTER:
                # Sandbox journals are read by the control plane itself, never reported.
                raise Conflict("Egress journals are accepted only for local-cpu operations.")
            profile, policy = frozen_egress(self, connection, worker, operation)
            if profile != "allowlist-proxy-v1" or policy is None:
                raise Conflict("Operation package does not use the allowlist egress profile.")
            event = record_egress_journal(
                self, connection, worker, operation, payload["journal_sha256"], summary, policy
            )
            return 201, event | {"recorded": True}

        return self._mutate(principal, key, "POST", path, digest, command, audience="worker")

    def reconcile_egress_journal(
        self, principal: dict[str, Any], operation_id: str, key: str, journal: bytes
    ) -> tuple[int, dict[str, Any]]:
        """Check a recorded worker summary against the retained journal itself (a person's action).

        The bytes must be the journal the worker committed to: their SHA-256 has to equal the
        recorded ``journal_sha256``. They are read, compared and not stored.
        """
        if not isinstance(journal, bytes):
            raise StoreError("The retained egress journal bytes are required.")
        journal = _journal_bytes(journal)
        journal_sha256 = hashlib.sha256(journal).hexdigest()

        def command(
            connection: sqlite3.Connection, actor: dict[str, Any]
        ) -> tuple[int, dict[str, Any]]:
            self._require_human(actor)
            operation = connection.execute(
                "SELECT * FROM external_operations WHERE operation_id=? AND org_id=?",
                (operation_id, actor["org_id"]),
            ).fetchone()
            if operation is None:
                raise NotFound("External operation was not found.")
            self._project(connection, actor, operation["project_id"])
            recorded = egress_journal_for_operation(connection, operation_id)
            if recorded is None:
                raise NotFound("No egress journal was recorded for this operation.")
            if recorded["journal_sha256"] != journal_sha256:
                raise Conflict("The journal does not match the recorded journal digest.")
            _, policy = frozen_egress(self, connection, actor, operation)
            return 200, record_reconciliation(
                self, connection, actor, operation, recorded, journal, policy
            )

        return self._mutate(
            principal,
            key,
            "POST",
            f"/operations/{operation_id}/egress-journal/reconciliation",
            canonical_digest({"journal_sha256": journal_sha256}),
            command,
        )
