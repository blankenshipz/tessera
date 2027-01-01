"""A note keeps the labels of its run through the host's report, the context index and a search."""

from __future__ import annotations

import pytest
from agent_host_support import AGENT, CAMPAIGN, TOOLS, HostRig
from test_context_search import SearchWorld

from tessera_agent.agent_loop import fold
from tessera_agent.run_handoff import EXTERNAL_TAINT_TAG
from tessera_agent.startup_brief import StartupBriefInputs
from tessera_control.mcp_taint_rules import MALFORMED_LABEL

LOOK = {"name": "tessera_get_campaign", "arguments": {"campaign_id": CAMPAIGN}}
SEARCH = {"name": "tessera_status", "arguments": {}}  # answered with a real search, see ``Pair``
MEMORY = {"name": "write_memory", "arguments": {"key": "k", "value": "v"}}
WORST = frozenset({MALFORMED_LABEL})


class Pair:
    """An agent host, and a real control plane that takes its notes and answers its searches."""

    def __init__(self, tmp_path, monkeypatch):
        for name in ("host", "control"):
            (tmp_path / name).mkdir()
        self.plane = SearchWorld(tmp_path / "control")
        self.rig = HostRig(tmp_path / "host", tools=[*TOOLS, "write_note", "write_memory"])
        self.rig.control.campaigns[CAMPAIGN] = {"id": CAMPAIGN, "status": "running", "tags": []}
        served = self.rig.control.request

        def request(method, path, body, key, headers=None):
            if path.split("?")[0].endswith("/status"):
                return 200, {}, self.plane.find("curriculum")
            return served(method, path, body, key, headers)

        monkeypatch.setattr(self.rig.control, "request", request)

    def run(self, *calls):
        self.rig.say()
        self.rig.plays(*({"tool_calls": [call]} for call in calls), {"text": "Done."})
        self.rig.tick()
        return self.rig.runs()[-1]

    def note(self, scope, tainted):
        self.rig.control.campaigns[CAMPAIGN]["tags"] = [EXTERNAL_TAINT_TAG] if tainted else []
        text = {"text": "The curriculum plan.", "scope": scope}
        run = self.run(LOOK, {"name": "write_note", "arguments": text})
        assert self.rig.log.run_taint(run) == (WORST if tainted else frozenset())
        self.rig.tick()
        notes = [n for _, body, _ in self.rig.control.reports for n in body.get("notes", ())]
        assert [(n["run_id"], n["scope"]) for n in notes] == [(run, scope)]
        body = {"status": {"state": "idle", "open_runs": []}, "notes": notes}
        path = f"{self.plane.base}/agents/{AGENT}/reports"
        self.plane.post(path, body, headers=self.plane.agent("host"))
        return run

    def refusals(self, run):
        return [e["refusal_code"] for e in self.rig.log.events(run) if e["refusal_code"]]


@pytest.fixture
def pair(tmp_path, monkeypatch):
    return Pair(tmp_path, monkeypatch)


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("tainted", [True, False])
def test_a_note_found_by_search_carries_the_labels_of_its_run(pair, tainted, indexed):
    author = pair.note("run", tainted)
    if indexed:
        pair.plane.index()
    (hit,) = pair.plane.find("curriculum")["hits"]
    assert (hit["source_kind"], hit["run_id"], hit["tags"]) == ("note", author, [])
    reader = pair.run(SEARCH, MEMORY)
    assert pair.rig.log.run_taint(reader) == (WORST if tainted else frozenset())
    assert pair.refusals(reader) == (["memory_write_tainted"] if tainted else [])


@pytest.mark.parametrize("tainted", [True, False])
def test_a_note_found_for_the_brief_carries_the_labels_of_its_run(pair, tainted):
    pair.note("run", tainted)
    pair.plane.index()
    hits = pair.plane.find("curriculum")["hits"]
    pair.rig.loop.brief_inputs = StartupBriefInputs(pair.rig.loop.project_id, search_hits=hits)
    reader = pair.run(MEMORY)
    assert pair.rig.log.run_taint(reader) == (WORST if tainted else frozenset())
    assert pair.refusals(reader) == (["memory_write_tainted"] if tainted else [])


def test_notes_and_questions_of_a_run_not_known_here_count_as_the_worst(pair):
    loop, st = pair.rig.loop, fold(pair.rig.log, pair.rig.runs()[0])
    note = {"source_kind": "note", "tags": []}
    event = {"event_type": "agent.note_written", "payload": {"run_id": "elsewhere"}}
    question = {"kind": "agent_question", "run_id": "elsewhere"}
    for item in (note, {**note, "run_id": "elsewhere"}, event, question):
        assert loop._source_labels(st, {"items": [item]}) == WORST
    known = pair.run()
    for item in (note, question, {**event, "payload": {"run_id": known}}):
        item = item if "payload" in item else {**item, "run_id": known}
        assert loop._source_labels(st, {"items": [item]}) == frozenset()
    # The records of the question's run were read, and say it met nothing external.
    assert loop._source_labels(st, [{**question, "tags": []}]) == frozenset()
    # A tag is not outweighed by a run without labels.
    tagged = {"run_id": known, "tags": [EXTERNAL_TAINT_TAG]}
    assert loop._source_labels(st, [tagged]) == WORST
