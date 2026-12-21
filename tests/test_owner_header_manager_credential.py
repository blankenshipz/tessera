"""The owner header accepts a systemd LoadCredential= file only where systemd puts it.

``tessera agent renew-host`` runs under ``tessera-renew-agents.service`` as the ``tessera`` user
with ``--owner-header %d/owner-header``; systemd places that file root-owned 0400/0440 inside a
root-owned ``$CREDENTIALS_DIRECTORY``. ``read_owner_header`` must accept exactly that shape (the
same rule as ``tessera_agent.remote_reasoning_store``) plus the caller's own private file, and
nothing wider.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from tessera_control import agent_research_review as review

HEADER = "Authorization: Bearer secret\n"
REAL_FSTAT = os.fstat
REAL_LSTAT = os.lstat


def _fake(real, mode, uid, gid=0, links=1):
    fields = list(real)
    fields[0] = stat.S_IFMT(real.st_mode) | mode
    fields[3] = links
    fields[4] = uid
    fields[5] = gid
    return os.stat_result(fields)


@pytest.fixture
def creds(tmp_path, monkeypatch):
    directory = tmp_path / "credentials"
    directory.mkdir(mode=0o700)
    header = directory / "owner-header"
    header.write_text(HEADER)
    header.chmod(0o400)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(directory))
    return directory, header


def _present(monkeypatch, *, file_mode, file_uid, file_gid=0, links=1, dir_mode=0o500, dir_uid=0):
    monkeypatch.setattr(
        review, "_fstat", lambda fd: _fake(REAL_FSTAT(fd), file_mode, file_uid, file_gid, links)
    )
    monkeypatch.setattr(
        review, "_lstat", lambda path: _fake(REAL_LSTAT(path), dir_mode, dir_uid, 0)
    )


def test_the_callers_own_private_file_is_accepted(tmp_path, monkeypatch):
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    header = tmp_path / "owner.header"
    header.write_text(HEADER)
    for mode in (0o600, 0o400):
        header.chmod(mode)
        assert review.read_owner_header(header) == "Bearer secret"


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620, 0o644, 0o660])
def test_the_callers_own_file_must_be_private(tmp_path, monkeypatch, mode):
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    header = tmp_path / "owner.header"
    header.write_text(HEADER)
    header.chmod(mode)
    with pytest.raises(review.ReviewError, match="private regular file"):
        review.read_owner_header(header)


@pytest.mark.parametrize("mode", [0o400, 0o440])
def test_a_root_owned_manager_credential_inside_the_directory_is_accepted(creds, monkeypatch, mode):
    _, header = creds
    _present(monkeypatch, file_mode=mode, file_uid=0)
    assert review.read_owner_header(header) == "Bearer secret"
    # The literal ``%d/owner-header`` form the unit passes.
    assert review.read_owner_header(str(header)) == "Bearer secret"


def test_the_service_group_may_own_a_0440_manager_credential(creds, monkeypatch):
    _, header = creds
    _present(monkeypatch, file_mode=0o440, file_uid=0, file_gid=os.getegid())
    assert review.read_owner_header(header) == "Bearer secret"


@pytest.mark.parametrize(
    ("file_mode", "file_uid", "file_gid", "links"),
    [
        (0o444, 0, 0, 1),  # world-readable
        (0o404, 0, 0, 1),
        (0o600, 0, 0, 1),  # root-owned but writable: not what a manager produces
        (0o640, 0, 0, 1),
        (0o660, 0, 0, 1),  # group-writable
        (0o4440, 0, 0, 1),  # setuid bit
        (0o440, 0, 100, 1),  # a foreign group (e.g. ``users``) could read it
        (0o440, 0, 0, 2),  # a hard link to somewhere else
        (0o400, 12345, 0, 1),  # a stranger's file
    ],
)
def test_unsafe_files_inside_the_directory_are_refused(
    creds, monkeypatch, file_mode, file_uid, file_gid, links
):
    _, header = creds
    _present(monkeypatch, file_mode=file_mode, file_uid=file_uid, file_gid=file_gid, links=links)
    with pytest.raises(review.ReviewError, match="private regular file"):
        review.read_owner_header(header)


@pytest.mark.parametrize(
    ("dir_mode", "dir_uid"),
    [(0o755, 0), (0o770, 0), (0o705, 0), (0o500, 12345)],
)
def test_an_unsafe_credentials_directory_is_refused(creds, monkeypatch, dir_mode, dir_uid):
    _, header = creds
    _present(monkeypatch, file_mode=0o400, file_uid=0, dir_mode=dir_mode, dir_uid=dir_uid)
    with pytest.raises(review.ReviewError, match="private regular file"):
        review.read_owner_header(header)


def test_a_root_owned_file_outside_the_credentials_directory_is_refused(
    creds, tmp_path, monkeypatch
):
    elsewhere = tmp_path / "owner.header"
    elsewhere.write_text(HEADER)
    elsewhere.chmod(0o400)
    _present(monkeypatch, file_mode=0o400, file_uid=0)
    with pytest.raises(review.ReviewError, match="private regular file"):
        review.read_owner_header(elsewhere)
    # Nested below the directory is not "directly inside" it either.
    directory, _ = creds
    nested = directory / "sub"
    nested.mkdir()
    (nested / "owner-header").write_text(HEADER)
    with pytest.raises(review.ReviewError, match="private regular file"):
        review.read_owner_header(nested / "owner-header")


@pytest.mark.parametrize("value", [None, "", "relative/credentials"])
def test_a_root_owned_file_needs_an_absolute_credentials_directory(creds, monkeypatch, value):
    _, header = creds
    if value is None:
        monkeypatch.delenv("CREDENTIALS_DIRECTORY")
    else:
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", value)
    _present(monkeypatch, file_mode=0o400, file_uid=0)
    with pytest.raises(review.ReviewError, match="private regular file"):
        review.read_owner_header(header)


def test_a_symlink_inside_the_directory_is_refused(creds, monkeypatch):
    directory, header = creds
    link = directory / "linked-header"
    link.symlink_to(header)
    _present(monkeypatch, file_mode=0o400, file_uid=0)
    with pytest.raises(review.ReviewError, match="unreadable"):
        review.read_owner_header(link)


def test_the_renew_unit_passes_the_manager_credential_path():
    unit = (
        Path(__file__).resolve().parents[1] / "deploy/systemd/tessera-renew-agents.service"
    ).read_text()
    assert "LoadCredential=owner-header:" in unit
    assert "--owner-header %d/owner-header" in unit
    assert "User=tessera" in unit
