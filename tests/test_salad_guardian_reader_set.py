"""Several Salad guardians on one organization: the guardian's label setting, its read-only
``holds`` answer as control reads it, and control's reader over several guardians.

Control asks the one guardian that holds a reservation, and only when every guardian answered,
every label is distinct and exactly one holds it; anything else is no answer (the hold stays,
the group is kept). No network: fake clients only.
"""

from __future__ import annotations

import json
import os

import pytest
from test_salad_guardian_config import minimal

from tessera_control import deploy_state as ds
from tessera_control import guardian_record_reader as gr
from tessera_control import salad_safety_service as service

RES = "a" * 64
RECORD = {"reservation": RES, "verdict": "stopped", "sequence": 3, "record_digest": "b" * 64}


# --- guardian configuration -------------------------------------------------------------------


def test_an_unlabelled_config_builds_todays_service_parameters():
    assert "group_label" not in service.validate_guardian_config(minimal())
    cfg = {**minimal(), "group_label": None}
    assert "group_label" not in service.validate_guardian_config(cfg)


def test_a_label_is_passed_to_the_service_and_validated():
    cfg = {**minimal(), "group_label": "pair-a"}
    assert service.validate_guardian_config(cfg)["group_label"] == "pair-a"
    for bad in ("Pair-A", "-a", "a" * 33, "a b", "", 5):
        with pytest.raises(ValueError) as caught:
            service.validate_guardian_config({**minimal(), "group_label": bad})
        assert str(caught.value).startswith("invalid_")
        assert "Pair" not in str(caught.value)


def test_the_service_validator_refuses_a_bad_label():
    with pytest.raises(ValueError, match="invalid_group_label"):
        service.validate_service_parameters(group_label="UPPER")
    service.validate_service_parameters(group_label="pair-e")


# --- one guardian's ``holds`` answer, as control reads it --------------------------------------


class Client:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def _call(self, body):
        self.calls.append(body)
        reply = self.replies.get(body["operation"])
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_holds_reads_the_closed_reply():
    client = Client({"holds": {"reservation": RES, "held": True, "group_label": "pair-a"}})
    assert gr.HttpsGuardianRecordReader(client).holds(RES) == (True, "pair-a")
    assert client.calls == [{"operation": "holds", "reservation": RES}]


@pytest.mark.parametrize(
    "reply",
    [
        None,
        ValueError("service_unavailable"),
        {"reservation": RES, "held": 1, "group_label": "pair-a"},
        {"reservation": "c" * 64, "held": True, "group_label": "pair-a"},
        {"reservation": RES, "held": True, "group_label": "Pair A"},
        {"reservation": RES, "held": True, "group_label": "pair-a", "extra": 1},
        {"reservation": RES, "held": True},
    ],
)
def test_holds_is_none_for_anything_else(reply):
    assert gr.HttpsGuardianRecordReader(Client({"holds": reply})).holds(RES) is None


def test_holds_refuses_a_malformed_reservation_without_a_call():
    client = Client({})
    assert gr.HttpsGuardianRecordReader(client).holds("not-hex") is None
    assert client.calls == []


# --- control's reader over several guardians ---------------------------------------------------


class Reader:
    def __init__(self, label, held, *, holds_error=False):
        self.label, self.held, self.holds_error = label, held, holds_error
        self.calls = []

    def holds(self, reservation):
        self.calls.append("holds")
        if self.holds_error:
            return None
        return self.held, self.label

    def read(self, reservation):
        self.calls.append("read")
        return dict(RECORD)

    def read_final(self, reservation):
        self.calls.append("read_final")
        return {"status": "stopped"}

    def delete_settled_group(self, reservation):
        self.calls.append("delete_settled_group")
        return {"deleted": True}


def _effects(reader):
    return [c for c in reader.calls if c != "holds"]


def test_the_one_holder_answers_and_no_other_guardian_is_asked_to_act():
    readers = [Reader("pair-a", False), Reader("pair-b", True), Reader("pair-c", False)]
    group = gr.GuardianReaderSet(readers)
    assert group.read(RES) == RECORD
    assert group.read_final(RES) == {"status": "stopped"}
    assert group.delete_settled_group(RES) == {"deleted": True}
    assert _effects(readers[1]) == ["read", "read_final", "delete_settled_group"]
    assert _effects(readers[0]) == _effects(readers[2]) == []


@pytest.mark.parametrize(
    "readers",
    [
        # nobody holds it
        [Reader("pair-a", False), Reader("pair-b", False)],
        # two guardians claim one reservation
        [Reader("pair-a", True), Reader("pair-b", True)],
        # one guardian did not answer: it might hold it too
        [Reader("pair-a", True), Reader("pair-b", False, holds_error=True)],
        # an unlabelled guardian among several
        [Reader("pair-a", True), Reader(None, False)],
        # two guardians configured with one label
        [Reader("pair-a", True), Reader("pair-a", False)],
    ],
)
def test_anything_but_one_labelled_holder_is_no_answer(readers):
    group = gr.GuardianReaderSet(readers)
    assert group.read(RES) is None
    assert group.read_final(RES) is None
    assert group.delete_settled_group(RES) is None
    assert all(_effects(r) == [] for r in readers)


def test_a_raising_reader_is_no_answer():
    class Raising(Reader):
        def holds(self, reservation):
            raise RuntimeError("boom")

    group = gr.GuardianReaderSet([Reader("pair-a", True), Raising("pair-b", False)])
    assert group.read(RES) is None


def test_ownership_is_never_cached():
    a, b = Reader("pair-a", True), Reader("pair-b", False)
    group = gr.GuardianReaderSet([a, b])
    assert group.read(RES) == RECORD
    b.held = True  # a second holder appears later
    assert group.read(RES) is None


def test_the_set_needs_two_to_eight_readers():
    with pytest.raises(ValueError):
        gr.GuardianReaderSet([Reader("pair-a", True)])
    with pytest.raises(ValueError):
        gr.GuardianReaderSet([Reader(f"p{i}", False) for i in range(9)])


# --- configuration of several reader files ----------------------------------------------------


def _config(tmp_path, name, host="guardian-a.internal", pin="a"):
    path = tmp_path / f"{name}.json"
    path.write_text(
        json.dumps(
            {
                "schema": gr.CONFIG_SCHEMA,
                "host": host,
                "port": 443,
                "token_file": "/etc/tessera/token",
                "ca_file": "/etc/tessera/ca.pem",
                "certificate_sha256": pin * 64,
            }
        )
    )
    os.chmod(path, 0o600)
    return str(path)


@pytest.fixture
def fake_client(monkeypatch):
    import tessera_control.salad_server as server

    built = []

    class FakeClient:
        def __init__(self, **fields):
            built.append(fields)

    monkeypatch.setattr(server, "SaladSafetyHTTPSClient", FakeClient)
    return built


def test_a_reader_set_is_built_from_distinct_guardian_configs(tmp_path, fake_client):
    paths = [
        _config(tmp_path, "a", "guardian-a.internal", "a"),
        _config(tmp_path, "b", "guardian-b.internal", "b"),
    ]
    group = gr.build_https_reader_set(paths)
    assert isinstance(group, gr.GuardianReaderSet) and len(group.readers) == 2
    assert [f["host"] for f in fake_client] == ["guardian-a.internal", "guardian-b.internal"]


def test_a_reader_set_refuses_a_repeated_guardian_or_bad_list(tmp_path, fake_client):
    one = _config(tmp_path, "a")
    same = _config(tmp_path, "a2")  # same host and pin under another file name
    for bad in ([one], [one, one], [one, same], [one, "relative.json"], one):
        with pytest.raises(ValueError):
            gr.build_https_reader_set(bad)
    assert fake_client == []


def test_the_provider_refuses_both_reader_keys(tmp_path, fake_client):
    from tessera_control import campaign_provider_salad as salad

    with pytest.raises(ValueError, match="not both"):
        salad.register_from_config(
            {
                "salad_guardian_read": _config(tmp_path, "a"),
                "salad_guardian_reads": [
                    _config(tmp_path, "b", "guardian-b.internal", "b"),
                    _config(tmp_path, "c", "guardian-c.internal", "c"),
                ],
            }
        )


PROFILES = {"schema": "x", "profiles": [{}]}


def test_deploy_check_accepts_several_reader_configs(tmp_path):
    paths = [
        _config(tmp_path, "a", "guardian-a.internal", "a"),
        _config(tmp_path, "b", "guardian-b.internal", "b"),
    ]
    finding = ds.check_frame_verdict_read(
        {"salad_profiles": PROFILES, "salad_guardian_reads": paths}
    )
    assert finding.status == "ok"


@pytest.mark.parametrize("kind", ["both", "one", "repeated", "unreadable"])
def test_deploy_check_refuses_a_bad_reader_list(tmp_path, kind):
    a = _config(tmp_path, "a", "guardian-a.internal", "a")
    b = _config(tmp_path, "b", "guardian-b.internal", "b")
    document = {"salad_profiles": PROFILES}
    if kind == "both":
        document.update(salad_guardian_read=a, salad_guardian_reads=[a, b])
    elif kind == "one":
        document["salad_guardian_reads"] = [a]
    elif kind == "repeated":
        document["salad_guardian_reads"] = [a, _config(tmp_path, "a2", "guardian-a.internal", "a")]
    else:
        document["salad_guardian_reads"] = [a, str(tmp_path / "missing.json")]
    finding = ds.check_frame_verdict_read(document)
    assert finding.status == "fail"
    assert finding.detail["reason"] == "config_invalid"
