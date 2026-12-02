"""The slot read route and wait event never expose another tenant's holders (B1, B2)."""

from __future__ import annotations

import json

from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_salad_slot_ledger import NOW, _sql, _until_ready, _world

from tessera_control.campaign_salad_slots import project_ledgers

OTHER = ("campB", "orgB", "projB")


def _foreign_holders(world) -> list[str]:
    """Two live holders of another org's and project's campaign sharing the provider width."""
    _sql(
        world,
        "INSERT INTO campaigns SELECT ?, ?, ?, spec_json, spec_digest, status, stop_reason, "
        "budget_cap_cents, held_cents, settled_cents, revision, submitted_by_principal_id, "
        "submitted_credential_id, created_at, updated_at FROM campaigns LIMIT 1",
        OTHER[0],
        OTHER[1],
        OTHER[2],
    )
    ids = []
    for n in range(2):
        attempt = f"foreignattempt{n}"
        ids.append(attempt)
        _sql(
            world,
            "INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt, status, "
            "hold_cents, grant_id, revision, created_at, updated_at, provider_id) "
            "VALUES (?, ?, ?, 1, 'running', 0, ?, 1, ?, ?, 'salad')",
            attempt,
            OTHER[0],
            f"secretstage{n}",
            f"gx{n}",
            NOW,
            NOW,
        )
        _sql(
            world,
            "INSERT INTO campaign_salad_attempts (attempt_id, phase, revision, updated_at) "
            "VALUES (?, 'route_started', 1, ?)",
            attempt,
            NOW,
        )
    return ids


def test_foreign_holders_are_reason_counts_only(tmp_path):
    world = _world(tmp_path, 4)
    world.start()
    ids = _foreign_holders(world)
    body = project_ledgers(world.env.store, world.human, world.env.project["id"])
    entry = body["providers"][0]
    assert entry["held"] == []
    assert entry["held_elsewhere"] == {"live_route": 2}
    assert entry["free_slots"] == 2  # width arithmetic still counts them
    text = json.dumps(body)
    for needle in (*ids, OTHER[0], "secretstage0", "secretstage1", "route_started"):
        assert needle not in text


def test_the_wait_event_stores_counts_and_no_holder_ids(tmp_path):
    world = _world(tmp_path, 2)
    _until_ready(world)
    ids = _foreign_holders(world)
    world.tick(10)
    assert world.attempt("g1")["grant_id"] is None
    payloads = [
        r["payload_json"]
        for r in world.env.query(
            "SELECT payload_json FROM events WHERE event_type='campaign.stage_waiting_slot'"
        )
    ]
    assert payloads
    for payload in payloads:
        data = json.loads(payload)
        assert "held" not in data and "2 live_route" in data["held_summary"]
        for needle in (*ids, OTHER[0], "secretstage0", "route_started"):
            assert needle not in payload
