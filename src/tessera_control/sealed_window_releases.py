"""Governed release of a sealed window after its one holdout opening was scored.

A locked plan's gate card may pre-register ``post_score_release``: the connectors whose sealed
window opens once the holdout claim is closed. ``release_window`` checks that rule and appends
one row to ``sealed_window_releases`` (append-only by trigger, hash-chained over ``seq``), in
the same transaction as its audit event and idempotency record.

A release is scoped to one ``(experiment, connector, window)``. It lifts the date seal
(``sealed_windows.read_windows``) and the byte seal on that connector's segment files
(``campaign_holdout``). The pinned snapshot's id and digest stay sealed for good, the claim
stays closed, and the released days can never be sealed again (``plan_seals``).

``released_windows`` is the one reader. It verifies the whole chain on every read and raises
``PlanSealRefused(plan_seal_unreadable)`` for anything it cannot verify, so a damaged row never
opens a window.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .plan_seals import PLAN_SEAL_UNREADABLE, SEALED_WINDOW_ALREADY_RELEASED, PlanSealRefused
from .store import Conflict, NotFound, canonical_digest, utc_now

GENESIS_HASH = "0" * 64
RELEASE_PATH = "/data/sealed-windows/release"
RELEASED_EVENT = "research_data.sealed_window_released"

RELEASE_NOT_PLANNED = "release_not_planned"
RELEASE_CLAIM_NOT_FINAL = "release_claim_not_final"
RELEASE_SLICE_NOT_SPENT = "release_slice_not_spent"

_TERMINAL_CAMPAIGN = frozenset({"succeeded", "stopped", "failed", "cancelled"})
# The hashed body: every column but the two hashes.
_BODY = (
    "id",
    "seq",
    "org_id",
    "experiment_id",
    "plan_content_digest",
    "connector_id",
    "window_start",
    "window_end",
    "claim_id",
    "claim_status",
    "statistic_digest",
    "receipt_digest",
    "ledger_entry_hash",
    "released_at",
    "released_by",
)
_COLUMNS = (*_BODY, "prev_hash", "entry_hash")


class WindowReleaseRefused(Conflict):
    """A release the plan, claim or ledger does not support (409, stable ``code``)."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class ReleasedWindow:
    experiment_id: str
    connector_id: str
    start: str
    end: str
    entry_hash: str

    @property
    def key(self) -> tuple[str, str, str, str]:
        return self.experiment_id, self.connector_id, self.start, self.end


def _entry_hash(prev_hash: str, body: Mapping[str, Any]) -> str:
    return canonical_digest({"prev_hash": prev_hash, "body": dict(body)})


def _verified_rows(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every release row in ``seq`` order, with the hash chain verified. A database without
    the table (older than schema 103) holds no release."""
    from .research_experiments import _has_table

    try:
        if not _has_table(connection, "sealed_window_releases"):
            return []
        found = connection.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM sealed_window_releases ORDER BY seq"
        ).fetchall()
    except sqlite3.Error as error:
        raise PlanSealRefused(
            PLAN_SEAL_UNREADABLE, "the sealed-window releases are unreadable"
        ) from error
    rows, previous = [], GENESIS_HASH
    for number, values in enumerate(found, start=1):
        row = dict(zip(_COLUMNS, tuple(values), strict=True))
        body = {name: row[name] for name in _BODY}
        if (
            row["seq"] != number
            or row["prev_hash"] != previous
            or row["entry_hash"] != _entry_hash(previous, body)
        ):
            raise PlanSealRefused(
                PLAN_SEAL_UNREADABLE, f"sealed-window release {number} does not verify"
            )
        previous = row["entry_hash"]
        rows.append(row)
    return rows


def released_windows(connection: sqlite3.Connection) -> list[ReleasedWindow]:
    """Every recorded release; ``PlanSealRefused(plan_seal_unreadable)`` when unverifiable."""
    return [
        ReleasedWindow(
            row["experiment_id"],
            row["connector_id"],
            row["window_start"],
            row["window_end"],
            row["entry_hash"],
        )
        for row in _verified_rows(connection)
    ]


# -- the decision ----------------------------------------------------------------------------


def _claim_row(
    connection: sqlite3.Connection, org_id: str, claim_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The claim and its typed statistic (``{}`` when it has none)."""
    row = connection.execute(
        "SELECT * FROM campaign_holdout_claims WHERE id=? AND org_id=?", (claim_id, org_id)
    ).fetchone()
    if row is None:
        raise NotFound("Holdout claim was not found.")
    try:
        statistic = json.loads(row["statistic_json"] or "{}")
    except ValueError:
        statistic = {}
    return dict(row), statistic if isinstance(statistic, dict) else {}


def _planned_release(
    connection: sqlite3.Connection,
    experiment_id: str,
    connector_id: str,
    claim: Mapping[str, Any],
    statistic: Mapping[str, Any],
) -> tuple[Mapping[str, Any], str, str]:
    """``(gate card, window start, window end)`` the locked version that authorised the claim
    pre-registered for ``connector_id``; otherwise ``release_not_planned``.

    The version is the one the claim recorded at its opening, current or superseded. Its card
    must hash to the digest the claim recorded, so a card cannot be swapped afterwards."""
    from .plan_seals import _hook_windows, _sealed_items

    def refuse(why: str) -> WindowReleaseRefused:
        return WindowReleaseRefused(RELEASE_NOT_PLANNED, why)

    digest = statistic.get("plan_digest")
    card_digest = statistic.get("gate_card_digest")
    if statistic.get("experiment_id") != experiment_id or not digest or not card_digest:
        raise refuse("the claim was not opened under a gate card of this experiment")
    row = connection.execute(
        """SELECT content_json FROM experiment_definition_versions
        WHERE experiment_id=? AND content_digest=? AND status='locked' LIMIT 1""",
        (experiment_id, digest),
    ).fetchone()
    if row is None:
        raise refuse("the claim's plan version is not a locked version of this experiment")
    try:
        extensions = json.loads(row[0])["extensions"]
        found = _version_card(extensions, experiment_id, digest, card_digest)
        if found is None:
            raise refuse("the plan version holds no gate card with the claim's digest")
        module_id, target, extension, holdout = found
        card = holdout["gate_card"]
        pins = _sealed_items(module_id, experiment_id, target.plan_sealed_inputs(extension))
        windows = _hook_windows(module_id, experiment_id, target, extension)
        listed = (card.get("post_score_release") or {}).get("connectors") or []
        span = (str(holdout["start"]), str(holdout["end"]))
    except WindowReleaseRefused:
        raise
    except Exception:  # noqa: BLE001 - a plan that cannot be read plans no release
        raise refuse("the claim's plan version cannot be read") from None
    if claim["partition_digest"] not in {pin.digest for pin in pins}:
        raise refuse("the plan version does not pin the claimed snapshot")
    if connector_id not in listed:
        raise refuse(f"the gate card does not list connector {connector_id} for release")
    if (connector_id, *span) not in {(w.connector_id, w.start, w.end) for w in windows}:
        raise refuse(f"the plan version seals no window of connector {connector_id}")
    return card, *span


def _version_card(
    extensions: Mapping[str, Any], experiment_id: str, digest: str, card_digest: str
) -> tuple[str, Any, Any, Mapping[str, Any]] | None:
    """``(module id, hook owner, extension, policy holdout)`` of the namespace whose
    ``split_policy`` declares the gate card with ``card_digest``, or None. The hook is given
    this exact version, so a superseded plan still answers for the claim it authorised."""
    from .research_experiments import _extension_model_for_namespace

    for namespace, extension in sorted(extensions.items()):
        owner = _extension_model_for_namespace(namespace)
        if owner is None:
            continue
        module_id, target = owner
        hook = getattr(target, "split_policy", None)
        if not callable(hook):
            continue

        def resolve(wanted_id: str, wanted_digest: str, wanted: str) -> Any:
            if (wanted_id, wanted_digest) != (experiment_id, digest):
                raise ValueError("another plan version was asked for")
            return extensions[wanted]

        policy = hook({"experiment_ref": f"{experiment_id}@{digest}"}, resolve=resolve)
        holdout = policy["holdout"]
        card = holdout.get("gate_card")
        if card is not None and canonical_digest(card) == card_digest:
            return module_id, target, extension, holdout
    return None


def _final_receipt(connection: sqlite3.Connection, claim: Mapping[str, Any]) -> str:
    """The digest of the claiming campaign's verified terminal receipt, which must list the
    claim as it is stored now."""
    from .campaign_receipt_read import load_verified_receipt

    row = connection.execute(
        "SELECT status FROM campaigns WHERE id=?", (claim["campaign_id"],)
    ).fetchone()
    if row is None or row["status"] not in _TERMINAL_CAMPAIGN:
        raise WindowReleaseRefused(
            RELEASE_CLAIM_NOT_FINAL, "the claiming campaign has not finished"
        )
    verified = load_verified_receipt(connection, claim["campaign_id"])
    listed = [] if verified is None else verified.receipt.get("holdout_claims") or []
    if not any(
        item.get("claim_id") == claim["id"] and item.get("status") == claim["status"]
        for item in listed
    ):
        raise WindowReleaseRefused(
            RELEASE_CLAIM_NOT_FINAL, "the claiming campaign has no receipt listing the claim"
        )
    assert verified is not None
    return verified.digest


def _spent_slice(
    connection: sqlite3.Connection,
    org_id: str,
    experiment_id: str,
    campaign_id: str,
    label: str,
) -> str:
    """The entry hash of the ``confirmatory_test`` that spent ``label`` for this campaign.

    A labelled program stores its labels in slice order (``slice_labels_json``), so an entry's
    label is the one at its ``test_index``. An unlabelled program names no slice and never
    satisfies a card. The program's chain is verified before an entry is believed."""
    from .attempt_ledger import list_entries

    for program in connection.execute(
        """SELECT DISTINCT p.id, p.slice_labels_json FROM research_attempt_programs p
        JOIN research_attempt_entries e ON e.program_id=p.id
        WHERE p.org_id=? AND e.campaign_id=? AND e.kind='confirmatory_test' ORDER BY p.id""",
        (org_id, campaign_id),
    ).fetchall():
        try:
            labels = json.loads(program["slice_labels_json"] or "null")
        except ValueError:
            labels = None
        if not isinstance(labels, list):
            continue
        for entry in list_entries(connection, program["id"]):
            if (
                entry.kind == "confirmatory_test"
                and entry.campaign_id == campaign_id
                and entry.experiment_id in (None, experiment_id)
                and entry.test_index is not None
                and 0 <= entry.test_index < len(labels)
                and labels[entry.test_index] == label
            ):
                return entry.entry_hash
    raise WindowReleaseRefused(
        RELEASE_SLICE_NOT_SPENT,
        f"no confirmatory test of the claiming campaign spent slice {label!r}",
    )


def release_window(
    connection: sqlite3.Connection,
    live: Mapping[str, Any],
    *,
    experiment_id: str,
    connector_id: str,
    claim_id: str,
) -> dict[str, Any]:
    """Append one release inside the caller's write transaction. The caller has checked that
    ``live`` is the instance owner."""
    from .provider_trust import audit_operator_event

    claim, statistic = _claim_row(connection, live["org_id"], claim_id)
    card, start, end = _planned_release(connection, experiment_id, connector_id, claim, statistic)
    after = card["post_score_release"].get("after")
    allowed = {"scored", "spent"} if after == "scored_or_spent" else {"scored"}
    if claim["status"] not in allowed:
        raise WindowReleaseRefused(
            RELEASE_CLAIM_NOT_FINAL,
            f"the claim is {claim['status']}; the gate card releases after {after}",
        )
    receipt_digest = _final_receipt(connection, claim)
    entry = _spent_slice(
        connection, live["org_id"], experiment_id, claim["campaign_id"], card["alpha_slice"]
    )
    try:
        rows = _verified_rows(connection)
    except PlanSealRefused as error:
        # Never append to a chain that does not verify; a 409 with its code, not a server error.
        raise WindowReleaseRefused(error.code, error.detail) from None
    key = (experiment_id, connector_id, start, end)
    if any(
        (r["experiment_id"], r["connector_id"], r["window_start"], r["window_end"]) == key
        for r in rows
    ):
        raise WindowReleaseRefused(
            SEALED_WINDOW_ALREADY_RELEASED,
            f"connector {connector_id} rows dated {start} to {end} were already released",
        )
    now = utc_now()
    previous = rows[-1]["entry_hash"] if rows else GENESIS_HASH
    body = {
        "id": "swr_" + uuid.uuid4().hex,
        "seq": len(rows) + 1,
        "org_id": live["org_id"],
        "experiment_id": experiment_id,
        "plan_content_digest": statistic["plan_digest"],
        "connector_id": connector_id,
        "window_start": start,
        "window_end": end,
        "claim_id": claim["id"],
        "claim_status": claim["status"],
        "statistic_digest": canonical_digest(statistic),
        "receipt_digest": receipt_digest,
        "ledger_entry_hash": entry,
        "released_at": now,
        "released_by": live["id"],
    }
    row = {**body, "prev_hash": previous, "entry_hash": _entry_hash(previous, body)}
    connection.execute(
        f"INSERT INTO sealed_window_releases ({', '.join(_COLUMNS)}) "
        f"VALUES ({', '.join('?' for _ in _COLUMNS)})",
        tuple(row[name] for name in _COLUMNS),
    )
    audit_operator_event(
        connection,
        RELEASED_EVENT,
        "allowed",
        live["id"],
        {
            "release_id": row["id"],
            "experiment_id": experiment_id,
            "connector_id": connector_id,
            "window_start": start,
            "window_end": end,
            "claim_id": claim["id"],
            "entry_hash": row["entry_hash"],
        },
        now,
    )
    return row


def release(store: Any, principal: Any, key: str, payload: Mapping[str, str]) -> Any:
    """The owner command, through the data store's own owner check and idempotent write."""
    body = dict(payload)

    def command(connection: sqlite3.Connection, live: dict[str, Any]) -> tuple[int, dict]:
        store._require_owner(connection, live)
        return 201, release_window(connection, live, **body)

    return store._mutate(principal, key, "POST", RELEASE_PATH, canonical_digest(body), command)


__all__ = [
    "RELEASE_CLAIM_NOT_FINAL",
    "RELEASE_NOT_PLANNED",
    "RELEASE_SLICE_NOT_SPENT",
    "ReleasedWindow",
    "WindowReleaseRefused",
    "release",
    "release_window",
    "released_windows",
]
