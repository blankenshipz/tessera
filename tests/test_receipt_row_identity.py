"""A campaign receipt is used only for the campaign it names.

The digest covers the receipt body, not the row's key, so an intact receipt filed under
another campaign used to verify there.
"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import pytest
from campaign_runner_harness import World
from test_campaign_io import _finished

from tessera_control.campaign_receipt_read import ReceiptDigestMismatch, load_verified_receipt
from tessera_control.store import _connect, canonical_digest

MISSING = object()


def _refile(state: Path, campaign_id: str, names) -> dict:
    """Make the stored receipt name ``names`` (or nobody), with an honest digest for its body."""
    with closing(_connect(state / "tessera.sqlite3")) as connection:
        connection.execute("DROP TRIGGER campaign_receipts_no_update")
        row = connection.execute(
            "SELECT receipt_json FROM campaign_receipts WHERE campaign_id=?", (campaign_id,)
        ).fetchone()
        receipt = json.loads(row["receipt_json"])
        assert receipt["campaign_id"] == campaign_id  # what the real builder writes
        if names is MISSING:
            del receipt["campaign_id"]
        else:
            receipt["campaign_id"] = names
        connection.execute(
            "UPDATE campaign_receipts SET receipt_json=?, receipt_digest=? WHERE campaign_id=?",
            (json.dumps(receipt), canonical_digest(receipt), campaign_id),
        )
    return receipt


def _load(world: World, campaign_id: str):
    with closing(_connect(world.env.state / "tessera.sqlite3")) as connection:
        return load_verified_receipt(connection, campaign_id)


@pytest.mark.parametrize("names", ["campaign_other", "", None, 7])
def test_a_receipt_that_names_another_campaign_is_refused(tmp_path: Path, names) -> None:
    world = World(tmp_path)
    campaign, _ = _finished(world)
    assert _load(world, campaign["id"]).receipt["campaign_id"] == campaign["id"]
    _refile(world.env.state, campaign["id"], names)
    with pytest.raises(ReceiptDigestMismatch) as error:
        _load(world, campaign["id"])
    assert "campaign_other" not in str(error.value)
    with pytest.raises(ReceiptDigestMismatch):
        world.env.store.get_campaign_receipt(world.env.owner, campaign["id"])


def test_a_receipt_that_names_no_campaign_still_loads(tmp_path: Path) -> None:
    world = World(tmp_path)
    campaign, _ = _finished(world)
    receipt = _refile(world.env.state, campaign["id"], MISSING)
    assert _load(world, campaign["id"]).receipt == receipt
