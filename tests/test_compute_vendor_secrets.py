"""Where a vendor credential may come from, and that its holder does not leak it."""

from __future__ import annotations

import copy
import os
import pickle

import pytest

from tessera_control.compute_vendor_secrets import VendorCredential, resolve_credential
from tessera_control.compute_vendors import CredentialRef, VendorUnavailable

VALUE = "synthetic-key-value-123"


def _file(path, content=VALUE, mode=0o600):
    path.write_text(content)
    path.chmod(mode)
    return path


def _refused(ref, environ=None, *hidden):
    with pytest.raises(VendorUnavailable) as caught:
        resolve_credential(ref, environ=environ or {})
    assert str(caught.value) == "compute_vendor_unavailable: credential unavailable"
    assert caught.value.__context__ is None and caught.value.__cause__ is None


def test_the_holder_does_not_print_pickle_hash_or_compare():
    one = VendorCredential(VALUE, source="synthetic")
    for text in (repr(one), str(one), f"{one}", f"{one!r}", "%s" % one):  # noqa: UP031
        assert VALUE not in text and "redacted" in text
    for dump in (pickle.dumps, copy.copy, copy.deepcopy):
        with pytest.raises(TypeError):
            dump(one)
    with pytest.raises(TypeError):
        hash(one)
    assert one != VendorCredential(VALUE, source="synthetic")
    assert not hasattr(one, "__dict__")
    assert one.reveal() == VALUE
    assert one.redact(f"x {VALUE} y") == "x [redacted] y"


@pytest.mark.parametrize(
    "value", ["", "has space", "new\nline", "caf\u00e9", "x" * 4097, None, b"x"]
)
def test_a_malformed_value_is_refused_without_repeating_it(value):
    with pytest.raises(ValueError) as caught:
        VendorCredential(value, source="synthetic")
    assert str(caught.value) == "a printable credential without spaces is required"


def test_unknown_source():
    with pytest.raises(ValueError):
        VendorCredential(VALUE, source="guess")


def test_file_source(tmp_path):
    for content in (VALUE, VALUE + "\n"):
        ref = CredentialRef(source="file", path=str(_file(tmp_path / "key", content)))
        found = resolve_credential(ref, environ={})
        assert found.reveal() == VALUE and found.source == "file"


def test_file_refusals(tmp_path):
    good = _file(tmp_path / "good")
    link = tmp_path / "link"
    link.symlink_to(good)
    for path in (
        _file(tmp_path / "open", mode=0o640),
        _file(tmp_path / "blank", ""),
        _file(tmp_path / "two", f"{VALUE}\n\n"),
        _file(tmp_path / "big", "x" * 5000),
        link,
        tmp_path / "missing",
        tmp_path,
    ):
        _refused(CredentialRef(source="file", path=str(path)))


def test_env_source_reads_only_the_named_variable(monkeypatch):
    ref = CredentialRef(source="env", name="TESSERA_COMPUTE_RUNPOD")
    found = resolve_credential(ref, environ={"TESSERA_COMPUTE_RUNPOD": VALUE})
    assert found.reveal() == VALUE and found.source == "env"

    class Watched(dict):
        def __getitem__(self, key):
            asked.append(key)
            return super().__getitem__(key)

    asked = []
    _refused(ref, Watched(RUNPOD_API_KEY=VALUE, TESSERA_COMPUTE_VAST=VALUE))
    assert asked == ["TESSERA_COMPUTE_RUNPOD"]
    monkeypatch.setenv("RUNPOD_API_KEY", VALUE)
    monkeypatch.delenv("TESSERA_COMPUTE_RUNPOD", raising=False)
    with pytest.raises(VendorUnavailable):
        resolve_credential(ref)


def test_systemd_source(tmp_path):
    ref = CredentialRef(source="systemd", name="runpod-key")
    path = _file(tmp_path / "runpod-key", VALUE + "\n", 0o400)
    environ = {"CREDENTIALS_DIRECTORY": str(tmp_path)}
    found = resolve_credential(ref, environ=environ)
    assert found.reveal() == VALUE and found.source == "systemd"
    path.chmod(0o440)
    assert resolve_credential(ref, environ=environ).reveal() == VALUE
    for mode in (0o444, 0o460, 0o404):
        path.chmod(mode)
        _refused(ref, environ)
    path.chmod(0o600)
    os.rename(path, tmp_path / "real")
    path.symlink_to(tmp_path / "real")
    _refused(ref, environ)
    _refused(ref, {})
    _refused(ref, {"CREDENTIALS_DIRECTORY": "relative"})
    os.unlink(path)
    os.mkfifo(path, 0o600)
    _refused(ref, environ)  # and does not block
