"""Check Markdown docs against the repository, without network access.

Three checks run by default (select some with ``--checks``):

* ``links``: local links, images and heading anchors resolve;
* ``cli-verbs``: every documented ``tessera <verb> ...`` exists in the real argparse parser;
* ``refusal-codes``: every documented refusal code occurs in ``src/`` or ``packages/``.

Defects listed in ``KNOWN_DOC_BASELINE`` are printed as warnings and do not fail the run. A new
defect, one more occurrence of a listed one, or a listed one that is gone does. ``--strict``
ignores the baseline.
"""

from __future__ import annotations

import argparse
import ast
import itertools
import json
import re
import string
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

REPOSITORY = Path(__file__).resolve().parents[1]


def prose(text: str) -> str:
    """Ignore fenced code, preserving indented list links and continuations."""
    result = []
    fence = None
    for line in text.splitlines():
        match = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if match:
            marker = match[1]
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
            result.append("")
        elif fence is None:
            result.append(line)
        else:
            result.append("")
    return "\n".join(result)


def anchors(text: str) -> set[str]:
    text = prose(text)
    found = set(re.findall(r'<(?:a|h[1-6])\s+[^>]*(?:id|name)=["\']([^"\']+)', text))
    counts: dict[str, int] = {}
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        title = match[1] if match else None
        if (
            title is None
            and index + 1 < len(lines)
            and re.fullmatch(r"\s*(?:=+|-+)\s*", lines[index + 1])
        ):
            title = line.strip() or None
        if title is None:
            continue
        title = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", title)
        title = re.sub(r"<[^>]+>", "", title).lower()
        slug = re.sub(r"[^\w\- ]", "", title).replace(" ", "-")
        duplicate = counts.get(slug, 0)
        counts[slug] = duplicate + 1
        found.add(f"{slug}-{duplicate}" if duplicate else slug)
    return found


def links(text: str) -> list[str]:
    text = prose(text)
    text = re.sub(r"(`+).*?\1", "", text)
    references = {
        label.strip().lower(): target
        for label, target in re.findall(r"^\s{0,3}\[([^\]]+)\]:\s*<?([^\s>]+)>?", text, re.M)
    }
    result = re.findall(r"!?\[[^\]\n]*\]\(\s*<?([^\s>]+?)>?(?:\s+[\"'][^\n]*?[\"'])?\s*\)", text)
    for label, reference in re.findall(r"!?\[([^\]\n]+)\]\[([^\]\n]*)\]", text):
        key = (reference or label).strip().lower()
        if key in references:
            result.append(references[key])
        else:
            result.append(f"missing-reference:{key}")
    for label in re.findall(r"(?<!!)\[([^\]\n]+)\](?![\[( :])", text):
        if label.strip().lower() in references:
            result.append(references[label.strip().lower()])
    return result


def check(root: Path, paths: list[Path]) -> list[str]:
    errors = []
    cache: dict[Path, set[str]] = {}
    for source in paths:
        for target in links(source.read_text(encoding="utf-8")):
            url = urlsplit(target)
            if url.scheme == "missing-reference":
                errors.append(f"{source.relative_to(root)}: undefined reference {url.path}")
                continue
            if url.scheme or url.netloc:
                continue
            destination = (
                (source.parent / unquote(url.path)).resolve() if url.path else source.resolve()
            )
            if not destination.is_relative_to(root.resolve()):
                errors.append(f"{source.relative_to(root)}: link escapes repository: {target}")
            elif not destination.exists():
                errors.append(f"{source.relative_to(root)}: missing target: {target}")
            elif url.fragment and destination.suffix.lower() == ".md":
                if destination not in cache:
                    cache[destination] = anchors(destination.read_text(encoding="utf-8"))
                if unquote(url.fragment) not in cache[destination]:
                    errors.append(f"{source.relative_to(root)}: missing anchor: {target}")
    return errors


def inventory(root: Path) -> list[Path]:
    if not (root / ".git").exists():
        # Reviewed source archives have no Git metadata. Never scan a whole
        # environment/runtime directory to compensate for that missing metadata.
        roots = (
            "docs",
            "desktop",
            "deploy",
            "examples",
            "skills",
            "plugins",
            "release",
            ".agents",
            ".github",
        )
        excluded = {
            "node_modules",
            ".venv",
            ".git",
            ".tessera",
            "build",
            "dist",
            "receipts",
            "runtime",
        }
        paths = list(root.glob("*.md"))
        for name in roots:
            paths.extend(
                path
                for path in (root / name).rglob("*.md")
                if not excluded.intersection(path.relative_to(root).parts)
            )
        return sorted(set(paths))
    names = (
        subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=root
        )
        .decode()
        .split("\0")
    )
    return sorted(
        {root / name for name in names if name.endswith(".md") and (root / name).is_file()}
    )


# Fence languages that hold commands; "" is an unlabelled fence, ini/systemd have ExecStart=.
_SHELL_FENCES = frozenset(
    ("", "sh", "bash", "shell", "zsh", "console", "shell-session", "shellsession")
    + ("terminal", "ini", "systemd", "service")
)


def _split_fences(text: str) -> tuple[str, str]:
    """(prose, fenced shell code), with every other line blanked so line numbers hold.

    Unlike ``prose`` this also sees fences nested in lists and block quotes.
    """
    outside, inside = [], []
    fence = None
    shell = False
    for line in text.splitlines():
        match = re.match(r"^[\s>]*(?:(?:[-*+]|\d+[.)])\s+)?(`{3,}(?=[^`]*$)|~{3,})(.*)$", line)
        delimiter = False
        if match and fence is None:
            fence, delimiter = match[1], True
            language = re.match(r"[\s{.]*([^\s{},]*)", match[2])[1]
            shell = language.lower() in _SHELL_FENCES
        elif (
            match
            and match[1][0] == fence[0]
            and len(match[1]) >= len(fence)
            and not match[2].strip()
        ):
            fence, delimiter = None, True
        outside.append("" if delimiter or fence else line)
        inside.append(line if fence and shell and not delimiter else "")
    return "\n".join(outside), "\n".join(inside)


def _line(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


# --- CLI verbs -------------------------------------------------------------------------------


class Command(NamedTuple):
    """One parser: its subcommands (or first-positional choices) and its options' arity."""

    verbs: dict[str, Command]
    options: dict[str, int]

    @classmethod
    def from_json(cls, value: dict) -> Command:
        return cls(
            {name: cls.from_json(child) for name, child in value["verbs"].items()},
            dict(value["options"]),
        )


# Runs in a child process: the parser is imported from the checked root, never from whatever
# tessera is installed, and the caller's modules stay untouched. The module commands are entry
# points, so their declarations are read from packages/*/pyproject.toml: the result does not
# depend on which optional distributions happen to be installed.
_DUMP_PARSER = """
import argparse, importlib.metadata, json, os, sys, tomllib
from pathlib import Path

root = Path(sys.argv[1])
packages = sorted((root / "packages").glob("*/pyproject.toml"))
sys.path[:0] = [str(root / "src"), *(str(path.parent / "src") for path in packages)]
for switch in ("TESSERA_TRADING_PLUGINS", "TESSERA_MODULE_PLUGINS", "TESSERA_MODULE_PLUGINS_OFF"):
    os.environ.pop(switch, None)
from tessera_control import cli, module_plugins, trading_plugins

if not Path(cli.__file__).resolve().is_relative_to(root):
    sys.exit("no src/tessera_control/cli.py in the checked root")  # an installed one answered

declared = []
for path in packages:
    groups = tomllib.loads(path.read_text(encoding="utf-8"))["project"].get("entry-points", {})
    for group in (trading_plugins.CLI_GROUP, module_plugins.CLI_GROUP):
        for name, value in groups.get(group, {}).items():
            entry = importlib.metadata.EntryPoint(name, value, group)
            entry.load()  # the host skips a broken plugin; here it must be an error
            declared.append(entry)
trading_plugins._entry_points = lambda group: [e for e in declared if e.group == group]
module_plugins._entry_points = trading_plugins._entry_points
module_plugins.module_enabled = lambda module_id: True  # else no command is loaded


def dump(parser):
    verbs, options, positional = {}, {}, False
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            verbs = {name: dump(child) for name, child in action.choices.items()}
            positional = True
        elif action.option_strings:
            arity = 1 if action.nargs is None else action.nargs
            for option in action.option_strings:
                options[option] = arity if isinstance(arity, int) else -1
        elif not positional:
            positional = True
            if action.choices and all(isinstance(item, str) for item in action.choices):
                verbs = {name: {"verbs": {}, "options": {}} for name in action.choices}
    return {"verbs": verbs, "options": options}


tree = dump(cli.parser())
for entry in declared:
    if entry.group == module_plugins.CLI_GROUP:  # the real commands behind core's stand-in
        namespace = entry.name.split(".")[0]
        commands = module_plugins.module_command_parser(f"tessera.{namespace}")
        if commands is None:
            sys.exit(f"no usable command plugin for {namespace}")
        tree["verbs"][namespace] = dump(commands)
print(json.dumps(tree))
"""


def load_cli(root: Path) -> Command:
    """The command tree of the real ``tessera`` parser in ``root``. Raises ``RuntimeError``."""
    result = subprocess.run(
        [sys.executable, "-B", "-c", _DUMP_PARSER, str(root.resolve())],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        reason = (result.stderr.strip().splitlines() or ["no output"])[-1]
        raise RuntimeError(f"cannot build the tessera parser: {reason}")
    return Command.from_json(json.loads(result.stdout.splitlines()[-1]))


_VALUE = r"(?:\"[^\"]*\"|'[^']*'|[^\s\"'])+"


def _options(flags: str) -> str:
    """Options before a command: the ``flags`` stand alone, any other one takes a value.

    So in ``docker exec -u tessera app ls`` the user name is not read as the command.
    """
    return (
        rf"(?:\s+(?:(?:{flags})(?=\s)|--[\w-]+={_VALUE}|(?!(?:{flags})\s)--?\w[\w-]*\s+{_VALUE}))*"
    )


_DOCKER_FLAGS = (
    r"-[ditTPDq]+|--(?:detach|interactive|tty|rm|init|privileged|read-only|publish-all|debug"
    r"|quiet|build|no-deps|no-TTY|no-healthcheck|service-ports|use-aliases|remove-orphans)"
)
_KUBECTL_FLAGS = r"-[itq]+|--(?:stdin|tty|quiet|rm|attach)"
_RUNNERS = (
    r"[$%#]",  # a prompt
    rf"[A-Za-z_]\w*=(?:{_VALUE})?",
    r"(?:env|exec|nohup|time|then|do|else|if|!)",
    r"timeout(?:\s+-\S+)*\s+\S+",
    r"sudo(?:\s+(?:-[ugh]\s+\S+|(?!-[ugh]\s)-[\w-]+(?:=\S+)?))*(?:\s+\w+=\S*)*",
    r"uv\s+run(?:\s+(?:--(?:extra|group|project|directory|with|python)\s+\S+"
    r"|(?!--(?:extra|group|project|directory|with|python)\s)-[\w-]+(?:=\S+)?))*",
    # docker [compose] exec|run [options] CONTAINER
    rf"(?:docker|podman|docker-compose|compose){_options(_DOCKER_FLAGS)}"
    rf"(?:\s+(?:compose|container){_options(_DOCKER_FLAGS)})?"
    rf"\s+(?:exec|run){_options(_DOCKER_FLAGS)}\s+[^\s-]\S*",
    # kubectl exec|run POD [options] --
    rf"kubectl{_options(_KUBECTL_FLAGS)}\s+(?:exec|run|debug)\s(?:.*\s)?--",
)
_INVOCATION = re.compile(
    rf"^\s*(?:(?:{'|'.join(_RUNNERS)})\s+)*(?:ExecStart=)?(?:[^\s=]*/)?tessera[ \t]+(?P<rest>.*)$"
)
_VERB = re.compile(r"[a-z][a-z0-9_-]*")


class Invocation(NamedTuple):
    line: int
    words: tuple[str, ...]


def _invocation(command: str, line: int) -> Iterator[Invocation]:
    """The ``tessera`` calls of one logical shell line (a pipeline may hold several)."""
    # "a|b" without spaces is a documented choice of verbs, not a pipe.
    for part in re.split(r"&&|\|\||;|\$\(|\s\|\s|^\(", command):
        match = _INVOCATION.match(part)
        if match:
            words = re.split(r"\s#(?:\s|$)", " " + match["rest"])[0].split()
            if words:
                yield Invocation(line, tuple(words))


def cli_invocations(text: str) -> list[Invocation]:
    """``tessera ...`` commands in inline code and fenced blocks; plain prose never counts."""
    outside, inside = _split_fences(text)
    found: list[Invocation] = []
    for match in _spans(outside):
        command = re.sub(r"\\?\n[\s>]*", " ", match["code"]).replace(r"\|", "|")
        found.extend(_invocation(command, _line(outside, match.start("code"))))
    pending, start = "", 0
    for number, raw in enumerate(inside.splitlines(), 1):
        line = re.sub(r"^\s*(?:>\s?)+", "", raw)
        start = start if pending else number
        if line.rstrip().endswith("\\"):
            pending += line.rstrip()[:-1] + " "
            continue
        found.extend(_invocation(pending + line, start))
        pending = ""
    return sorted(found, key=lambda item: item.line)


def _spans(text: str) -> Iterator[re.Match[str]]:
    """Inline code spans; a span never crosses a blank line."""
    return re.finditer(
        r"(?<!`)(?P<tick>`+)(?!`)(?P<code>(?:(?!\n\s*\n).)+?)(?<!`)(?P=tick)(?!`)", text, re.S
    )


def unknown_verb(words: Sequence[str], tree: Command) -> tuple[str, list[str]] | None:
    """(command, valid verbs) of the first word the parser would refuse, or None.

    Stops, without an error, at the first word that is not a literal verb: a placeholder, an
    ellipsis, or an option this parser does not know.
    """
    node, path = tree, ["tessera"]
    index = 0
    while index < len(words) and node.verbs:
        word = words[index].rstrip(",.:")
        index += 1
        if word.startswith("-"):
            name, assigned, _ = word.partition("=")
            arity = node.options.get(name, -1)
            values = words[index : index + max(arity, 0)]
            if arity < 0 or any(re.search(r"[\"'<\[]", value) for value in values):
                return None
            index += 0 if assigned else arity
            continue
        choices = word.split("|")
        if not all(_VERB.fullmatch(choice) for choice in choices):
            # "a|b|" is cut off by a line break or placeholder: check the literal ones only.
            choices = [choice for choice in choices if _VERB.fullmatch(choice)]
            if "|" not in word:
                return None
        for choice in choices:
            if choice not in node.verbs:
                return " ".join([*path, choice]), sorted(node.verbs)
        if len(choices) != 1 or "|" in word:
            return None
        node = node.verbs[choices[0]]
        path.append(choices[0])
    return None


def check_cli_verbs(root: Path, paths: Iterable[Path], tree: Command | None = None) -> list[str]:
    """Documented ``tessera`` commands that the real parser does not have."""
    if tree is None:
        try:
            tree = load_cli(root)
        except RuntimeError as error:
            return [str(error)]
    errors = []
    for source in paths:
        for call in cli_invocations(source.read_text(encoding="utf-8")):
            unknown = unknown_verb(call.words, tree)
            if unknown:
                errors.append(
                    f"{source.relative_to(root)}:{call.line}: unknown command `{unknown[0]}`"
                    f" (expected one of: {', '.join(unknown[1])})"
                )
    return errors


# --- Refusal codes ---------------------------------------------------------------------------

_CODE = r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+"
_TICKED = rf"`{_CODE}`"
# `a`, `b` or `c`
_CODES = rf"(?P<codes>{_TICKED}(?:(?:\s*[,/]\s*(?:(?:or|and)\s+)?|\s+(?:or|and)\s+){_TICKED})*)"
_NAMED = r"(?:(?:refusal|rejection|error|reason)\s+codes?|(?:refusal|rejection)\s+reasons?)"
_HTTP = r"(?:(?:HTTP\s+)?4\d\d:?,?\s+)?"
# "with the typed refusal code"
_NAMING = (
    r"(?:\s+(?:a|an|the|its))?(?:\s+(?:typed|named|stable|closed|new))?"
    r"(?:\s+(?:refusal|reason|error))?(?:\s+codes?)?"
)
_CONTEXTS = tuple(
    re.compile(pattern, re.I)
    for pattern in (
        # refused `x`; refused as `x`; refused with the typed code `x`; the stage fails `x`.
        # "A refused `x`" names the thing refused, so it is left out.
        r"(?<!\ba\s)(?<!\ban\s)(?<!\bthe\s)(?<!\bevery\s)\b(?:refused|rejected|denied)"
        rf"(?:\s+(?:with|as))?{_NAMING}[:,]?\s+\(?{_HTTP}{_CODES}",
        rf"\bfails\s+{_CODES}",
        rf"\bheld\s+(?:with|as){_NAMING}\s+{_CODES}",
        # refuses with `x`. A bare "refuses `x`" usually names an input, not a code.
        rf"\b(?:refuses?|refusing|rejects?)\s+(?:with|as){_NAMING}\s+{_HTTP}{_CODES}",
        # refuses a stale plan (`x`)
        r"\b(?:refus(?:e|es|ed|al|als|ing)|reject(?:s|ed|ion|ions)?|denied)\b"
        rf"[^`.;:()|]{{0,80}}\({_HTTP}{_CODES}\)",
        # refusal code `x`; reason codes: `x`, `y`
        rf"\b{_NAMED}\s*[:(]?\s*(?:is|are)?\s*{_CODES}",
        # 409 `x`
        rf"\b4\d\d:?\s+\(?{_CODES}",
        # the `x` refusal
        rf"{_CODES}\s+(?:refusals?|rejections?|refusal\s+codes?|error\s+codes?)\b",
    )
)
_CODE_HEADER = re.compile(
    r"(?:(?:refusal|error|reason|rejection)\s+)?codes?(?:\s+when\b.*)?|refusals?|rejections?", re.I
)
_CODE_HEADING = re.compile(rf"^\s{{0,3}}#+\s.*\b{_NAMED}\b", re.I)


class DocumentedCode(NamedTuple):
    line: int
    code: str


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def _leading_codes(text: str) -> list[str]:
    match = re.match(_CODES, text)
    return re.findall(_CODE, match["codes"]) if match else []


def documented_refusal_codes(text: str) -> list[DocumentedCode]:
    """Codes the text says are returned by a refusal: code tables, lists under a "refusal codes"
    heading, and sentences that say so. Other snake_case names are not refusal codes."""
    outside, _ = _split_fences(text)
    found: set[tuple[int, str]] = set()
    lines = outside.splitlines()
    columns: list[int] = []
    in_table = in_section = False
    for index, line in enumerate(lines):
        if re.match(r"^\s{0,3}#+\s", line):
            in_section = bool(_CODE_HEADING.match(line))
        if not line.strip().startswith("|"):
            in_table = False
            bullet = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$", line)
            if in_section and bullet:
                found.update((index + 1, code) for code in _leading_codes(bullet[1]))
            continue
        cells = _cells(line)
        if not in_table:
            in_table = True
            columns = [
                number
                for number, cell in enumerate(cells)
                if _CODE_HEADER.fullmatch(cell.strip("*` "))
            ]
        for number in columns:
            if number < len(cells):
                found.update((index + 1, code) for code in _leading_codes(cells[number]))
    for pattern in _CONTEXTS:
        for match in pattern.finditer(outside):
            if re.search(r"\n[\s>]*\n", match[0]):
                continue  # spans two paragraphs
            for code in re.finditer(_CODE, match["codes"]):
                found.add((_line(outside, match.start("codes") + code.start()), code[0]))
    return [DocumentedCode(line, code) for line, code in sorted(found)]


class DefinedCodes(NamedTuple):
    names: set[str]  # in string literals, or built from them
    # Functions, parameters and annotated fields. Docs name these in the same places as codes
    # ("is refused (`check_stage`)"): they are references to code, not codes.
    identifiers: set[str]


_HOLE = "\0"  # an interpolated value that the source does not spell out
_BUILT_CODE = re.compile(rf"(?<![\w{_HOLE}]){_CODE}(?![\w{_HOLE}])")
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_NOT_SOURCE = frozenset((".venv", "build", "dist", "__pycache__", "node_modules"))

_NOTHING = (ast.Name, ast.expr_context, ast.operator)

# What a name may hold: expressions, or None for a value that is not spelled out.
Bindings = dict[str, list[ast.expr | None]]


class _Scope:
    """A module, function, loop or comprehension, inside its ``parent``."""

    def __init__(self, node: ast.AST, parent: _Scope | None) -> None:
        self.node, self.parent = node, parent
        self._rows: list[Bindings] | None = None

    def rows(self) -> list[Bindings]:
        """Alternative bindings: one per iteration of a loop over a literal, else just one."""
        if self._rows is None:
            if isinstance(self.node, ast.For | ast.AsyncFor):
                self._rows = self._loop([self.node])
            elif isinstance(self.node, _COMPREHENSIONS):
                self._rows = self._loop(self.node.generators)
            else:
                self._rows = [_assignments(self.node)]
        return self._rows

    def _loop(self, loops: Sequence[ast.For | ast.AsyncFor | ast.comprehension]) -> list[Bindings]:
        rows: list[Bindings] = [{}]
        for loop in loops:
            items = self._items(loop.iter) or [None]
            rows = [{**row, **_bind(loop.target, item)} for row in rows for item in items]
        return rows

    def _items(self, node: ast.expr) -> list[ast.expr] | None:
        """The elements of a literal collection, also through a name or ``.items()``."""
        pairs = (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "items"
        )
        if pairs:
            node = node.func.value
        if isinstance(node, ast.Name):
            values = self.parent.lookup(node.id) if self.parent else []
            node = values[0] if len(values) == 1 else None
        if isinstance(node, ast.Dict) and None not in node.keys:
            if pairs:
                both = zip(node.keys, node.values, strict=True)
                return [ast.Tuple([key, value], ast.Load()) for key, value in both]
            return node.keys
        if isinstance(node, ast.Tuple | ast.List | ast.Set) and not pairs:
            return node.elts
        return None

    def lookup(self, name: str) -> list[ast.expr | None]:
        scope: _Scope | None = self
        while scope:
            found = [value for row in scope.rows() for value in row.get(name, ())]
            if found:
                return found
            scope = scope.parent
        return []

    def values(self, names: set[str]) -> list[dict[str, str]]:
        """Each combination of strings the names can hold together. Names bound by the same loop
        row stay paired; a name without a literal value is a hole."""
        found: list[dict[str, str]] = [{}]
        scope: _Scope | None = self
        while scope and names:
            here = names.intersection(*scope.rows()) if scope.rows() else set()
            if here:
                order = sorted(here)
                combinations = {
                    combination
                    for row in scope.rows()
                    for combination in itertools.product(
                        *({text for value in row[name] for text in _texts(value)} for name in order)
                    )
                }
                found = [
                    {**known, **dict(zip(order, combination, strict=True))}
                    for known in found
                    for combination in combinations
                ]
                names = names - here
            scope = scope.parent
        return found


def _texts(node: ast.expr | None) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.IfExp):
        return _texts(node.body) + _texts(node.orelse)
    return [_HOLE]


def _bind(target: ast.expr, value: ast.expr | None) -> Bindings:
    """The names an assignment of ``value`` to ``target`` binds."""
    if isinstance(target, ast.Name):
        return {target.id: [value]}
    if (
        isinstance(target, ast.Tuple | ast.List)
        and isinstance(value, ast.Tuple | ast.List)
        and len(target.elts) == len(value.elts)
        and not any(isinstance(item, ast.Starred) for item in target.elts + value.elts)
    ):
        bound: Bindings = {}
        for item, part in zip(target.elts, value.elts, strict=True):
            bound.update(_bind(item, part))
        return bound
    return {node.id: [None] for node in ast.walk(target) if _stored(node)}


def _stored(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)


def _assignments(scope: ast.AST) -> Bindings:
    """Everything a module or function binds itself, not in the scopes nested in it."""
    bound: Bindings = {}
    if isinstance(scope, _FUNCTIONS):
        bound.update({node.arg: [None] for node in ast.walk(scope.args) if hasattr(node, "arg")})
    handled = set()
    body = scope.body if isinstance(scope.body, list) else [scope.body]
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, (*_FUNCTIONS, ast.ClassDef, *_COMPREHENSIONS)):
            continue
        if isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr) and node.value:
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                handled.update(id(name) for name in ast.walk(target))
                for name, values in _bind(target, node.value).items():
                    bound.setdefault(name, []).extend(values)
        elif _stored(node) and id(node) not in handled:
            bound.setdefault(node.id, []).append(None)
        stack.extend(ast.iter_child_nodes(node))
    return bound


def _is_format(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
        and isinstance(node.func.value, ast.Constant)
        and isinstance(node.func.value.value, str)
    )


def _is_built(node: ast.AST) -> bool:
    """An f-string, a ``+`` or a ``"...".format()``."""
    return (
        isinstance(node, ast.JoinedStr)
        or (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add))
        or _is_format(node)
    )


def _pieces(node: ast.AST) -> list[ast.expr]:
    """The expressions whose text becomes part of the text of ``node``."""
    if isinstance(node, ast.JoinedStr):
        return node.values
    if isinstance(node, ast.FormattedValue):
        plain = node.conversion in (-1, ord("s")) and node.format_spec is None
        return [node.value] if plain else []
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [node.left, node.right]
    if isinstance(node, ast.IfExp):
        return [node.body, node.orelse]
    if _is_format(node):
        return [*node.args, *(keyword.value for keyword in node.keywords)]
    return []


def _render(node: ast.AST, values: Mapping[str, str]) -> set[str]:
    """The texts ``node`` can yield, with a hole for each part that is not spelled out."""
    if isinstance(node, ast.Name):
        return {values.get(node.id, _HOLE)}
    if isinstance(node, ast.IfExp):
        return _render(node.body, values) | _render(node.orelse, values)
    if _is_format(node):
        return _render_format(node, values)
    pieces = _pieces(node)
    if not pieces:
        return set(_texts(node))
    return {
        "".join(parts) for parts in itertools.product(*(_render(piece, values) for piece in pieces))
    }


def _render_format(node: ast.Call, values: Mapping[str, str]) -> set[str]:
    arguments: dict[str, ast.expr] = {str(index): arg for index, arg in enumerate(node.args)}
    if any(isinstance(arg, ast.Starred) for arg in node.args):
        arguments = {}
    arguments.update({keyword.arg: keyword.value for keyword in node.keywords if keyword.arg})
    parts: list[set[str]] = []
    automatic = itertools.count()
    try:
        for text, field, spec, conversion in string.Formatter().parse(node.func.value.value):
            parts.append({text})
            if field is not None:
                argument = arguments.get(field or str(next(automatic)))
                plain = argument is not None and not spec and conversion in (None, "s")
                parts.append(_render(argument, values) if plain else {_HOLE})
    except ValueError:  # not a valid format string
        return {_HOLE}
    return {"".join(texts) for texts in itertools.product(*parts)}


def _built_codes(node: ast.AST, scope: _Scope) -> tuple[set[str], set[int]]:
    """(codes the expression can yield, ids of the nodes that are only a part of it)."""
    inner = list(_pieces(node))  # a copy: the tree must not grow
    for piece in inner:  # grows while it is walked
        inner.extend(_pieces(piece))
    names = {piece.id for piece in inner if isinstance(piece, ast.Name)}
    texts = {text for values in scope.values(names) for text in _render(node, values)}
    return {code for text in texts for code in _BUILT_CODE.findall(text)}, set(map(id, inner))


def _module_codes(tree: ast.Module, defined: DefinedCodes) -> None:
    skipped: set[int] = set()  # parts of an expression already read whole
    stack: list[tuple[ast.AST, _Scope]] = [(tree, _Scope(tree, None))]
    while stack:  # parents first
        node, scope = stack.pop()
        if not isinstance(node, ast.AST):  # e.g. the names in a `global`
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                defined.names.update(re.findall(rf"\b{_CODE}\b", node.value))
            continue
        if isinstance(node, (*_FUNCTIONS, ast.For, ast.AsyncFor, *_COMPREHENSIONS)):
            scope = _Scope(node, scope)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            defined.identifiers.add(node.name)
        elif isinstance(node, ast.arg):
            defined.identifiers.add(node.arg)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined.identifiers.add(node.target.id)
        elif _is_built(node) and id(node) not in skipped:
            codes, parts = _built_codes(node, scope)
            defined.names.update(codes)
            skipped |= parts
        # Bare names make up most of a tree and hold nothing.
        for value in vars(node).values():
            if type(value) is list:
                stack.extend((item, scope) for item in value if type(item) is not ast.Name)
            elif isinstance(value, ast.AST) and not isinstance(value, _NOTHING):
                stack.append((value, scope))


def defined_refusal_codes(root: Path) -> DefinedCodes:
    """Every name that code under ``src/`` or ``packages/`` spells out in a string.

    That is a string literal, or an f-string, ``+`` or ``.format()`` whose parts are literals:
    directly, or through a name assigned or looped over literals (``for item, suffix in
    (("poll_gap", "_below_minimum"), ...)``). A name with a part known only at run time is not
    defined; guessing it would accept almost any documented name. Docstrings and comments do not
    count either: naming a code there does not return it. Raises ``RuntimeError`` for a file that
    is not valid Python.
    """
    defined = DefinedCodes(set(), set())
    for base in ("src", "packages"):
        for path in sorted((root / base).rglob("*.py")):
            relative = path.relative_to(root)
            if _NOT_SOURCE.intersection(relative.parts):
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except (SyntaxError, ValueError) as error:
                raise RuntimeError(f"cannot parse {relative}: {error}") from error
            _module_codes(tree, defined)
    return defined


def check_refusal_codes(
    root: Path, paths: Iterable[Path], defined: DefinedCodes | None = None
) -> list[str]:
    """Documented refusal codes that no code under ``src/`` or ``packages/`` can return."""
    if defined is None:
        try:
            defined = defined_refusal_codes(root)
        except RuntimeError as error:
            return [str(error)]
    return [
        f"{source.relative_to(root)}:{item.line}: refusal code `{item.code}`"
        " is not defined in src/ or packages/"
        for source in paths
        for item in documented_refusal_codes(source.read_text(encoding="utf-8"))
        if item.code not in defined.names
        and item.code not in defined.identifiers
        and not item.code.startswith("test_")
    ]


# --- Known defects ---------------------------------------------------------------------------

# Doc defects that predate these checks: (check, file, token) -> occurrences. An entry expires:
# once its document is fixed the check fails until the entry is removed. Add none.
KNOWN_DOC_BASELINE: dict[tuple[str, str, str], int] = {
    # The program is `tessera-service-credential`, not a `tessera` subcommand.
    ("cli-verbs", "CHANGELOG.md", "tessera service-credential"): 1,
}


class Reconciled(NamedTuple):
    errors: dict[str, list[str]]  # by check name; anything here fails the run
    warnings: list[str]


def reconcile_baseline(
    results: Mapping[str, Iterable[str]],
    baseline: Mapping[tuple[str, str, str], int] = KNOWN_DOC_BASELINE,
) -> Reconciled:
    """Separate the known defects in ``results`` (findings by check name) from the errors.

    A known defect is a warning only while it occurs exactly as often as the baseline says. More
    occurrences are all errors, and fewer make the entry itself an error. Entries of checks that
    did not run are left alone.
    """
    errors: dict[str, list[str]] = {}
    warnings: list[str] = []
    for name, findings in results.items():
        errors[name] = []
        known: dict[tuple[str, str, str], list[str]] = {
            key: [] for key in baseline if key[0] == name
        }
        ran = True
        for finding in findings:
            # "file:line: message `token` ..."; a check that could not run names no file and line.
            match = re.match(r"(?P<file>.+?):\d+: [^`]*`(?P<token>[^`]+)`", finding)
            ran = ran and (match is not None or name == "links")
            key = (name, match["file"], match["token"]) if match else None
            (known[key] if key in known else errors[name]).append(finding)
        for key, found in known.items():
            expected = baseline[key]
            if len(found) == expected:
                warnings.extend(found)
            elif len(found) > expected:
                errors[name].extend(
                    f"{finding} [found {len(found)} times; the baseline allows {expected}]"
                    for finding in found
                )
            else:
                errors[name].extend(found)
                if ran:
                    errors[name].append(
                        f"stale baseline entry {key}: expected {expected}, found {len(found)};"
                        " update KNOWN_DOC_BASELINE in dev/check_docs.py"
                    )
    return Reconciled(errors, warnings)


# --- Entry point -----------------------------------------------------------------------------

CHECKS: dict[str, Callable[[Path, list[Path]], list[str]]] = {
    "links": check,
    "cli-verbs": check_cli_verbs,
    "refusal-codes": check_refusal_codes,
}


def check_all(
    root: Path, paths: list[Path], checks: Iterable[str] = tuple(CHECKS)
) -> dict[str, list[str]]:
    """Errors by check name, for the selected checks."""
    return {name: CHECKS[name](root, paths) for name in checks}


def _selected(value: str) -> tuple[str, ...]:
    names = {name.strip() for name in value.split(",")}
    if names == {"all"}:
        return tuple(CHECKS)
    if not names <= set(CHECKS):
        raise argparse.ArgumentTypeError(f"expected all, or some of {','.join(CHECKS)}")
    return tuple(name for name in CHECKS if name in names)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--root", type=Path, default=REPOSITORY)
    parser.add_argument(
        "--checks",
        type=_selected,
        default="all",
        metavar="NAMES",
        help=f"all (default), or a comma-separated subset of {','.join(CHECKS)}",
    )
    parser.add_argument(
        "--strict",
        "--no-baseline",
        action="store_true",
        help="fail on the known defects in KNOWN_DOC_BASELINE too",
    )
    args = parser.parse_args(argv)
    paths = inventory(args.root)
    # The baseline describes the checkout this script belongs to, not any other root.
    known = not args.strict and args.root.resolve() == REPOSITORY
    results, warnings = reconcile_baseline(
        check_all(args.root, paths, args.checks), KNOWN_DOC_BASELINE if known else {}
    )
    for warning in warnings:
        print(f"WARNING (baseline): {warning}")
    for errors in results.values():
        for error in errors:
            print(error)
    counts = ", ".join(f"{name}: {len(errors)}" for name, errors in results.items())
    baseline = f" Baseline warnings: {len(warnings)}." if warnings else ""
    print(f"Checked {len(paths)} Markdown files; errors by check: {counts}.{baseline}")
    return int(any(results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
