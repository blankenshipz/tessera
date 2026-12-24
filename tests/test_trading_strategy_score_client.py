"""``tessera trading strategy score``: the digest check, the two requests and their refusals.

No request leaves the process: the transport, or the opener under it, is a fake.
"""

from __future__ import annotations

import io
import json
import sys
import urllib.error
from hashlib import sha256
from pathlib import Path

import pytest

_PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in (
    "tessera-trading",
    "tessera-trading-panel",
    "tessera-trading-forecast",
    "tessera-trading-book",
    "tessera-trading-historicaldata",
    "tessera-trading-securitymaster",
    "tessera-trading-strategy",
):
    if str(_PACKAGES / _name / "src") not in sys.path:
        sys.path.insert(0, str(_PACKAGES / _name / "src"))

from tessera_trading.scoring import write_periods_output  # noqa: E402
from tessera_trading_strategy import StrategyError, cli, score_client  # noqa: E402
from tessera_trading_strategy.returns_writer import RUN_FORMAT  # noqa: E402

from tessera_control.attempt_ledger_api import ComputeScore, ProposeScore  # noqa: E402

PROGRAM = "rprog_" + "a" * 32
SCORES = f"/attempt-programs/{PROGRAM}/scores"
RESULT = "d" * 64
ROWS = [
    {"period": f"2010-01-0{day}", "gross_return": 0.001 * day, "turnover": 0.1}
    for day in range(4, 8)
]
COMPUTED = (200, {"result_digest": RESULT, "compute_id": "c1"})
RECORDED = (201, {"id": "rscore_1", "result_digest": RESULT, "n_trials": 1, "result": {"n": 4}})


class FakeTransport:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, method, path, body, key):
        self.calls.append((method, path, body, key))
        return self.answers.pop(0)


def _name_periods(root: Path) -> None:
    digest = sha256((root / "periods.json").read_bytes()).hexdigest()
    run = {"format": RUN_FORMAT, "outputs": {"periods.json": digest}}
    (root / "run.json").write_text(json.dumps(run))


@pytest.fixture
def outputs(tmp_path):
    root = tmp_path / "outputs"
    root.mkdir()
    write_periods_output(ROWS, root / "periods.json")
    _name_periods(root)
    return root


@pytest.fixture
def header(tmp_path):
    path = tmp_path / "owner-header"
    path.write_text("Authorization: Bearer synthetic-secret\n")
    path.chmod(0o600)
    return path


def _submit(outputs, transport):
    return score_client.submit_score(
        score_client.read_bound_returns(outputs),
        program_id=PROGRAM,
        campaign_id="camp1",
        idempotency_key="k1",
        transport=transport,
    )


def _cli(outputs, header, *more) -> int:
    arguments = ["--outputs", outputs, "--program-id", PROGRAM, "--campaign-id", "camp1"]
    arguments += ["--owner-header", header, *more]
    return cli.main(["strategy", "score", *map(str, arguments)])


def _use(monkeypatch, transport) -> None:
    monkeypatch.setattr(score_client, "ControlTransport", lambda url, header: transport)


def test_compute_comes_first_and_the_record_pins_its_digest(outputs):
    transport = FakeTransport(COMPUTED, RECORDED)
    done = _submit(outputs, transport)
    compute, record = transport.calls
    assert (compute[:2], compute[3]) == (("POST", f"{SCORES}/compute"), None)
    assert (record[:2], record[3]) == (("POST", SCORES), "k1")
    assert compute[2] == {"role": "gate", "campaign_id": "camp1", "periods": ROWS}
    assert record[2] == compute[2] | {"expected_result_digest": RESULT}
    # Core's own request models take both bodies.
    ComputeScore.model_validate(compute[2])
    ProposeScore.model_validate(record[2])
    assert done["periods_digest"] == sha256((outputs / "periods.json").read_bytes()).hexdigest()
    assert (done["score_id"], done["result_digest"]) == ("rscore_1", RESULT)


def test_returns_the_run_did_not_write_are_refused_before_any_request(
    outputs, header, monkeypatch, capsys
):
    transport = FakeTransport()
    _use(monkeypatch, transport)
    write_periods_output([ROWS[0] | {"gross_return": 0.5}, *ROWS[1:]], outputs / "periods.json")
    assert _cli(outputs, header) == 2
    assert capsys.readouterr().err.startswith("score_output_unbound: periods.json has digest")
    # Named by run.json, but not the bytes core would hash.
    (outputs / "periods.json").write_text(json.dumps(ROWS, indent=1))
    _name_periods(outputs)
    assert _cli(outputs, header) == 2
    assert "canonical form" in capsys.readouterr().err
    (outputs / "run.json").unlink()
    assert _cli(outputs, header) == 2
    assert capsys.readouterr().err.startswith("score_output_unbound: ")
    assert transport.calls == []


def test_a_refused_compute_is_surfaced_and_nothing_is_recorded(
    outputs, header, monkeypatch, capsys
):
    refusal = {"code": "score_output_unbound", "detail": "not an output of the receipt"}
    transport = FakeTransport((409, refusal))
    _use(monkeypatch, transport)
    assert _cli(outputs, header, "--idempotency-key", "k1") == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("score_output_unbound: not an output of the receipt (HTTP 409")
    assert captured.out == ""
    assert [call[1] for call in transport.calls] == [f"{SCORES}/compute"]


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (
            (409, {"code": "score_result_changed", "detail": "compute again"}),
            "score_result_changed",
        ),
        ((401, {"detail": "Unauthorized"}), "control_refused"),
        ((503, None), "control_outcome_unknown"),
        ((201, None), "control_outcome_unknown"),
        ((201, {"id": "rscore_1", "result_digest": "e" * 64}), "control_bad_response"),
    ],
)
def test_a_record_that_fails_is_never_reported_as_a_score(outputs, answer, code):
    transport = FakeTransport(COMPUTED, answer)
    with pytest.raises(StrategyError) as caught:
        _submit(outputs, transport)
    assert caught.value.code == code
    assert len(transport.calls) == 2


def test_the_command_prints_the_score_and_the_key(outputs, header, monkeypatch, capsys):
    transport = FakeTransport(COMPUTED, RECORDED)
    _use(monkeypatch, transport)
    assert _cli(outputs, header) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["score_id"] == "rscore_1"
    assert captured.err == f"idempotency-key: {transport.calls[1][3]}\n"


class FakeOpener:
    def __init__(self, error):
        self.error = error
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        raise self.error


def test_the_real_transport_sends_the_owner_headers_and_reads_refusals(header, monkeypatch):
    monkeypatch.delenv("TESSERA_AUTOMATION_LABEL", raising=False)
    monkeypatch.delenv("TESSERA_DELEGATION_REF", raising=False)
    transport = score_client.ControlTransport("http://127.0.0.1:8765", header)
    body = io.BytesIO(b'{"code": "receipt_missing", "detail": "none"}')
    opener = FakeOpener(urllib.error.HTTPError("u", 409, "Conflict", {}, body))
    transport._opener = opener
    assert transport("POST", SCORES, {}, "k1") == (
        409,
        {"code": "receipt_missing", "detail": "none"},
    )
    request = opener.requests[0]
    assert request.full_url == f"http://127.0.0.1:8765{SCORES}"
    assert request.get_header("Authorization") == "Bearer synthetic-secret"
    assert request.get_header("Idempotency-key") == "k1"
    assert request.get_header("X-tessera-automation") == "tessera-cli:trading-strategy-score"

    transport._opener = FakeOpener(TimeoutError("synthetic-secret"))
    for key, code in ((None, "control_unreachable"), ("k1", "control_outcome_unknown")):
        with pytest.raises(StrategyError) as caught:
            transport("POST", SCORES, {}, key)
        assert caught.value.code == code
        assert "synthetic-secret" not in str(caught.value)


def test_the_credential_stays_on_this_host_and_private(header):
    for url in ("https://example.com:443", "http://example.com:80", "http://127.0.0.1", "http://["):
        with pytest.raises(StrategyError, match="invalid_score_request"):
            score_client.ControlTransport(url, header)
    header.chmod(0o644)
    with pytest.raises(StrategyError, match="owner_header_invalid") as caught:
        score_client.ControlTransport("http://127.0.0.1:8765", header)
    assert "synthetic-secret" not in str(caught.value)
