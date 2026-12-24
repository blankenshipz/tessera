"""Receipt revisions (ADR 0253) form a verified chain back to the original receipt.

``supersedes_digest`` was written and never read. A reader now refuses a chain with a wrong
link, a gap or a row that does not verify, and an append refuses to extend or create one. The
real re-measure flows are covered by test_remeasure_campaign_state.py.
"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import pytest
from campaign_runner_harness import World
from test_campaign_io import _finished

from tessera_control.campaign_receipt_read import ReceiptDigestMismatch, load_verified_receipt
from tessera_control.campaign_receipt_revisions import append_receipt_revision
from tessera_control.store import _connect, canonical_digest

STAMP = "2026-01-01T00:00:00Z"


class Chain:
    """One finished campaign's receipt rows on an open connection."""

    def __init__(self, world: World, connection) -> None:
        self.connection = connection
        self.campaign_id = _finished(world)[0]["id"]
        self.principal_id = world.env.worker["id"]
        self.original = self.load()

    def load(self):
        return load_verified_receipt(self.connection, self.campaign_id)

    def receipt(self, note: str, **fields) -> dict:
        return self.original.receipt | {"note": note} | fields

    def append(self, receipt: dict, *, text: str | None = None, digest: str | None = None) -> int:
        return append_receipt_revision(
            self.connection,
            self.campaign_id,
            json.dumps(receipt, sort_keys=True, separators=(",", ":")) if text is None else text,
            digest or canonical_digest(receipt),
            reason="test",
            created_at=STAMP,
            created_by_principal_id=self.principal_id,
        )

    def insert(self, revision: int, receipt: dict, supersedes: str, digest=None) -> str:
        """A revision row written past ``append_receipt_revision``; returns its digest."""
        digest = digest or canonical_digest(receipt)
        self.connection.execute(
            "INSERT INTO campaign_receipt_revisions VALUES (?, ?, ?, ?, ?, 'test', ?, ?)",
            (
                self.campaign_id,
                revision,
                json.dumps(receipt),
                digest,
                supersedes,
                STAMP,
                self.principal_id,
            ),
        )
        return digest

    def break_original(self) -> None:
        self.connection.execute("DROP TRIGGER campaign_receipts_no_update")
        self.connection.execute(
            "UPDATE campaign_receipts SET receipt_json='{}' WHERE campaign_id=?",
            (self.campaign_id,),
        )

    def count(self) -> int:
        return self.connection.execute(
            "SELECT count(*) FROM campaign_receipt_revisions"
        ).fetchone()[0]


@pytest.fixture
def chain(tmp_path: Path):
    world = World(tmp_path)
    with closing(_connect(world.env.state / "tessera.sqlite3")) as connection:
        yield Chain(world, connection)


def test_appended_revisions_link_back_to_the_original_and_the_last_one_is_read(chain) -> None:
    second, third = chain.receipt("second"), chain.receipt("third")
    assert chain.append(second) == 2
    assert chain.load().receipt == second
    assert chain.append(third) == 3
    latest = chain.load()
    assert latest.receipt == third and latest.digest == canonical_digest(third)
    assert latest.created_at == STAMP
    links = chain.connection.execute(
        "SELECT supersedes_digest FROM campaign_receipt_revisions ORDER BY revision"
    ).fetchall()
    assert [row[0] for row in links] == [chain.original.digest, canonical_digest(second)]


def _wrong_link(chain):
    chain.insert(2, chain.receipt("second"), "0" * 64)


def _skipped_link(chain):
    chain.insert(2, chain.receipt("second"), chain.original.digest)
    chain.insert(3, chain.receipt("third"), chain.original.digest)


def _gap(chain):
    second = chain.insert(2, chain.receipt("second"), chain.original.digest)
    chain.insert(4, chain.receipt("fourth"), second)


def _does_not_start_at_two(chain):
    chain.insert(3, chain.receipt("third"), chain.original.digest)


def _unverified_middle(chain):
    second = chain.insert(2, chain.receipt("second"), chain.original.digest, digest="1" * 64)
    chain.insert(3, chain.receipt("third"), second)


def _unverified_original(chain):
    chain.insert(2, chain.receipt("second"), chain.original.digest)
    chain.break_original()


def _names_another_campaign(chain):
    chain.insert(2, chain.receipt("second", campaign_id="campaign_other"), chain.original.digest)


BREAKS = [
    _wrong_link,
    _skipped_link,
    _gap,
    _does_not_start_at_two,
    _unverified_middle,
    _unverified_original,
    _names_another_campaign,
]


@pytest.mark.parametrize("broken", BREAKS)
def test_a_broken_chain_is_neither_read_nor_extended(chain, broken) -> None:
    broken(chain)
    before = chain.count()
    with pytest.raises(ReceiptDigestMismatch):
        chain.load()
    with pytest.raises(ReceiptDigestMismatch):
        chain.append(chain.receipt("next"))
    assert chain.count() == before


def test_an_append_refuses_a_receipt_that_does_not_verify(chain) -> None:
    receipt = chain.receipt("second")
    for call in (
        {"receipt": receipt, "digest": "2" * 64},
        {"receipt": receipt, "text": "{not json"},
        {"receipt": receipt, "text": "[]"},
        {"receipt": chain.receipt("second", campaign_id="campaign_other")},
    ):
        with pytest.raises(ReceiptDigestMismatch):
            chain.append(**call)
    assert chain.count() == 0 and chain.load() == chain.original
    chain.break_original()
    with pytest.raises(ReceiptDigestMismatch):
        chain.append(receipt)
    assert chain.count() == 0


def test_a_campaign_without_an_original_receipt_still_raises_lookup_error(chain) -> None:
    chain.campaign_id = "campaign_missing"
    with pytest.raises(LookupError):
        chain.append({"note": "x"}, digest="3" * 64)
