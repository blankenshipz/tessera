"""The concurrent executor's receiptless-end hold is scoped to the receiptless attempts: it lifts
once each is resolved (control stopped listing it after its delivered no-receipt report, or its
route-lost report carried the guardian's stopped/reconciled final), not only when every other
long route in flight has drained. Fakes only (no subprocess, no network, no live Salad)."""

from test_campaign_salad_executor import PROFILE, WORKER, config_for
from test_salad_executor_concurrent_routes import (
    ConcurrentControl,
    GatedRunner,
    actions,
    importer,
    started,
)

from tessera_control.campaign_salad_executor import (
    ROUTE_LOST_SETTLE_SECONDS,
    ExecutorConfig,
    RouteExitedWithoutReceipt,
    SaladCampaignExecutor,
)

NO_RECEIPT = "live_check_exited_without_receipt"


class HoldingControl(ConcurrentControl):
    """Control that keeps a receiptless attempt listed as executing (as the store does until it
    resolves it); the test withdraws it. Optional route-lost reporting with per-route finals."""

    def __init__(self, *, limit=4, finals=None, route_lost=False, no_receipt_error=None):
        super().__init__(limit=limit)
        self.finals = finals if finals is not None else {}
        self.route_lost = route_lost
        self.no_receipt_error = no_receipt_error
        self.work_error = None

    def work(self):
        if self.work_error is not None:
            raise self.work_error
        return super().work()

    def record_no_receipt(self, attempt_id, route_id):
        self._c("record_no_receipt", attempt_id, route_id)
        if self.no_receipt_error is not None:
            raise self.no_receipt_error

    def guardian_final(self, route_id):
        self._c("guardian_final", route_id)
        value = self.finals.get(route_id)
        if isinstance(value, BaseException):
            raise value
        return value

    def __getattr__(self, name):
        if name == "record_route_lost" and self.__dict__.get("route_lost"):
            return lambda attempt_id, route_id, final: self._c(
                "record_route_lost", attempt_id, route_id
            )
        raise AttributeError(name)

    def withdraw(self, attempt_id):
        self.items = [e for e in self.items if e["attempt_id"] != attempt_id]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def executor_for(tmp_path, control, runner, *, routes, clock=None):
    document = config_for(tmp_path).model_dump(by_alias=True)
    document["max_concurrent_paid_routes"] = routes
    return SaladCampaignExecutor(
        ExecutorConfig.model_validate(document),
        PROFILE,
        control,
        worker_principal_id=WORKER,
        route_runner=runner,
        importer=importer,
        sleep=lambda _seconds: None,
        clock=clock or Clock(),
    )


def receiptless_with_long_route(tmp_path, control, *, routes=3, fail=(1,), long=(2,), clock=None):
    """Launch ``fail`` and ``long`` routes; end ``fail`` without a receipt; queue att_9."""
    control.items = started(fail + long)
    runner = GatedRunner()
    for n in fail:
        runner.outcome[f"route_{n}"] = RouteExitedWithoutReceipt(NO_RECEIPT)
    executor = executor_for(tmp_path, control, runner, routes=routes, clock=clock)
    executor.run_once()
    assert set(executor._in_flight) == {f"att_{n}" for n in fail + long}
    for n in fail:
        runner.finish(executor, f"route_{n}")
    control.items += started((9,))
    return executor, runner


def finish_all(executor, runner):
    for run in list(executor._in_flight.values()):
        runner.finish(executor, run.item["route_id"])
    executor.run_once()


# (a) resolved receiptless end: the waiting route starts although a long route is in flight -----


def test_hold_lifts_once_control_ends_the_receiptless_attempt(tmp_path):
    control = HoldingControl()
    executor, runner = receiptless_with_long_route(tmp_path, control)
    log = executor.run_once()
    assert ("no_receipt_reported", "") in actions(log, "att_1")
    # Still listed as executing: unresolved, the hold applies.
    assert actions(log, "att_9") == [("route_deferred", "draining_after_no_receipt")]
    control.withdraw("att_1")  # control resolved it (e.g. its unwind or route-lost decision)
    log = executor.run_once()
    assert ("concurrency_hold_released", "control_ended_attempt") in actions(log, "att_1")
    assert ("route_launched", "") in actions(log, "att_9")
    assert set(executor._in_flight) == {"att_2", "att_9"}
    finish_all(executor, runner)


def test_hold_lifts_on_the_guardians_settled_route_lost_report(tmp_path):
    clock = Clock()
    control = HoldingControl(finals={"route_1": {"status": "stopped"}}, route_lost=True)
    executor, runner = receiptless_with_long_route(tmp_path, control, clock=clock)
    log = executor.run_once()
    assert ("route_lost_held", "settling") in actions(log, "att_1")
    assert actions(log, "att_9") == [("route_deferred", "draining_after_no_receipt")]
    clock.now += ROUTE_LOST_SETTLE_SECONDS + 1
    log = executor.run_once()
    assert ("route_lost_reported", "stopped") in actions(log, "att_1")
    assert ("concurrency_hold_released", "route_lost_reported") in actions(log, "att_1")
    # att_1 is still listed executing (its frame counts) and att_2 runs: 3 of 3 admitted.
    assert ("route_launched", "") in actions(log, "att_9")
    finish_all(executor, runner)


# (b) unresolved: waiting routes still defer -----------------------------------------------------


def test_unresolved_receiptless_end_keeps_deferring(tmp_path):
    clock = Clock()
    control = HoldingControl(finals={"route_1": {"status": "running"}}, route_lost=True)
    executor, runner = receiptless_with_long_route(tmp_path, control, clock=clock)
    for _ in range(3):
        log = executor.run_once()
        clock.now += ROUTE_LOST_SETTLE_SECONDS + 1
        assert actions(log, "att_9") == [("route_deferred", "draining_after_no_receipt")]
        assert not [a for a in log if a["action"] == "concurrency_hold_released"]
    # The old bound still applies: once everything in flight drains, the hold lifts.
    runner.finish(executor, "route_2")
    log = executor.run_once()
    assert ("concurrency_hold_released", "in_flight_drained") in actions(log, "att_1")
    assert ("route_launched", "") in actions(log, "att_9")
    finish_all(executor, runner)


# (c) unreadable or unknown state keeps the hold -------------------------------------------------


def test_unreadable_guardian_keeps_the_hold(tmp_path):
    clock = Clock()
    control = HoldingControl(finals={"route_1": OSError("down")}, route_lost=True)
    executor, runner = receiptless_with_long_route(tmp_path, control, clock=clock)
    for _ in range(2):
        log = executor.run_once()
        clock.now += ROUTE_LOST_SETTLE_SECONDS + 1
        assert ("route_lost_held", "OSError") in actions(log, "att_1")
        assert actions(log, "att_9") == [("route_deferred", "draining_after_no_receipt")]
    finish_all(executor, runner)


def test_undelivered_no_receipt_report_keeps_the_hold_when_unlisted(tmp_path):
    control = HoldingControl(no_receipt_error=OSError("down"))
    executor, runner = receiptless_with_long_route(tmp_path, control)
    control.withdraw("att_1")
    log = executor.run_once()
    assert ("no_receipt_report_failed", "OSError") in actions(log, "att_1")
    assert actions(log, "att_9") == [("route_deferred", "draining_after_no_receipt")]
    assert executor._receiptless_held == {"att_1"}
    finish_all(executor, runner)


def test_unread_work_list_keeps_the_hold(tmp_path):
    control = HoldingControl()
    executor, runner = receiptless_with_long_route(tmp_path, control)
    control.withdraw("att_1")
    control.work_error = OSError("down")
    log = executor.run_once()
    assert ("work_unavailable", "OSError") in actions(log)
    assert executor._receiptless_held == {"att_1"}
    control.work_error = None
    log = executor.run_once()
    assert ("concurrency_hold_released", "control_ended_attempt") in actions(log, "att_1")
    finish_all(executor, runner)


def test_a_route_timeout_is_not_released_by_absence(tmp_path):
    from tessera_control.campaign_salad_executor import RouteTimeout

    control = HoldingControl()
    control.items = started((1, 2))
    runner = GatedRunner()
    runner.outcome["route_1"] = RouteTimeout()
    executor = executor_for(tmp_path, control, runner, routes=3)
    executor.run_once()
    runner.finish(executor, "route_1")
    control.items += started((9,))
    control.withdraw("att_1")
    log = executor.run_once()
    assert ("route_timeout", "") in actions(log, "att_1")
    # Nothing was reported to control for it: absence proves nothing, the hold stays.
    assert actions(log, "att_9") == [("route_deferred", "draining_after_no_receipt")]
    finish_all(executor, runner)


# (d) two receiptless ends: the hold lifts only after both are resolved --------------------------


def test_two_receiptless_ends_both_must_resolve(tmp_path):
    control = HoldingControl(limit=4)
    executor, runner = receiptless_with_long_route(
        tmp_path, control, routes=4, fail=(1, 2), long=(3,)
    )
    executor.run_once()
    control.withdraw("att_1")
    log = executor.run_once()
    assert ("concurrency_hold_released", "control_ended_attempt") in actions(log, "att_1")
    assert actions(log, "att_9") == [("route_deferred", "draining_after_no_receipt")]
    assert executor._receiptless_held == {"att_2"}
    control.withdraw("att_2")
    log = executor.run_once()
    assert ("concurrency_hold_released", "control_ended_attempt") in actions(log, "att_2")
    assert ("route_launched", "") in actions(log, "att_9")
    finish_all(executor, runner)


# (e) the guardian frame limit still applies after the hold lifts --------------------------------


def test_guardian_frame_limit_still_defers_after_release(tmp_path):
    control = HoldingControl(limit=3)
    executor, runner = receiptless_with_long_route(tmp_path, control)
    executor.run_once()
    control.limit = 1  # the guardian now admits one open frame: the in-flight route
    control.withdraw("att_1")
    log = executor.run_once()
    assert ("concurrency_hold_released", "control_ended_attempt") in actions(log, "att_1")
    assert actions(log, "att_9") == [("route_deferred", "guardian_frame_limit")]
    finish_all(executor, runner)


# (f) the serial executor is unchanged ----------------------------------------------------------


def test_serial_executor_has_no_hold(tmp_path):
    control = HoldingControl()
    control.items = started((1,))
    runner = GatedRunner()
    runner.outcome["route_1"] = RouteExitedWithoutReceipt(NO_RECEIPT)
    executor = executor_for(tmp_path, control, runner, routes=1)
    log = executor.run_once()
    assert ("no_receipt", NO_RECEIPT) in actions(log, "att_1")
    control.withdraw("att_1")
    control.items += started((2,))
    log = executor.run_once()
    assert ("route_launched", "") not in actions(log)  # serial: no concurrent launch notes
    assert ("mark_executing", "att_2") in control.calls
    assert not [a for a in log if a["action"] in ("route_deferred", "concurrency_hold_released")]
    assert executor._in_flight == {}
