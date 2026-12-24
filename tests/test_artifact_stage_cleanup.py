"""A failed filesystem stage leaves no ``.stage-*`` file and raises the original error."""

from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path

import pytest

from tessera_control.project_artifacts import FilesystemProjectArtifactBackend

CONTENT = b"durable bytes"
DIGEST = hashlib.sha256(CONTENT).hexdigest()


@pytest.fixture
def backend(tmp_path: Path) -> FilesystemProjectArtifactBackend:
    return FilesystemProjectArtifactBackend(tmp_path / "store")


def _stage(backend: FilesystemProjectArtifactBackend):
    return backend.stage("tenant", "project", "artifact", DIGEST, CONTENT)


def _stages(backend: FilesystemProjectArtifactBackend) -> list[Path]:
    return list(backend.root.rglob(".stage-*"))


def _raise(error: BaseException):
    def failing(*args, **kwargs):
        raise error

    return failing


def _partial_write():
    real, calls = os.write, []

    def write(descriptor, data):
        calls.append(descriptor)
        if len(calls) > 1:
            raise OSError(errno.ENOSPC, "full")
        return real(descriptor, data[:3])

    return write


@pytest.mark.parametrize(
    ("name", "replacement", "expected"),
    [
        ("write", lambda: _raise(OSError(errno.ENOSPC, "full")), OSError),
        ("write", _partial_write, OSError),
        ("write", lambda: lambda descriptor, data: 0, OSError),
        ("write", lambda: _raise(KeyboardInterrupt()), KeyboardInterrupt),
        ("fsync", lambda: _raise(OSError(errno.EIO, "io")), OSError),
    ],
    ids=["write", "partial-write", "zero-write", "interrupt", "fsync"],
)
def test_a_failed_write_removes_the_stage_and_closes_it(
    backend, monkeypatch, name, replacement, expected
):
    closed: list[int] = []
    real_close = os.close

    def close(descriptor):
        closed.append(descriptor)
        real_close(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, name, replacement())
        patch.setattr(os, "close", close)
        with pytest.raises(expected):
            _stage(backend)
    assert len(closed) == 1
    assert _stages(backend) == []
    # The identity is not poisoned: the same stage then succeeds.
    placement = backend.commit(_stage(backend))
    assert backend.read("tenant", "project", "artifact", placement) == CONTENT
    assert _stages(backend) == []


def _failing_close():
    real = os.close

    def close(descriptor):
        real(descriptor)
        raise OSError(errno.EIO, "close failed")

    return close


def test_a_failed_close_removes_the_stage(backend, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(os, "close", _failing_close())
        with pytest.raises(OSError, match="close failed"):
            _stage(backend)
    assert _stages(backend) == []


def test_cleanup_errors_do_not_mask_the_write_error(backend, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(os, "write", _raise(OSError(errno.ENOSPC, "original")))
        patch.setattr(os, "close", _failing_close())
        patch.setattr(Path, "unlink", _raise(PermissionError(errno.EACCES, "unlink failed")))
        with pytest.raises(OSError, match="original") as raised:
            _stage(backend)
    assert raised.value.errno == errno.ENOSPC


def test_a_successful_stage_is_kept_for_its_commit(backend):
    stage = _stage(backend)
    assert [path.name for path in _stages(backend)] == [stage.token]
    backend.commit(stage)
    assert _stages(backend) == []
