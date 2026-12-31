"""The security master as the data log of delegated decisions.

Core's ``trading_data_delegation`` decides whether a delegation covers a proposal and records the
decision; this adapter tells it what the journal holds and runs the build under the decision's id.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tessera_control.connector_kit import ConnectorError
from tessera_control.store import NotFound
from tessera_control.trading_data_delegation import DataOutcome, TradingDataFacts

from .service import NotFoundError, SecmasterError, SecmasterService

# Refusals after which the recorded decision can never be applied as it was judged. After any
# other one (a hold, another build running) the same decision can be applied later.
FINAL_REFUSALS = frozenset(
    {
        "delegated_policy_changed",
        "proposal_digest_stale",
        "proposal_kind_mismatch",
        "proposal_not_pending",
    }
)


class DelegatedDataLog:
    def __init__(self, service: SecmasterService):
        self._service = service

    def facts(self, proposal_id: str) -> TradingDataFacts:
        try:
            return TradingDataFacts(**self._service.delegated_facts(proposal_id))
        except NotFoundError as error:
            raise NotFound(str(error)) from None

    def outcome(self, decision: Mapping[str, Any]) -> DataOutcome:
        return DataOutcome(
            **self._service.delegated_outcome(decision["decision_id"], decision["proposal_id"])
        )

    def apply(self, decision: Mapping[str, Any]) -> DataOutcome:
        try:
            self._service.apply_delegated(decision)
        except (SecmasterError, ConnectorError) as error:
            code = getattr(error, "code", "connector_not_usable")
            if code in FINAL_REFUSALS:
                return self.abandon(decision, code)
            found = self.outcome(decision)
            if found.state != "not_reached":
                return found
            text = str(error).removeprefix(f"{code}: ")
            return DataOutcome("not_reached", code, text)
        return self.outcome(decision)

    def abandon(self, decision: Mapping[str, Any], reason: str) -> DataOutcome:
        try:
            return DataOutcome(**self._service.abandon_delegated(decision, reason))
        except SecmasterError as error:  # a restore hold: it stays open
            return DataOutcome("not_reached", error.code, str(error).partition(": ")[2])
