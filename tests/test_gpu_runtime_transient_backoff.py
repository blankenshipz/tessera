"""ADR 0317: the runtime backs off a transient custody failure of an input read or output chunk.

One ``_Backoff`` per pull and per upload_outputs call: exponential pauses with jitter, inside
TRANSIENT_BUDGET_SECONDS from the first transient failure and a margin before the run (input) or
custody (output) deadline, and count-capped so the retries stay inside the guardian's request
bounds, which charge a refused call too. A definite refusal or a verification mismatch is never
retried; the periodic checkpoint upload gets no backoff. Fake clock and fakes only: no network.
"""

import pytest

pytest.importorskip("cryptography")
from test_gpu_runtime_custody_retry import Reply, _custody
from test_gpu_runtime_v1 import rt
from test_salad_input_path import InputCustody, small_chunks, snapshot_of  # noqa: F401

from tessera_control.salad_safety_service import INPUT_REQUEST_SLACK, OUTPUT_REQUEST_SLACK

START = 1000.0


@pytest.fixture
def clock(monkeypatch):
    """A fake monotonic clock that only the custody pauses advance; returns (now, sleeps)."""
    now, sleeps = [START], []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(rt, "MONOTONIC", lambda: now[0])
    monkeypatch.setattr(rt, "CUSTODY_SLEEP", sleep)
    monkeypatch.setattr(rt, "CUSTODY_JITTER", lambda: 1.0)  # pause = the full base
    return now, sleeps


def busy(status=503):
    failure = rt.Failure("custody")
    failure.transient, failure.status = True, status
    return failure


def refused_connect():
    failure = rt.Failure("custody")
    failure.transient = failure.unsent = True
    return failure


def timed_out():
    failure = rt.Failure("custody")
    failure.transient = True
    return failure


def refusal(status=401):
    failure = rt.Failure("custody")
    failure.status = status
    return failure


def _pauses(*exponents):
    return [min(rt.CUSTODY_KEYED_PAUSE_CAP, rt.CUSTODY_KEYED_PAUSE_BASE * 2**n) for n in exponents]


# ------------------------------------------------------------------ guardian bounds


def test_the_count_caps_stay_inside_the_guardian_request_slacks():
    # Input: every request is charged, refused or not; quick and backed-off retries together.
    assert rt.INPUT_RETRY_BUDGET + rt.INPUT_BACKOFF_TRIES < INPUT_REQUEST_SLACK
    # Output: a 429/503 on a chunk is charged to output_requests before the provider read
    # (test_salad_input_fetch_transient). A failed run makes two upload_outputs calls, each with
    # its own spare and backoff, after the plan read and its retries.
    worst = 2 * (rt.UPLOAD_RETRY_BUDGET + rt.UPLOAD_BACKOFF_TRIES) + rt.CUSTODY_POST_ATTEMPTS
    assert worst <= OUTPUT_REQUEST_SLACK


def test_a_custody_reply_carries_its_status_so_a_busy_one_is_backed_off(monkeypatch):
    custody, _, _ = _custody(monkeypatch, [Reply(503, b"busy")])
    with pytest.raises(rt.Failure) as caught:
        custody.put_chunk("log.txt", 3, "a" * 64, 0, b"abc")
    assert caught.value.status == 503 and rt._busy(caught.value)
    custody, _, _ = _custody(monkeypatch, [Reply(502, b"gateway")])
    with pytest.raises(rt.Failure) as caught:
        custody.put_chunk("log.txt", 3, "a" * 64, 0, b"abc")
    assert caught.value.transient and not rt._busy(caught.value)  # may have landed
    custody, _, _ = _custody(monkeypatch, [ConnectionRefusedError()])
    with pytest.raises(rt.Failure) as caught:
        custody.input_request({"request": "manifest"})
    assert caught.value.unsent and rt._busy(caught.value)


# --------------------------------------------------------------------------- input


class ScriptedInput(InputCustody):
    """InputCustody whose first calls raise the scripted failures (None: answer normally)."""

    def __init__(self, snap, script):
        super().__init__([], snap)
        self.script = list(script)

    def input_request(self, body):
        step = self.script.pop(0) if self.script else None
        if step is not None:
            self.input_calls.append(body.get("seq", "manifest"))
            raise step
        return super().input_request(body)


def pull(tmp_path, custody, deadline, snap):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    expected = {"digest": snap["digest"], "max_bytes": 10_000}
    return rt.fetch_input(custody, expected, str(work), deadline)


def test_input_503_is_backed_off_then_the_pull_completes(tmp_path, clock):
    now, sleeps = clock
    snap = snapshot_of()
    custody = ScriptedInput(snap, [busy(), busy(429), busy()])
    pull(tmp_path, custody, START + 600, snap)
    assert custody.input_calls[:4] == ["manifest"] * 4
    assert sleeps == _pauses(0, 1, 2)  # backed off from the first busy reply, no quick retry


def test_input_backoff_resets_after_a_success(tmp_path, clock):
    _, sleeps = clock
    snap = snapshot_of()
    custody = ScriptedInput(snap, [busy(), busy(), None, busy()])
    pull(tmp_path, custody, START + 600, snap)
    assert sleeps == _pauses(0, 1, 0)


def test_input_backoff_is_count_capped_per_pull(tmp_path, clock):
    snap = snapshot_of()
    custody = ScriptedInput(snap, [busy()] * 99)
    with pytest.raises(rt.Failure) as caught:
        pull(tmp_path, custody, START + 3600, snap)
    assert caught.value.code == "input_fetch"
    assert custody.input_calls == ["manifest"] * (1 + rt.INPUT_BACKOFF_TRIES)
    assert not (tmp_path / "work" / "input").exists()


def test_input_backoff_ends_at_its_budget(tmp_path, clock, monkeypatch):
    now, sleeps = clock
    monkeypatch.setattr(rt, "INPUT_BACKOFF_TRIES", 999)
    snap = snapshot_of()
    custody = ScriptedInput(snap, [busy()] * 999)
    with pytest.raises(rt.Failure) as caught:
        pull(tmp_path, custody, START + 3600, snap)
    assert caught.value.code == "input_fetch"
    assert now[0] <= START + rt.TRANSIENT_BUDGET_SECONDS
    assert now[0] + rt.CUSTODY_KEYED_PAUSE_CAP >= START + rt.TRANSIENT_BUDGET_SECONDS


def test_input_backoff_keeps_the_claim_margin_before_the_deadline(tmp_path, clock):
    now, sleeps = clock
    snap = snapshot_of()
    deadline = START + rt.MIN_CLAIM_SECONDS + 40
    custody = ScriptedInput(snap, [busy()] * 99)
    with pytest.raises(rt.Failure) as caught:
        pull(tmp_path, custody, deadline, snap)
    assert caught.value.code == "input_fetch"
    # 1 + 2 + 4 + 8 * 4 = 39 s; the next 8 s pause would pass deadline - MIN_CLAIM_SECONDS.
    assert sleeps == _pauses(0, 1, 2, 3, 4, 5, 6) and now[0] == START + 39
    assert now[0] <= deadline - rt.MIN_CLAIM_SECONDS


def test_input_quick_retries_come_first_for_a_timeout(tmp_path, clock):
    _, sleeps = clock
    snap = snapshot_of()
    custody = ScriptedInput(snap, [timed_out()] * 4)
    pull(tmp_path, custody, START + 600, snap)
    # Two quick retries (the per-range bound), then the backoff takes over.
    assert sleeps == [rt.CUSTODY_CHUNK_RETRY_PAUSE] * 2 + _pauses(0, 1)


@pytest.mark.parametrize("status", [400, 401, 403, None])
def test_a_definite_input_refusal_is_never_retried(tmp_path, clock, status):
    _, sleeps = clock
    snap = snapshot_of()
    custody = ScriptedInput(snap, [refusal(status)])
    with pytest.raises(rt.Failure) as caught:
        pull(tmp_path, custody, START + 600, snap)
    assert caught.value.code == "input_fetch"
    assert custody.input_calls == ["manifest"] and sleeps == []


def test_an_input_digest_mismatch_is_never_retried(tmp_path, clock):
    _, sleeps = clock
    snap, other = snapshot_of(), snapshot_of({"o.txt": b"other"})
    custody = ScriptedInput(other, [busy()])  # a busy reply, then a different snapshot
    with pytest.raises(rt.Failure) as caught:
        pull(tmp_path, custody, START + 600, snap)
    assert caught.value.code == "input_digest"
    assert custody.input_calls == ["manifest"] * 2 and sleeps == _pauses(0)


# -------------------------------------------------------------------------- output


class Chunks:
    """Chunk custody whose first calls raise the scripted failures (None: store the chunk)."""

    def __init__(self, script, deadline=START + 600):
        self.script = list(script)
        self.calls = []
        self.deadline = deadline

    def put_chunk(self, name, size, digest, seq, data):
        self.calls.append((name, seq))
        step = self.script.pop(0) if self.script else None
        if step is not None:
            raise step
        return True, True


def staged(tmp_path, *names):
    rows = []
    for name in names:
        path = tmp_path / name
        path.write_bytes(b"abc")
        rows.append((name, str(path), 3, "a" * 64))
    return rows


def put(custody, row, spare=rt.UPLOAD_RETRY_BUDGET, backoff=None):
    return rt._put_file(custody, *row, spare, backoff)


def test_output_503_is_backed_off_without_spending_the_spare(tmp_path, clock):
    _, sleeps = clock
    custody = Chunks([busy(), busy(429), busy()])
    backoff = rt._Backoff(custody.deadline, rt.UPLOAD_BACKOFF_MARGIN_SECONDS, 6)
    row = staged(tmp_path, "out.bin")[0]
    assert put(custody, row, backoff=backoff) == (rt.UPLOAD_RETRY_BUDGET, True)
    assert len(custody.calls) == 4 and sleeps == _pauses(0, 1, 2) and backoff.tries == 3


def test_output_503_is_count_capped_per_upload_outputs_call(tmp_path, clock):
    _, sleeps = clock
    custody = Chunks([busy()] * 99, deadline=START + 3600)
    with pytest.raises(rt.Failure):
        rt.upload_outputs(custody, staged(tmp_path, "a.bin", "b.bin"))
    assert len(custody.calls) == 1 + rt.UPLOAD_BACKOFF_TRIES


def test_the_output_backoff_is_shared_across_the_files_of_one_call(tmp_path, clock):
    _, sleeps = clock
    tries = rt.UPLOAD_BACKOFF_TRIES
    custody = Chunks([busy()] * (tries - 1) + [None] + [busy()] * 99, deadline=START + 3600)
    with pytest.raises(rt.Failure):
        rt.upload_outputs(custody, staged(tmp_path, "a.bin", "b.bin"))
    assert [name for name, _ in custody.calls].count("b.bin") == 2  # one try was left


def test_a_refused_connect_is_bounded_by_time_only(tmp_path, clock):
    now, sleeps = clock
    custody = Chunks([refused_connect()] * 99, deadline=START + 60)
    with pytest.raises(rt.Failure):
        rt.upload_outputs(custody, staged(tmp_path, "out.bin"))
    assert len(custody.calls) - 1 > rt.UPLOAD_BACKOFF_TRIES  # not counted: never reached custody
    # It stops a pause short of custody.deadline - UPLOAD_BACKOFF_MARGIN_SECONDS.
    end = custody.deadline - rt.UPLOAD_BACKOFF_MARGIN_SECONDS
    assert end - rt.CUSTODY_KEYED_PAUSE_CAP <= now[0] <= end


def test_output_backoff_keeps_the_report_margin_before_the_custody_deadline(tmp_path, clock):
    now, sleeps = clock
    custody = Chunks([busy()] * 99, deadline=START + 20)
    with pytest.raises(rt.Failure):
        rt.upload_outputs(custody, staged(tmp_path, "out.bin"))
    # end = deadline - 10 = START + 10: 1 + 2 + 4 = 7 s, and the next 8 s pause does not fit.
    assert sleeps == _pauses(0, 1, 2) and now[0] == START + 7


def test_a_timeout_on_a_chunk_still_spends_the_spare(tmp_path, clock):
    _, sleeps = clock
    custody = Chunks([timed_out(), busy(502)])
    backoff = rt._Backoff(custody.deadline, rt.UPLOAD_BACKOFF_MARGIN_SECONDS, 6)
    row = staged(tmp_path, "out.bin")[0]
    assert put(custody, row, backoff=backoff) == (rt.UPLOAD_RETRY_BUDGET - 2, True)
    assert sleeps == [rt.CUSTODY_CHUNK_RETRY_PAUSE] * 2 and backoff.tries == 6


def test_output_backoff_resets_after_a_success(tmp_path, clock):
    _, sleeps = clock
    custody = Chunks([busy(), busy(), None, busy()])
    rt.upload_outputs(custody, staged(tmp_path, "a.bin", "b.bin"))
    assert sleeps == _pauses(0, 1, 0)


@pytest.mark.parametrize("status", [400, 401, 403, None])
def test_a_definite_output_refusal_is_never_retried(tmp_path, clock, status):
    _, sleeps = clock
    custody = Chunks([refusal(status)])
    with pytest.raises(rt.Failure):
        rt.upload_outputs(custody, staged(tmp_path, "out.bin"))
    assert len(custody.calls) == 1 and sleeps == []


def test_the_checkpoint_upload_gets_no_backoff(tmp_path, clock):
    _, sleeps = clock
    for failure in (busy(), refused_connect(), timed_out()):
        custody = Chunks([failure])
        with pytest.raises(rt.Failure):
            put(custody, staged(tmp_path, rt.CHECKPOINT_NAME)[0], spare=0)
        assert len(custody.calls) == 1
    assert sleeps == []
