"""ADR 0257: no Tessera cap ends a 3600 s segment near 3300 s.

Two hour-budget Salad runs ended about 3300 s after their route started (about 3090 s of
provider running). This pins every cap Tessera puts on such a segment, from its own code,
and checks that the earliest one lies at least five minutes past that point and is sized
from the segment budget: the entry's SIGTERM (the runtime's soft deadline), the guardian's
billed running window, and the execution lease's hard expiry (pinned in
test_salad_route_ended_promptly)."""

import importlib.util
import signal
import subprocess
from pathlib import Path

from tessera_control.remote_execution_models import SALAD_PROVISIONING_ALLOWANCE_SECONDS
from tessera_control.salad_workload_contract import RESERVED_UPLOAD_GRACE_SECONDS

ROOT = Path(__file__).resolve().parent.parent
SEGMENT = 3600  # workload_seconds of the incidents' stage
OBSERVED_END_RUNNING = 3100  # both incidents: about 3083-3097 s after first running
MARGIN = 300


def _runtime():
    spec = importlib.util.spec_from_file_location(
        "gpu_runtime_v1_caps", ROOT / "workloads/gpu_runtime_v1/runtime.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _Proc:
    """An entry that runs until signalled; each wait advances the fake clock."""

    pid = 4242
    returncode = None

    def __init__(self, clock):
        self.clock = clock
        self.signals = []

    def wait(self, timeout):
        if self.signals:
            self.returncode = -signal.SIGTERM
            return self.returncode
        self.clock.now += timeout
        raise subprocess.TimeoutExpired("entry", timeout)


class _Supervisor:
    terminated = False

    def attach(self, stream):
        pass

    def tick(self):
        pass

    def finish(self):
        pass


def test_the_entry_is_told_its_deadlines_and_signalled_only_at_the_segment_budget(monkeypatch):
    rt = _runtime()
    clock = _Clock()
    monkeypatch.setattr(rt, "MONOTONIC", clock)
    monkeypatch.setattr(rt.time, "monotonic", clock)
    seen = {}
    proc = _Proc(clock)

    def runner(argv, **kwargs):
        seen["env"] = kwargs["env"]
        return proc

    def signal_group(p, signum):
        p.signals.append((clock.now, signum))

    monkeypatch.setattr(rt, "_signal_group", signal_group)
    pre_entry = 60  # fetch + install before the entry starts
    deadline = clock.now + SEGMENT - pre_entry  # main(): runtime start + max_seconds
    supervisor = _Supervisor()
    started = clock.now
    try:
        rt.run_entry("entry.py", "/w", "site", "/o", deadline, runner=runner, supervisor=supervisor)
    except rt.Failure as error:
        assert str(error) == "entry_timeout"
    soft = int(seen["env"][rt.SOFT_DEADLINE_ENV])
    hard = int(seen["env"][rt.HARD_DEADLINE_ENV])
    assert hard == SEGMENT - pre_entry
    assert soft == hard - rt.ENTRY_TERM_GRACE_SECONDS
    sigterm_at, signum = proc.signals[0]
    assert signum == signal.SIGTERM
    assert sigterm_at - started >= soft
    # The entry's own SIGTERM, counted from the runtime start, is the segment budget less 20 s.
    assert pre_entry + soft == SEGMENT - rt.ENTRY_TERM_GRACE_SECONDS
    assert pre_entry + soft >= OBSERVED_END_RUNNING + MARGIN - 20  # 3580 vs ~3100


def test_the_guardian_and_lease_caps_are_sized_from_the_segment_budget_plus_upload_time():
    from tessera_control.salad_safety_service import SaladSafetyService

    class _Execution:
        argv_binding = "workload_v1"

    window = SaladSafetyService._running_window(_Execution, {"max_seconds": SEGMENT}, 6900)
    assert window == SEGMENT + RESERVED_UPLOAD_GRACE_SECONDS  # 3720 s after first running
    assert window >= OBSERVED_END_RUNNING + MARGIN
    # The runtime's upload grace sits inside the guardian's billed one.
    assert _runtime().UPLOAD_GRACE_SECONDS < RESERVED_UPLOAD_GRACE_SECONDS
    # The lease's task deadline: issue + duration + provisioning allowance (5100 s), past
    # first running (incident A: ~275 s after issue) + the guardian window.
    assert SEGMENT + SALAD_PROVISIONING_ALLOWANCE_SECONDS >= 275 + window
