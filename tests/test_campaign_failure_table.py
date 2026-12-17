"""The campaign failure table: aggregation, rendering and the CLI path over a fake transport."""

from __future__ import annotations

import json

import pytest

from tessera_control import cli
from tessera_control.campaign_failure_table import attempt_minutes, build_failure_table, render_text


def _attempt(stage, status, cls=None, start="2026-01-01T00:00:00Z", end="2026-01-01T00:10:00Z",
             cents=None, attempt=1):  # fmt: skip
    return {
        "id": f"a-{stage}-{attempt}-{status}",
        "campaign_id": "c1",
        "stage_key": stage,
        "attempt": attempt,
        "status": status,
        "hold_cents": 5,
        "settled_cents": cents,
        "failure_class": cls,
        "created_at": start,
        "updated_at": end,
        "provider_id": "p",
    }


def _campaign(*attempts):
    return {"id": "c1", "status": "failed", "attempts": list(attempts)}


def test_minutes_definition_and_unknown_cases():
    assert attempt_minutes(_attempt("s", "failed_permanent")) == 10.0
    assert attempt_minutes(_attempt("s", "failed_permanent", end=None)) is None
    assert attempt_minutes(_attempt("s", "failed_permanent", end="2025-12-31T00:00:00Z")) is None
    assert attempt_minutes(_attempt("s", "failed_permanent", start="garbage")) is None


def test_groups_counts_minutes_cents_and_rate():
    payload = _campaign(
        _attempt("train", "failed_transient", "infra_container_killed", cents=3),
        _attempt(
            "train",
            "failed_transient",
            "infra_container_killed",
            cents=2,
            attempt=2,
            end="2026-01-01T00:05:00Z",
        ),  # fmt: skip
        _attempt(
            "train", "failed_permanent", "t2_declared_exit_code", cents=None, end=None, attempt=3
        ),
        _attempt("eval", "unknown", None, cents=0),
        _attempt("eval", "succeeded", cents=4),
        _attempt("eval", "cancelled", "cancelled"),
        _attempt("fetch", "running"),
    )
    table = build_failure_table([payload])
    totals = table["totals"]
    assert totals["attempts"] == 7 and totals["failed_attempts"] == 4
    assert totals["succeeded_attempts"] == 1 and totals["cancelled_attempts"] == 1
    assert totals["failure_rate"] == round(4 / 7, 4)
    assert totals["minutes_lost"] == 25.0 and totals["unknown_minutes_attempts"] == 1
    assert totals["cents_spent"] == 5 and totals["unsettled_attempts"] == 1
    killed = next(r for r in table["rows"] if r["failure_class"] == "infra_container_killed")
    assert (killed["stage_key"], killed["attempts"], killed["minutes_lost"]) == ("train", 2, 15.0)
    classes = {c["failure_class"]: c for c in table["classes"]}
    assert classes["infra_container_killed"]["cents_spent"] == 5
    assert "(none recorded)" in classes and "cancelled" not in classes
    assert table["rows"][0]["attempts"] == 2  # most frequent first


def test_empty_and_multiple_campaigns():
    assert build_failure_table([])["totals"]["failure_rate"] is None
    one = _campaign(_attempt("a", "failed_permanent", "x"))
    two = _campaign(_attempt("a", "failed_permanent", "x"), _attempt("a", "succeeded"))
    totals = build_failure_table([one, two])["totals"]
    assert (totals["campaigns"], totals["attempts"], totals["failed_attempts"]) == (2, 3, 2)


def test_text_render_has_sections():
    text = render_text(build_failure_table([_campaign(_attempt("s", "failed_permanent", "x"))]))
    assert "failure rate: 100.0%" in text
    assert "by failure class and stage" in text and "minutes lost = created_at" in text
    assert any(r.split()[:2] == ["x", "s"] for r in text.splitlines())


class FakeTransport:
    def __init__(self, campaigns, listing=None):
        self.campaigns, self.listing, self.calls = campaigns, listing or [], []

    def __call__(self, method, path, body=None, key=None):
        self.calls.append((method, path))
        if path.startswith("/projects/"):
            query = dict(p.split("=") for p in path.split("?")[1].split("&"))
            start, size = int(query["offset"]), int(query["limit"])
            return 200, {"campaigns": self.listing[start : start + size]}
        campaign_id = path.rsplit("/", 1)[1]
        if campaign_id in self.campaigns:
            return 200, self.campaigns[campaign_id]
        return 404, {"detail": "Not found"}


@pytest.fixture
def owner_header(tmp_path):
    path = tmp_path / "owner.header"
    path.write_text("Authorization: Bearer synthetic-owner\n")
    path.chmod(0o600)
    return path


def _run(argv, transport, capsys):
    arguments = cli.parser().parse_args(["campaign", "failure-table", *argv])
    code = cli.run_campaign(arguments, lambda origin, auth: transport)
    return code, capsys.readouterr()


def test_cli_campaign_ids_json(owner_header, capsys):
    transport = FakeTransport({"c1": _campaign(_attempt("s", "failed_permanent", "x"))})
    header = ["--owner-header", str(owner_header)]
    code, out = _run(["--campaign-id", "c1", "--format", "json", *header], transport, capsys)
    assert code == 0 and transport.calls == [("GET", "/campaigns/c1")]
    assert json.loads(out.out)["totals"]["failed_attempts"] == 1


def test_cli_project_listing_filters_and_limits(owner_header, capsys):
    listing = [{"id": f"c{i}", "created_at": f"2026-01-0{i}T00:00:00Z"} for i in range(1, 6)]
    campaigns = {r["id"]: _campaign(_attempt("s", "failed_permanent", "x")) for r in listing}
    transport = FakeTransport(campaigns, listing)
    code, out = _run(["--project-id", "p", "--since", "2026-01-02T00:00:00Z",
                      "--until", "2026-01-05T00:00:00Z", "--limit", "2",
                      "--owner-header", str(owner_header)], transport, capsys)  # fmt: skip
    assert code == 0
    reads = [p for _, p in transport.calls if p.startswith("/campaigns/")]
    assert reads == ["/campaigns/c2", "/campaigns/c3"]
    assert "failure rate: 100.0%" in out.out


def test_cli_errors(owner_header, capsys):
    header = ["--owner-header", str(owner_header)]
    code, out = _run(["--campaign-id", "nope", *header], FakeTransport({}), capsys)
    assert code == 1 and json.loads(out.out)["status"] == 404
    code, out = _run([*header], FakeTransport({}), capsys)
    assert code == 2 and "campaign-id" in out.err
    code, out = _run(["--project-id", "p", "--since", "bad", *header], FakeTransport({}), capsys)
    assert code == 2


# -- the reliability go rule's own numbers (charged attempts) ---------------------------------


def test_dec16_campaign_has_no_charged_attempt():
    """Create refused before the call (0 c), then a delegation decline (0 c): the old rate reads
    1.0, the go rule's numbers read zero charged and no rate."""
    payload = _campaign(
        _attempt("g1", "failed_transient", "infra_salad_create_not_sent", cents=0),
        _attempt("g1", "failed_permanent", "review_declined_by_delegation", cents=0, attempt=2),
    )
    totals = build_failure_table([payload])["totals"]
    assert totals["failure_rate"] == 1.0  # unchanged
    assert totals["charged_attempts"] == 0 and totals["charged_failed"] == 0
    assert totals["charged_failure_rate"] is None
    assert "charged failure rate: n/a" in render_text(build_failure_table([payload]))


def test_smoke149_five_campaigns_yield_five_charged_and_two_charged_failed():
    def campaign(cid, *attempts):
        return {"id": cid, "status": "done", "attempts": list(attempts)}

    payloads = [
        campaign("c00", _attempt("g1", "succeeded", cents=13)),
        campaign("c01", _attempt("g1", "succeeded", cents=13)),
        campaign("c02", _attempt("g1", "succeeded", cents=13)),
        campaign(
            "c03",
            _attempt("g1", "failed_transient", "infra_salad_create_not_sent", cents=0),
            _attempt("g1", "failed_transient", "infra_salad_create_not_sent", cents=0, attempt=2),
            _attempt("g1", "cancelled", "cancelled", cents=13, attempt=3),
        ),
        campaign("c04", _attempt("g1", "failed_permanent", "salad_not_passed", cents=13)),
    ]
    table = build_failure_table(payloads)
    totals = table["totals"]
    assert totals["charged_attempts"] == 5 and totals["charged_failed"] == 2
    assert totals["charged_failure_rate"] == 0.4
    # The existing fields keep their meaning: the cancelled attempt is not a failure there.
    assert totals["failed_attempts"] == 3 and totals["cancelled_attempts"] == 1
    assert "charged attempts: 5  charged failed: 2  charged failure rate: 40.0%" in render_text(
        table
    )


def test_an_unsettled_or_boolean_amount_is_not_charged():
    payload = _campaign(
        _attempt("g1", "running", cents=None),
        _attempt("g1", "failed_transient", cents=True, attempt=2),
    )
    totals = build_failure_table([payload])["totals"]
    assert totals["charged_attempts"] == 0
