"""`tessera fidelity-cascade` against the real control API (see ``ControlCli``)."""

import io
import json

import pytest
import test_cli_campaign_ops
import test_fidelity_cascade_api
from test_cli_campaign_ops import ControlCli
from test_fidelity_cascade_api import candidates, cascade

from tessera_control import cli
from tessera_control.json_request_cli import CONTROL_URL_ENV

# The API tests' fixtures: one application for the module, new campaigns for each test.
shared_world = test_fidelity_cascade_api.shared_world
world = test_fidelity_cascade_api.world
VERBS = ["validate", "admit", "show", "recomputation-sample", "promote", "verify-promotion"]


class Tool(ControlCli):
    """``tessera fidelity-cascade VERB`` for the world's project, with files for documents."""

    def __init__(self, world, folder, monkeypatch, capsys):
        super().__init__(world.env.state, monkeypatch, capsys)
        self.world, self.folder = world, folder

    def file(self, name, value):
        path = self.folder / f"{name}.json"
        path.write_text(value if isinstance(value, str) else json.dumps(value))
        return str(path)

    def verb(self, verb, *argv):
        return self.run("fidelity-cascade", verb, "--project-id", self.world.project, *argv)

    def body(self, verb, body, *argv):
        return self.verb(verb, "--request", self.file("request", body), *argv)


def tool_for(world, folder, monkeypatch, capsys):
    """Reuse the world's application, because building another takes seconds."""
    monkeypatch.setattr(test_cli_campaign_ops, "create_app", lambda state: None)
    monkeypatch.setattr(test_cli_campaign_ops, "TestClient", lambda *a, **k: world.client)
    return Tool(world, folder, monkeypatch, capsys)


@pytest.fixture
def tool(world, tmp_path, monkeypatch, capsys):
    return tool_for(world, tmp_path, monkeypatch, capsys)


def admission(world):
    return {"campaign_id": world.campaign(), "cascade": cascade(), "candidates": candidates()}


# --- Arguments ------------------------------------------------------------------------


@pytest.mark.parametrize("verb", VERBS)
def test_help_and_required_arguments(verb, capsys):
    with pytest.raises(SystemExit) as shown:
        cli.main(["fidelity-cascade", verb, "--help"])
    text = capsys.readouterr().out
    assert shown.value.code == 0 and "--project-id" in text and "--owner-header" in text
    writes = verb in ("admit", "recomputation-sample", "promote")
    assert ("--idempotency-key" in text) is writes
    assert ("--request" in text) is (verb != "show")
    # The locked values have no option.
    assert "--nonce" not in text and "--rule" not in text and "fraction" not in text
    with pytest.raises(SystemExit) as missing:
        cli.main(["fidelity-cascade", verb])
    assert missing.value.code == 2


def test_an_unusable_document_is_a_usage_error_and_nothing_is_sent(tool):
    for content, reason in ((None, "No such file"), ("{", "not valid JSON"), ("[]", "JSON object")):
        path = str(tool.folder / "absent.json") if content is None else tool.file("bad", content)
        code, out, err = tool.verb("validate", "--request", path)
        assert (code, out, tool.requests) == (2, None, [])
        assert reason in json.loads(err)["error"]
    code, _, err = tool.verb("validate")
    assert code == 2 and "--request" in err
    code, _, err = tool.verb("validate", "--cascade", "-", "--candidates", "-")
    assert code == 2 and "stdin" in err
    assert tool.requests == []


def test_the_control_url_comes_from_the_option_then_the_environment(monkeypatch):
    words = ["fidelity-cascade", "show", "x", "--project-id", "p", "--owner-header", "h"]
    monkeypatch.delenv(CONTROL_URL_ENV, raising=False)
    assert cli.parser().parse_args(words).control_url == "http://127.0.0.1:8765"
    monkeypatch.setenv(CONTROL_URL_ENV, "http://127.0.0.1:9001")
    assert cli.parser().parse_args(words).control_url == "http://127.0.0.1:9001"
    given = cli.parser().parse_args([*words, "--control-url", "http://127.0.0.1:9002"])
    assert given.control_url == "http://127.0.0.1:9002"


def test_transport_failures_exit_one_and_a_check_needs_no_key_to_repeat(tool):
    body = {"campaign_id": "c"}
    tool.failure = TimeoutError()
    code, out, err = tool.body("validate", body)
    assert (code, out) == (1, None) and "safe to retry" in err
    code, _, err = tool.body("admit", body, "--idempotency-key", "again")
    assert code == 1 and "same idempotency key again" in err
    tool.requests.clear()
    code, _, err = tool.body("admit", body, "--control-url", "http://example.com:80")
    assert (code, tool.requests) == (1, []) and "loopback" in err


# --- Validation and admission ---------------------------------------------------------


def test_validate_exits_by_the_verdict(tool, monkeypatch):
    body = admission(tool.world)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(body)))
    code, out, err = tool.verb("validate", "--request", "-")
    assert (code, out["valid"], err) == (0, True, "")
    assert tool.sent.path == f"/projects/{tool.world.project}/fidelity-cascades/validate"
    assert tool.sent.body == body
    assert "idempotency-key" not in tool.sent.headers
    assert "x-tessera-automation" not in tool.sent.headers

    body["cascade"]["levels"][0]["max_cents"] = 51
    code, out, err = tool.body("validate", body)
    assert (code, out["valid"]) == (1, False)
    assert err.startswith("refused: cascade_admission_refused: ") and "exposure cap" in err


def test_validate_without_a_campaign_prints_the_set_to_pin(tool):
    body = admission(tool.world)
    parts = [
        *("--cascade", tool.file("cascade", body["cascade"])),
        *("--candidates", tool.file("candidates", body["candidates"])),
    ]
    code, out, err = tool.verb("validate", *parts)
    assert (code, out["campaign_checked"], err) == (0, False, "")
    assert "campaign_id" not in tool.sent.body
    code, admitted, _ = tool.body("admit", body)
    assert code == 0
    assert admitted["server_sent_set_artifact"] == out["server_sent_set_artifact"]


def test_admit_sends_a_key_and_a_label_and_a_retry_repeats_the_answer(tool):
    body = admission(tool.world)
    parts = [
        *("--campaign-id", body["campaign_id"]),
        *("--cascade", tool.file("cascade", body["cascade"])),
        *("--candidates", tool.file("candidates", body["candidates"])),
        *("--idempotency-key", f"cli-{body['campaign_id']}"),
    ]
    code, first, _ = tool.verb("admit", *parts)
    assert code == 0 and first["server_sent_set"]["rows"]
    assert tool.sent.body == body
    assert tool.sent.headers["idempotency-key"] == f"cli-{body['campaign_id']}"
    assert tool.sent.headers["x-tessera-automation"] == "tessera-cli:fidelity-cascade-admit"
    assert tool.verb("admit", *parts)[1] == first

    code, out, err = tool.body("admit", body)
    assert (code, out["status"]) == (1, 409)
    assert out["body"]["code"] == "cascade_already_admitted"
    assert f"idempotency-key: {tool.sent.headers['idempotency-key']}" in err
    assert "refused: cascade_already_admitted: " in err


def test_refusals_by_status_name_the_code_and_the_bad_field(tool):
    body = admission(tool.world)
    code, out, err = tool.body("admit", {**body, "audit_nonces": {"mid": "secret-value"}})
    assert (code, out["status"], out["body"]["code"]) == (1, 422, "invalid_request")
    assert "audit_nonces" in err and "secret-value" not in err
    code, out, err = tool.verb("show", "cascade/../missing")
    assert (code, out["status"]) == (1, 404)
    assert tool.sent.path.endswith("/fidelity-cascades/cascade%2F..%2Fmissing")
    assert "refused: http_404: " in err  # an escaped slash reaches no route
    code, out, err = tool.verb("show", "cascade_missing")
    assert (code, out["body"]["code"]) == (1, "not_found")
    assert "refused: not_found: " in err and "hint: " in err
    tool.world.env.agent(["snapshot:read"], "cli-stranger")
    tool.header = tool.folder / "agent.header"
    tool.header.write_text("Authorization: Bearer synthetic-cli-stranger-token-" + "x" * 30)
    tool.header.chmod(0o600)
    code, out, _ = tool.body("validate", body)
    assert (code, out["status"], out["body"]["code"]) == (1, 403, "forbidden")


# --- Promotion ------------------------------------------------------------------------


def sampled(tool):
    """An admitted cascade whose first stage is finished and sampled, all by command."""
    run = tool.world.admit()
    returned = run.returned()
    attempt = tool.world.attempt(run.campaign_id, returned)
    sets = [
        *("--to-level", "mid"),
        *("--server-sent-set", tool.file("sent", run.admission["server_sent_set"])),
        *("--input-set", tool.file("returned", returned.model_dump(mode="json"))),
    ]
    admission_id = run.admission["admission_id"]
    code, sample, err = tool.verb(
        "recomputation-sample", admission_id, *sets, "--promoting-attempt-id", attempt
    )
    assert code == 0, err
    assert sample["candidate_ids"]
    return run, admission_id, returned, sets, sample


def recomputed(tool, run, sample, **options):
    evidence = run.recomputed(sample, **options)
    return [
        *("--recomputed-set", tool.file("again", evidence["recomputed_set"])),
        *("--recomputation-attempt-id", evidence["recomputation_attempt_id"]),
    ]


def test_a_level_is_sampled_promoted_shown_and_verified(tool):
    run, ident, returned, sets, sample = sampled(tool)
    code, out, _ = tool.verb("promote", ident, *sets)
    assert (code, out["body"]["code"]) == (1, "recomputation_required")

    code, done, err = tool.verb("promote", ident, *sets, *recomputed(tool, run, sample))
    assert code == 0, err
    assert tool.sent.path.endswith(f"/{ident}/promotions")
    again = tool.sent.body["recomputed_set"]

    code, shown, _ = tool.verb("show", ident)
    assert (code, tool.sent.method, tool.sent.body) == (0, "GET", None)
    assert [item["state"] for item in shown["rules"]] == ["promoted", "committed"]
    assert shown["rules"][0]["record"] == done["record"]

    record = ("--record", tool.file("record", done["record"]))
    code, answer, _ = tool.verb("verify-promotion", ident, *record)
    assert (code, answer["verified"], answer["replayed"]) == (0, True, False)
    replay = {
        "server_sent_set": run.admission["server_sent_set"],
        "input_set": returned.model_dump(mode="json"),
        "recomputed_set": again,
    }
    code, answer, _ = tool.verb(
        "verify-promotion", ident, *record, "--replay", tool.file("replay", replay)
    )
    assert (code, answer["verified"], answer["replayed"]) == (0, True, True)
    assert "idempotency-key" not in tool.sent.headers

    forged = {**done["record"], "primary_promoted_count": 4}
    code, answer, err = tool.body("verify-promotion", {"record": forged}, ident)
    assert (code, answer["verified"]) == (1, False)
    assert "refused: promotion_record_invalid: " in err


def test_a_dispute_exits_one_and_names_every_candidate(tool):
    run, ident, _, sets, sample = sampled(tool)

    def lower(row):
        row["estimates"]["score"]["value"] -= 1.0

    code, out, err = tool.verb(
        "promote", ident, *sets, *recomputed(tool, run, sample, change=lower)
    )
    assert (code, out["status"]) == (1, 409)
    assert out["body"]["disputed_candidate_ids"] == sample["candidate_ids"]
    assert "refused: candidate_set_disputed: " in err
    code, out, _ = tool.verb("promote", ident, *sets, *recomputed(tool, run, sample, number=3))
    assert (code, out["body"]["code"]) == (1, "nonce_commitment_spent")


def test_a_refusal_longer_than_the_default_limit_keeps_its_code(tool, monkeypatch):
    body = {
        "detail": "x",
        "code": "candidate_set_disputed",
        "disputed_candidate_ids": ["c"] * 50_000,
    }
    reply = type("Reply", (), {"status_code": 409, "content": json.dumps(body).encode()})
    monkeypatch.setattr(tool, "client", type("C", (), {"request": lambda *a, **k: reply})())
    code, out, err = tool.body("promote", {"to_level": "mid"}, "cascade_x")
    assert (code, out["body"]) == (1, body)
    assert "refused: candidate_set_disputed: x" in err
