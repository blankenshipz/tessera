"""Real HTTP/SQLite human role proof; synthetic research records and model input."""

import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from test_capture_context_api import contexts, registered, separated  # noqa: F401

from tessera_agent.research_backend_ports import BackendJourneyRecords, resolve_contexts
from tessera_agent.research_consumer_store import ConsumerBlocked


class Endpoint:
    def __init__(self, setup):
        self.setup = setup

    def call(self, method, path, body=None):
        response = self.setup["client"].request(
            method, path, headers=self.setup["author"], json=body
        )
        if response.status_code != 200:
            raise ConsumerBlocked("actual_backend_read_denied")
        return response.json()


def issue_record(setup, *, decision="approved", sequence=1, peer=None):
    body = json.dumps(
        {
            "schema_version": "tessera-human-research-record-v1",
            "journey_id": "journey",
            "sequence": sequence,
            "references": {"control_state": "continue"},
            "disclosures": {} if peer is None else {peer["output_id"]: peer["disclosure_id"]},
            "planner_input": peer,
            "review": {"subject_id": "proposal", "decision": decision},
        }
    )

    def create(text):
        response = setup["client"].post(
            f"/projects/{setup['project']}/agent-contexts",
            headers=setup["http_human"]
            | {"Idempotency-Key": hashlib.sha256(text.encode()).hexdigest()},
            json={
                "title": "Human journey decision",
                "body": text,
                "classification": "project",
                "credential_id": setup["binding"]["credential_id"],
                "destination": setup["author"]["X-Agent-Destination"],
                "disclosure_approved": True,
            },
        )
        assert response.status_code == 201
        return response.json()

    record = create(body)
    policy = dict(
        setup["policy"],
        input_context_id=record["id"],
        input_body_digest=hashlib.sha256(body.encode()).hexdigest(),
        context_digest=hashlib.sha256(body.encode()).hexdigest(),
    )
    create(json.dumps(policy))
    return record


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_actual_human_context_record_review_never_mints_execution_authority(request, decision):
    setup = request.getfixturevalue("contexts")
    endpoint = Endpoint(setup)
    resolution = resolve_contexts(endpoint, setup["binding"])
    assert resolution["input_context"]["issuer_role"] == "human"
    record = issue_record(setup, decision=decision)
    records = BackendJourneyRecords(endpoint, setup["binding"], "journey")
    review = records.read_human_review("proposal")
    assert review["id"] == record["id"] and review["decision"] == decision
    assert review["issuer_role"] == "human"
    assert "commands" not in records.read_current_references("journey")
    with pytest.raises(ConsumerBlocked, match="subject_changed"):
        records.read_human_review("foreign-proposal")


def test_current_human_issuer_revocation_blocks_record_not_a_cached_boolean(request):
    import sqlite3

    from tessera_control.store import Store

    setup = request.getfixturevalue("contexts")
    issue_record(setup)
    records = BackendJourneyRecords(Endpoint(setup), setup["binding"], "journey")
    assert records.read_human_review("proposal")["decision"] == "approved"
    with sqlite3.connect(Store(setup["state"]).database_path) as conn:
        conn.execute(
            "UPDATE principals SET revoked_at='now' WHERE id=?",
            (setup["http_issuer"]["principal_id"],),
        )
    with pytest.raises(ConsumerBlocked):
        records.read_human_review("proposal")


def test_admitted_prompt_restart_keeps_digest_and_opaque_references_only(tmp_path):
    from tessera_agent.remote_reasoning_store import ReasoningStore

    refs = {
        "output_id": "registered-output",
        "disclosure_id": "human-disclosure",
        "content_digest": "a" * 64,
        "input_context_id": "curated-input",
        "human_input_record_id": "human-input-record",
    }
    store = ReasoningStore(tmp_path / "private")
    store.bind("run", {"prompt_sha256": "b" * 64}, 1)
    store.admit_input("run", "c" * 64, refs)
    store.close()
    store = ReasoningStore(tmp_path / "private")
    try:
        assert store.input_digest("run") == "c" * 64
        store.admit_input("run", "c" * 64, refs)
        with pytest.raises(ValueError):
            store.admit_input("run", "d" * 64, refs)
        with pytest.raises(ValueError):
            store.admit_input("run", "c" * 64, {"raw_prompt": "must never persist"})
    finally:
        store.close()


def test_continuation_contains_actual_disclosed_critic_bytes_not_just_ack(request):
    from types import SimpleNamespace

    from tessera_agent.research_inputs import ResearchInputs

    setup = request.getfixturevalue("contexts")
    peer = {"output_id": setup["output"]["id"], "disclosure_id": setup["disclosure"]["id"]}
    issue_record(setup, peer=peer)
    endpoint = Endpoint(setup)
    records = BackendJourneyRecords(endpoint, setup["binding"], "journey")
    consumer = SimpleNamespace(binding=setup["binding"], fence=lambda: None)
    inputs = ResearchInputs({"planner": consumer}, {"planner": endpoint}, {"planner": records})
    text = inputs.read_continuation(peer["output_id"])
    assert setup["input_body"] in text
    assert "Synthetic separate-input critic recommendation; review required." in text
    assert "not authority" in text


class PagedEndpoint:
    """A control plane that lists the given contexts and verifies any of them. None stands for a
    withdrawn file: it takes its place in a page but is left out of the reply."""

    def __init__(self, listed, *, following=True):
        self.listed, self.following, self.offsets = listed, following, []

    def call(self, method, path, body=None):
        if method == "POST":
            row = next(r for r in self.listed if r and r["id"] == body["input_context_id"])
            return {
                "verified_binding": body,
                "resolution": {"input_context": {"body": row["body"], "issuer_role": "human"}},
                "verification_scope": "current_issuer_context_policy_and_input_digest",
                "authority_effect": "none",
            }
        query = {key: int(value[0]) for key, value in parse_qs(urlsplit(path).query).items()}
        offset, end = query["offset"], query["offset"] + query["limit"]
        self.offsets.append(offset)
        reply = {"contexts": [row for row in self.listed[offset:end] if row]}
        if self.following:
            reply["next_offset"] = end if end < len(self.listed) else None
        return reply


def other(count):
    return [{"id": f"other-{index}", "body": "{}"} for index in range(count)]


def journey_rows(sequence=1):
    """A human record and its capture policy, as the list returns them."""
    record = {
        "schema_version": "tessera-human-research-record-v1",
        "journey_id": "journey",
        "sequence": sequence,
    }
    policy = {
        "schema_version": "tessera-separated-public-harness-disclosure-v1",
        "input_context_id": f"record-{sequence}",
    }
    return [
        {"id": f"record-{sequence}", "body": json.dumps(record)},
        {"id": f"policy-{sequence}", "body": json.dumps(policy)},
    ]


@pytest.fixture
def paged(monkeypatch):
    """Journey records over a PagedEndpoint. Only the paging is under test, so the pins and the
    resolution, which the tests above check against the real API, are taken as they are."""
    from types import SimpleNamespace

    from tessera_agent import research_backend_ports as ports

    monkeypatch.setattr(
        ports,
        "CaptureBinding",
        SimpleNamespace(model_validate=lambda pins: SimpleNamespace(model_dump=lambda mode: pins)),
    )
    monkeypatch.setattr(ports, "validate_separated_resolution", lambda pins, resolution: resolution)
    return lambda endpoint: BackendJourneyRecords(endpoint, {"project_id": "p1"}, "journey")


@pytest.mark.parametrize(
    "first_page",
    [[*other(99), None], [*journey_rows(1), None, *other(97)], [None] * 100],
    ids=["one-withdrawn", "older-record-first", "all-withdrawn"],
)
def test_a_page_short_of_withdrawn_files_does_not_end_the_list(paged, first_page):
    endpoint = PagedEndpoint([*first_page, *journey_rows(2)])
    assert paged(endpoint).record().sequence == 2
    assert endpoint.offsets == [0, 100]


def test_next_offset_alone_says_where_the_list_goes_on_and_ends(paged):
    # A full last page needs no further read, even at the bound on pages.
    endpoint = PagedEndpoint([*other(398), *journey_rows()])
    assert paged(endpoint).record().sequence == 1
    assert endpoint.offsets == [0, 100, 200, 300]


def test_the_next_page_is_read_where_the_control_plane_says(paged):
    class Uneven(PagedEndpoint):
        def call(self, method, path, body=None):
            reply = super().call(method, path, body)
            if method == "GET" and self.offsets == [0]:
                reply["next_offset"] = 107
            return reply

    endpoint = Uneven([*[None] * 107, *journey_rows()])
    assert paged(endpoint).record().sequence == 1
    assert endpoint.offsets == [0, 107]


@pytest.mark.parametrize("following", [100, 99, 0, -1, True, False, "200", 200.0, [200]])
def test_a_next_offset_that_does_not_advance_is_refused(paged, following):
    class Stuck(PagedEndpoint):
        def call(self, method, path, body=None):
            reply = super().call(method, path, body)
            return reply if self.offsets == [0] else reply | {"next_offset": following}

    endpoint = Stuck([*journey_rows(), *other(300)])
    with pytest.raises(ConsumerBlocked, match="human_control_context_cursor_unknown"):
        paged(endpoint).current()
    assert endpoint.offsets == [0, 100]


@pytest.mark.parametrize("step", [1, 100])
def test_a_list_that_never_ends_is_refused_at_the_page_bound(paged, step):
    class Endless(PagedEndpoint):
        def call(self, method, path, body=None):
            super().call(method, path, body)
            return {"contexts": [], "next_offset": self.offsets[-1] + step}

    endpoint = Endless([])
    with pytest.raises(ConsumerBlocked, match="human_control_context_catalog_bound"):
        paged(endpoint).current()
    assert endpoint.offsets == [0, step, 2 * step, 3 * step]


def test_an_older_control_plane_without_next_offset_is_read_until_a_short_page(paged):
    endpoint = PagedEndpoint([*other(150), *journey_rows(), *other(48)], following=False)
    assert paged(endpoint).record().sequence == 1
    assert endpoint.offsets == [0, 100, 200]  # two full pages, then an empty one
    endpoint = PagedEndpoint([*other(150), *journey_rows()], following=False)
    assert paged(endpoint).record().sequence == 1
    assert endpoint.offsets == [0, 100]
    with pytest.raises(ConsumerBlocked, match="human_control_context_catalog_bound"):
        paged(PagedEndpoint(other(400), following=False)).current()


def test_actual_control_plane_pages_are_followed_to_the_end(request, monkeypatch):
    setup = request.getfixturevalue("contexts")
    record = issue_record(setup)
    monkeypatch.setattr("tessera_agent.research_backend_ports.CONTEXT_PAGE", 2)
    replies = []

    class Recorded(Endpoint):
        def call(self, method, path, body=None):
            reply = super().call(method, path, body)
            if method == "GET":
                replies.append(reply["next_offset"])
            return reply

    records = BackendJourneyRecords(Recorded(setup), setup["binding"], "journey")
    assert records.current()[1] == record["id"]
    # More than one page, and the last one is known by its null.
    assert len(replies) > 1 and replies == [*range(2, 2 * len(replies), 2), None]
