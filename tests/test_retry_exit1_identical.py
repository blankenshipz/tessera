"""Server-side exit-1 identical-output retry predicate, at its boundaries."""

from __future__ import annotations

import pytest

from tessera_control.agent_campaign_ops import EXIT1_MAX_RERUNS, retry_exit1_identical

EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
SEEN = "a" * 64
ROW = {"status": "failed_permanent", "failure_class": "salad_container_exited_nonzero",
       "exit_code": 1}
OK = dict(stop_confirmed=True, exposure_open=False, output_sha256=EMPTY,
          earlier_exit1_sha256=frozenset({SEEN}), exit1_reruns_done=0)


@pytest.mark.parametrize(
    "case, row, facts, expect",
    [
        ("empty_output_eligible", {}, {}, None),
        ("seen_sha_eligible", {}, {"output_sha256": SEEN}, None),
        ("new_sha_refused", {}, {"output_sha256": "b" * 64}, "output_new"),
        ("exit_2", {"exit_code": 2}, {}, "exit_code_not_1"),
        ("exit_0", {"exit_code": 0}, {}, "exit_code_not_1"),
        ("exit_missing", {"exit_code": None}, {}, "exit_code_not_1"),
        ("exit_true_is_not_1", {"exit_code": True}, {}, "exit_code_not_1"),
        ("other_class", {"failure_class": "verdict_failed"}, {}, "not_container_exit"),
        ("not_permanent", {"status": "failed_retryable"}, {}, "not_failed_permanent"),
        ("stop_unconfirmed", {}, {"stop_confirmed": None}, "stop_unconfirmed"),
        ("exposure_open", {}, {"exposure_open": True}, "stop_unconfirmed"),
        ("exposure_unknown", {}, {"exposure_open": None}, "stop_unconfirmed"),
        ("sha_unreadable", {}, {"output_sha256": None}, "output_unknown"),
        ("history_unreadable", {}, {"earlier_exit1_sha256": None}, "history_unknown"),
        ("just_under_limit", {}, {"exit1_reruns_done": EXIT1_MAX_RERUNS - 1}, None),
        ("at_limit", {}, {"exit1_reruns_done": EXIT1_MAX_RERUNS}, "rerun_limit"),
        ("count_unknown", {}, {"exit1_reruns_done": None}, "history_unknown"),
    ],
)
def test_retry_exit1_identical(case, row, facts, expect):
    assert retry_exit1_identical({**ROW, **row}, **{**OK, **facts}) == expect, case
