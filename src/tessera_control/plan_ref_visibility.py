"""Who sees the locked plan a stored record names.

An experiment that carries a module extension is private (for Trading, the plan; D-6), and its id
and content digest are shown to the instance owner only. Other readers get the record without
them, marked ``plan_ref_withheld``. Anything that cannot be established withholds: a failed owner
lookup, a plan that is not stored, unreadable plan content. Stored rows are never changed, and
digests over a record (``result_digest``) stay those of the stored one.
"""

from __future__ import annotations

import re
from typing import Any

from .research_experiments import experiment_versions

# Set to true beside the emptied fields when something was withheld; absent otherwise.
WITHHELD_KEY = "plan_ref_withheld"
WITHHELD_TEXT = "[withheld]"
# An experiment id, with the digest attached to it if there is one.
_EXPERIMENT_REF = re.compile(r"(rexp_[0-9a-f]+)(?:@[0-9a-f]+)?")
_DIGEST = re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")


# What a holdout claim's ``statistic`` records of its plan. The gate card is a part of it.
_STATISTIC_REFS = ("experiment_id", "plan_digest", "gate_card_digest")


def _searchable(values: Any) -> set[str]:
    """The values long enough to look for elsewhere in a record. A short or malformed value is
    only emptied in place."""
    return {value for value in values if isinstance(value, str) and len(value) >= 32}


def _without(node: Any, refs: set[str]) -> Any:
    """A copy of ``node`` in which no string holds one of ``refs``, at any depth."""
    if isinstance(node, dict):
        return {key: _without(value, refs) for key, value in node.items()}
    if isinstance(node, list):
        return [_without(item, refs) for item in node]
    if isinstance(node, str):
        if node in refs:
            return None
        for ref in refs:
            node = node.replace(ref, WITHHELD_TEXT)
    return node


class PlanRefView:
    """Plan references as one caller may see them, over one open connection."""

    def __init__(self, connection: Any, live: dict[str, Any] | None) -> None:
        self._connection = connection
        self._owner = self._reads_as_owner(live)
        self._private: dict[tuple[str | None, str | None], bool] = {}

    def _reads_as_owner(self, live) -> bool:
        from .research_module_commands import owner_reader

        try:
            # The predicate of ``ResearchDataStore.reads_as_owner``, on this connection.
            return owner_reader(self._connection, live) is True
        except Exception:  # noqa: BLE001 - whatever failed, the caller is not shown to be the owner
            return False

    def _withholds(self, experiment_id: str | None, plan_digest: str | None) -> bool:
        if self._owner is True:
            return False
        key = (experiment_id, plan_digest)
        if key not in self._private:
            try:
                self._private[key] = self._is_private(experiment_id, plan_digest)
            except Exception:  # noqa: BLE001 - an unreadable plan is treated as private
                return True
        return self._private[key]

    def _is_private(self, experiment_id: str | None, plan_digest: str | None) -> bool:
        from .research_experiment_commands import _has_extension

        experiments = set() if experiment_id is None else {experiment_id}
        if plan_digest is not None:
            named = {
                row["experiment_id"]
                for row in self._connection.execute(
                    "SELECT experiment_id FROM experiment_definition_versions "
                    "WHERE content_digest=?",
                    (plan_digest,),
                )
            }
            if not named:
                return True
            experiments |= named
        return not experiments or any(
            not experiment_versions(self._connection, item)
            or _has_extension(self._connection, item)
            for item in experiments
        )

    def hides(self, experiment_id: str) -> bool:
        """Whether this experiment is a private plan that the caller may not be told of."""
        return self._withholds(experiment_id, None)

    def score(self, score: dict[str, Any]) -> dict[str, Any]:
        """A gate score or compute answer; its ``binding`` names the plan."""
        binding = score.get("binding")
        if not isinstance(binding, dict) or not self._withholds(
            binding.get("experiment_id"), binding.get("plan_digest")
        ):
            return score
        hidden = {"plan_digest": None, "experiment_id": None, WITHHELD_KEY: True}
        return {**score, "binding": {**binding, **hidden}}

    def compute_record(self, row: dict[str, Any]) -> dict[str, Any]:
        """A recorded gate compute; it names the plan by digest only."""
        if not self._withholds(None, row.get("plan_digest")):
            return row
        return {**row, "plan_digest": None, WITHHELD_KEY: True}

    def holdout_claim(self, claim: dict[str, Any]) -> dict[str, Any]:
        """A holdout claim; its typed ``statistic`` names the plan that authorised the opening
        and, under a gate card, the digest of that part of the plan."""
        return self._claim(claim)[0]

    def _claim(self, claim: dict[str, Any]) -> tuple[dict[str, Any], set[str]]:
        """The claim as this caller may see it, and the plan references withheld from it."""
        statistic = claim.get("statistic")
        if not isinstance(statistic, dict) or not self._withholds(
            statistic.get("experiment_id"), statistic.get("plan_digest")
        ):
            return claim, set()
        named = [key for key in _STATISTIC_REFS if key in statistic]
        refs = _searchable(statistic[key] for key in named)
        shown = _without(claim, refs)
        hidden = {**dict.fromkeys(named), WITHHELD_KEY: True}
        return {**shown, "statistic": {**shown["statistic"], **hidden}}, refs

    def _bound(self, entry: Any) -> tuple[Any, set[str]]:
        """One ``experiments`` entry of a receipt without the private plan it names, and the
        references withheld: its id, and the digests of every version of that plan."""
        if not isinstance(entry, dict):
            return None, set()
        plan, digest = entry.get("experiment_id"), entry.get("content_digest")
        typed = all(value is None or isinstance(value, str) for value in (plan, digest))
        if typed and not self._withholds(plan, digest):
            return entry, set()
        refs = {plan, digest} if typed else set()
        try:
            for row in experiment_versions(self._connection, plan) if typed else ():
                refs |= {row["content_digest"], row["proposal_digest"]}
        except Exception:  # noqa: BLE001 - the entry itself is emptied all the same
            pass
        hidden = {key: None for key in ("experiment_id", "content_digest") if key in entry}
        return {**entry, **hidden}, _searchable(refs)

    def receipt(self, receipt: dict[str, Any]) -> dict[str, Any]:
        """A campaign receipt. When a holdout claim has its plan withheld, that plan and every
        private plan that ``experiments`` names, in any version, are withheld from the whole
        body, which is then marked: it no longer matches the stored ``receipt_digest``. Any
        other receipt is returned as it is."""
        listed = receipt.get("holdout_claims")
        if not isinstance(listed, list):
            return receipt
        seen = [self._claim(item) if isinstance(item, dict) else (item, set()) for item in listed]
        if all(shown is item for (shown, _refs), item in zip(seen, listed, strict=True)):
            return receipt
        refs = set().union(*(found for _shown, found in seen))
        changed: dict[str, Any] = {}
        if "experiments" in receipt:
            listed = receipt["experiments"]
            bound = [self._bound(item) for item in listed] if isinstance(listed, list) else None
            refs = refs.union(*(found for _shown, found in bound or ()))
            # A section that is not a list cannot be checked, so none of it is shown.
            changed["experiments"] = bound and [_without(shown, refs) for shown, _found in bound]
        changed["holdout_claims"] = [_without(shown, refs) for shown, _refs in seen]
        return {**_without(receipt, refs), **changed, WITHHELD_KEY: True}

    def _private_digest(self, digest: str) -> bool:
        """Whether this is the digest of a private plan's version. Most digests in a text are
        not of an experiment at all, so unlike ``_withholds`` an unknown one is not private."""
        if self._owner is True:
            return False
        try:
            rows = self._connection.execute(
                "SELECT experiment_id FROM experiment_definition_versions "
                "WHERE content_digest=? OR proposal_digest=?",
                (digest, digest),
            ).fetchall()
            return any(self._withholds(row["experiment_id"], None) for row in rows)
        except Exception:  # noqa: BLE001 - what cannot be looked up is treated as private
            return True

    def refusal(self, error: Exception) -> None:
        """Take private plans' ids and version digests out of a refusal's text, in place."""
        text = str(error)
        shown = _EXPERIMENT_REF.sub(
            lambda found: WITHHELD_TEXT if self._withholds(found[1], None) else found[0], text
        )
        shown = _DIGEST.sub(
            lambda found: WITHHELD_TEXT if self._private_digest(found[0]) else found[0], shown
        )
        if shown != text:
            error.args = (shown,)


def visible_claims(
    connection: Any, live: dict[str, Any], claims: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Holdout claims as ``live`` may see them. Only a typed claim names a plan, so the owner is
    looked up only when there is one."""
    if not any("statistic" in claim for claim in claims):
        return claims
    view = PlanRefView(connection, live)
    return [view.holdout_claim(claim) for claim in claims]


__all__ = ["WITHHELD_KEY", "WITHHELD_TEXT", "PlanRefView", "visible_claims"]
