"""The gate card of one holdout opening: recorded when the claim opens, decided when it closes.

Synthetic fixtures only (``CardWorld``)."""

from __future__ import annotations

import json

import pytest
from campaign_runner_harness import dump
from test_holdout_admission_exemption import (  # noqa: F401 (card is a fixture)
    AS_OF,
    GATE_CARD,
    _source_change,
    card,
)

from tessera_control import campaign_holdout as holdout
from tessera_control.campaign_models import normalize, parse_spec
from tessera_control.plan_seals import PlanSealRefused
from tessera_control.store import Conflict, canonical_digest


def _statistic(claim: dict) -> dict:
    return json.loads(claim["statistic_json"])


def _score(card, campaign: str, score, periods) -> tuple[dict, list[str]]:  # noqa: F811
    """``score_claim`` on the open claim; the stored row, and the distinct UPDATEs it took."""
    measured = [("test_score", score), ("test_periods", periods)]
    rows = [{"name": name, "value": value} for name, value in measured if value is not None]
    attempt = {"attempt": 1, "measurements_json": json.dumps(rows)}
    statements: list[str] = []
    with card.env.store.runner_connection() as connection:
        connection.set_trace_callback(statements.append)
        closed = holdout.score_claim(connection, campaign, "final", attempt, AS_OF)
        connection.set_trace_callback(None)
    (row,) = card.claims()
    assert (closed["claim_id"], closed["status"]) == (row["id"], row["status"])
    # SQLite traces a statement again for each trigger it fires: distinct ones are counted.
    updates = {s for s in statements if s.lstrip().startswith("UPDATE campaign_holdout_claims")}
    return row, sorted(updates)


# -- open_claim -------------------------------------------------------------------------------


def test_open_claim_records_the_card_and_every_candidate_model(card):  # noqa: F811
    """Two models were trained under the locked plan; the spec picked one, and both are on the
    record. A model trained under another plan version is no candidate."""
    world = card.world
    other = world.campaign(card.training_spec("train-2"))["id"]
    world.default_scenario, usual = (
        (0, {"data.json": json.dumps({"score": 4, "periods": 1})}),
        world.default_scenario,
    )
    try:
        world.tick_all(other)
    finally:
        world.default_scenario = usual
    assert world.status(other) == "succeeded", dump(world, other)
    second = world.row(
        "SELECT sha256 FROM campaign_stage_io WHERE campaign_id=? AND direction='output'", other
    )["sha256"]
    assert second != card.model
    card.save("two-models")

    def candidates() -> dict:
        from tessera_control.holdout_admission import frozen_candidates
        from tessera_control.research_split_checks import declared_split_policy

        connection = card.connect()
        try:
            declared = declared_split_policy(connection, "tessera.synthetic")
            return frozen_candidates(
                connection, card.env.owner["org_id"], card.env.project["id"], declared, card.ref
            )
        finally:
            connection.close()

    def entry(campaign: str, digest: str) -> dict:
        return {"campaign_id": campaign, "attempt": 1, "digest": digest}

    both = [entry(card.source, card.model), entry(other, second)]
    assert candidates() == {"model": sorted(both, key=lambda item: item["campaign_id"])}
    card.env.execute(
        "UPDATE campaign_stage_attempts SET status='failed_permanent' WHERE campaign_id=?", other
    )
    assert candidates() == {"model": both[:1]}
    card.restore("two-models")
    for change in (
        lambda s: s["experiments"][0].update(content_digest="a" * 64),
        lambda s: s.update(as_of="2007-01-01T00:00:01Z"),
    ):
        _source_change(card, change)  # the first model's campaign
        assert candidates() == {"model": both[1:]}
        card.restore("two-models")

    card.opened()
    (claim,) = card.claims()
    assert _statistic(claim) == {
        "metric": "test_score",
        "value": None,
        "experiment_id": card.ref[0],
        "plan_digest": card.ref[1],
        "model_inputs": [
            {
                "name": "model",
                "digest": card.model,
                "campaign_id": card.source,
                "stage": "train",
                "output": "data.json",
            }
        ],
        "gate_card_digest": canonical_digest(GATE_CARD),
        "comparison": "gt",
        "threshold": 1.0,
        "periods_metric": "test_periods",
        "min_periods": 700,
        "frozen_candidates": {"model": both[:1]},
    }


def test_open_claim_refuses_a_model_the_card_did_not_freeze(card):  # noqa: F811
    """The claim transaction checks again: the plan's card changed after approval."""
    card.approved()
    card.policy["gate_card"]["frozen_from"]["model"]["stage"] = "tune"
    with pytest.raises(PlanSealRefused) as refused:
        card.opened()
    assert refused.value.code == "holdout_model_not_frozen"
    assert card.claims() == []


# -- score_claim ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("score", "periods", "status", "reason", "verdict"),
    [
        (3.0, 800, "scored", "stage_succeeded", "pass"),
        (1.0000001, 700, "scored", "stage_succeeded", "pass"),  # exactly min_periods is enough
        (1.0, 800, "scored", "stage_succeeded", "fail"),  # gt, not ge
        (-2.0, 800, "scored", "stage_succeeded", "fail"),
        (3.0, 699, "spent", "below_min_periods", None),
        (3.0, None, "spent", "below_min_periods", None),
        (3.0, float("nan"), "spent", "below_min_periods", None),
        (3.0, "800", "spent", "below_min_periods", None),
        (float("inf"), 800, "spent", "statistic_not_finite", None),
        (None, 10, "spent", "statistic_not_finite", None),
    ],
)
def test_the_verdict_is_written_as_the_claim_closes(
    card,  # noqa: F811
    score,
    periods,
    status,
    reason,
    verdict,
):
    campaign = card.opened()
    # The rule is the one recorded at the opening, whatever a plan says now.
    card.policy["gate_card"]["statistic"]["threshold"] = 100.0
    card.policy["gate_card"]["min_periods"] = 5
    row, updates = _score(card, campaign, score, periods)
    assert (row["status"], row["close_reason"]) == (status, reason)
    assert len(updates) == 1  # one UPDATE closes the claim, values and verdict included
    statistic = _statistic(row)
    assert statistic.get("verdict") == verdict
    if status == "scored":
        assert statistic["value"] == score and row["scored_attempt"] == 1
    else:
        assert "verdict" not in statistic and statistic["value"] is None
        assert row["metrics_json"] is None and row["scored_attempt"] is None
    # Closed for good: a second result changes nothing.
    with card.env.store.runner_connection() as connection:
        again = {"attempt": 2, "measurements_json": "[]"}
        assert holdout.score_claim(connection, campaign, "final", again, AS_OF) is None
    assert card.claims() == [row]


def test_a_claim_without_a_card_gets_no_verdict(card):  # noqa: F811
    card.approved()
    card.policy["gate_card"] = None
    campaign = card.opened()
    assert "gate_card_digest" not in _statistic(card.claims()[0])
    row, _updates = _score(card, campaign, 3.0, 1)
    assert row["status"] == "scored" and "verdict" not in _statistic(row)


# -- the receipt ------------------------------------------------------------------------------


def _claim_view(card, campaign: str) -> dict:  # noqa: F811
    connection = card.connect()
    try:
        (claim,) = holdout.campaign_claims(connection, campaign)
        return claim
    finally:
        connection.close()


def test_the_receipt_carries_the_release_time_and_the_verdict(card):  # noqa: F811
    campaign = card.scored()
    (row,) = card.claims()
    receipt = json.loads(
        card.world.row("SELECT receipt_json FROM campaign_receipts WHERE campaign_id=?", campaign)[
            "receipt_json"
        ]
    )
    (claim,) = receipt["holdout_claims"]
    assert claim["verdict"] == "pass" and claim["statistic"]["verdict"] == "pass"
    assert claim["released_at"] == row["released_at"] is not None
    assert row["released_attempt"] == 1
    (event,) = card.world.events_of("campaign.holdout_scored")
    assert event["payload"]["verdict"] == "pass"
    assert event["payload"]["claim_id"] == row["id"]


def test_the_claim_view_omits_an_absent_release_and_verdict(card):  # noqa: F811
    campaign = card.opened()
    assert not {"released_at", "verdict"} & set(_claim_view(card, campaign))
    _score(card, campaign, 3.0, 1)
    spent = _claim_view(card, campaign)
    assert spent["status"] == "spent" and not {"released_at", "verdict"} & set(spent)


# -- a stored spec that no longer parses (audit P2-26) ----------------------------------------


def _store_spec(card, campaign: str, text: str) -> None:  # noqa: F811
    card.env.execute("UPDATE campaigns SET spec_json=? WHERE id=?", text, campaign)


def test_an_unparseable_approved_spec_keeps_its_partition_sealed(card):  # noqa: F811
    campaign = card.approved()
    project = card.env.project["id"]

    def sealed() -> set[str]:
        connection = card.connect()
        try:
            return holdout._project_sealed(connection, project)
        finally:
            connection.close()

    assert sealed() == {card.cut[1]}
    future = card.spec() | {"version": 99}
    with pytest.raises(ValueError):
        parse_spec(future)
    _store_spec(card, campaign, json.dumps(future))
    assert sealed() == {card.cut[1]}  # read from the raw JSON

    unnamed = json.loads(json.dumps(future))
    del unnamed["stages"][0]["evaluation"]["holdout"]["partition_digest"]
    shapeless = {"version": 99, "stages": {"evaluation": {"holdout": {}}}}
    # JSON to SQLite, but past Python's integer digit limit: it cannot be read here either.
    too_long = json.dumps(future).replace('"version": 99', '"version": ' + "9" * 5000)
    for text in (json.dumps(unnamed), json.dumps(shapeless), '{"holdout": ', too_long):
        _store_spec(card, campaign, text)
        with pytest.raises(PlanSealRefused) as refused:
            sealed()
        assert refused.value.code == "plan_seal_unreadable"
        # And at submit, for any campaign of the project.
        with pytest.raises(Conflict) as submitted:
            card.env.submit(spec=card.training_spec("after"))
        assert submitted.value.code == "plan_seal_unreadable"


def test_the_outputs_of_an_unparseable_holdout_stage_feed_nothing(card):  # noqa: F811
    campaign = card.scored()
    project = card.env.project["id"]
    spec = card.training_spec("reader")
    output = card.world.row(
        "SELECT sha256 FROM campaign_stage_io WHERE campaign_id=? AND direction='output'",
        campaign,
    )["sha256"]
    spec["stages"][0]["inputs"] = [
        {
            "kind": "artifact",
            "name": "scores",
            "campaign_id": campaign,
            "stage": "final",
            "output": "result",
            "sha256": output,
        }
    ]
    stage = normalize(parse_spec(spec)).stages[0]

    def refusal() -> str | None:
        connection = card.connect()
        try:
            return holdout.sealed_input_refusal(connection, project, stage)
        finally:
            connection.close()

    before = refusal()
    assert before is not None
    _store_spec(card, campaign, json.dumps(card.spec() | {"version": 99}))
    assert refusal() == before
