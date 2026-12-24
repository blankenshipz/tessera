"""Every ``tessera <verb> ...`` in the Markdown docs exists in the real argparse parser."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location("check_docs", ROOT / "dev/check_docs.py")
docs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(docs)


def command(verbs=None, **options):
    return docs.Command(verbs or {}, {f"--{name}": arity for name, arity in options.items()})


TREE = command(
    {
        "serve": command(port=1),
        "mcp": command({"manifest": command()}),
        "campaign": command(
            {"submit": command(), "standing": command({"list": command(), "show": command()})},
            state=1,
            quiet=0,
        ),
        "retention": command({"plan": command(), "apply": command()}),
    }
)


@pytest.fixture(scope="module")
def real_tree():
    return docs.load_cli(ROOT)


def errors(tmp_path, text):
    source = tmp_path / "guide.md"
    source.write_text(text)
    return docs.check_cli_verbs(tmp_path, [source], TREE)


@pytest.mark.parametrize(
    "text",
    [
        "Run `tessera serve --port 1`.",
        "Run `tessera mcp manifest --out FILE`.",
        "Run `tessera campaign standing show ID`.",
        "Run `tessera campaign --state DIR --quiet submit`.",
        "Run `tessera campaign submit|standing`.",
        "| `tessera campaign standing list\\|show` | table |",
        "Run `tessera\nserve`.",
        "```sh\n$ uv run --locked tessera serve --port 1  # start it\n```",
        "```sh\ntessera campaign \\\n  standing list\n```",
    ],
)
def test_valid_commands(tmp_path, text):
    assert docs.cli_invocations(text)
    assert errors(tmp_path, text) == []


@pytest.mark.parametrize(
    "text",
    [
        "`tessera --help`, `tessera -h`, `tessera --version`, `tessera campaign --help`",
        "`tessera <verb>`, `tessera <verb> <subcommand>`, `tessera ...`, `tessera campaign …`",
        "`tessera campaign ACTION`, `tessera campaign [submit]`, `tessera campaign {a,b}`",
        "`tessera campaign --unknown-option value`",
        "In prose tessera nonsense is not a command, nor is `the tessera nonsense`.",
        "`tessera-mcp nonsense`, `pip install tessera`, `cd tessera && ls`",
        "`install -o tessera -g tessera /dev/null x`",
        "```\nhello tessera nonsense\n```",
        "```text\ntessera version 1.2\n```",
        "~~~python\ntessera nonsense\n~~~",
        # `tessera` as an option value, a container or an image is not the program.
        "`kubectl -n tessera get pods`, `kubectl exec -n tessera pod -- ls`",
        "`docker exec -u tessera app ls`, `docker exec tessera ls`",
        "`docker run --user tessera i x`",
        "`docker run -v ./tessera data img`, `docker compose -p tessera up x`",
        "`sudo -u tessera ls`, `uv run --group tessera ls`",
    ],
)
def test_placeholders_flags_and_prose_are_ignored(tmp_path, text):
    assert errors(tmp_path, text) == []


@pytest.mark.parametrize(
    ("text", "line", "unknown"),
    [
        ("# Title\n\nRun `tessera nonsense --x`.", 3, "tessera nonsense"),
        ("Run `tessera mcp manifst`.", 1, "tessera mcp manifst"),
        ("Run `tessera campaign standing lst`.", 1, "tessera campaign standing lst"),
        ("Run `tessera campaign --state DIR sbmit`.", 1, "tessera campaign sbmit"),
        ("Run `tessera campaign submit|cancle`.", 1, "tessera campaign cancle"),
        ("Run `tessera retention prune`.", 1, "tessera retention prune"),
        ("Run `sudo -u tessera /opt/bin/tessera nonsense`.", 1, "tessera nonsense"),
        ("```sh\ncd x && tessera nonsense\n```", 2, "tessera nonsense"),
        ("```bash title=x\ntessera nonsense\n```", 2, "tessera nonsense"),
        ("```text\nx\n```\n\n```console\n$ tessera nonsense\n```", 6, "tessera nonsense"),
        ("Run `docker exec -it -u tessera app tessera nonsense`.", 1, "tessera nonsense"),
        ("Run `docker run --rm -v ./tessera:/x img tessera nonsense`.", 1, "tessera nonsense"),
        (
            "Run `docker --host unix:///x compose --project-name tessera run --rm control"
            " tessera nonsense`.",
            1,
            "tessera nonsense",
        ),
        ("Run `kubectl -n tessera exec -it pod -- tessera nonsense`.", 1, "tessera nonsense"),
        ("```sh\nls\ntessera campaign \\\n  sbmit\n```", 3, "tessera campaign sbmit"),
        ("1. Step\n\n     ```sh\n     tessera nonsense\n     ```", 4, "tessera nonsense"),
        ("> ```sh\n> tessera nonsense\n> ```", 2, "tessera nonsense"),
    ],
)
def test_unknown_verbs_are_reported_with_their_line(tmp_path, text, line, unknown):
    [error] = errors(tmp_path, text)
    assert error.startswith(f"guide.md:{line}: unknown command `{unknown}` (expected one of: ")


def test_long_option_lists_do_not_backtrack():
    # These took exponential time when an option could match in two ways.
    for runner in ("sudo", "uv run", "docker run", "kubectl"):
        assert docs.cli_invocations(f"`{runner} {'--x ' * 60}`") == []


def test_real_parser_tree(real_tree):
    assert "manifest" in real_tree.verbs["mcp"].verbs
    assert "create" in real_tree.verbs["campaign"].verbs["standing"].verbs
    # A first positional with choices is checked like a subcommand.
    assert {"plan", "apply", "verify", "scheduled"} <= set(real_tree.verbs["retention"].verbs)
    # Optional plugin commands come from packages/, installed or not.
    assert "build" in real_tree.verbs["trading"].verbs["secmaster"].verbs


def test_unbuildable_parser_is_an_error(tmp_path):
    [error] = docs.check_cli_verbs(tmp_path, [])
    assert error.startswith("cannot build the tessera parser: ")


def test_repository_cli_verbs(real_tree):
    paths = docs.inventory(ROOT)
    found = docs.check_cli_verbs(ROOT, paths, real_tree)
    assert docs.reconcile_baseline({"cli-verbs": found}).errors == {"cli-verbs": []}
    # Guards against an extractor that silently stops finding commands.
    assert sum(len(docs.cli_invocations(path.read_text())) for path in paths) > 300


def test_main_selects_checks_and_sets_the_exit_code(tmp_path, capsys):
    (tmp_path / "README.md").write_text("[x](missing.md)\n\nRefused with code `no_such_code`.\n")
    root = ["--root", str(tmp_path)]
    assert docs.main([*root, "--checks", "links"]) == 1
    out = capsys.readouterr().out
    assert "missing target" in out and "no_such_code" not in out
    assert docs.main([*root, "--checks", "refusal-codes,links"]) == 1
    assert "links: 1, refusal-codes: 1." in capsys.readouterr().out
    (tmp_path / "README.md").write_text("# Fine\n")
    assert docs.main([*root, "--checks", "links,refusal-codes"]) == 0
    assert set(docs.check_all(tmp_path, [])) == {"links", "cli-verbs", "refusal-codes"}
    with pytest.raises(SystemExit):
        docs.main([*root, "--checks", "nonsense"])


KEY = ("cli-verbs", "guide.md", "tessera nonsense")


def test_baselined_defect_is_a_warning(tmp_path):
    found = errors(tmp_path, "Run `tessera nonsense`.")
    result = docs.reconcile_baseline({"cli-verbs": found}, {KEY: 1})
    assert result == ({"cli-verbs": []}, found)


@pytest.mark.parametrize(
    "text",
    [
        "Run `tessera nonsense`, then `tessera other`.",  # a new token
        "Run `tessera nonsense`.\n\nRun `tessera nonsense`.",  # one more occurrence
        "Run `tessera serve`.",  # fixed: the entry is stale
    ],
)
def test_new_extra_and_stale_defects_fail(tmp_path, text):
    result = docs.reconcile_baseline({"cli-verbs": errors(tmp_path, text)}, {KEY: 1})
    assert result.errors["cli-verbs"]


def test_same_defect_in_another_file_or_check_is_new(tmp_path):
    found = errors(tmp_path, "Run `tessera nonsense`.")
    for key in (("cli-verbs", "other.md", KEY[2]), ("refusal-codes", *KEY[1:])):
        assert found[0] in docs.reconcile_baseline({"cli-verbs": found}, {key: 1}).errors[KEY[0]]


def test_entries_of_checks_that_did_not_run_are_not_stale():
    assert docs.reconcile_baseline({"links": []}, {KEY: 1}) == ({"links": []}, [])
    broken = ["cannot build the tessera parser: x"]
    assert docs.reconcile_baseline({"cli-verbs": broken}, {KEY: 1}).errors["cli-verbs"] == broken


def test_main_applies_the_baseline_unless_strict(tmp_path, capsys, monkeypatch):
    readme = tmp_path / "README.md"
    readme.write_text("Refused with code `no_such_code`.\n")
    run = ["--root", str(tmp_path), "--checks", "refusal-codes"]
    key = ("refusal-codes", "README.md", "no_such_code")
    monkeypatch.setattr(docs, "KNOWN_DOC_BASELINE", {key: 1})
    assert docs.main(run) == 1  # the baseline is only for this script's own checkout
    capsys.readouterr()
    monkeypatch.setattr(docs, "REPOSITORY", tmp_path.resolve())
    assert docs.main(run) == 0
    assert "WARNING (baseline): README.md:1: refusal code `no_such_code`" in capsys.readouterr().out
    for option in ("--strict", "--no-baseline"):
        assert docs.main([*run, option]) == 1
        assert "WARNING" not in capsys.readouterr().out
    readme.write_text("Fixed.\n")
    assert docs.main(run) == 1
    assert "stale baseline entry" in capsys.readouterr().out
    assert docs.main([*run, "--strict"]) == 0
