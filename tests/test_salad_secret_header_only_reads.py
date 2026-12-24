"""``read_metadata`` takes the header line from the kernel and nothing after it: a buffered stream
would have read the secret into its buffer. The file offset shows what was really read."""

from __future__ import annotations

import json
import os
import time

import pytest

from tessera_control.salad_secret_files import PrivateFileSecretResolver
from tessera_control.salad_secrets import SecretBuffer

REFERENCE = "credential-ref:synthetic"
SECRET = b"SYNTHETIC-salad-key-0123456789"


@pytest.fixture
def private(tmp_path):
    directory = tmp_path / "creds"
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    resolver = PrivateFileSecretResolver(directory)
    resolver.enroll(REFERENCE, 1, SecretBuffer(bytearray(SECRET)), expires_at=time.time() + 3600)
    yield resolver, directory / "synthetic.credential"
    resolver.close()


@pytest.fixture
def offsets(private, monkeypatch):
    """The offset of the credential file each time it is closed: the bytes the kernel handed out."""
    seen = []
    inode = private[1].stat().st_ino
    real = os.close

    def close(fd):
        if os.fstat(fd).st_ino == inode:
            seen.append(os.lseek(fd, 0, os.SEEK_CUR))
        real(fd)

    monkeypatch.setattr(os, "close", close)
    return seen


def test_only_the_header_line_is_read(private, offsets):
    resolver, path = private
    header = path.read_bytes().split(b"\n")[0] + b"\n"
    got = resolver.read_metadata(REFERENCE)
    assert offsets == [len(header)]
    assert got == json.loads(header) and got["version"] == 1


def test_the_offset_check_notices_a_read_of_the_secret(private, offsets):
    resolver, path = private
    resolver.metadata(REFERENCE)  # this one does hold (and wipes) the secret
    assert offsets == [path.stat().st_size]


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"no newline",
        b"not json\n" + SECRET,
        b"[]\n" + SECRET,
        b"{}\n" + SECRET,
        b"x" * 3000 + b"\n" + SECRET,
    ],
)
def test_a_malformed_header_is_refused_with_the_fixed_error_and_a_bounded_read(
    private, offsets, content
):
    resolver, path = private
    path.write_bytes(content)
    with pytest.raises(ValueError, match="^credential unavailable$"):
        resolver.read_metadata(REFERENCE)
    line = content.split(b"\n")[0]
    assert offsets == [min(len(line) + (b"\n" in content), 1025)]
