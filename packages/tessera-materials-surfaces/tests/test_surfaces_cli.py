"""``materials <surface>``: one GET each. urllib's opener is replaced by one that hands the same
request to the app in process, so nothing listens and nothing is dialled."""

from __future__ import annotations

import argparse
import io
import json
import urllib.error
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from surface_samples import NAMES
from tessera_materials_surfaces import PREFIX, SURFACES, cli

ORIGIN = "http://127.0.0.1:8765"


class Bridge:
    def __init__(self, instance) -> None:
        self.instance, self.sent, self.failure = instance, [], None

    def open(self, request, timeout=None):
        self.sent.append((request.get_method(), request.full_url))
        assert request.data is None
        if self.failure is not None:
            raise self.failure
        response = self.instance.client.get(
            urlsplit(request.full_url).path, headers=dict(request.header_items())
        )
        body = io.BytesIO(response.content)
        if response.status_code >= 400:
            raise urllib.error.HTTPError(
                request.full_url, response.status_code, "refused", response.headers, body
            )
        return body


@pytest.fixture
def bridge(instance, monkeypatch) -> Bridge:
    found = Bridge(instance)
    monkeypatch.setattr(cli.urllib.request, "build_opener", lambda *_handlers: found)
    return found


def run(instance, name="plugins", *more, header=None):
    return cli.main(["materials", name, "--owner-header", str(header or instance.header), *more])


def test_the_parser_has_one_verb_per_surface(capsys):
    # As the host builds it: it owns ``materials`` and ``--state-dir``, the plugin the verbs.
    root = argparse.ArgumentParser()
    command = root.add_subparsers(dest="command").add_parser("materials")
    command.add_argument("--state-dir", type=Path)
    command.set_defaults(plugin_module_id="tessera.materials")
    areas = command.add_subparsers(dest="module_command", required=True)
    cli.add_parser(areas)
    assert list(areas.choices) == list(NAMES)
    for surface in SURFACES:
        parsed = root.parse_args(
            ["materials", "--state-dir", "state", surface.name, "--owner-header", "file"]
        )
        assert parsed.handler is cli.run and parsed.surface_entry is surface
        assert parsed.state_dir == Path("state")
        assert parsed.plugin_module_id == "tessera.materials"
        assert parsed.control_url == ORIGIN
    with pytest.raises(SystemExit) as stopped:
        cli.main(["materials", "structures"])
    assert stopped.value.code == 2 and "--owner-header" in capsys.readouterr().err


@pytest.mark.parametrize("name", NAMES)
def test_a_verb_prints_the_routes_answer(instance, bridge, capsys, name):
    assert run(instance, name) == 0
    printed = capsys.readouterr()
    answer = json.loads(printed.out)
    assert printed.err == "" and answer["surface"] == name and answer["records"]
    assert bridge.sent == [("GET", f"{ORIGIN}{PREFIX}/{name}")]


@pytest.mark.parametrize("name", NAMES)
def test_a_verb_exits_two_while_the_module_is_off(instance, bridge, capsys, name):
    instance.enabled = False
    assert run(instance, name) == 2
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err.startswith("materials_module_disabled: ")
    assert printed.err.count("materials_module_disabled") == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org:8765",
        "http://127.0.0.1",
        "http://user:word@127.0.0.1:8765",
        "https://user@example.org",
        "http://127.0.0.1:8765/path",
        "https://example.org?x=1",
        "http://127.0.0.1:99999",
        "https://",
        "ftp://127.0.0.1:21",
        "http://[::1",
    ],
)
def test_the_credential_is_not_sent_to_an_unsafe_origin(instance, bridge, capsys, url):
    assert run(instance, "plugins", "--control-url", url) == 2
    assert capsys.readouterr().err.startswith("control_url_invalid: ")
    assert bridge.sent == []


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        ("https://control.example.org", "https://control.example.org"),
        ("https://control.example.org:8443/", "https://control.example.org:8443"),
        ("http://[::1]:8765", "http://[::1]:8765"),
    ],
)
def test_https_or_loopback_is_accepted(instance, bridge, capsys, url, origin):
    assert run(instance, "plugins", "--control-url", url) == 0
    assert bridge.sent == [("GET", f"{origin}{PREFIX}/plugins")]


def test_the_header_file_must_be_private_and_hold_one_bearer_line(
    instance, bridge, capsys, tmp_path
):
    shared = tmp_path / "shared.header"
    shared.write_text(instance.header.read_text())
    shared.chmod(0o644)
    link = tmp_path / "link.header"
    link.symlink_to(instance.header)
    other = tmp_path / "other.header"
    other.write_text("X-Other: value\n")
    other.chmod(0o600)
    for path in (shared, link, other, tmp_path / "none"):
        assert run(instance, header=path) == 2
        assert capsys.readouterr().err.startswith("owner_header_invalid: ")
    assert bridge.sent == []


def test_a_server_that_fails_is_a_coded_refusal(instance, bridge, capsys):
    for failure, code in (
        (urllib.error.URLError("refused"), "control_unreachable: "),
        (
            urllib.error.HTTPError(ORIGIN, 502, "bad", None, io.BytesIO(b"<html>")),
            "control_refused: HTTP 502",
        ),
    ):
        bridge.failure = failure
        assert run(instance) == 2
        assert capsys.readouterr().err.startswith(code)


def test_a_redirect_is_not_followed():
    assert cli._NoRedirect().redirect_request(None, None, 302, "", {}, "https://e.test") is None
