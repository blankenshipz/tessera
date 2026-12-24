"""Enrolling a person with a token that is already in use is a clean conflict (409) that names no
token and leaves no row behind. Synthetic only."""

from __future__ import annotations

import sqlite3

import pytest
from test_people_enrollment import w  # noqa: F401

TABLES = ("principals", "credentials", "enrolled_people", "idempotency")


def counts(world):
    with sqlite3.connect(world.db) as db:
        return {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}


@pytest.mark.parametrize("holder", ["person", "owner"])
def test_a_token_already_in_use_is_a_conflict_without_partial_rows(w, holder):  # noqa: F811
    if holder == "person":
        response, headers = w.enrol()
        assert response.status_code == 201
    else:
        headers = w.owner
    token = headers["Authorization"].split()[1]
    before, audits = counts(w), len(w.audit("person.enrolled"))
    refused, _ = w.enrol(token=token, key="again", label="Someone Else")
    assert refused.status_code == 409, refused.text
    assert "already in use" in refused.text and token not in refused.text
    assert "UNIQUE" not in refused.text and "token_hash" not in refused.text
    assert counts(w) == before and len(w.audit("person.enrolled")) == audits
    # the refusal did not consume the idempotency key: a fresh token succeeds with it
    accepted, _ = w.enrol(key="again", label="Someone Else")
    assert accepted.status_code == 201
    assert w.client.get("/me", headers=headers).status_code == 200  # the holder is unaffected
