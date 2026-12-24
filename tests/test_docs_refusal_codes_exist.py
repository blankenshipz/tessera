"""Every refusal code the Markdown docs name is defined under ``src/`` or ``packages/``."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location("check_docs", ROOT / "dev/check_docs.py")
docs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(docs)


@pytest.fixture
def root(tmp_path):
    core = tmp_path / "src/core/app.py"
    core.parent.mkdir(parents=True)
    core.write_text(
        '"""Mentions docstring_only_code."""\n'
        "# comment_only_code\n"
        'STALE = "plan_stale"\n'
        "def check_shape(cause, name):\n"
        '    """Also raises other_docstring_code."""\n'
        '    raise ValueError("cap_exceeded: the cap is spent")\n'
        '    raise ValueError(f"{cause}_exhausted")\n'
        '    stem = "lost_route" if name else "lost_host"\n'
        '    raise ValueError(f"{stem}_expired: {name}")\n'
        '    raise ValueError("{}_{kind}".format(stem, kind="fenced"))\n'
        '    for item, suffix in (("poll_gap", "_below_minimum"), ("lost_route", "")):\n'
        '        raise ValueError(f"{item}{suffix}")\n'
        '        raise ValueError("invalid_" + item + "_seconds")\n'
        '    for item, suffix in {"frame_gap": "_too_long"}.items():\n'
        "        raise ValueError(item + suffix)\n"
        '    return [f"{part}_unknown" for part in PARTS]\n'
        'PARTS = ("disk_state", "host_state")\n'
    )
    plugin = tmp_path / "packages/plugin/src/plugin/errors.py"
    plugin.parent.mkdir(parents=True)
    plugin.write_text('CODES = {"module_disabled": 409}\n')
    return tmp_path


def errors(root, text):
    source = root / "guide.md"
    source.write_text(text)
    return docs.check_refusal_codes(root, [source])


def codes(text):
    return [(item.line, item.code) for item in docs.documented_refusal_codes(text)]


@pytest.mark.parametrize(
    "code",
    [
        "plan_stale",
        "cap_exceeded",
        "module_disabled",  # packages/
        "lost_route_expired",  # an f-string around an assigned literal
        "lost_host_expired",
        "lost_host_fenced",  # str.format
        "poll_gap_below_minimum",  # a stem and suffix paired in a loop over tuples
        "invalid_poll_gap_seconds",
        "frame_gap_too_long",  # paired in a dict
        "host_state_unknown",  # a comprehension over a module constant
    ],
)
def test_defined_codes(root, code):
    text = f"It is refused with `{code}`."
    assert codes(text) == [(1, code)]
    assert errors(root, text) == []


@pytest.mark.parametrize(
    "code",
    ["no_such_code", "docstring_only_code", "other_docstring_code", "comment_only_code"]
    # The stem is known only at run time, or is not the one paired with the suffix.
    + ["never_heard_exhausted", "lost_route_exhausted", "lost_route_below_minimum"]
    + ["invalid_poll_gap", "poll_gap_too_long", "the_exhausted", "the_seconds"],
)
def test_undefined_codes_are_reported(root, code):
    assert errors(root, f"# Title\n\nIt is refused with `{code}`.\n") == [
        f"guide.md:3: refusal code `{code}` is not defined in src/ or packages/"
    ]


def test_src_only_repository(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/app.py").write_text('CODE = "plan_stale"\n')
    assert errors(tmp_path, "Refused with `plan_stale`.") == []
    assert len(errors(tmp_path, "Refused with `module_disabled`.")) == 1


@pytest.mark.parametrize(
    "text",
    [
        "The call is refused `code_a`.",
        "It refuses with `code_a`.",
        "It is rejected as `code_a`.",
        "It is refused with the typed refusal code `code_a`.",
        "It refuses a stale plan\n(`code_a`).",
        "It is refused (409 `code_a`).",
        "It answers 409 `code_a`.",
        "Refusal code: `code_a`.",
        "The `code_a` refusal is final.",
        "The stage fails `code_a`.",
        "The stage is held with `code_a`.",
        "| Code | When |\n| --- | --- |\n| `code_a` | `not_this` is set |",
        "| Cap | Refusal code |\n| --- | --- |\n| `not_this` | `code_a` |",
        "## Refusal codes\n\n- `code_a`: when `not_this` is set\n\n## Next\n\n- `not_this`",
    ],
)
def test_refusal_contexts(text):
    assert [code for _, code in codes(text)] == ["code_a"]


def test_lists_of_codes_keep_their_lines():
    text = "Refused with `code_a`,\n`code_b` or\n`code_c`; see `not_this`."
    assert codes(text) == [(1, "code_a"), (2, "code_b"), (3, "code_c")]


@pytest.mark.parametrize(
    "text",
    [
        "Set `max_runtime_seconds` in `config_file.json` and read `created_at`.",
        "The store refuses a `max_concurrency` above the ceiling.",
        "A refused `propose_score` records nothing.",
        "Set `TESSERA_STATE_DIR`; a bad value is refused. `state_dir` is the key.",
        "It is refused.\n\n`next_paragraph` is a column.",
        "| Column | Type |\n| --- | --- |\n| `refused_at` | text |",
        "```\nrefused with `code_a`\n```",
    ],
)
def test_other_snake_case_is_not_a_refusal_code(text):
    assert codes(text) == []


def test_references_to_functions_and_tests_are_not_codes(root):
    text = "A bad shape is refused (`check_shape`), as tested (refused: `test_bad_shape`)."
    assert errors(root, text) == []


def test_vendored_and_built_files_do_not_define_codes(root):
    for name in (".venv", "build", "dist", "__pycache__", "node_modules"):
        for base in ("src", "packages/plugin"):
            path = root / base / name / "x.py"
            path.parent.mkdir(parents=True)
            path.write_text('CODE = "vendored_code"\nnot python\n')
    assert len(errors(root, "Refused with `vendored_code`.")) == 1


def test_unparsable_source_is_a_named_error(root):
    (root / "src/core/broken.py").write_text("def broken(:\n")
    [error] = errors(root, "Refused with `plan_stale`.")
    assert error.startswith("cannot parse src/core/broken.py: ") and "line 1" in error


KEY = ("refusal-codes", "guide.md", "no_such_code")


def test_baselined_defect_is_a_warning(root):
    found = errors(root, "Refused with `no_such_code`.")
    result = docs.reconcile_baseline({"refusal-codes": found}, {KEY: 1})
    assert result == ({"refusal-codes": []}, found)


@pytest.mark.parametrize(
    "text",
    [
        "Refused with `no_such_code`, or refused with `other_code`.",  # a new token
        "Refused with `no_such_code`.\n\nRefused with `no_such_code`.",  # one more occurrence
        "Refused with `plan_stale`.",  # fixed: the entry is stale
    ],
)
def test_new_extra_and_stale_defects_fail(root, text):
    result = docs.reconcile_baseline({"refusal-codes": errors(root, text)}, {KEY: 1})
    assert result.errors["refusal-codes"]


@pytest.fixture(scope="module")
def real_codes():
    return docs.defined_refusal_codes(ROOT)


def test_repository_codes_built_at_run_time(real_codes):
    # salad_safety_service.liveness_bounds joins each name to the suffix in its own tuple.
    built = {"heartbeat_silence_below_pass_gap", "missed_poll_below_frame_interval"}
    assert built <= real_codes.names
    assert "missed_poll_below_pass_gap" not in real_codes.names


@pytest.mark.parametrize(
    "code", ["the_id", "with_exhausted", "nothing_at", "admission_revoked_failed"]
)
def test_words_joined_to_a_common_suffix_are_not_defined(real_codes, tmp_path, code):
    source = tmp_path / "guide.md"
    source.write_text(f"Refused with `{code}`.")
    assert len(docs.check_refusal_codes(tmp_path, [source], real_codes)) == 1


def test_repository_refusal_codes(real_codes):
    paths = docs.inventory(ROOT)
    found = docs.check_refusal_codes(ROOT, paths, real_codes)
    assert docs.reconcile_baseline({"refusal-codes": found}).errors == {"refusal-codes": []}
    # Guards against an extractor that silently stops finding codes.
    assert sum(len(docs.documented_refusal_codes(path.read_text())) for path in paths) > 300
