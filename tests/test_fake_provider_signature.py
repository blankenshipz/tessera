"""``FakeProvider`` declares its optional ``subtasks`` argument as optional."""

from __future__ import annotations

import typing

from tessera_agent.agent_loop import FakeProvider


def test_subtasks_annotation_includes_none():
    hint = typing.get_type_hints(FakeProvider.__init__)["subtasks"]
    assert type(None) in typing.get_args(hint)


def test_missing_or_none_subtasks_is_an_empty_mapping():
    assert FakeProvider([{"text": "x"}]).subtasks == {}
    assert FakeProvider([{"text": "x"}], None).subtasks == {}
