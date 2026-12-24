"""P2-B and P2-H: how long a finish waits on a guardian refusal, and how often it re-reads.

A definite refusal (4xx) is never retried; a known outage (5xx) and a genuine transient keep the
full FINISH_RETRY_SECONDS for a passed run; a refusal that names no status class gets a few
passes over at least FINISH_REFUSAL_MIN_SECONDS. Isolated fakes only: no guardian, network
or database."""

from __future__ import annotations

import pytest
from test_campaign_salad_executor import RECEIPT, Harness
from test_salad_completion_tail_retries import FinishControl, guardian_status
from test_salad_finish_durability import FAILED, executing, names, outcome, passes

from tessera_control import campaign_salad_executor as module
from tessera_control.salad_safety_service import TRANSIENT_SERVICE_DETAILS, ServiceUnavailable

CAP = module.FINISH_REFUSAL_RETRY_PASSES
FLOOR = module.FINISH_REFUSAL_MIN_SECONDS
STEP = FLOOR / CAP  # the pass after CAP deferred ones is exactly at the minimum time


def refusal(detail="non_200", status_class=None):
    error = ServiceUnavailable(detail)
    if status_class is not None:
        error.status_class = status_class
    return error


def exhausted(actions):
    return [a["detail"] for a in actions if a["action"] == "finish_retries_exhausted"]


# --- P2-B: classification ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "detail,status_class,transient,refused",
    [
        ("non_200", "4xx", False, True),
        ("timeout", "4xx", False, False),
        ("non_200", "5xx", True, False),
        ("identity_mismatch", None, False, False),
        ("oversize", None, False, False),
        *[(detail, None, True, True) for detail in sorted(module.FINISH_RETRY_DETAILS)],
        *[(detail, None, True, False) for detail in sorted(TRANSIENT_SERVICE_DETAILS)],
    ],
)
def test_each_guardian_failure_has_one_class(detail, status_class, transient, refused):
    error = refusal(detail, status_class)
    assert module._finish_transient(error) is transient
    assert module._finish_refusal(error) is refused


# --- P2-B: bounds -----------------------------------------------------------------------------


@pytest.mark.parametrize("receipt", [RECEIPT, FAILED], ids=["passed", "failed"])
def test_a_4xx_final_is_read_once_and_never_deferred(tmp_path, receipt):
    control = FinishControl([refusal(status_class="4xx")])
    h = executing(Harness(tmp_path, control), receipt)
    actions = passes(h, 1)
    assert "finish_deferred" not in names(actions)
    assert h.names().count("guardian_final") == 1 and h.sleeps == []
    assert outcome(control)["guardian_final"] is None


def test_a_4xx_import_refusal_is_recorded_at_once(tmp_path):
    control = FinishControl(
        [guardian_status("stopped")], upload_errors=[refusal(status_class="4xx")]
    )
    h = executing(Harness(tmp_path, control), RECEIPT)
    assert "finish_deferred" not in names(passes(h, 1))
    assert outcome(control)["manifest_id"] is None


@pytest.mark.parametrize("detail", sorted(module.FINISH_RETRY_DETAILS))
@pytest.mark.parametrize("receipt", [RECEIPT, FAILED], ids=["passed", "failed"])
def test_an_unclassed_refusal_gets_a_few_passes(tmp_path, receipt, detail):
    control = FinishControl([refusal(detail)])
    h = executing(Harness(tmp_path, control), receipt)
    actions = passes(h, CAP + 3, seconds=STEP)
    assert names(actions).count("finish_deferred") == CAP
    assert exhausted(actions) == ["guardian_final"]
    assert outcome(control)["guardian_final"] is None
    assert outcome(control)["manifest_id"] == "manifest_1"
    # Nothing of the attempt's finish state outlives its outcome.
    assert h.executor._finish_refusals == {} and h.executor._final_refused == set()


def test_a_short_poll_does_not_shrink_the_refusal_bound_below_its_minimum_time(tmp_path):
    control = FinishControl([refusal()])
    h = executing(Harness(tmp_path, control), RECEIPT)
    count = int(FLOOR / 2)
    actions = passes(h, count, seconds=2)  # the last pass is 2 s short of the minimum
    assert names(actions).count("finish_deferred") == count > CAP
    assert "record_outcome" not in h.names()
    assert exhausted(passes(h, 1)) == ["guardian_final"]
    assert outcome(control)["manifest_id"] == "manifest_1"


def test_a_passed_run_is_recorded_whole_after_a_brief_refusal_at_a_short_poll(tmp_path):
    control = FinishControl([guardian_status("stopped")], upload_errors=[refusal()] * (CAP * 3))
    h = executing(Harness(tmp_path, control), RECEIPT)
    actions = passes(h, CAP * 3 + 1, seconds=2)
    assert exhausted(actions) == []
    assert outcome(control)["manifest_id"] == "manifest_1"


def test_an_import_refused_on_every_pass_gives_up_with_its_exit_reported(tmp_path):
    control = FinishControl([guardian_status("stopped")], upload_errors=[refusal()] * 99)
    h = executing(Harness(tmp_path, control), RECEIPT)
    actions = passes(h, CAP + 3, seconds=STEP)
    assert exhausted(actions) == ["import,exit_report"]
    order = [n for n in h.names() if n in {"report_exited", "record_outcome"}]
    assert order == ["report_exited", "record_outcome"]
    assert outcome(control)["manifest_id"] is None


@pytest.mark.parametrize(
    "error",
    [refusal(status_class="5xx"), *[refusal(d) for d in sorted(TRANSIENT_SERVICE_DETAILS)]],
    ids=lambda e: f"{e.detail}-{getattr(e, 'status_class', None)}",
)
def test_an_outage_keeps_the_whole_time_bound_of_a_passed_run(tmp_path, error):
    control = FinishControl([error])
    h = executing(Harness(tmp_path, control), RECEIPT)
    early = passes(h, 29, seconds=60)  # 28 minutes, far past the refusal cap
    assert names(early).count("finish_deferred") == 29
    assert "record_outcome" not in h.names()
    late = passes(h, 5, seconds=60)
    assert exhausted(late) == ["guardian_final"]
    assert outcome(control)["manifest_id"] == "manifest_1"


def test_a_refusal_beside_a_genuine_transient_is_not_capped(tmp_path):
    control = FinishControl([TimeoutError("t")], upload_errors=[refusal()] * 99)
    h = executing(Harness(tmp_path, control), RECEIPT)
    actions = passes(h, CAP * 3, seconds=2)
    assert names(actions).count("finish_deferred") == CAP * 3


def test_a_transient_pass_restarts_the_refusal_count(tmp_path):
    control = FinishControl([refusal()])
    h = executing(Harness(tmp_path, control), RECEIPT)
    passes(h, CAP, seconds=STEP)
    control.finals = [guardian_status("armed")]  # an answer, just not a terminal one yet
    passes(h, 1, seconds=STEP)
    control.finals = [refusal()]
    actions = passes(h, CAP, seconds=STEP)
    assert names(actions).count("finish_deferred") == CAP and exhausted(actions) == []
    assert exhausted(passes(h, 1)) == ["guardian_final"]


# --- P2-H: a deferred pass of a failed run reads the final once ---------------------------------


@pytest.mark.parametrize("final", [TimeoutError("t"), guardian_status("armed")])
def test_a_deferred_failed_pass_reads_the_final_once_without_sleeping(tmp_path, final):
    control = FinishControl([final])
    h = executing(Harness(tmp_path, control), FAILED)
    config = h.executor.config
    passes(h, 1)
    first = h.names().count("guardian_final")
    assert first == 1 + config.guardian_retries
    assert h.sleeps == [config.guardian_retry_seconds] * config.guardian_retries
    for later in (1, 2, 3):
        passes(h, 1)
        assert h.names().count("guardian_final") == first + later
    assert len(h.sleeps) == config.guardian_retries  # not one more

    control.finals = [guardian_status("stopped")]
    passes(h, 1)
    assert outcome(control)["guardian_final"]["status"] == "stopped"


def test_a_deferred_passed_run_keeps_its_in_pass_reads(tmp_path):
    control = FinishControl([guardian_status("armed")])
    h = executing(Harness(tmp_path, control), RECEIPT)
    passes(h, 2)
    assert h.names().count("guardian_final") == 2 * (1 + h.executor.config.guardian_retries)
