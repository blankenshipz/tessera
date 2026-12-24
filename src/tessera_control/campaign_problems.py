"""Coded validation problems of a campaign request: every one found, not only the first.

A :class:`Problem` is a stable ``code``, the ``path`` of the field it is about (relative to the
campaign spec, for example ``stages[2].inputs[0].stage``; a field outside the spec keeps its own
name, for example ``predecessors.data``) and the plain-words ``message``. They are produced in
three phases, and a phase runs only when the one before it found nothing, because it reads what
that one established:

1. the request's shape: pydantic's own field errors, whose code is pydantic's error type;
2. the spec's structure (``campaign_models.validate_structure``);
3. references, against the control plane (``CampaignStore._check_references``).

The refusal keeps the exception type, HTTP status and leading text of the first problem, so a
caller that reads only ``detail`` sees what it always saw; ``problems`` is additive.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any

from .store import StoreError

_log = logging.getLogger(__name__)

# How many problems a response lists. ``problem_count`` always gives the full number.
MAX_REQUEST_PROBLEMS = 20  # a 422 body
MAX_REFUSAL_PROBLEMS = 100  # a validate or submit refusal
_MAX_MESSAGE = 1000
_SUMMARY_PROBLEMS = 9
_SUMMARY_MESSAGE = 200


@dataclass(frozen=True)
class Problem:
    code: str
    path: str
    message: str

    def as_json(self) -> dict[str, str]:
        return {"code": self.code, "path": self.path, "message": self.message[:_MAX_MESSAGE]}


def summary(problems: Sequence[Problem]) -> str:
    """The first problem's own message, then the others in brief. A single problem reads
    exactly as it did before problems were collected."""
    first, *rest = problems
    if not rest:
        return first.message
    shown = "; ".join(
        f"{item.path}: {item.message[:_SUMMARY_MESSAGE]}" for item in rest[:_SUMMARY_PROBLEMS]
    )
    more = "; ..." if len(rest) > _SUMMARY_PROBLEMS else ""
    noun = "problem" if len(rest) == 1 else "problems"
    return f"{first.message} ({len(rest)} more {noun}: {shown}{more})"


class SpecProblems(ValueError):  # noqa: N818 - a set of problems, raised as one ValueError
    """Every structural problem of a spec, in a fixed order."""

    def __init__(self, problems: Iterable[Problem]) -> None:
        self.problems = tuple(problems)
        super().__init__(summary(self.problems))


def distinct(problems: Iterable[Problem]) -> list[Problem]:
    """``problems`` in order without exact repeats."""
    return list(dict.fromkeys(problems))


def body_fields(problems: Sequence[Problem], limit: int = MAX_REFUSAL_PROBLEMS) -> dict[str, Any]:
    """The additive response fields that carry ``problems``."""
    fields: dict[str, Any] = {
        "problems": [item.as_json() for item in problems[:limit]],
        "problem_count": len(problems),
    }
    if len(problems) > limit:
        fields["problems_truncated"] = True
    return fields


# -- reference checks -------------------------------------------------------------------


def _error_code(error: StoreError, default: str) -> str:
    code = getattr(error, "code", None)
    return code if isinstance(code, str) and code else default


class Refusals:
    """Runs reference checks. With ``collect`` every ``StoreError`` is kept and the rest still
    run; without it the first one propagates, for callers that need only a yes or no."""

    def __init__(self, collect: bool = True) -> None:
        self.collect = collect
        self._errors: list[StoreError] = []
        self._problems: list[Problem] = []

    def run(
        self, code: str, path: str, check: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> bool:
        """True when ``check`` passed. ``code`` is used unless the refusal has its own."""
        try:
            check(*args, **kwargs)
        except sqlite3.OperationalError:
            raise  # storage trouble is transient, never a verdict on the spec
        except StoreError as error:
            if not self.collect:
                raise
            self.add(code, path, error)
            return False
        except Exception as error:
            # A check that breaks on a spec already refused must not hide that refusal.
            if not self._errors:
                raise
            # The type only: an exception's text may repeat a submitted value.
            _log.warning(
                "campaign check %s at %s broke after a refusal: %s",
                code,
                path,
                type(error).__name__,
            )
            return False
        return True

    def add(self, code: str, path: str, error: StoreError) -> None:
        self._errors.append(error)
        self._problems.append(Problem(_error_code(error, code), path, str(error)))

    def raise_found(self) -> None:
        """Raise the first refusal, unchanged in type, carrying every problem."""
        if not self._errors:
            return
        problems = distinct(self._problems)
        error = self._errors[0]
        if len(problems) > 1:
            error.args = (summary(problems),)
        error.problems = tuple(problems)  # type: ignore[attr-defined]
        raise error from None


# -- request shape ----------------------------------------------------------------------

_SAFE_KEY = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
_REDACTED = "<redacted>"
_MIN_REDACTED = 6
# Fields holding names that a message needs in order to say what is wrong. Any other submitted
# text (environment values, arguments, urls, free text, unknown fields) is never repeated.
_NAME_FIELDS = frozenset(
    {
        "alternate_profiles",
        "backend",
        "campaign_id",
        "code_input",
        "context_input",
        "experiment_id",
        "forbid_providers",
        "input",
        "key",
        "kind",
        "metric",
        "metrics",
        "name",
        "other",
        "output",
        "output_paths",
        "outputs",
        "path",
        "paths",
        "predecessor",
        "profile",
        "provider",
        "reroute_providers",
        "resource_limit_metrics",
        "role",
        "roles",
        "runtime",
        "snapshot_id",
        "stage",
        "stage_keys",
        "test_inputs",
    }
)


# Free text whatever the keys below it are called: ``env: {"key": ...}`` names nothing.
_OPAQUE_FIELDS = frozenset({"append_argv", "args", "argv", "argv_template", "command", "env"})
_WORD = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")


def safe_key(part: str) -> str:
    """A location part as a path may show it: a plain key, or ``<key>`` for anything else."""
    return part if _SAFE_KEY.fullmatch(part) else "<key>"


@lru_cache(maxsize=1)
def _vocabulary() -> frozenset[str]:
    """The request schema's own words: every literal value and field name. A message is written
    in them, so a submitted value that equals one (``data_class: public``) says nothing private."""
    from .campaign_models import ApproveCampaign, SubmitCampaign  # they import this module

    words: set[str] = set()
    pending: list[Any] = [SubmitCampaign.model_json_schema(), ApproveCampaign.model_json_schema()]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            for literal in (node.get("const"), *_as_list(node.get("enum"))):
                if isinstance(literal, str):
                    words.add(literal)
            if isinstance(node.get("properties"), dict):
                words.update(node["properties"])
            pending.extend(node.values())
    return frozenset(words)


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _private_texts(body: Any) -> set[str]:
    """Submitted strings no message may repeat. Walks without recursion: a body may nest as
    deeply as its sender likes."""
    names: set[str] = set()
    others: set[str] = set()
    pending: list[tuple[Any, bool, bool]] = [(body, False, False)]  # value, is a name, opaque
    while pending:
        value, named, opaque = pending.pop()
        if isinstance(value, str):
            (names if named else others).add(value)
        elif isinstance(value, Mapping):
            for key, item in value.items():
                below = opaque or key in _OPAQUE_FIELDS
                pending.append((item, not below and key in _NAME_FIELDS, below))
        elif isinstance(value, list | tuple):
            pending.extend((item, named, opaque) for item in value)
    return {text for text in others - names - _vocabulary() if len(text) >= _MIN_REDACTED}


def _spans(message: str, text: str) -> Iterator[tuple[int, int]]:
    """Where ``text`` stands in ``message`` as whole words, not as a part of a longer word."""
    start = message.find(text)
    while start >= 0:
        end = start + len(text)
        joined_before = start > 0 and message[start - 1] in _WORD and text[0] in _WORD
        joined_after = end < len(message) and message[end] in _WORD and text[-1] in _WORD
        if joined_before or joined_after:
            start = message.find(text, start + 1)
        else:
            yield start, end
            start = message.find(text, end)


def _redact(messages: Sequence[str], private: Iterable[str]) -> list[str]:
    """``messages`` without any private text, as it is or as ``repr`` writes it. The private
    texts are gone through once for all messages; there may be very many of them."""
    everything = "\n".join(messages)
    present = {form for text in private for form in (text, repr(text)[1:-1]) if form in everything}
    redacted = []
    for message in messages:
        parts, done = [], 0
        for start, end in sorted(span for form in present for span in _spans(message, form)):
            if start >= done:
                parts += [message[done:start], _REDACTED]
            done = max(done, end)
        redacted.append("".join([*parts, message[done:]]))
    return redacted


def _is_tag(node: Any, loc: Sequence[Any], index: int, missing: bool) -> bool:
    """A union adds its tag to a location (the spec version, an input's kind). It is a part the
    submitted value does not have there, unless it names the missing field. A tag may also equal
    a field's name (an input of kind ``stage`` has a ``stage``): then what follows it belongs to
    ``node`` itself, not to that field's plain value."""
    last = index == len(loc) - 1
    if not isinstance(node, Mapping) or loc[index] not in node:
        return not (missing and last)
    if last or isinstance(node[loc[index]], Mapping | list | tuple):
        return False
    return loc[index + 1] in node or (missing and index + 1 == len(loc) - 1)


def _field_path(error: Mapping[str, Any], body: Any) -> str:
    """The path of a pydantic location, without the tags of unions."""
    loc = tuple(error.get("loc") or ())
    if loc and loc[0] != "body":
        if loc[0] in ("query", "path", "header", "cookie"):
            return ".".join(str(part) for part in loc)
    else:
        loc = loc[1:]
    path, node = "", body
    for index, part in enumerate(loc):
        if isinstance(part, int):
            if body is not None and not isinstance(node, list | tuple):
                continue
            path += f"[{part}]"
            node = node[part] if node is not None and part < len(node) else None
            continue
        # Without the submitted body nothing tells a tag from a field: keep every part.
        if body is not None and _is_tag(node, loc, index, error.get("type") == "missing"):
            continue
        name = safe_key(part)
        path += f".{name}" if path else name
        node = node.get(part) if isinstance(node, Mapping) else None
    return path.removeprefix("spec.") or "body"


def _message(error: Mapping[str, Any]) -> str:
    if error.get("type") == "union_tag_invalid":  # pydantic's text repeats the submitted tag
        expected = (error.get("ctx") or {}).get("expected_tags", "")
        return f"Input tag does not match any of the expected tags: {expected}"
    return str(error.get("msg", "")).removeprefix("Value error, ")


def request_problems(
    errors: Iterable[Mapping[str, Any]], body: Any, limit: int = MAX_REFUSAL_PROBLEMS
) -> list[Problem]:
    """Pydantic ``errors()`` as problems. Neither ``input`` nor ``ctx`` is ever copied, and
    submitted text other than names is redacted from the messages. Only the first ``limit``, the
    ones a response lists, keep a message; the rest are there to be counted."""
    found: list[Problem] = []
    for error in errors:
        cause = (error.get("ctx") or {}).get("error")
        if isinstance(cause, SpecProblems):
            found.extend(cause.problems)
        else:
            path = _field_path(error, body)
            found.append(Problem(str(error.get("type", "")), path, _message(error)))
    listed = found[:limit]
    messages = _redact([item.message for item in listed], _private_texts(body))
    return [
        *(replace(item, message=text) for item, text in zip(listed, messages, strict=True)),
        *(replace(item, message=_REDACTED) for item in found[limit:]),
    ]


def argument_problems(errors: Iterable[Mapping[str, Any]], arguments: Any) -> list[str]:
    """Pydantic ``errors()`` of a tool call's arguments as ``path: message [type]`` lines, with no
    submitted value in them. ``arguments`` is what the caller sent."""
    listed = list(errors)[:MAX_REQUEST_PROBLEMS]
    messages = _redact([_message(error) for error in listed], _private_texts(arguments))
    return [
        ".".join(
            str(part) if isinstance(part, int) else safe_key(part) for part in error.get("loc", ())
        )
        + f": {message} [{error.get('type', '')}]"
        for error, message in zip(listed, messages, strict=True)
    ]


def request_refusal(error: Any, body: Any) -> StoreError:
    """A ``ValidationError`` met inside the store: the first error's text, every problem."""
    errors = error.errors()
    first = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))[:200]
    refusal = StoreError(f"Invalid campaign request: {location}: {str(first.get('msg', ''))[:200]}")
    refusal.problems = tuple(request_problems(errors, body))  # type: ignore[attr-defined]
    return refusal


# Every route that takes or acts on a campaign, or takes a campaign spec.
_CAMPAIGN_PATH = re.compile(
    r"/(campaigns|projects/[^/]+/"
    r"(campaigns|campaign-specs|campaign-report|standing-approvals|submission-approvals))(/.*)?"
)


def is_campaign_path(path: str) -> bool:
    return _CAMPAIGN_PATH.fullmatch(path) is not None


def request_error_body(errors: Iterable[Mapping[str, Any]], body: Any) -> dict[str, Any]:
    """The 422 body of a campaign route: the long-standing ``detail`` plus coded problems."""
    return {
        "detail": "Invalid request.",
        "code": "invalid_request",
        **body_fields(request_problems(errors, body, MAX_REQUEST_PROBLEMS), MAX_REQUEST_PROBLEMS),
    }
