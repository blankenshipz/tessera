from __future__ import annotations

import hashlib
import hmac
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest
from pydantic import ValidationError

from tessera_control.external_oracles import (
    CrossScopeReceiptError,
    ExternalOracleError,
    ExternalOracleStore,
    IdempotencyConflictError,
    InvalidRequestStateError,
    InvalidSignatureError,
    OracleActor,
    OracleReceipt,
    OracleSignerIdentity,
    OracleSignerKey,
    OracleSignerRegistry,
    OwnerAuthorityRequiredError,
    PhysicalRequestProposal,
    ReceiptRefusedError,
    ReceiptSupersessionError,
    ReplayAttackError,
    RequestNotFoundError,
    SelfGradingForbiddenError,
    SignatureAlgorithmUnavailableError,
    SignerIdentityError,
    SignerKeyError,
    StaleDigestError,
    canonical_json,
    generate_key_material,
    sha256_digest,
    sign_receipt,
)
from tessera_control.oracle_calibration import (
    OracleCalibrationError,
    OracleCalibrationRecord,
    OracleCalibrationRegistry,
    ValidityDomain,
)
from tessera_control.oracle_journal import MAX_JSON_DEPTH, OracleJournalError, require_exact

OWNER = OracleActor("owner-1", "owner")
AGENT = OracleActor("agent-1", "agent")
NOW = "2030-06-01T00:00:00Z"
DEADLINE = "2030-07-01T00:00:00Z"
LATE = "2030-07-02T00:00:00Z"
A = {"project_id": "project-a"}
LAB = {"principal_id": "lab-1", "principal_kind": "oracle_signer"}
RUN = {"principal_id": "agent-7", "principal_kind": "agent_run"}


def identity(**changes) -> OracleSignerIdentity:
    """What a transport reports for the laboratory's own credential."""
    return OracleSignerIdentity(
        **{**LAB, "credential_id": "credential-1", "run_tree_ids": (), **changes}
    )


def proposal(**changes) -> PhysicalRequestProposal:
    return PhysicalRequestProposal(
        **{
            "decision_changed_by": "Choose which candidate to scale up.",
            "uncertainty_before": "The simulated ranking is within its error.",
            "expected_after": "The top two are separated.",
            "cheaper_alternatives": ["Reran the simulation with more seeds."],
            "max_cost_cents": 5000,
            "physical_units": {"samples": 3, "instrument_hours": 1.5},
            "failure_plan": "Report as inconclusive and stop.",
            "hazard_class": "none",
            **changes,
        }
    )


class Lab:
    """A fake laboratory with its own key and restartable control-side stores."""

    def __init__(self, root, algorithm="hmac-sha256", synthetic=True):
        self.root = root
        self.algorithm = algorithm
        self.synthetic = synthetic
        self.signing_keys = {}
        self.count = 0
        self.open()
        self.add_key("lab-key")

    def open(self):
        self.signers = OracleSignerRegistry(self.root / "signers.jsonl")
        self.store = ExternalOracleStore(self.root / "oracles.jsonl", signers=self.signers)

    def add_key(self, key_id, material=None, **changes):
        material = material or generate_key_material(self.algorithm)
        self.signing_keys[key_id] = material.signing_key
        fields = {
            "project_id": "project-a",
            "oracle_id": "fake-lab",
            "synthetic_only": self.synthetic,
            **LAB,
            **changes,
        }
        key = OracleSignerKey(
            key_id=key_id,
            algorithm=material.algorithm,
            verification_key=material.verification_key,
            **fields,
        )
        self.signers.register_key(key, actor=OWNER)
        return material

    def draft(self, **changes):
        return self.store.draft_request(
            **{
                "request_id": "request-1",
                "project_id": "project-a",
                "campaign_id": "campaign-1",
                "stage_id": "stage-1",
                "oracle_id": "fake-lab",
                "oracle_version": "v1",
                "quantity": "yield_fraction",
                "protocol_digest": "b" * 64,
                "item_ids": ["a", "b", "c"],
                "proposal": proposal(),
                "proposer_run_id": "run-child",
                "proposer_run_tree_ids": ["run-root", "run-grandchild"],
                "settlement_deadline": DEADLINE,
                "synthetic": self.synthetic,
                **changes,
            }
        )

    def release(self, request, key="release-1", actor=OWNER, digest=None):
        return self.store.release_request(
            request.request_id,
            project_id=request.project_id,
            actor=actor,
            expected_digest=digest or request.request_digest,
            idempotency_key=key,
            now=NOW,
        )

    def released(self, **changes):
        request = self.draft(**changes)
        self.store.submit_for_release(request.request_id, project_id=request.project_id)
        return self.release(request)

    def receipt(self, item="a", **changes):
        self.count += 1
        request_id = changes.get("request_id", "request-1")
        project_id = changes.get("project_id", "project-a")
        known = [
            request.request_digest
            for request in self.store.list_requests(project_id=project_id)
            if request.request_id == request_id
        ]
        fields = {
            "request_digest": known[0] if known else "0" * 64,
            "receipt_id": f"receipt-{self.count}",
            "request_id": "request-1",
            "project_id": "project-a",
            "oracle_id": "fake-lab",
            "sequence": self.count,
            "item_id": item,
            "execution_outcome": "executed_as_protocol",
            "scientific_result": {"yield_fraction": 0.4},
            "raw_data_digests": ["c" * 64],
            "custody_chain": [{"holder": "bench", "step": 1}, "archived"],
            "nonce": f"nonce-{self.count:016d}",
            "signer_key_id": "lab-key",
            "algorithm": self.algorithm,
            "issued_at": NOW,
            "synthetic": self.synthetic,
            **changes,
        }
        return sign_receipt(OracleReceipt(**fields), self.signing_keys[fields["signer_key_id"]])

    def record(self, receipt, signer=None):
        return self.store.record_receipt(receipt, project_id=receipt.project_id, signer=signer)

    def settlement(self, now=NOW):
        return self.store.settlement("request-1", now=now, **A)

    @property
    def journal(self):
        return (self.root / "oracles.jsonl").read_bytes()


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


@pytest.fixture(params=["hmac-sha256", "ed25519"])
def any_lab(tmp_path, request):
    if request.param == "ed25519":
        pytest.importorskip("cryptography")
    return Lab(tmp_path, request.param)


@pytest.fixture
def real_lab(tmp_path):
    """Requests, keys and receipts labelled non-synthetic. Still no real laboratory."""
    pytest.importorskip("cryptography")
    return Lab(tmp_path, "ed25519", synthetic=False)


def refuse(lab, receipt, error, code=None, signer=None):
    """Assert a receipt is refused and leaves no trace."""
    before = lab.journal
    with pytest.raises(error) as caught:
        lab.record(receipt, signer)
    if code is not None:
        assert caught.value.code == code
    assert lab.journal == before


def test_canonical_json_is_deterministic_and_strict():
    assert canonical_json({"b": (1, "é"), "a": None}) == '{"a":null,"b":[1,"\\u00e9"]}'
    assert sha256_digest({"a": 1, "b": 2}) == sha256_digest({"b": 2, "a": 1})
    for value in (float("nan"), float("inf"), {1: "x"}, {"x": object()}, [float("-inf")]):
        with pytest.raises(ValueError):
            canonical_json(value)


# --- Lifecycle --------------------------------------------------------------------


def test_batch_settles_across_restarts(any_lab):
    lab = any_lab
    request = lab.draft()
    assert (request.state, request.synthetic) == ("drafted", True)
    lab.open()
    assert lab.store.submit_for_release("request-1", **A).state == "awaiting_owner_release"
    lab.open()
    released = lab.release(request)
    assert (released.state, released.released_by) == ("released", "owner-1")
    assert released.request_digest == request.request_digest

    lab.record(lab.receipt("b"))
    before = lab.settlement()
    lab.open()
    after = lab.settlement()
    assert after == before
    assert after.state == "partially_settled" and not after.is_complete
    assert set(after.settled_items) == {"b"} and after.missing_items == ("a", "c")

    lab.record(
        lab.receipt("a", execution_outcome="executed_with_deviation", deviations=["Ran cold."])
    )
    lab.open()
    lab.record(lab.receipt("c", execution_outcome="not_executed", scientific_result=None))
    lab.open()
    final = lab.settlement(now=LATE)
    assert final.state == "settled" and final.is_complete and final.synthetic
    assert final.total_items == 3 and len(final.receipt_history) == 3
    assert final.correction_chains == {} and not final.past_deadline
    assert final.execution_summary == {
        "executed_as_protocol": 1,
        "executed_with_deviation": 1,
        "not_executed": 1,
    }


def test_single_item_batch_settles_directly(lab):
    lab.released(item_ids=["a"])
    lab.record(lab.receipt("a"))
    assert lab.settlement().state == "settled"


def test_transitions_are_strict(lab):
    request = lab.draft()
    with pytest.raises(InvalidRequestStateError):
        lab.release(request)
    refuse(lab, lab.receipt(), InvalidRequestStateError)
    with pytest.raises(InvalidRequestStateError):
        lab.store.fail_request("request-1", actor=OWNER, reason="x", **A)
    lab.store.submit_for_release("request-1", **A)
    refuse(lab, lab.receipt(), InvalidRequestStateError)
    lab.release(request)
    with pytest.raises(InvalidRequestStateError):
        lab.store.submit_for_release("request-1", **A)
    with pytest.raises(InvalidRequestStateError):
        lab.store.revise_request(
            "request-1", expected_digest=request.request_digest, reviser_run_ids=(), **A
        )


@pytest.mark.parametrize(
    ("command", "state"), [("cancel_request", "canceled"), ("fail_request", "failed")]
)
def test_closed_requests_keep_receipts_but_accept_no_more(lab, command, state):
    lab.released()
    lab.record(lab.receipt("a"))
    close = getattr(lab.store, command)
    with pytest.raises(OwnerAuthorityRequiredError):
        close("request-1", actor=AGENT, reason="No.", **A)
    closed = close("request-1", actor=OWNER, reason="Instrument lost.", **A)
    lab.open()
    assert closed.state == state and closed.closed_reason == "Instrument lost."
    assert getattr(lab.store, command)("request-1", actor=OWNER, reason="Again.", **A) == closed
    refuse(lab, lab.receipt("b"), InvalidRequestStateError)
    assert set(lab.settlement().settled_items) == {"a"}
    other = "fail_request" if command == "cancel_request" else "cancel_request"
    with pytest.raises(InvalidRequestStateError):
        getattr(lab.store, other)("request-1", actor=OWNER, reason="Switch.", **A)


def test_draft_retry_is_idempotent_and_conflicts_are_refused(lab):
    request = lab.draft()
    lab.open()
    assert lab.draft() == request
    with pytest.raises(IdempotencyConflictError):
        lab.draft(item_ids=["a"])
    assert len(lab.store.list_requests(**A)) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"item_ids": []},
        {"item_ids": ["a", "a"]},
        {"protocol_digest": "nope"},
        {"item_parameters": {"z": {}}},
        {"settlement_deadline": "2030-07-01"},
        {"quantity": ""},
        {"request_id": ""},
        {"item_parameters": {"a": {"temperature_k": 10**400}}},
        {"item_parameters": {"a": {"nested": [{"x": -(10**400)}]}}},
    ],
)
def test_invalid_requests_are_refused(lab, change):
    with pytest.raises(ValidationError):
        lab.draft(**change)
    assert lab.journal == b""


# --- Text and nesting that cannot be replayed -------------------------------------

# Ordinary JSON can carry a lone surrogate, as a key or a value.
SURROGATES = [
    {"item_parameters": json.loads(text)}
    for text in (
        '{"a": {"\\ud800": 1}}',
        '{"a": {"x": "\\udfff"}}',
        '{"a": {"x": [{"y\\ud800": 1}]}}',
        '{"\\ud800": {}}',
    )
] + [{"quantity": "yield\ud800"}, {"item_ids": ["a", "\ud800"]}]


def nested(depth):
    value = 1
    for _ in range(depth):
        value = [value]
    return {"item_parameters": {"a": {"x": value}}}


UNREPLAYABLE = [*SURROGATES, nested(MAX_JSON_DEPTH), nested(400), nested(5000)]


@pytest.mark.parametrize("change", UNREPLAYABLE)
@pytest.mark.parametrize("command", ["draft", "revise"])
def test_unreplayable_content_cannot_poison_the_store(lab, command, change):
    first = lab.draft()
    other = lab.draft(project_id="project-b")
    before = lab.journal
    head = (lab.root / "oracles.jsonl.head").read_bytes()
    with pytest.raises(ValueError):
        if command == "draft":
            lab.draft(request_id="request-2", **change)
        else:
            lab.store.revise_request(
                "request-1",
                expected_digest=first.request_digest,
                reviser_run_ids=(),
                **change,
                **A,
            )
    assert lab.journal == before
    assert (lab.root / "oracles.jsonl.head").read_bytes() == head
    # The open instance still works, and so does a reopened one.
    for _ in range(2):
        assert lab.store.list_requests(**A) == (first,)
        assert lab.store.get_request("request-1", project_id="project-b") == other
        lab.open()
    assert lab.draft(request_id="request-3").state == "drafted"


def test_surrogates_are_refused_wherever_text_is_stored(lab):
    bad = "x\ud800"
    with pytest.raises(ValueError):
        canonical_json({bad: 1})
    with pytest.raises(ValueError):
        canonical_json([bad])
    # model_copy skips validation, so these reach the store unchecked.
    with pytest.raises(ValueError):
        lab.draft(proposal=proposal().model_copy(update={"failure_plan": bad}))
    before = (lab.root / "signers.jsonl").read_bytes()
    with pytest.raises(ValueError):
        lab.signers.register_key(hmac_key("k1", b"k" * 32, principal_id=bad), actor=OWNER)
    with pytest.raises(ValueError):
        lab.signers.revoke_key("lab-key", reason=bad, actor=OWNER, **A)
    assert (lab.root / "signers.jsonl").read_bytes() == before
    request = lab.draft()
    lab.store.submit_for_release("request-1", **A)
    journal = lab.journal
    with pytest.raises(ValueError):
        lab.release(request, key=bad)
    with pytest.raises(ValueError):
        lab.store.cancel_request("request-1", actor=OWNER, reason=bad, **A)
    assert lab.journal == journal
    lab.release(request)
    with pytest.raises(ValidationError):
        lab.receipt(scientific_result={bad: 1})
    copied = lab.receipt().model_copy(update={"scientific_result": {bad: 1}, "result_digest": None})
    refuse(lab, sign_receipt(copied, lab.signing_keys["lab-key"]), ValueError)
    lab.open()
    lab.record(lab.receipt())


def test_valid_non_ascii_text_survives_a_restart(lab):
    request = lab.draft(item_parameters={"a": {"température 🌡": "é\ufffd"}})
    lab.open()
    assert lab.store.get_request("request-1", **A) == request


@pytest.mark.parametrize("value", ["run-1", b"run-1", bytearray(b"run-1")])
def test_a_plain_string_is_not_a_list_of_ids(lab, value):
    for name in ("item_ids", "proposer_run_tree_ids"):
        with pytest.raises(TypeError, match=name):
            lab.draft(**{name: value})
    assert lab.journal == b""
    request = lab.draft()
    journal = lab.journal
    for change in ({"reviser_run_ids": value}, {"reviser_run_ids": (), "item_ids": value}):
        with pytest.raises(TypeError, match="sequence of IDs"):
            lab.store.revise_request(
                "request-1", expected_digest=request.request_digest, **change, **A
            )
    assert lab.journal == journal
    with pytest.raises(ValidationError):
        identity(run_tree_ids=value)


# --- Release ----------------------------------------------------------------------


def test_release_is_owner_only_and_bound_to_the_digest_shown(lab):
    first = lab.draft()
    lab.store.submit_for_release("request-1", **A)
    with pytest.raises(OwnerAuthorityRequiredError):
        lab.release(first, actor=AGENT)
    revised = lab.store.revise_request(
        "request-1",
        expected_digest=first.request_digest,
        reviser_run_ids=(),
        item_ids=["a", "b"],
        **A,
    )
    assert revised.revision == 2 and revised.state == "awaiting_owner_release"
    assert revised.item_set_digest != first.item_set_digest
    with pytest.raises(StaleDigestError) as error:
        lab.release(first)
    assert error.value.code == "item_changed"
    with pytest.raises(StaleDigestError):
        lab.store.revise_request(
            "request-1", expected_digest=first.request_digest, reviser_run_ids=(), **A
        )
    lab.open()
    assert lab.store.get_request("request-1", **A) == revised
    assert lab.release(revised).state == "released"


def test_release_retry_is_idempotent_across_restart(lab):
    released = lab.released()
    journal = lab.journal
    lab.open()
    assert lab.release(released) == released
    with pytest.raises(InvalidRequestStateError):
        lab.release(released, key="release-2")
    with pytest.raises(IdempotencyConflictError):
        lab.release(released, digest="d" * 64)
    with pytest.raises(IdempotencyConflictError):
        lab.release(released, actor=OracleActor("owner-2", "owner"))
    assert lab.journal == journal
    lab.draft(request_id="request-2")
    second = lab.store.submit_for_release("request-2", **A)
    with pytest.raises(IdempotencyConflictError):
        lab.release(second)


def test_concurrent_releases_from_separate_stores_release_once(lab):
    request = lab.draft()
    lab.store.submit_for_release("request-1", **A)

    def release(_):
        peer = ExternalOracleStore(lab.root / "oracles.jsonl", signers=lab.signers)
        return peer.release_request(
            "request-1",
            actor=OWNER,
            expected_digest=request.request_digest,
            idempotency_key="release-1",
            **A,
        )

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(release, range(8)))
    assert all(result == results[0] for result in results)
    assert lab.journal.count(b'"kind":"request_released"') == 1


# --- Receipts ---------------------------------------------------------------------


def test_exact_duplicate_is_idempotent_across_restart_and_revocation(any_lab):
    lab = any_lab
    lab.released()
    receipt = lab.receipt()
    stored = lab.record(receipt)
    lab.signers.revoke_key("lab-key", reason="rotated", actor=OWNER, **A)
    lab.open()
    journal = lab.journal
    assert lab.record(receipt) == stored
    assert lab.journal == journal


def test_forged_and_tampered_receipts_are_refused(any_lab):
    lab = any_lab
    lab.released()
    good = lab.receipt()
    stranger = generate_key_material(lab.algorithm)
    refuse(lab, sign_receipt(good, stranger.signing_key), InvalidSignatureError)
    for change in (
        {"signature": ""},
        {"signature": "00" * 64},
        {"signature": "abc"},
        {"item_id": "b"},
        {"sequence": 99},
        {"nonce": "another-nonce-0001"},
        {"signer_key_id": "lab-key", "custody_chain": ()},
        {"synthetic": False},
        {"request_digest": "d" * 64},
        {"raw_data_digests": ("d" * 64,)},
    ):
        refuse(lab, good.model_copy(update=change), InvalidSignatureError)
    # A changed result no longer matches its own digest.
    refuse(lab, good.model_copy(update={"scientific_result": {"x": 1}}), ValidationError)
    lab.record(good)
    # An altered copy of an accepted receipt is not mistaken for a duplicate.
    refuse(lab, good.model_copy(update={"signature": "00" * 32}), InvalidSignatureError)


def test_receipt_cannot_choose_the_verification_algorithm(tmp_path):
    pytest.importorskip("cryptography")
    lab = Lab(tmp_path, "ed25519")
    lab.released()
    public = lab.signers.get("lab-key", **A).verification_key
    forged = lab.receipt().model_copy(update={"algorithm": "hmac-sha256"})
    refuse(lab, sign_receipt(forged, public), InvalidSignatureError)


def test_reused_nonce_or_receipt_id_is_a_replay(lab):
    lab.released()
    first = lab.record(lab.receipt("a"))
    lab.open()
    refuse(lab, lab.receipt("b", nonce=first.nonce), ReplayAttackError)
    refuse(lab, lab.receipt("b", receipt_id=first.receipt_id), ReplayAttackError)
    second = lab.draft(request_id="request-2")
    lab.store.submit_for_release("request-2", **A)
    lab.release(second, key="release-2")
    refuse(lab, lab.receipt("a", request_id="request-2", nonce=first.nonce), ReplayAttackError)


def test_unknown_and_revoked_keys_are_refused(lab):
    lab.released()
    waiting = lab.receipt()
    lab.signing_keys["ghost"] = "00" * 32
    refuse(lab, lab.receipt(signer_key_id="ghost"), SignerKeyError, "signer_key_unknown")
    lab.signers.revoke_key("lab-key", reason="leaked", actor=OWNER, **A)
    refuse(lab, waiting, SignerKeyError, "signer_key_revoked")
    lab.open()
    refuse(lab, waiting, SignerKeyError, "signer_key_revoked")


def test_cross_tenant_and_cross_oracle_receipts_are_refused(lab):
    lab.released()
    lab.add_key("b-key", project_id="project-b")
    lab.add_key("other-lab-key", oracle_id="other-lab")
    refuse(lab, lab.receipt(signer_key_id="b-key"), SignerKeyError, "signer_key_unknown")
    refuse(lab, lab.receipt(signer_key_id="other-lab-key"), CrossScopeReceiptError)
    refuse(
        lab,
        lab.receipt(oracle_id="other-lab", signer_key_id="other-lab-key"),
        CrossScopeReceiptError,
    )
    # Project B's own valid key cannot reach project A's request.
    foreign = lab.receipt(project_id="project-b", signer_key_id="b-key")
    refuse(lab, foreign, RequestNotFoundError)
    with pytest.raises(CrossScopeReceiptError):
        lab.store.record_receipt(foreign, **A)
    with pytest.raises(RequestNotFoundError):
        lab.store.get_request("request-1", project_id="project-b")
    assert lab.store.list_requests(project_id="project-b") == ()


@pytest.mark.parametrize(
    "changes",
    [
        {"run_tree_ids": ["run-child"]},
        {"run_tree_ids": ["run-root"]},
        {"run_tree_ids": ["elsewhere", "run-grandchild"]},
        {**RUN, "run_tree_ids": ["run-root"]},
        {**RUN, "principal_id": "run-child", "run_tree_ids": ["elsewhere"]},
    ],
)
@pytest.mark.parametrize("synthetic", [True, False])
def test_a_credential_from_the_proposers_tree_is_refused(tmp_path, synthetic, changes):
    if not synthetic:
        pytest.importorskip("cryptography")
    lab = Lab(tmp_path, "hmac-sha256" if synthetic else "ed25519", synthetic)
    lab.released()
    # Validly signed, and the signed body claims another origin.
    receipt = lab.receipt(custody_chain=[{"signer_run_id": "lab-run", "run_tree_ids": []}])
    signer = identity(**changes)
    refuse(lab, receipt, SelfGradingForbiddenError, "self_grading_forbidden", signer)
    lab.record(receipt, identity())
    # Not even an exact resend is acknowledged to the proposer.
    refuse(lab, receipt, SelfGradingForbiddenError, signer=signer)


@pytest.mark.parametrize("principal", [{}, {"principal_id": "run-child"}])
def test_a_key_bound_to_the_proposers_tree_cannot_sign(lab, principal):
    lab.released()
    tree = "elsewhere" if principal else "run-root"
    lab.add_key("bound-key", run_tree_id=tree, **{**RUN, **principal})
    refuse(lab, lab.receipt(signer_key_id="bound-key"), SelfGradingForbiddenError)


@pytest.mark.parametrize("field", ["signer_run_id", "signer_run_tree_ids"])
def test_a_receipt_body_cannot_state_its_own_lineage(lab, field):
    with pytest.raises(ValidationError):
        lab.receipt(**{field: None})


# --- Non-synthetic receipts -------------------------------------------------------


def test_an_ed25519_receipt_settles_a_non_synthetic_request(real_lab):
    lab = real_lab
    lab.released(item_ids=["a"])
    receipt = lab.receipt()
    assert receipt.synthetic is False and receipt.algorithm == "ed25519"
    assert lab.record(receipt, identity()) == receipt
    # The authenticated sender is recorded beside the receipt.
    entry = json.loads(lab.journal.splitlines()[-1])
    assert entry["payload"]["signer"] == identity().model_dump(mode="json")
    lab.open()
    assert lab.record(receipt, identity()) == receipt
    assert lab.settlement().state == "settled" and lab.settlement().synthetic is False


def test_an_hmac_receipt_on_a_non_synthetic_request_is_refused(real_lab):
    lab = real_lab
    lab.released()
    material = lab.add_key("hmac-key", generate_key_material("hmac-sha256"), synthetic_only=True)
    receipt = lab.receipt(signer_key_id="hmac-key", algorithm=material.algorithm)
    refuse(lab, receipt, ReceiptRefusedError, "receipt_algorithm_not_allowed", identity())


def test_a_synthetic_only_key_cannot_sign_a_non_synthetic_receipt(real_lab):
    lab = real_lab
    request = lab.draft()
    lab.store.submit_for_release("request-1", **A)
    lab.add_key("practice-key", synthetic_only=True)
    (item,) = lab.store.owner_inbox(now=NOW, **A)
    assert item["server_facts"]["usable_signer_key_count"] == 1
    lab.release(request)
    receipt = lab.receipt(signer_key_id="practice-key")
    refuse(lab, receipt, SignerKeyError, "signer_key_synthetic_only", identity())


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        (None, "signer_identity_undeterminable"),
        ({"run_tree_ids": None}, "signer_identity_undeterminable"),
        ({**RUN, "run_tree_ids": ()}, "signer_identity_undeterminable"),
        ({**RUN, "run_tree_ids": ["unrelated-run"]}, "signer_principal_not_allowed"),
        ({"run_tree_ids": ["unrelated-run"]}, "signer_principal_not_allowed"),
        ({"principal_id": "lab-2"}, "signer_identity_mismatch"),
    ],
)
def test_a_non_synthetic_receipt_needs_the_laboratorys_own_identity(real_lab, changes, code):
    lab = real_lab
    lab.released()
    signer = None if changes is None else identity(**changes)
    refuse(lab, lab.receipt(), SignerIdentityError, code, signer)


def test_a_supplied_identity_is_checked_on_synthetic_requests_too(lab):
    lab.released()
    receipt = lab.receipt()
    for changes, code in (
        ({"run_tree_ids": None}, "signer_identity_undeterminable"),
        ({"principal_id": "lab-2"}, "signer_identity_mismatch"),
    ):
        refuse(lab, receipt, SignerIdentityError, code, identity(**changes))
    lab.add_key("run-key", run_tree_id="unrelated-run", **RUN)
    lab.record(
        lab.receipt(signer_key_id="run-key"), identity(**RUN, run_tree_ids=["unrelated-run"])
    )
    lab.record(lab.receipt("b"), identity())


@pytest.mark.parametrize(
    ("algorithm", "changes", "code"),
    [
        ("hmac-sha256", {}, "signer_key_algorithm_not_allowed"),
        ("ed25519", {**RUN, "run_tree_id": "run-9"}, "signer_key_principal_not_allowed"),
    ],
)
def test_unfit_keys_cannot_be_registered_for_non_synthetic_use(real_lab, algorithm, changes, code):
    lab = real_lab
    path = lab.root / "signers.jsonl"
    before = path.read_bytes()
    material = generate_key_material(algorithm)
    with pytest.raises(SignerKeyError) as error:
        lab.add_key("unfit", material, **changes)
    assert error.value.code == code
    # Nothing is stored, so no HMAC secret can reach the journal this way.
    assert path.read_bytes() == before
    assert material.verification_key.encode() not in before
    # The same key is fine for synthetic use.
    lab.add_key("fit", material, synthetic_only=True, **changes)


def test_only_the_public_half_of_an_ed25519_key_is_stored(real_lab):
    stored = (real_lab.root / "signers.jsonl").read_bytes()
    assert real_lab.signers.get("lab-key", **A).verification_key.encode() in stored
    assert real_lab.signing_keys["lab-key"].encode() not in stored


def test_a_key_names_a_run_tree_only_for_an_agent_run():
    for changes in (RUN, {"run_tree_id": "run-9"}):
        with pytest.raises(ValidationError, match="run_tree_id"):
            hmac_key("k", b"k" * 32, **changes)
    with pytest.raises(ValidationError):
        hmac_key("k", b"k" * 32, principal_kind="owner")


# --- Settlement artifact ----------------------------------------------------------


def test_settlement_artifact_is_final_content_addressed_and_read_only(lab):
    lab.released(item_ids=["a", "b"])

    def not_final():
        with pytest.raises(InvalidRequestStateError) as error:
            lab.store.settlement_artifact("request-1", **A)
        assert error.value.code == "settlement_not_final"

    not_final()
    first = lab.record(lab.receipt("a"))
    not_final()
    lab.record(lab.receipt("b"))
    journal = lab.journal
    artifact = lab.store.settlement_artifact("request-1", **A)
    assert artifact.state == "settled" and artifact.missing_items == () and artifact.synthetic
    assert [entry.receipt_digest for entry in artifact.receipts] == [
        receipt.canonical_digest() for receipt in lab.settlement().receipt_history
    ]
    assert lab.journal == journal
    lab.open()
    again = lab.store.settlement_artifact("request-1", **A)
    assert again == artifact and again.artifact_digest() == artifact.artifact_digest()
    with pytest.raises(RequestNotFoundError):
        lab.store.settlement_artifact("request-1", project_id="project-b")

    # A correction gives a new artifact that keeps the earlier receipts.
    lab.record(lab.receipt("a", supersedes_receipt_id=first.receipt_id))
    corrected = lab.store.settlement_artifact("request-1", **A)
    assert corrected.receipts[:2] == artifact.receipts and len(corrected.receipts) == 3
    assert corrected.artifact_digest() != artifact.artifact_digest()


def test_an_owner_closed_request_lists_missing_items_in_its_artifact(lab):
    lab.released()
    lab.record(lab.receipt("b"))
    lab.store.fail_request("request-1", actor=OWNER, reason="Instrument lost.", **A)
    artifact = lab.store.settlement_artifact("request-1", **A)
    assert artifact.state == "failed" and artifact.missing_items == ("a", "c")
    lab.draft(request_id="request-2")
    lab.store.cancel_request("request-2", actor=OWNER, reason="Not needed.", **A)
    with pytest.raises(InvalidRequestStateError):
        lab.store.settlement_artifact("request-2", **A)


# --- Storage interface ------------------------------------------------------------


class MemoryJournal:
    """An ``OracleJournal`` over a plain list, with no file, path or line format."""

    def __init__(self, entries):
        self.entries = entries
        self.applied = 0
        self.depth = 0

    def attach(self, *, stream, parse, apply):
        self.stream, self.parse, self.apply = stream, parse, apply
        with self.transaction():
            pass

    @contextmanager
    def transaction(self):
        if self.depth == 0:
            self.catch_up()
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

    def append(self, kind, payload):
        if self.depth == 0:
            raise OracleJournalError("Appends need a transaction.")
        text = canonical_json(payload)
        require_exact(self.parse, kind, json.loads(text))
        self.entries.append((self.stream, kind, text))
        self.catch_up()
        return len(self.entries)

    def catch_up(self):
        for stream, kind, text in self.entries[self.applied :]:
            if stream != self.stream:
                raise OracleJournalError("Another store wrote this.")
            self.apply(kind, self.parse(kind, json.loads(text)))
            self.applied += 1


def test_the_stores_run_on_any_journal_implementation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    storage = {"signers": [], "calibrations": [], "requests": []}

    class MemoryLab(Lab):
        def open(self):
            self.signers = OracleSignerRegistry(MemoryJournal(storage["signers"]))
            self.calibrations = OracleCalibrationRegistry(MemoryJournal(storage["calibrations"]))
            self.store = ExternalOracleStore(
                MemoryJournal(storage["requests"]),
                signers=self.signers,
                calibrations=self.calibrations,
            )

    lab = MemoryLab(None)
    lab.calibrations.register(
        OracleCalibrationRecord(
            calibration_id="cal-1",
            oracle_id="fake-lab",
            oracle_version="v1",
            quantity="yield_fraction",
            reference_set_digest="a" * 64,
            error_metrics={"mae": 0.02},
            validity_domain=ValidityDomain(numeric_bounds={"temperature_k": (250, 400)}),
            issued_at="2030-01-01T00:00:00Z",
            expires_at="2031-01-01T00:00:00Z",
            **A,
        )
    )
    points = {"a": {"temperature_k": 300}, "b": {"temperature_k": 310}}
    released = lab.released(item_ids=["a", "b"], item_parameters=points, calibration_id="cal-1")
    first = lab.record(lab.receipt("a"), identity())
    lab.open()
    assert lab.release(released).state == "partially_settled"
    assert lab.record(first, identity()) == first
    with pytest.raises(ReplayAttackError):
        lab.record(lab.receipt("b", nonce=first.nonce))
    lab.record(lab.receipt("b"))
    artifact = lab.store.settlement_artifact("request-1", **A)
    lab.signers.revoke_key("lab-key", reason="rotated", actor=OWNER, **A)
    lab.calibrations.revoke("cal-1", reason="drift", now=NOW, **A)

    lab.open()
    assert lab.store.settlement_artifact("request-1", **A) == artifact
    assert lab.signers.get("lab-key", **A).revoked_at is not None
    with pytest.raises(OracleCalibrationError):
        lab.calibrations.require_valid_calibration(
            calibration_id="cal-1", query_point=points["a"], now=NOW, **A
        )
    with pytest.raises(OracleJournalError):
        OracleSignerRegistry(MemoryJournal(storage["requests"]))
    assert list(tmp_path.iterdir()) == []


# --- Receipt binding --------------------------------------------------------------


def test_a_reviser_joins_the_proposer_tree(lab):
    request = lab.draft()
    lab.store.submit_for_release("request-1", **A)
    revised = lab.store.revise_request(
        "request-1",
        expected_digest=request.request_digest,
        reviser_run_ids=["run-reviser"],
        **A,
    )
    lab.release(revised)
    signer = identity(run_tree_ids=["run-reviser"])
    refuse(lab, lab.receipt(), SelfGradingForbiddenError, signer=signer)


def test_a_revision_must_say_which_runs_made_it(lab):
    request = lab.draft()
    with pytest.raises(TypeError, match="reviser_run_ids"):
        lab.store.revise_request("request-1", expected_digest=request.request_digest, **A)
    assert lab.store.get_request("request-1", **A) == request


def test_receipt_is_bound_to_the_released_revision(any_lab):
    lab = any_lab
    first = lab.draft()
    early = lab.receipt()
    assert early.request_digest == first.request_digest
    revised = lab.store.revise_request(
        "request-1",
        expected_digest=first.request_digest,
        reviser_run_ids=(),
        protocol_digest="e" * 64,
        quantity="purity",
        **A,
    )
    assert revised.quantity == "purity"
    lab.store.submit_for_release("request-1", **A)
    lab.release(revised)
    refuse(lab, early, ReceiptRefusedError, "receipt_request_mismatch")
    lab.record(lab.receipt())


def test_receipt_cannot_predate_the_release(lab):
    lab.released()
    for issued_at in ("2001-01-01T00:00:00Z", "2030-05-31T23:59:59.999999Z"):
        receipt = lab.receipt(issued_at=issued_at)
        refuse(lab, receipt, ReceiptRefusedError, "receipt_predates_release")
    lab.record(lab.receipt(issued_at=NOW))


def test_receipt_requires_a_request_digest(lab):
    fields = lab.receipt().model_dump(exclude={"request_digest"})
    with pytest.raises(ValidationError):
        OracleReceipt(**fields)


def test_corrections_append_and_cannot_overwrite_or_branch(lab):
    lab.released(item_ids=["a", "b"])
    first = lab.record(lab.receipt("a"))
    refuse(lab, lab.receipt("a"), ReceiptSupersessionError)
    refuse(lab, lab.receipt("b", supersedes_receipt_id="receipt-1"), ReceiptSupersessionError)
    second = lab.record(
        lab.receipt(
            "a",
            supersedes_receipt_id=first.receipt_id,
            scientific_result={"yield_fraction": 0.5},
        )
    )
    assert lab.settlement().state == "partially_settled"
    lab.record(lab.receipt("b"))
    lab.open()
    # Settled: only a correction of the current receipt is accepted.
    refuse(lab, lab.receipt("a"), ReceiptSupersessionError)
    refuse(lab, lab.receipt("a", supersedes_receipt_id=first.receipt_id), ReceiptSupersessionError)
    refuse(
        lab,
        lab.receipt("a", supersedes_receipt_id=second.receipt_id, sequence=1),
        ReceiptRefusedError,
    )
    third = lab.record(lab.receipt("a", supersedes_receipt_id=second.receipt_id))
    lab.open()
    summary = lab.settlement()
    chain = (first.receipt_id, second.receipt_id, third.receipt_id)
    assert summary.state == "settled" and summary.correction_chains == {"a": chain}
    assert summary.settled_items["a"] == third and len(summary.receipt_history) == 4
    assert lab.store.get_receipt(first.receipt_id, **A) == first


@pytest.mark.parametrize(
    "change",
    [
        {"item": "unrequested"},
        {"synthetic": False},
        {"calibration_id": "not-released"},
        {"sequence": 1},
    ],
)
def test_receipts_that_do_not_fit_the_request_are_refused(lab, change):
    lab.released()
    lab.record(lab.receipt("b"))
    refuse(lab, lab.receipt(**change), ReceiptRefusedError)


@pytest.mark.parametrize(
    "change",
    [
        {"execution_outcome": "not_executed"},
        {"execution_outcome": "executed_with_deviation"},
        {"execution_outcome": "succeeded"},
        {"deviations": ["Ran cold."]},
        {"result_digest": "d" * 64},
        {"scientific_result": {"x": float("nan")}},
        {"nonce": "short"},
        {"sequence": 0},
        {"sequence": 10**400},
        {"scientific_result": {"x": 10**400}},
        {"request_digest": "nope"},
        {"issued_at": "2030-06-01T00:00:00"},
    ],
)
def test_invalid_receipts_are_refused(lab, change):
    with pytest.raises(ValidationError):
        lab.receipt(**change)


# --- Signer registry --------------------------------------------------------------


def test_key_registration_is_owner_only_scoped_and_permanent(lab):
    material = generate_key_material("hmac-sha256")
    fields = {
        "key_id": "k",
        "oracle_id": "fake-lab",
        "algorithm": "hmac-sha256",
        "verification_key": material.verification_key,
        **LAB,
        **A,
    }
    key = OracleSignerKey(**fields)
    with pytest.raises(OwnerAuthorityRequiredError):
        lab.signers.register_key(key, actor=AGENT)
    lab.signers.register_key(key, actor=OWNER)
    with pytest.raises(OwnerAuthorityRequiredError):
        lab.signers.revoke_key("k", reason="x", actor=AGENT, **A)
    with pytest.raises(SignerKeyError):
        lab.signers.register_key(OracleSignerKey(**{**fields, "oracle_id": "z"}), actor=OWNER)
    revoked = lab.signers.revoke_key("k", reason="leaked", actor=OWNER, **A)
    lab.open()
    assert lab.signers.register_key(key, actor=OWNER) == revoked
    with pytest.raises(SignerKeyError) as error:
        lab.signers.register_key(OracleSignerKey(**{**fields, "key_id": "k2"}), actor=OWNER)
    assert error.value.code == "signer_key_revoked"
    assert [item.key_id for item in lab.signers.list_keys(oracle_id="fake-lab", **A)] == [
        "lab-key",
        "k",
    ]


def test_another_projects_key_is_reported_as_unknown(lab):
    lab.add_key("b-key", project_id="project-b")
    path = lab.root / "signers.jsonl"
    before = path.read_bytes()
    assert lab.signers.get("b-key", **A) is None
    for key_id in ("b-key", "no-such-key"):
        with pytest.raises(SignerKeyError) as error:
            lab.signers.revoke_key(key_id, reason="x", actor=OWNER, **A)
        assert error.value.code == "signer_key_unknown"
        assert str(error.value) == "Signer key not found."
    with pytest.raises(TypeError, match="project_id"):
        lab.signers.get("b-key")
    with pytest.raises(TypeError, match="project_id"):
        lab.signers.revoke_key("b-key", reason="x", actor=OWNER)
    assert path.read_bytes() == before
    b = {"project_id": "project-b"}
    assert lab.signers.get("b-key", **b).revoked_at is None
    assert lab.signers.revoke_key("b-key", reason="x", actor=OWNER, **b).revoked_at


def hmac_key(key_id, secret: bytes, **changes) -> OracleSignerKey:
    return OracleSignerKey(
        **{
            "key_id": key_id,
            "oracle_id": "fake-lab",
            "algorithm": "hmac-sha256",
            "verification_key": secret.hex(),
            **LAB,
            **A,
            **changes,
        }
    )


@pytest.mark.parametrize("revoked", [False, True])
@pytest.mark.parametrize(
    ("secret", "same"),
    [
        (b"k" * 32, b"k" * 32),
        (b"k" * 32, b"k" * 32 + b"\x00"),
        (b"k" * 32, b"k" * 32 + b"\x00" * 32),
        (b"k" * 100, hashlib.sha256(b"k" * 100).digest()),
    ],
)
def test_equivalent_key_material_cannot_have_two_ids(lab, secret, same, revoked):
    assert hmac.digest(secret, b"m", "sha256") == hmac.digest(same, b"m", "sha256")
    lab.signers.register_key(hmac_key("k1", secret, run_tree_id="run-root", **RUN), actor=OWNER)
    if revoked:
        lab.signers.revoke_key("k1", reason="leaked", actor=OWNER, **A)
    lab.open()
    for scope in ({}, {"project_id": "project-b"}):
        with pytest.raises(SignerKeyError) as error:
            lab.signers.register_key(hmac_key("k2", same, **scope), actor=OWNER)
        assert error.value.code == ("signer_key_revoked" if revoked else "signer_key_duplicate")
    assert lab.signers.get("k2", **A) is None
    assert lab.signers.get("k2", project_id="project-b") is None


def test_different_key_material_is_not_a_duplicate(lab):
    # Past the block size, trailing zeros make a different HMAC key.
    for number, secret in enumerate((b"k" * 32, b"k" * 33, b"k" * 65, b"k" * 65 + b"\x00")):
        lab.signers.register_key(hmac_key(f"k{number}", secret), actor=OWNER)
    assert len(lab.signers.list_keys(oracle_id="fake-lab", **A)) == 5


def test_an_invalid_key_copy_is_refused_before_it_is_written(lab):
    path = lab.root / "signers.jsonl"
    before = path.read_bytes()
    good = hmac_key("k1", b"k" * 32)
    for change in ({"verification_key": "not hex"}, {"key_id": ""}, {"algorithm": "none"}):
        with pytest.raises(ValidationError):
            lab.signers.register_key(good.model_copy(update=change), actor=OWNER)
    assert path.read_bytes() == before
    lab.open()
    assert lab.signers.register_key(good, actor=OWNER) == good


def test_hmac_secrets_stay_out_of_views_and_the_journal_is_private(lab):
    key = lab.signers.get("lab-key", **A)
    secret = key.verification_key
    assert secret not in repr(key) and secret not in str(key.public_view())
    assert secret not in repr(generate_key_material("hmac-sha256"))
    assert secret.encode() not in lab.journal
    assert (lab.root / "signers.jsonl").stat().st_mode & 0o777 == 0o600


def test_ed25519_without_its_library_fails_clearly(lab, monkeypatch):
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.asymmetric", None)
    with pytest.raises(SignatureAlgorithmUnavailableError):
        generate_key_material("ed25519")
    key = OracleSignerKey(
        key_id="ed",
        oracle_id="fake-lab",
        algorithm="ed25519",
        verification_key="ab" * 32,
        **LAB,
        **A,
    )
    with pytest.raises(SignatureAlgorithmUnavailableError):
        lab.signers.register_key(key, actor=OWNER)
    assert lab.signers.get("ed", **A) is None
    lab.released()
    lab.record(lab.receipt())


# --- Proposal and inbox -----------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"decision_changed_by": " "},
        {"uncertainty_before": ""},
        {"expected_after": ""},
        {"failure_plan": ""},
        {"cheaper_alternatives": []},
        {"max_cost_cents": -1},
        {"max_cost_cents": True},
        {"max_cost_cents": 1.5},
        {"physical_units": {}},
        {"physical_units": {"samples": float("inf")}},
        {"physical_units": {"samples": -1}},
        {"physical_units": {"samples": 10**400}},
        {"physical_units": {"samples": True}},
        {"max_cost_cents": 10**400},
        {"hazard_class": "extreme"},
        {"hazard_class": "low"},
        {"hazard_class": "high", "hazard_screen_digest": "nope"},
        {"hazard_screen_required": True},
        {"server_rate_card_cost_cents": 5001},
    ],
)
def test_invalid_proposals_are_refused(change):
    with pytest.raises(ValidationError):
        proposal(**change)


def test_hazard_screen_digest_satisfies_the_requirement():
    screened = proposal(hazard_class="moderate", hazard_screen_digest="e" * 64)
    assert screened.proposal_digest() != proposal().proposal_digest()
    assert proposal(hazard_screen_required=True, hazard_screen_digest="e" * 64)


def test_inbox_separates_server_facts_from_agent_text(lab):
    with pytest.raises(ExternalOracleError) as error:
        lab.draft(proposal=proposal(server_rate_card_cost_cents=1))
    assert error.value.code == "server_fact_in_proposal"
    request = lab.draft(server_rate_card_cost_cents=4200)
    assert lab.store.owner_inbox(now=NOW, **A) == ()
    lab.store.submit_for_release("request-1", **A)
    lab.add_key("bound-key", run_tree_id="run-root", **RUN)
    (item,) = lab.store.owner_inbox(now=NOW, **A)
    assert item["kind"] == "physical_oracle_release"
    assert item["request_digest"] == request.request_digest
    facts, claims = item["server_facts"], item["agent_justification"]
    assert facts["rate_card_cost_cents"] == 4200 and facts["cost_basis"] == "server_rate_card"
    assert facts["quantity"] == "yield_fraction"
    assert facts["item_count"] == 3 and facts["synthetic"] is True
    assert facts["calibration"]["status"] == "not_checked"
    assert facts["usable_signer_key_count"] == 1
    assert claims["max_cost_cents"] == 5000 and claims["hazard_class"] == "none"
    assert not set(facts) & set(claims) and "server_rate_card_cost_cents" not in claims
    assert lab.store.owner_inbox(project_id="project-b", now=NOW) == ()
    lab.release(request)
    assert lab.store.owner_inbox(now=NOW, **A) == ()


def test_revised_proposal_does_not_keep_the_old_server_cost(lab):
    request = lab.draft(server_rate_card_cost_cents=4200)
    revised = lab.store.revise_request(
        "request-1",
        expected_digest=request.request_digest,
        reviser_run_ids=(),
        proposal=proposal(),
        **A,
    )
    assert revised.proposal.server_rate_card_cost_cents is None


def test_missed_deadline_asks_the_owner_and_changes_nothing(lab):
    request = lab.draft()
    lab.store.submit_for_release("request-1", **A)
    journal = lab.journal
    (item,) = lab.store.owner_inbox(now=LATE, **A)
    assert item["kind"] == "physical_oracle_release" and item["server_facts"]["past_deadline"]
    assert lab.journal == journal

    lab.release(request)
    lab.record(lab.receipt("a"))
    journal = lab.journal
    assert lab.settlement(now=LATE).past_deadline
    (item,) = lab.store.owner_inbox(now=LATE, **A)
    assert item["kind"] == "physical_oracle_deadline"
    assert item["server_facts"]["missing_items"] == ["b", "c"]
    assert lab.journal == journal
    assert lab.settlement(now=LATE).state == "partially_settled"
    # Late evidence is still evidence.
    lab.record(lab.receipt("b"))
    lab.record(lab.receipt("c"))
    assert lab.settlement(now=LATE).state == "settled"
    assert lab.store.owner_inbox(now=LATE, **A) == ()


# --- Published signing vector -----------------------------------------------------

VECTOR_KEY = bytes(range(32)).hex()


def vector_receipt(algorithm: str) -> OracleReceipt:
    """Only required fields and a result, so the payload shows every default."""
    return OracleReceipt(
        receipt_id="receipt-1",
        request_id="request-1",
        request_digest="a" * 64,
        project_id="project-a",
        oracle_id="synthetic-lab",
        sequence=1,
        item_id="item-a",
        execution_outcome="executed_as_protocol",
        scientific_result={"yield": 0.71},
        nonce="example-nonce-0001",
        signer_key_id="lab-key-1",
        algorithm=algorithm,
        issued_at="2030-06-01T00:00:00Z",
    )


@pytest.mark.parametrize("algorithm", ["hmac-sha256", "ed25519"])
def test_documented_signing_vector_matches_the_code(algorithm):
    docs = (Path(__file__).parents[1] / "docs/external-oracles.md").read_text()
    section = docs.split("#### Test vector", 1)[1].split("\n### ", 1)[0]
    (payload,) = re.findall(r"```json\n(.*?)\n```", section, re.DOTALL)
    values = dict(re.findall(r"^\| ([^|]+?) \| `([0-9a-f]+)` \|$", section, re.MULTILINE))
    assert values["Signing key"] == VECTOR_KEY

    # An independent signer needs only the documented bytes and the standard library.
    receipt = vector_receipt("hmac-sha256")
    assert canonical_json(receipt.signing_payload()) == payload
    digest = hashlib.sha256(payload.encode("ascii")).hexdigest()
    assert digest == values["HMAC payload digest"] == receipt.canonical_digest()
    expected = hmac.new(bytes.fromhex(VECTOR_KEY), digest.encode("ascii"), "sha256").hexdigest()
    assert values["HMAC signature"] == expected

    receipt = vector_receipt(algorithm)
    label = {"hmac-sha256": "HMAC", "ed25519": "Ed25519"}[algorithm]
    assert values[f"{label} payload digest"] == receipt.canonical_digest()
    if algorithm == "ed25519":
        pytest.importorskip("cryptography")
    assert sign_receipt(receipt, VECTOR_KEY).signature == values[f"{label} signature"]


def test_the_documented_example_runs():
    docs = (Path(__file__).parents[1] / "docs/external-oracles.md").read_text()
    (example,) = re.findall(r"```python\n(.*?)\n```", docs, re.DOTALL)
    exec(compile(example, "docs/external-oracles.md", "exec"), {"__name__": "example"})
