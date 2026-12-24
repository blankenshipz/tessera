"""The doctor's catalog, the adapter's fixed texts and the troubleshooting page must agree."""

import ast
import re
from pathlib import Path

import pytest

from tessera_mcp import doctor

ROOT = Path(__file__).parents[1]
SOURCES = ROOT / "src/tessera_mcp"
PAGE = "mcp-troubleshooting.md"
DOC = (ROOT / "docs" / PAGE).read_text(encoding="utf-8")
CONFIG = (SOURCES / "config.py").read_text(encoding="utf-8")
SERVER = (SOURCES / "server.py").read_text(encoding="utf-8")
ENV_NAMES = {*doctor.REQUIRED_ENV, *doctor.OPTIONAL_ENV}
CHECK_IDS = ("installation", "configuration", "credential", "ca_bundle", "control_probe")
RUNTIME = [entry for entry in doctor.CATALOG if entry.source in {"client", "server"}]


def by_code(entry):
    return entry.code


def value_error_messages(source):
    """The text of every ``raise ValueError(...)``; a computed text fails, as it cannot match."""
    messages = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Raise) or not isinstance(node.exc, ast.Call):
            continue
        call = node.exc
        if not isinstance(call.func, ast.Name) or call.func.id != "ValueError":
            continue
        assert call.args and isinstance(call.args[0], ast.Constant), f"line {node.lineno}"
        messages.add(call.args[0].value)
    return messages


def stderr_lines(source):
    """Every text printed to stderr; one that is not a literal or a module constant fails."""
    tree = ast.parse(source)
    constants = {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or ast.unparse(node.func) != "print":
            continue
        if not any(k.arg == "file" and ast.unparse(k.value) == "sys.stderr" for k in node.keywords):
            continue
        for value in node.args:
            text = constants.get(value.id) if isinstance(value, ast.Name) else None
            if isinstance(value, ast.Constant):
                text = value.value
            assert isinstance(text, str), f"line {node.lineno}"
            lines.append(text)
    return lines


def test_every_server_stderr_line_is_explained_and_quoted():
    lines = stderr_lines(SERVER)
    codes = {entry.code for entry in doctor.CATALOG if entry.code.startswith("MCP-START-")}
    assert {line for line in lines if doctor.explain(line) is None} == set()
    assert {doctor.explain(line).code for line in lines} == codes
    assert {line for line in lines if line not in DOC} == set()


def test_the_example_shows_the_current_hint():
    entry = next(entry for entry in doctor.CATALOG if entry.code == "MCP-CRED-001")
    assert f"    hint: {entry.hint}\n" in DOC


def test_every_config_error_is_in_the_catalog_and_no_other():
    catalog = {entry.match for entry in doctor.CATALOG if entry.source == "config"}
    assert value_error_messages(CONFIG) == catalog


def test_environment_names_match_the_configuration():
    assert set(re.findall(r"TESSERA_[A-Z_]+", CONFIG)) == ENV_NAMES


@pytest.mark.parametrize("entry", RUNTIME, ids=by_code)
def test_runtime_text_is_in_its_source(entry):
    assert entry.match in (SOURCES / f"{entry.source}.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("entry", doctor.CATALOG, ids=by_code)
def test_every_code_is_documented(entry):
    assert f"`{entry.code}`" in DOC


@pytest.mark.parametrize("entry", RUNTIME, ids=by_code)
def test_runtime_text_is_quoted_in_the_page(entry):
    assert entry.match.strip() in DOC


def test_the_page_has_no_stale_code():
    documented = set(re.findall(r"MCP-[A-Z]+-\d{3}", DOC))
    assert documented <= {entry.code for entry in doctor.CATALOG}


def test_the_page_names_the_interface():
    names = {
        "python -m tessera_mcp.doctor",
        "--probe",
        "--json",
        "--explain",
        "--list",
        doctor.SCHEMA,
        *(f"`{check_id}`" for check_id in CHECK_IDS),
        *ENV_NAMES,
    }
    assert {name for name in names if name not in DOC} == set()


@pytest.mark.parametrize("name", ["mcp-full-workflow.md", "mcp-steering.md"])
def test_the_page_is_linked(name):
    assert f"]({PAGE})" in (ROOT / "docs" / name).read_text(encoding="utf-8")


def test_every_parser_option_is_documented():
    options = {
        option
        for action in doctor._parser()._actions
        for option in action.option_strings
        if option.startswith("--")
    } - {"--help"}
    assert options
    assert {option for option in options if option not in DOC} == set()
