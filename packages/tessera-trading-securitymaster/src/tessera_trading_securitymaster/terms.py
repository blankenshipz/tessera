"""Best-effort reading of deal terms from filing text. Never guesses.

Recognised patterns (U.S. merger and spin-off boilerplate):

* cash: ``the right to receive $54.20 in cash``, ``$54.20 per share in cash``,
  ``cash consideration of $54.20 per share``;
* stock: ``the right to receive 0.6545 shares of Acquirer common stock``,
  ``an exchange ratio of 0.6545``;
* spin-off: ``one share of SpinCo common stock for every three shares of Parent``.

A result is ``high`` confidence only when every kind found has exactly one distinct value
and the text has no election or proration language. Anything else is ``low`` with
``needs_review``: the owner resolves it, the parser never picks one of several numbers.

A text in which the filer calls itself the buyer (``the Company completed its acquisition
of ...``) carries the note ``filer_is_acquirer``. It says whose deal the terms are, not how
well they were read, so it changes no confidence; the resolver uses it (``master.py``).

``implausible_deal_return`` bounds the return that deal terms may imply.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

_WORDS = {
    "a": 1.0,
    "one": 1.0,
    "two": 2.0,
    "three": 3.0,
    "four": 4.0,
    "five": 5.0,
    "six": 6.0,
    "seven": 7.0,
    "eight": 8.0,
    "nine": 9.0,
    "ten": 10.0,
    "twenty": 20.0,
}
_NUM = r"(\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten|twenty)"
_MONEY = r"\$\s?(\d{1,5}(?:,\d{3})*(?:\.\d{1,6})?)"
_TAG = re.compile(r"<[^>]{0,2000}>")
_SPACE = re.compile(r"\s+")
_SENTENCE = re.compile(r"(?<=[.;])\s+(?=[A-Z(])")
_CASH = (
    re.compile(_MONEY + r"\s*(?:per share\s*)?,?\s*(?:net\s+)?in cash", re.I),
    re.compile(r"cash (?:consideration|payment|amount) of " + _MONEY, re.I),
    re.compile(_MONEY + r" per share,? (?:payable )?in cash", re.I),
)
_RATIO = (
    re.compile(
        r"(?:right to receive|converted into|exchanged for)\s+(?:\$[\d.,]+ in cash and\s+)?"
        + _NUM
        + r"\s+(?:of a\s+)?(?:validly issued, fully paid and non-?assessable\s+)?shares?\s+of\b",
        re.I,
    ),
    re.compile(r"exchange ratio\W{0,3}(?:of|equal to|is|was|being)?\s*(\d+\.\d+|\d+)", re.I),
    re.compile(r"\band\s+" + r"(\d+\.\d+)" + r"\s+(?:of a\s+)?shares?\s+of\b", re.I),
)
_SPIN = re.compile(
    _NUM + r"\s+shares?\s+of\s+.{1,120}?\s+for\s+(?:each|every)\s+" + _NUM + r"\s+shares?\b",
    re.I,
)
_ACQUIRER = re.compile(
    r"(?:wholly[- ]owned (?:direct |indirect )?subsidiary of|acquired by|acquisition by)\s+"
    r"([A-Z][A-Za-z0-9.&'\- ]{1,80}?)\s*(?:\(|,|;|\.\s| a [A-Z]| an [A-Z]|$)"
)
_ELECTION = re.compile(r"\b(cash election|stock election|proration|elect to receive)\b", re.I)
_BANKRUPTCY = re.compile(r"\b(chapter 11|chapter 7|voluntary petitions?|bankruptcy court)\b", re.I)
_VOLUNTARY = re.compile(r"\bvoluntar(?:y|ily)\s+(?:withdraw|delist|delisting)", re.I)
_SPIN_WORD = re.compile(r"\b(spin-?off|spun off|separation and distribution)\b", re.I)
_MERGER_WORD = re.compile(
    r"\b(agreement and plan of merger|merger agreement|completed (?:the|its) (?:merger|acquisition)"
    r"|consummated the merger|tender offer)\b",
    re.I,
)
_THE_FILER = r"(?:\bthe\s+[\"'\u201c]?(?:company|registrant)[\"'\u201d]?\)?|\bwe)"
_FILER_BUYS = (
    re.compile(
        _THE_FILER + r",?\s+(?:has\s+)?(?:completed|consummated|closed)\s+(?:the|its|our)\s+"
        r"(?:previously[- ]announced\s+)?(?:acquisition|purchase)\s+of\b"
        r"(?!\s+the\s+(?:company|registrant)\b)",
        re.I,
    ),
    re.compile(
        r"\b(?:became|becoming|as|is now)\s+an?\s+(?:direct\s+|indirect\s+)?wholly[- ]owned\s+"
        r"(?:direct\s+|indirect\s+)?subsidiary\s+of\s+the\s+(?:company|registrant)\b",
        re.I,
    ),
)
FILER_IS_ACQUIRER = "filer_is_acquirer"

# A deal closes near the target's last price, so a return beyond this, in either direction, is
# more likely the wrong document, share basis or company than a gain. Not a policy field: it
# decides when a number needs an owner, never what the number is.
MAX_PLAUSIBLE_DEAL_RETURN = 0.25
DEAL_RETURN_IMPLAUSIBLE = "deal_return_implausible"


def implausible_deal_return(value: float) -> bool:
    """True when a deal-derived final return needs an owner before it is used."""
    return not abs(value) <= MAX_PLAUSIBLE_DEAL_RETURN + 1e-9


@dataclass(frozen=True)
class Terms:
    consideration: str = "unknown"  # cash | stock | mixed | unknown
    cash_per_share: float | None = None
    exchange_ratio: float | None = None
    spinoff_ratio: float | None = None  # new shares per parent share
    acquirer_name: str | None = None
    election: bool = False
    mentions_merger: bool = False
    mentions_bankruptcy: bool = False
    mentions_voluntary_delisting: bool = False
    mentions_spinoff: bool = False
    confidence: str = "low"
    needs_review: bool = True
    notes: tuple[str, ...] = field(default_factory=tuple)


def html_to_text(content: bytes, *, limit: int = 4_000_000) -> str:
    text = content[:limit].decode("utf-8", errors="replace")
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = _TAG.sub(" ", text)
    return _SPACE.sub(" ", html.unescape(text)).strip()


def _number(token: str) -> float:
    lowered = token.lower()
    return _WORDS[lowered] if lowered in _WORDS else float(token.replace(",", ""))


def parse_terms(text: str) -> Terms:
    sentences = _SENTENCE.split(text)
    cash: set[float] = set()
    ratios: set[float] = set()
    spins: set[float] = set()
    for sentence in sentences:
        lowered = sentence.lower()
        if "share" not in lowered and "right to receive" not in lowered:
            continue
        if "cash" in lowered:
            for pattern in _CASH:
                cash.update(_number(m.group(1)) for m in pattern.finditer(sentence))
        if any(
            w in lowered
            for w in ("right to receive", "converted into", "exchange ratio", "exchanged for")
        ):
            for pattern in _RATIO:
                for match in pattern.finditer(sentence):
                    value = _number(match.group(1))
                    if 0 < value < 1000:
                        ratios.add(value)
        if _SPIN_WORD.search(sentence) or "distribut" in lowered:
            for match in _SPIN.finditer(sentence):
                new, old = _number(match.group(1)), _number(match.group(2))
                if new > 0 and old > 0:
                    spins.add(round(new / old, 10))
    notes = []
    election = bool(_ELECTION.search(text))
    if election:
        notes.append("election_or_proration")
    if len(cash) > 1:
        notes.append("several_cash_amounts")
    if len(ratios) > 1:
        notes.append("several_exchange_ratios")
    if len(spins) > 1:
        notes.append("several_distribution_ratios")
    if cash and ratios:
        consideration = "mixed"
    elif cash:
        consideration = "cash"
    elif ratios:
        consideration = "stock"
    else:
        consideration = "unknown"
    found_any = bool(cash or ratios or spins)
    confident = found_any and not notes
    if any(pattern.search(text) for pattern in _FILER_BUYS):
        notes.append(FILER_IS_ACQUIRER)  # after ``confident``: whose deal, not how well read
    acquirer = _ACQUIRER.search(text)
    return Terms(
        consideration=consideration,
        cash_per_share=next(iter(cash)) if len(cash) == 1 else None,
        exchange_ratio=next(iter(ratios)) if len(ratios) == 1 else None,
        spinoff_ratio=next(iter(spins)) if len(spins) == 1 else None,
        acquirer_name=acquirer.group(1).strip() if acquirer else None,
        election=election,
        mentions_merger=bool(_MERGER_WORD.search(text)),
        mentions_bankruptcy=bool(_BANKRUPTCY.search(text)),
        mentions_voluntary_delisting=bool(_VOLUNTARY.search(text)),
        mentions_spinoff=bool(_SPIN_WORD.search(text)),
        confidence="high" if confident else "low",
        needs_review=not confident,
        notes=tuple(notes) if found_any else ("no_terms_found", *notes),
    )
