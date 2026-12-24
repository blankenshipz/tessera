"""Labelled error-budget slices: each is spent by name at its own alpha, what they leave of the
total can never be spent, and a locked plan's allocation must be the program's. Synthetic only."""

from __future__ import annotations

import json

import pytest
from test_attempt_ledger import _insert_experiment, _owner_connection
from test_attempt_ledger_api import (  # noqa: F401 - _clean_modules is an autouse fixture
    _clean_modules,
    _post,
    _world,
)

from tessera_control.attempt_ledger import (
    AttemptLedgerRefused,
    budget_as_dict,
    create_program,
    enroll_experiment,
    get_program,
    list_entries,
    program_as_dict,
    program_budget,
    spend_test,
)
from tessera_control.store import LOCAL_ORG_ID, canonical_digest

SLICES = [
    {"label": "primary", "alpha": 0.04},
    {"label": "c_vs_a", "alpha": 0.01},
    {"label": "d_vs_a", "alpha": 0.01},
]
ALLOCATION = {"total_alpha": 0.10, "slices": SLICES}


@pytest.fixture
def ledger():
    connection, owner = _owner_connection()
    yield connection, owner
    connection.close()


def _refused(code, call, *args, **kwargs):
    with pytest.raises(AttemptLedgerRefused) as refused:
        call(*args, **kwargs)
    assert refused.value.code == code


def _planned_experiment(connection, suffix: str, allocation) -> str:
    """An experiment whose locked plan declares ``allocation``."""
    experiment_id = _insert_experiment(connection, suffix)
    content = {"extensions": {"synthetic": {"error_budget_allocation": allocation}}}
    digest = canonical_digest(content)
    connection.execute(
        """INSERT INTO experiment_definition_versions (
               id, experiment_id, version, status, content_json, content_digest, proposal_digest,
               created_at, created_by, created_org_id, decided_at, decided_by
           ) VALUES (?, ?, 1, 'locked', ?, ?, ?, '2026-01-01T00:00:00Z', 'owner', ?,
                     '2026-01-01T00:00:01Z', 'owner')""",
        (f"rexver_{suffix}", experiment_id, json.dumps(content), digest, digest, LOCAL_ORG_ID),
    )
    return experiment_id


# -- the ledger ---------------------------------------------------------------------------------


def test_the_unallocated_alpha_is_reported_and_never_spendable(ledger):
    connection, owner = ledger
    program = create_program(connection, owner, name="alpha", **ALLOCATION)
    assert program.unallocated_alpha == pytest.approx(0.04)
    assert get_program(connection, program.id) == program
    shown = program_as_dict(program)
    assert shown["slice_labels"] == ["primary", "c_vs_a", "d_vs_a"]
    assert shown["unallocated_alpha"] == pytest.approx(0.04)
    for item in SLICES:
        spend_test(connection, program.id, actor=owner, slice_label=item["label"])
    budget = program_budget(connection, program.id)
    assert budget.remaining_tests == 0
    assert budget.spent_alpha == pytest.approx(0.06)
    assert budget.remaining_alpha == pytest.approx(0.04)
    for label in ("primary", "c_vs_a", "d_vs_a"):
        _refused(
            "slice_already_spent",
            spend_test,
            connection,
            program.id,
            actor=owner,
            slice_label=label,
        )
    _refused("slice_label_required", spend_test, connection, program.id, actor=owner)
    assert program_budget(connection, program.id).spent_alpha == pytest.approx(0.06)


def test_the_second_spend_costs_its_own_slice(ledger):
    connection, owner = ledger
    program = create_program(connection, owner, name="alpha", **ALLOCATION)
    spend_test(connection, program.id, actor=owner, slice_label="primary")
    second = spend_test(connection, program.id, actor=owner, slice_label="c_vs_a")
    assert second.slice_spent == 0.01  # a front-loaded program's second test costs 0.02
    assert (second.test_index, second.payload["slice_label"]) == (1, "c_vs_a")


def test_labelled_slices_are_spent_in_any_order(ledger):
    connection, owner = ledger
    program = create_program(connection, owner, name="alpha", **ALLOCATION)
    spent = [
        spend_test(connection, program.id, actor=owner, slice_label=label).slice_spent
        for label in ("d_vs_a", "primary", "c_vs_a")
    ]
    assert spent == [0.01, 0.04, 0.01]


def test_a_double_a_missing_and_an_unknown_label_are_refused(ledger):
    connection, owner = ledger
    program = create_program(connection, owner, name="alpha", **ALLOCATION)
    spend_test(connection, program.id, actor=owner, slice_label="c_vs_a")
    for code, label in (
        ("slice_already_spent", "c_vs_a"),
        ("slice_label_required", None),
        ("slice_unknown", "e_vs_a"),
    ):
        _refused(code, spend_test, connection, program.id, actor=owner, slice_label=label)
    assert len(list_entries(connection, program.id)) == 1


def _sliced(**change):
    return [SLICES[0] | change]


@pytest.mark.parametrize(
    "budget",
    [
        {"total_alpha": 0.05, "slices": SLICES},
        {"slices": [{"label": "one", "alpha": 0.06}, {"label": "two", "alpha": 0.05}]},
        {"slices": _sliced(label="Primary")},
        {"slices": _sliced(label="1st")},
        {"slices": _sliced(label="c-vs-a")},
        {"slices": _sliced(label="")},
        {"slices": _sliced(label="a" * 65)},
        {"slices": _sliced(label="primary\n")},
        {"slices": [SLICES[1], SLICES[1]]},
        {"slices": []},
        {"slices": [{"label": f"s{i}", "alpha": 0.001} for i in range(33)]},
        {"slices": _sliced(alpha=0.0)},
        {"slices": _sliced(alpha=-0.01)},
        {"total_alpha": 0.99, "slices": _sliced(alpha=1.0)},
        {"slices": _sliced(alpha=float("nan"))},
        {"slices": _sliced(alpha="0.01")},
        {"slices": _sliced(note="x")},
        {"total_alpha": 1.0, "slices": SLICES},
        {"total_alpha": 0.0, "slices": SLICES},
        # A total alone would silently change the frozen default budget.
        {"total_alpha": 0.05},
    ],
)
def test_an_invalid_budget_is_refused(ledger, budget):
    connection, owner = ledger
    _refused("error_budget_invalid", create_program, connection, owner, name="alpha", **budget)


def test_slices_may_use_the_whole_total(ledger):
    connection, owner = ledger
    # 32 slices, and a sum that floating point puts a hair away from the total.
    slices = [{"label": f"s{i}", "alpha": 0.1 / 32} for i in range(32)]
    assert create_program(
        connection, owner, name="full", slices=slices
    ).unallocated_alpha == pytest.approx(0.0, abs=1e-12)


def test_an_unlabelled_program_is_unchanged(ledger):
    connection, owner = ledger
    program = create_program(connection, owner, name="alpha")
    assert program.slice_labels is None
    budget = budget_as_dict(program_budget(connection, program.id), trials=0, program=program)
    for shown in (program_as_dict(program), budget):
        assert "unallocated_alpha" not in shown and "slice_labels" not in shown
    _refused(
        "slice_unknown", spend_test, connection, program.id, actor=owner, slice_label="primary"
    )
    entries = [spend_test(connection, program.id, actor=owner) for _ in range(6)]
    assert [e.slice_spent for e in entries] == pytest.approx([0.04, 0.02, 0.01, 0.01, 0.01, 0.01])
    assert [e.test_index for e in entries] == list(range(6))
    assert all("slice_label" not in e.payload for e in entries)
    _refused("budget_exhausted", spend_test, connection, program.id, actor=owner)


# -- the locked plan's allocation ---------------------------------------------------------------


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize(
    "budget",
    [
        {},
        {"total_alpha": 0.08, "slices": SLICES},
        {"slices": SLICES[:2]},
        {"slices": [SLICES[0], SLICES[1], {"label": "e_vs_a", "alpha": 0.01}]},
        {"slices": [SLICES[0], SLICES[1], {"label": "d_vs_a", "alpha": 0.02}]},
    ],
)
def test_a_program_unlike_the_plan_cannot_spend(ledger, budget, named):
    connection, owner = ledger
    experiment_id = _planned_experiment(connection, "aa", ALLOCATION)
    program = create_program(connection, owner, name="alpha", **budget)
    enroll_experiment(connection, program.id, experiment_id, actor=owner)
    _refused(
        "budget_differs_from_plan",
        spend_test,
        connection,
        program.id,
        actor=owner,
        # Leaving the experiment out does not avoid the check: it is enrolled.
        experiment_id=experiment_id if named else None,
        slice_label="primary" if budget else None,
    )
    assert program_budget(connection, program.id).spent_index == ()


@pytest.mark.parametrize("named", [True, False])
def test_a_program_with_the_plans_budget_spends(ledger, named):
    connection, owner = ledger
    experiment_id = _planned_experiment(connection, "bb", ALLOCATION)
    # The declared order of the slices is not part of the allocation.
    program = create_program(connection, owner, name="alpha", total_alpha=0.10, slices=SLICES[::-1])
    enroll_experiment(connection, program.id, experiment_id, actor=owner)
    spent = spend_test(
        connection,
        program.id,
        actor=owner,
        experiment_id=experiment_id if named else None,
        slice_label="primary",
    )
    assert spent.slice_spent == 0.04


# -- the API ------------------------------------------------------------------------------------


def test_the_api_creates_and_spends_labelled_slices(tmp_path):
    _env, client, owner, _human = _world(tmp_path)
    created = _post(client, "/attempt-programs", {"name": "alpha", **ALLOCATION}, owner, "p")
    assert created.status_code == 201, created.text
    body = created.json()
    for shown in (body, body["budget"]):
        assert shown["slice_labels"] == ["primary", "c_vs_a", "d_vs_a"]
        assert shown["unallocated_alpha"] == pytest.approx(0.04)
    path = f"/attempt-programs/{body['id']}"
    for key, request, status, code in (
        ("s1", {"slice_label": "primary"}, 201, None),
        ("s2", {"slice_label": "c_vs_a"}, 201, None),
        ("s3", {"slice_label": "c_vs_a"}, 409, "slice_already_spent"),
        ("s4", {}, 409, "slice_label_required"),
        ("s5", {"slice_label": "e_vs_a"}, 409, "slice_unknown"),
        ("s6", {"slice_label": "C vs A"}, 422, "invalid_request"),
    ):
        spent = _post(client, f"{path}/spend", request, owner, key)
        assert (spent.status_code, spent.json().get("code")) == (status, code), spent.text
        if key == "s2":
            assert spent.json()["slice_spent"] == 0.01
    budget = client.get(f"{path}/budget", headers=owner).json()
    assert budget["remaining_tests"] == 1
    assert budget["unallocated_alpha"] == pytest.approx(0.04)
    assert budget["remaining_alpha"] == pytest.approx(0.05)  # d_vs_a and the unallocated part


@pytest.mark.parametrize(
    ("budget", "status", "code"),
    [
        ({"total_alpha": 0.05, "slices": SLICES}, 409, "error_budget_invalid"),
        ({"slices": [SLICES[1], SLICES[1]]}, 409, "error_budget_invalid"),
        ({"total_alpha": 0.05}, 409, "error_budget_invalid"),
        ({"total_alpha": 1.0, "slices": SLICES}, 422, "invalid_request"),
        ({"slices": []}, 422, "invalid_request"),
        ({"slices": _sliced(label="Primary")}, 422, "invalid_request"),
        ({"slices": _sliced(alpha=0.0)}, 422, "invalid_request"),
        ({"slices": _sliced(alpha=1.0)}, 422, "invalid_request"),
        ({"slices": _sliced(note="x")}, 422, "invalid_request"),
        (
            {"slices": [{"label": f"s{i}", "alpha": 0.001} for i in range(33)]},
            422,
            "invalid_request",
        ),
    ],
)
def test_the_api_refuses_an_invalid_budget(tmp_path, budget, status, code):
    _env, client, owner, _human = _world(tmp_path)
    refused = _post(client, "/attempt-programs", {"name": "alpha", **budget}, owner, "p")
    assert (refused.status_code, refused.json()["code"]) == (status, code)
    assert client.get("/attempt-programs", headers=owner).json()["programs"] == []


def test_the_api_shows_no_new_keys_for_an_unlabelled_program(tmp_path):
    _env, client, owner, _human = _world(tmp_path)
    body = _post(client, "/attempt-programs", {"name": "alpha"}, owner, "p").json()
    path = f"/attempt-programs/{body['id']}"
    read = client.get(path, headers=owner).json()
    budget = client.get(f"{path}/budget", headers=owner).json()
    for shown in (body, body["budget"], read, read["budget"], budget):
        assert "slice_labels" not in shown and "unallocated_alpha" not in shown
    refused = _post(client, f"{path}/spend", {"slice_label": "primary"}, owner, "s")
    assert (refused.status_code, refused.json()["code"]) == (409, "slice_unknown")
