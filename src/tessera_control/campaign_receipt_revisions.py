"""Append-only superseding revisions of a campaign's terminal receipt (ADR 0253).

The original ``campaign_receipts`` row is written once and cannot be updated or deleted.
A later owner re-measure that corrects a bookkeeping miss writes a new revision here.
``load_verified_receipt`` returns the latest revision once the whole chain verifies.

Idempotent: used for a fresh database and by the schema 95 migration.
"""

from __future__ import annotations

import sqlite3

from .campaign_receipt_read import load_verified_receipt, verify_campaign_receipt

RECEIPT_REVISIONS_TABLE = "campaign_receipt_revisions"
RECEIPT_REVISIONS_SCHEMA = f"""CREATE TABLE IF NOT EXISTS {RECEIPT_REVISIONS_TABLE} (
        campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        revision INTEGER NOT NULL CHECK(revision >= 2),
        receipt_json TEXT NOT NULL,
        receipt_digest TEXT NOT NULL,
        supersedes_digest TEXT NOT NULL,
        reason TEXT NOT NULL CHECK(length(reason) BETWEEN 1 AND 300),
        created_at TEXT NOT NULL,
        created_by_principal_id TEXT NOT NULL REFERENCES principals(id),
        PRIMARY KEY (campaign_id, revision))"""


def create_receipt_revisions_schema(connection: sqlite3.Connection) -> None:
    connection.execute(RECEIPT_REVISIONS_SCHEMA)
    for event in ("UPDATE", "DELETE"):
        connection.execute(
            f"""CREATE TRIGGER IF NOT EXISTS campaign_receipt_revisions_no_{event.lower()}
            BEFORE {event} ON {RECEIPT_REVISIONS_TABLE}
            BEGIN SELECT RAISE(ABORT,'campaign receipt revisions are append-only'); END"""
        )


def append_receipt_revision(
    connection: sqlite3.Connection,
    campaign_id: str,
    receipt_json: str,
    receipt_digest: str,
    *,
    reason: str,
    created_at: str,
    created_by_principal_id: str,
) -> int:
    """Append the next revision over the latest receipt (original or revision); returns it.

    The caller's transaction must already hold the original ``campaign_receipts`` row
    (``LookupError`` otherwise). Raises ``ReceiptDigestMismatch`` and writes nothing when the new
    receipt does not hash to ``receipt_digest`` or names another campaign, or when the receipts
    it would supersede do not verify."""
    original = connection.execute(
        "SELECT 1 FROM campaign_receipts WHERE campaign_id=?", (campaign_id,)
    ).fetchone()
    if original is None:
        raise LookupError("campaign has no original receipt to revise")
    verify_campaign_receipt(campaign_id, receipt_json, receipt_digest)
    superseded = load_verified_receipt(connection, campaign_id)
    assert superseded is not None  # the original row exists
    revision = connection.execute(
        f"SELECT COALESCE(MAX(revision), 1) + 1 FROM {RECEIPT_REVISIONS_TABLE} WHERE campaign_id=?",
        (campaign_id,),
    ).fetchone()[0]
    connection.execute(
        f"""INSERT INTO {RECEIPT_REVISIONS_TABLE} (
            campaign_id, revision, receipt_json, receipt_digest, supersedes_digest,
            reason, created_at, created_by_principal_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            campaign_id,
            revision,
            receipt_json,
            receipt_digest,
            superseded.digest,
            reason[:300],
            created_at,
            created_by_principal_id,
        ),
    )
    return revision
