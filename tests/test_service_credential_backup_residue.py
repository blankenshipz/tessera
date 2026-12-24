"""No key is left behind unreported: a failed backup deletion, files of an interrupted run, their
cleanup, and the one lock that keeps the receipt chain linear. Real files in a temporary directory;
no root needed."""

from __future__ import annotations

import io
import json
import multiprocessing
import os
import threading
import time

import pytest
from test_service_credentials import (  # noqa: F401
    NAME,
    SECRET,
    SENTINEL,
    SERVICE,
    run_install,
    store,
    tamper_middle,
    three_receipts,
)

from tessera_agent import service_credentials as sc
from tessera_agent.service_credentials import CredentialRefused

# ruff: noqa: F811 - ``store`` is the imported fixture
KEY, REFERENCE = "reasoning-anthropic-api-key", "reasoning-model-credential"
SECOND = b"sk-ant-SECOND-0123456789abcdef"
HEX = "0123abcd" * 2  # the shape of a temporary name's random part
OLD = b"OLD-LEFTOVER-KEY-must-never-return\n"


def leave(directory, name, content=OLD):
    path = directory / name
    path.write_bytes(content)
    os.chmod(path, 0o600)
    return path


def names(directory):
    return sorted(p.name for p in directory.iterdir())


def run_check(store):
    directory, units = store
    return sc.check(
        SERVICE, credentials_dir=directory, unit_dirs=[units], environ={}, require_root=False
    )


def run_clean(store, **over):
    options = dict(credentials_dir=store[0], owner_label="operator1", require_root=False)
    return sc.clean_residue(SERVICE, **{**options, **over})


def run_withdraw(store, **over):
    options = dict(credentials_dir=store[0], owner_label="operator1", require_root=False)
    return sc.withdraw(SERVICE, NAME, **{**options, **over})


def where(store):
    return ["--service", SERVICE, "--credentials-dir", str(store[0]), "--user-store"]


def refuse_backup_deletion(monkeypatch):
    real = os.unlink

    def unlink(path, *args, **kwargs):
        if os.fspath(path).endswith(".prev"):
            raise PermissionError("synthetic")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(sc.os, "unlink", unlink)


# -- a backup that cannot be deleted ----------------------------------------------------------


def test_install_reports_a_backup_it_could_not_delete_and_that_the_new_key_is_in(
    store, monkeypatch, capsys
):
    directory, units = store
    run_install(store)
    refuse_backup_deletion(monkeypatch)

    class Stdin:
        buffer = io.BytesIO(SECOND)

    monkeypatch.setattr(sc.sys, "stdin", Stdin)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    code = sc.main(
        ["install", *where(store), "--name", NAME, "--owner", "owner1", "--reference", "ref1",
         "--replace", "--unit-dir", str(units)]
    )  # fmt: skip
    monkeypatch.undo()
    out = capsys.readouterr()
    shown = json.loads(out.err)
    assert code == sc.EXIT_REFUSED and out.out == ""
    assert shown["refused"] == "store_unavailable" and shown["installed"] is True
    assert "NEW credential is installed" in shown["message"]
    assert shown["fingerprint"] == sc.fingerprint(SECOND)
    assert SENTINEL not in out.err and SECOND.decode() not in out.err
    # the statement is true: new key in place and receipted, the named backup holds the old key
    assert (directory / KEY).read_bytes() == SECOND + b"\n"
    assert sc.read_receipts(directory / sc.RECEIPTS_NAME)[-1]["fingerprint"] == shown["fingerprint"]
    (backup,) = shown["residue"]
    assert (directory / backup).read_bytes() == SECRET + b"\n"
    assert [r["name"] for r in run_check(store)["residue"]] == [backup]
    assert run_clean(store)["removed"] == [backup] and run_check(store)["ok"] is True


def test_install_reports_a_deletion_it_could_not_make_durable(store, monkeypatch):
    run_install(store)
    calls = []
    real = sc._fsync_directory

    def fsync(directory):
        calls.append(directory)
        if len(calls) == 2:  # the first is the new key's placement
            raise OSError("synthetic")
        real(directory)

    monkeypatch.setattr(sc, "_fsync_directory", fsync)
    with pytest.raises(CredentialRefused) as refused:
        run_install(store, secret=SECOND, replace=True)
    assert refused.value.facts["installed"] is True and refused.value.facts["residue"] == []
    assert (store[0] / KEY).read_bytes() == SECOND + b"\n"


def test_withdraw_names_the_backup_it_could_not_delete(store, monkeypatch):
    directory, _ = store
    run_install(store)
    refuse_backup_deletion(monkeypatch)
    with pytest.raises(CredentialRefused) as refused:
        run_withdraw(store)
    monkeypatch.undo()
    assert refused.value.facts["withdrawn"] is True and len(refused.value.facts["residue"]) == 2
    assert not (directory / KEY).exists()
    assert set(refused.value.facts["residue"]) <= set(names(directory))


# -- residue ----------------------------------------------------------------------------------


def test_check_reports_exact_pattern_residue_only(store, capsys):
    directory, _ = store
    run_install(store)
    assert run_check(store)["residue"] == [] and run_check(store)["ok"] is True
    leave(directory, f".{KEY}.{HEX}.tmp")
    leave(directory, f".{KEY}.{HEX}.prev")
    leave(directory, f".{REFERENCE}.{HEX}.prev")
    leave(directory, f".other-file.{HEX}.prev")
    result = run_check(store)
    assert result["ok"] is False and result["problems"] == [f"{NAME}:residue"]
    assert [(r["credential"], r["file"], r["kind"]) for r in result["residue"]] == [
        (NAME, KEY, "previous"),
        (NAME, KEY, "new"),
        (NAME, REFERENCE, "previous"),
    ]
    assert OLD.decode().strip() not in json.dumps(result)
    before = names(directory)
    assert sc.main(["residue", "list", *where(store)]) == 0
    assert len(json.loads(capsys.readouterr().out)["residue"]) == 3
    assert names(directory) == before  # neither changes anything


def test_clean_removes_exactly_the_residue_with_a_receipt_and_restores_nothing(store, tmp_path):
    directory, _ = store
    installed = run_install(store)
    gone = sorted(
        leave(directory, name).name
        for name in (f".{KEY}.{HEX}.tmp", f".{KEY}.{HEX}.prev", f".{REFERENCE}.{HEX}.prev")
    )
    kept = [
        f".other-file.{HEX}.prev",
        f".{KEY}.{HEX}.prev.txt",
        f".{KEY}.{HEX}.prev\n",
        f".{KEY}.{HEX.upper()}.prev",
        f".{KEY}.{HEX}0.prev",
        f".{KEY}.1234.prev",
        f"x.{KEY}.{HEX}.prev",
        f"{KEY}.{HEX}.prev",
        f".{KEY.replace('-', 'x')}.{HEX}.tmp",
    ]
    for name in kept:
        leave(directory, name)
    result = run_clean(store)
    assert result["ok"] is True and result["removed"] == gone and result["remaining"] == []
    receipt = result["receipt"]
    assert receipt["action"] == "residue_clean" and receipt["removed"] == gone
    assert receipt["previous_hash"] == installed["hash"] and receipt["owner_label"] == "operator1"
    assert names(directory) == sorted([KEY, REFERENCE, sc.RECEIPTS_NAME, *kept])
    assert (directory / KEY).read_bytes() == SECRET + b"\n"
    chain = directory / sc.RECEIPTS_NAME
    assert sc.verify_receipts(chain)["count"] == 2
    again = run_clean(store)  # nothing left: no receipt claims a cleanup
    assert again == {"ok": True, "removed": [], "remaining": [], "receipt": None}
    assert sc.verify_receipts(chain)["count"] == 2
    # the cleanup receipt is not mistaken for an install
    assert run_withdraw(store)["install_receipt_hash"] == installed["hash"]


def test_clean_never_follows_a_symlink_or_removes_a_directory(store, tmp_path, capsys):
    directory, _ = store
    outside = tmp_path / "outside"
    outside.write_text("keep\n")
    link, folder = f".{KEY}.{HEX}.prev", f".{KEY}.{HEX}.tmp"
    (directory / link).symlink_to(outside)
    (directory / folder).mkdir()
    code = sc.main(["residue", "clean", *where(store), "--owner-label", "operator1"])
    result = json.loads(capsys.readouterr().out)
    assert code == sc.EXIT_REFUSED and result["ok"] is False
    assert result["remaining"] == [link, folder] and result["removed"] == []
    assert outside.read_text() == "keep\n" and names(directory) == [link, folder]
    assert [r["regular_file"] for r in run_check(store)["residue"]] == [False, False]


def test_clean_repairs_a_hard_link_left_by_an_interrupted_replace(store):
    directory, _ = store
    run_install(store)
    os.link(directory / KEY, directory / f".{KEY}.{HEX}.prev")
    assert f"{NAME}:unsafe_permissions" in run_check(store)["problems"]
    run_clean(store)
    assert run_check(store)["ok"] is True
    assert (directory / KEY).read_bytes() == SECRET + b"\n"


def test_clean_refuses_a_broken_chain_an_unsafe_store_and_a_non_root_caller(store, monkeypatch):
    directory, _ = store
    tamper_middle(three_receipts(store))
    left = leave(directory, f".{KEY}.{HEX}.prev")
    with pytest.raises(CredentialRefused) as refused:
        run_clean(store)
    assert "archive-broken" in str(refused.value) and left.exists()
    os.chmod(directory, 0o777)
    with pytest.raises(CredentialRefused) as refused:
        run_clean(store)
    assert refused.value.code == "unsafe_permissions" and left.exists()
    monkeypatch.setattr(sc.os, "geteuid", lambda: 1000)
    with pytest.raises(CredentialRefused) as refused:
        run_clean(store, require_root=True)
    assert "needs root" in str(refused.value) and left.exists()


@pytest.mark.parametrize("present", [True, False])
def test_withdraw_is_not_clean_while_an_earlier_file_remains(store, present):
    directory, _ = store
    if present:
        run_install(store)
    left = leave(directory, f".{KEY}.{HEX}.prev")
    with pytest.raises(CredentialRefused) as refused:
        run_withdraw(store)
    assert refused.value.facts == {"withdrawn": present, "residue": [left.name]}
    assert ("was withdrawn" in str(refused.value)) is present
    receipt = sc.read_receipts(directory / sc.RECEIPTS_NAME)[-1]
    assert receipt["outcome"] == ("removed" if present else "already_absent")
    assert receipt["earlier_residue"] == [left.name]
    assert left.read_bytes() == OLD and not (directory / KEY).exists()  # reported, not touched
    run_clean(store)
    receipt = run_withdraw(store)
    assert receipt["outcome"] == "already_absent" and receipt["earlier_residue"] == []


# -- the lock ---------------------------------------------------------------------------------


def in_threads(*calls):
    errors = []

    def guarded(call):
        try:
            call()
        except Exception as error:  # noqa: BLE001 - reported by the assertion below
            errors.append(error)

    threads = [threading.Thread(target=guarded, args=(call,), daemon=True) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not any(thread.is_alive() for thread in threads), "deadlock"
    assert errors == []


def slow_verify(monkeypatch):
    """Widen the window between verifying the chain and appending to it."""
    real = sc.verify_receipts

    def verify(path):
        state = real(path)
        time.sleep(0.02)
        return state

    monkeypatch.setattr(sc, "verify_receipts", verify)


def test_concurrent_operations_keep_one_chain_and_leave_no_file(store, monkeypatch):
    directory, _ = store
    slow_verify(monkeypatch)
    installs = [lambda: run_install(store, replace=True)] * 5
    in_threads(*installs, *[lambda: run_withdraw(store)] * 3)
    monkeypatch.undo()
    state = sc.verify_receipts(directory / sc.RECEIPTS_NAME)
    assert state["ok"] is True and state["count"] == 8
    assert [n for n in names(directory) if n.startswith(".")] == []


def test_stores_sharing_one_outside_chain_exclude_each_other(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    chain = shared / "chain.jsonl"
    stores = []
    for name in ("a-store", "z-store"):  # one sorts before the chain's directory, one after
        directory, units = tmp_path / name, tmp_path / f"{name}-units"
        directory.mkdir(mode=0o755)
        units.mkdir()
        stores.append((directory, units))
    slow_verify(monkeypatch)
    in_threads(
        *[
            lambda s=s: run_install(s, replace=True, receipts_path=chain)
            for s in stores
            for _ in range(3)
        ]
    )
    monkeypatch.undo()
    assert sc.verify_receipts(chain)["ok"] is True and sc.verify_receipts(chain)["count"] == 6
    assert names(shared) == ["chain.jsonl"]


def _install_in_a_process(directory, units, barrier):
    barrier.wait(60)
    for _ in range(5):
        run_install((directory, units), replace=True)


def test_concurrent_processes_keep_one_chain(store):
    directory, units = store
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(3)
    workers = [
        context.Process(target=_install_in_a_process, args=(directory, units, barrier))
        for _ in range(3)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(90)
    assert [worker.exitcode for worker in workers] == [0, 0, 0]
    state = sc.verify_receipts(directory / sc.RECEIPTS_NAME)
    assert state["ok"] is True and state["count"] == 15


class Secret(io.BytesIO):
    """Standard input that says when it is read: the checks before the lock are over by then."""

    def __init__(self, on_read):
        super().__init__(SECOND)
        self.on_read = on_read

    def read(self, *args):
        self.on_read()
        return super().read(*args)


def install_from(store, stream, **over):
    directory, units = store
    options = dict(
        credentials_dir=directory,
        unit_dirs=[units],
        environ={},
        owner_label="owner1",
        reference_label="ref1",
        require_root=False,
    )
    return sc.install(SERVICE, NAME, stream, **{**options, **over})


def overlap(store, monkeypatch, step, file, first, **over):
    """Run ``first``, stop it just before ``os.<step>`` acts on ``file`` (which then has two
    links), and start a second install, whose read of the secret lets the first one go on."""
    target = store[0] / file
    stopped, resume = threading.Event(), threading.Event()
    real = getattr(os, step)

    def pause(*args, **kwargs):
        if os.fspath(args[-1]) == str(target) and not stopped.is_set():
            assert target.stat().st_nlink == 2
            stopped.set()
            assert resume.wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(sc.os, step, pause)

    def second():
        assert stopped.wait(30)
        try:
            install_from(store, Secret(resume.set), **over)
        finally:
            resume.set()

    in_threads(first, second)
    monkeypatch.undo()
    assert run_check(store)["ok"] is True
    assert (store[0] / KEY).read_bytes() == SECOND + b"\n"
    assert sc.verify_receipts(store[0] / sc.RECEIPTS_NAME)["count"] == 3


def test_an_install_waits_for_a_replace_that_is_halfway(store, monkeypatch):
    run_install(store)
    overlap(
        store, monkeypatch, "replace", KEY, lambda: run_install(store, replace=True), replace=True
    )


@pytest.mark.parametrize("file", [KEY, REFERENCE])
@pytest.mark.parametrize("replace", [True, False])
def test_an_install_waits_for_a_withdraw_that_is_halfway(store, monkeypatch, file, replace):
    run_install(store)
    overlap(store, monkeypatch, "unlink", file, lambda: run_withdraw(store), replace=replace)


def test_a_lasting_second_link_is_still_refused_under_the_lock(store):
    directory, _ = store
    run_install(store)
    os.link(directory / KEY, directory / "elsewhere")
    for replace, code in ((True, "unsafe_permissions"), (False, "exists")):
        with pytest.raises(CredentialRefused) as refused:
            run_install(store, secret=SECOND, replace=replace)
        assert refused.value.code == code
    assert (directory / KEY).read_bytes() == SECRET + b"\n"


def test_a_stable_refusal_comes_before_the_secret_is_read(store, tmp_path):
    directory, _ = store
    reads = []
    run_install(store)
    with pytest.raises(CredentialRefused) as refused:
        install_from(store, Secret(lambda: reads.append(1)))
    assert refused.value.code == "exists"
    (directory / KEY).unlink()
    (directory / KEY).symlink_to(tmp_path / "outside")
    with pytest.raises(CredentialRefused) as refused:
        install_from(store, Secret(lambda: reads.append(1)), replace=True)
    assert refused.value.code == "unsafe_permissions" and reads == []


@pytest.mark.parametrize("lasting", [False, True])
def test_a_file_that_cannot_be_inspected_is_decided_under_the_lock(store, monkeypatch, lasting):
    directory, _ = store
    run_install(store)
    real, read = os.lstat, []

    def lstat(path, *args, **kwargs):
        if os.fspath(path) == str(directory / KEY) and (lasting or not read):
            raise PermissionError("synthetic")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(sc.os, "lstat", lstat)
    stream = Secret(lambda: read.append(1))
    if lasting:
        with pytest.raises(CredentialRefused) as refused:
            install_from(store, stream, replace=True)
        assert refused.value.code == "store_unavailable"
    else:
        install_from(store, stream, replace=True)
    monkeypatch.undo()
    assert read == [1]
    assert (directory / KEY).read_bytes() == (SECRET if lasting else SECOND) + b"\n"


def test_clean_waits_for_a_run_in_progress_and_spares_its_files(store, monkeypatch):
    run_install(store)
    placed, resume = threading.Event(), threading.Event()
    real = sc._append_receipt
    results = []

    def append(path, record):
        if "installed_path" in record:
            placed.set()
            assert resume.wait(30)
        return real(path, record)

    monkeypatch.setattr(sc, "_append_receipt", append)

    def clean():
        assert placed.wait(30)
        threading.Timer(0.2, resume.set).start()
        results.append(run_clean(store))

    in_threads(lambda: run_install(store, secret=SECOND, replace=True), clean)
    assert results[0]["removed"] == []  # it ran after the install had deleted its own backup


def test_archive_broken_holds_the_lock_and_a_second_run_finds_an_intact_chain(store, monkeypatch):
    path = three_receipts(store)
    tamper_middle(path)
    slow_verify(monkeypatch)
    outcomes = []

    def archive():
        try:
            outcomes.append(sc.archive_broken_receipts(path)["event"])
        except CredentialRefused as refused:
            outcomes.append(refused.code)

    in_threads(archive, archive)
    assert sorted(outcomes) == ["chain_restarted", "receipts_intact"]
    assert len([n for n in names(store[0]) if ".broken-" in n]) == 1


def test_the_lock_is_private_reused_after_a_crash_and_never_a_symlink(store, tmp_path, monkeypatch):
    directory, _ = store
    lock = directory / f".{sc.RECEIPTS_NAME}.lock"
    modes = []
    real = sc._append_receipt

    def append(*args):
        modes.append(lock.stat().st_mode & 0o777)
        return real(*args)

    monkeypatch.setattr(sc, "_append_receipt", append)
    leave(directory, lock.name, b"")  # a killed run left it
    run_install(store)
    assert modes == [0o600] and not lock.exists()
    outside = tmp_path / "outside"
    lock.symlink_to(outside)
    with pytest.raises(CredentialRefused) as refused:
        run_install(store, secret=SECOND, replace=True)
    assert refused.value.code == "store_unavailable" and not outside.exists()
    assert (directory / KEY).read_bytes() == SECRET + b"\n"
