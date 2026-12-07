# ruff: noqa: F811
"""Every security-master output is flagged experimental (adversarial review F-B4)."""

from __future__ import annotations

from secmaster_fixture import FILERS
from tessera_trading_securitymaster import DEFAULT_POLICY
from tessera_trading_securitymaster.api import PREFIX
from tessera_trading_securitymaster.service import EXPERIMENTAL_NOTE, flagged
from test_trading_securitymaster_api import _agent, _post, _world, trading  # noqa: F401

from tessera_control.licensed_labels import is_experimental_label


def test_every_route_response_says_experimental(tmp_path, monkeypatch, trading):
    env, client, owner = _world(tmp_path, monkeypatch)
    reader = _agent(env, ["data:read"], "reader")
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    body = {"vendor": {}, "edgar": {"ciks": sorted(FILERS), "documents": True}}
    proposed = _post(client, "/builds", body, proposer, "b1")
    assert proposed.json()["experimental"] is True
    row = proposed.json()
    ran = _post(client, f"/builds/{row['id']}/run", {"expected_digest": row["digest"]}, owner, "r1")
    assert ran.status_code == 200, ran.text
    assert ran.json()["experimental"] is True
    sid = client.get(
        PREFIX + "/resolve", headers=reader, params={"ticker": "CASHT", "on": "2010-01-04"}
    ).json()["matches"][0]["security_id"]
    reads = [
        "/status",
        "/audit",
        "/review",
        "/policies",
        "/proposals",
        f"/proposals/{row['id']}",
        f"/securities/{sid}",
        f"/securities/{sid}/final-return",
    ]
    for path in reads:
        params = {"policy_ref": DEFAULT_POLICY.ref} if path.endswith("final-return") else {}
        response = client.get(PREFIX + path, headers=reader, params=params)
        assert response.status_code == 200, (path, response.text)
        assert response.json()["experimental"] is True, path
    universe = client.get(PREFIX + "/universe", params={"on": "2010-01-04"}, headers=reader)
    resolve = client.get(
        PREFIX + "/resolve", headers=reader, params={"ticker": "CASHT", "on": "2010-01-04"}
    )
    for response in (universe, resolve):
        assert response.json()["experimental"] is True
        assert response.json()["experimental_note"] == EXPERIMENTAL_NOTE


def test_its_output_label_is_the_one_core_refuses_in_gate_stages():
    from tessera_trading_securitymaster.service import LICENCE_LABEL

    assert is_experimental_label(LICENCE_LABEL)


def test_flagging_leaves_the_result_otherwise_untouched_and_is_idempotent():
    out = flagged({"a": 1})
    assert out["a"] == 1 and out["experimental"] is True
    assert flagged(out) == out
    assert flagged([1]) == [1]


def test_flagging_overrides_a_result_that_claims_not_experimental():
    """GB-n1: the flag is set unconditionally."""
    out = flagged({"a": 1, "experimental": False})
    assert out["experimental"] is True and out["experimental_note"] == EXPERIMENTAL_NOTE
