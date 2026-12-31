"""What an approver is shown of a call's arguments: secrets removed, long values cut.

The preview is stored with the approval, so nothing that looks like a secret may be in it. The
rules prefer hiding too much: every hidden or cut place is named, so that an approver knows there
is something they cannot see. The approval itself is bound to the digest of the exact arguments,
never to this preview.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from .token_purpose import provider_key_shaped

REDACTED = "[redacted]"
# Below the store's own limit of 16 KiB, to leave room for the lists of paths.
MAX_SHOWN_BYTES = 12 * 1024
MAX_LISTED_PATHS = 32
MAX_KEY = 80
MAX_DEPTH = 8

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SECRET_WORDS = frozenset(
    "password passwd passphrase pwd secret secrets token tokens apikey authorization auth "
    "bearer cookie cookies credential credentials otp pin signature jwt".split()
)
_SECRET_PAIRS = frozenset(
    {
        ("api", "key"),
        ("access", "key"),
        ("private", "key"),
        ("signing", "key"),
        ("encryption", "key"),
        ("session", "id"),
        ("client", "key"),
    }
)
_PATTERNS = (
    # A private key block, also one that was cut off.
    re.compile(
        r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----.*?(?:-----END [A-Z ]{0,40}-----|\Z)", re.S
    ),
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9+/_.~=-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]*)?"),  # a JWT
    re.compile(
        r"\b(?:gh[pousr]_|github_pat_|glpat-|xox[a-z]-|xapp-|AKIA|ASIA|AIza|ya29\.|npm_|pypi-|hf_)"
        r"[A-Za-z0-9_.-]{8,}"
    ),
    re.compile(r"(?<=://)[^/\s@]{1,512}(?=@)"),  # user:password@ in an address
)
# ``name=value`` in a text: only the value is hidden, so the name says what it was.
_ASSIGNED = re.compile(
    r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key)[\"']?\s{0,4}[:=]\s{0,4})"
    r"([^\s&,;]{1,4096})"
)
_WORD = re.compile(r"[A-Za-z0-9+/_=.-]{8,}")
_OPAQUE = re.compile(r"[A-Za-z0-9+/_=-]{24,}")


def _secret_key(name: str) -> bool:
    words = [w for w in re.split(r"[^a-z0-9]+", _CAMEL.sub("_", name).lower()) if w]
    return bool(_SECRET_WORDS & set(words)) or any(
        pair in _SECRET_PAIRS for pair in zip(words, words[1:], strict=False)
    )


def _opaque(match: re.Match[str]) -> str:
    """A long run of letters and digits mixed is more likely a key than a word."""
    text = match[0]
    kinds = sum(bool(re.search(kind, text)) for kind in ("[a-z]", "[A-Z]", "[0-9]"))
    return REDACTED if kinds >= 2 and re.search("[0-9]", text) else text


def _clean(text: str) -> str:
    """The text without anything shaped like a secret."""
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = _ASSIGNED.sub(lambda m: m[1] + REDACTED, text)
    text = _WORD.sub(lambda m: REDACTED if provider_key_shaped(m[0]) else m[0], text)
    return _OPAQUE.sub(_opaque, text)


class _Preview:
    def __init__(self, text_limit: int, item_limit: int) -> None:
        self.text_limit, self.item_limit = text_limit, item_limit
        self.redacted: list[str] = []
        self.cut: list[str] = []

    def show(self, value: Any, path: str, depth: int = 0) -> Any:
        if isinstance(value, str):
            text = _clean(value)
            if text != value:
                self.redacted.append(path)
            if len(text) > self.text_limit:
                self.cut.append(path)
                more = len(text) - self.text_limit
                text = f"{text[: self.text_limit]} [{more} more characters not shown]"
            return text
        if not isinstance(value, Mapping | list | tuple):
            return value
        if depth >= MAX_DEPTH:
            self.cut.append(path)
            return "[nested deeper than is shown]"
        items = list(value.items()) if isinstance(value, Mapping) else list(enumerate(value))
        if len(items) > self.item_limit:
            self.cut.append(path)
        shown: dict[Any, Any] = {}
        for key, item in items[: self.item_limit]:
            name = _clean(str(key))[:MAX_KEY]
            while name in shown:  # two keys that differ only in what was hidden or cut
                name += "'"
            here = f"{path}.{name}" if path else name
            if name.rstrip("'") != str(key):
                self.redacted.append(here)
            if isinstance(value, Mapping) and _secret_key(str(key)) and item not in (None, "", []):
                self.redacted.append(here)
                shown[name] = REDACTED
            else:
                shown[name] = self.show(item, here, depth + 1)
        return shown if isinstance(value, Mapping) else list(shown.values())


def arguments_preview(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """``{"arguments", "redacted", "not_shown_in_full"}``; the lists name the places."""
    for text_limit, item_limit in ((2000, 50), (400, 30), (80, 15), (20, 5)):
        preview = _Preview(text_limit, item_limit)
        shown = preview.show(arguments, "")
        if len(json.dumps(shown)) <= MAX_SHOWN_BYTES:
            break
    else:
        shown, preview.cut = "[too large to show]", ["everything"]

    def listed(paths: list[str]) -> list[str]:
        unique = [path[:120] or "everything" for path in dict.fromkeys(paths)]
        more = len(unique) - MAX_LISTED_PATHS
        rest = [f"and {more} more places"] if more > 0 else []
        return unique[:MAX_LISTED_PATHS] + rest

    return {
        "arguments": shown,
        "redacted": listed(preview.redacted),
        "not_shown_in_full": listed(preview.cut),
    }


__all__ = ["REDACTED", "arguments_preview"]
