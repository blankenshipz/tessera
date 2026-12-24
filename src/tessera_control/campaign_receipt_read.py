"""Read a stored campaign receipt only after its digest verifies.

A campaign receipt is written once, with ``receipt_digest = canonical_digest(receipt)`` over the
receipt object (the digest is not part of its own input). Every reader of a campaign receipt
loads the latest verified revision through
:func:`load_verified_receipt` (the original ``campaign_receipts`` row, or a later append-only
row in ``campaign_receipt_revisions``; ADR 0253). The function recomputes the digest over the
stored ``receipt_json``, checks that a receipt naming a campaign names this one, and walks the
revision chain back to the original row. It refuses on any mismatch: no partial data, and an
error that carries a stable code and nothing from the stored body.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from .store import Conflict, canonical_digest

RECEIPT_DIGEST_MISMATCH = "receipt_digest_mismatch"


class ReceiptDigestMismatch(Conflict):
    """The stored receipt does not match its recorded digest (409, stable ``code``)."""

    code = RECEIPT_DIGEST_MISMATCH

    def __init__(self) -> None:
        super().__init__(
            f"Campaign receipt failed digest verification ({RECEIPT_DIGEST_MISMATCH})."
        )


@dataclass(frozen=True)
class VerifiedReceipt:
    receipt: dict[str, Any]
    digest: str
    created_at: str


def verify_receipt_row(receipt_json: Any, receipt_digest: Any) -> dict[str, Any]:
    """The parsed receipt when ``canonical_digest`` of it equals the recorded digest."""
    if not isinstance(receipt_json, str) or not isinstance(receipt_digest, str):
        raise ReceiptDigestMismatch()
    try:
        receipt = json.loads(receipt_json)
    except (ValueError, TypeError, RecursionError):
        raise ReceiptDigestMismatch() from None
    if not isinstance(receipt, dict):
        raise ReceiptDigestMismatch()
    try:
        recomputed = canonical_digest(receipt)
    except (ValueError, TypeError, RecursionError):
        raise ReceiptDigestMismatch() from None
    if recomputed != receipt_digest:
        raise ReceiptDigestMismatch()
    return receipt


def verify_campaign_receipt(
    campaign_id: str, receipt_json: Any, receipt_digest: Any
) -> dict[str, Any]:
    """:func:`verify_receipt_row`, and a receipt that names a campaign must name this one."""
    receipt = verify_receipt_row(receipt_json, receipt_digest)
    if "campaign_id" in receipt and receipt["campaign_id"] != campaign_id:
        raise ReceiptDigestMismatch()
    return receipt


def load_verified_receipt(
    connection: sqlite3.Connection, campaign_id: str
) -> VerifiedReceipt | None:
    """The campaign's terminal receipt, verified, or None when it has none.

    The caller has already checked that ``campaign_id`` is a campaign of the caller's org and
    project; this reads only the receipt rows. Raises :class:`ReceiptDigestMismatch` when the
    original or any revision does not verify, or when the revisions are not numbered from 2
    without a gap, each superseding the digest before it.
    """
    original = connection.execute(
        "SELECT receipt_json, receipt_digest, created_at FROM campaign_receipts "
        "WHERE campaign_id=?",
        (campaign_id,),
    ).fetchone()
    revisions = connection.execute(
        """SELECT revision, receipt_json, receipt_digest, supersedes_digest, created_at
        FROM campaign_receipt_revisions WHERE campaign_id=? ORDER BY revision""",
        (campaign_id,),
    ).fetchall()
    if original is None:
        if revisions:
            raise ReceiptDigestMismatch()
        return None
    latest = original
    receipt = verify_campaign_receipt(
        campaign_id, original["receipt_json"], original["receipt_digest"]
    )
    for expected, row in enumerate(revisions, start=2):
        if row["revision"] != expected or row["supersedes_digest"] != latest["receipt_digest"]:
            raise ReceiptDigestMismatch()
        receipt = verify_campaign_receipt(campaign_id, row["receipt_json"], row["receipt_digest"])
        latest = row
    return VerifiedReceipt(receipt, latest["receipt_digest"], latest["created_at"])
