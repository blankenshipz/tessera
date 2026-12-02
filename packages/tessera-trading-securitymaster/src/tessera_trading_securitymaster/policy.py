"""The final-return rule: a versioned, digest-pinned policy that experiments cite.

When a security stops trading, a backtest must not quietly drop the position at its last
price. This policy says, in advance, what holders ended up with:

* ``acquired`` with cash terms: ``cash_per_share / last_close - 1``;
* ``acquired`` with stock terms and a known acquirer price: ``ratio * acquirer_close /
  last_close - 1``; mixed adds the cash. Without the acquirer price the result is
  ``needs_review`` (never a guess);
* ``acquired`` with no parsed terms: ``acquired_terms_unknown_return`` (default 0.0: the
  last close is usually near the deal price) and flagged;
* ``bankruptcy_or_for_cause``: ``performance_return``. Default -0.30, after Shumway (1997),
  who found NYSE/AMEX performance-related delistings (CRSP codes 500, 520-584) lose about
  30% on average once the missing delisting return is recovered. Set ``nasdaq_performance_
  return`` for Nasdaq names (-0.55 in Shumway and Warther 1999) or ``performance_return:
  -1.0`` for the most conservative choice;
* ``voluntary``: ``voluntary_return`` (default -0.30: CRSP code 570 "company request" is in
  Shumway's performance group); ``unknown``: ``unknown_return`` (default -0.30, so a
  missing explanation never flatters a backtest);
* ``exchange_move``: not terminal; no final return.

Sources: Shumway, T. (1997) "The Delisting Bias in CRSP Data", Journal of Finance 52(1),
327-340; Shumway, T. and Warther, V. (1999) "The Delisting Bias in CRSP's Nasdaq Data and
Its Implications for the Size Effect", Journal of Finance 54(6), 2361-2379; Beaver, W.,
McNichols, M. and Price, R. (2007) "Delisting Returns and Their Effect on Accounting-Based
Market Anomalies", Journal of Accounting and Economics 43(2-3), 341-368.

The policy is canonical JSON; ``policy_ref`` is ``{policy_id}@{sha256}``. An experiment
cites the ref; ``resolve_policy`` refuses a ref whose digest does not match the content.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ._scope import digest

POLICY_VERSION = "tessera-secmaster-final-return-v1"
Return = Annotated[float, Field(ge=-1.0, le=10.0)]


class PolicyError(ValueError):
    """A policy ref that does not pin, or a policy that does not validate."""


class FinalReturnPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["tessera-secmaster-final-return-v1"] = POLICY_VERSION
    policy_id: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")] = (
        "textbook-default"
    )
    description: Annotated[str, StringConstraints(max_length=1000)] = (
        "Shumway (1997) style: -30% for performance-related delistings with no final price."
    )
    performance_return: Return = -0.30
    nasdaq_performance_return: Return | None = None
    voluntary_return: Return = -0.30
    unknown_return: Return = -0.30
    acquired_terms_unknown_return: Return = 0.0
    # Price used for the acquirer leg of a stock deal: its close on the effective date.
    acquirer_price: Literal["close_on_effective_date"] = "close_on_effective_date"
    # A parsed deal term below this confidence is used only after an owner resolution. It
    # cannot be switched off: a policy that says false does not validate (review F-M3).
    require_high_confidence_terms: Literal[True] = True
    # How far from the vendor delisting date an EDGAR filing may be to explain it.
    match_days_before: Annotated[int, Field(ge=0, le=730)] = 180
    match_days_after: Annotated[int, Field(ge=0, le=365)] = 60
    sources: tuple[str, ...] = (
        "Shumway 1997, J. Finance 52(1):327-340",
        "Shumway and Warther 1999, J. Finance 54(6):2361-2379",
        "Beaver, McNichols and Price 2007, J. Accounting and Economics 43:341-368",
    )

    def content(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    @property
    def digest(self) -> str:
        return digest(self.content())

    @property
    def ref(self) -> str:
        return f"{self.policy_id}@{self.digest}"


DEFAULT_POLICY = FinalReturnPolicy()
CONSERVATIVE_POLICY = FinalReturnPolicy(
    policy_id="conservative-total-loss",
    description="Every performance, voluntary or unexplained delisting is a total loss.",
    performance_return=-1.0,
    voluntary_return=-1.0,
    unknown_return=-1.0,
)
BUILTIN_POLICIES = {p.ref: p for p in (DEFAULT_POLICY, CONSERVATIVE_POLICY)}


def policy_from(content: dict[str, Any]) -> FinalReturnPolicy:
    try:
        return FinalReturnPolicy.model_validate(content)
    except ValueError as error:
        raise PolicyError(f"the final-return policy is invalid: {error}") from None


def resolve_policy(
    ref: str, known: dict[str, FinalReturnPolicy] | None = None
) -> FinalReturnPolicy:
    """The policy a ref pins, refusing a digest that does not match its content."""
    policy_id, _, pinned = (ref or "").partition("@")
    pool = {**BUILTIN_POLICIES, **(known or {})}
    policy = pool.get(ref)
    if policy is None:
        same_id = [p for p in pool.values() if p.policy_id == policy_id]
        if same_id:
            raise PolicyError(
                f"policy_digest_mismatch: {policy_id} is pinned at {pinned or '(none)'}, "
                f"its content digests to {same_id[0].digest}"
            )
        raise PolicyError(f"policy_unknown: no policy {ref!r}")
    if policy.digest != pinned:
        raise PolicyError("policy_digest_mismatch: the stored policy changed under its ref")
    return policy
