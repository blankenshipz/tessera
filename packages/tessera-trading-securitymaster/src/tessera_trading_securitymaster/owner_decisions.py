"""The security master's contribution to the owner inbox: its proposals and how to decide them.

Every call goes to the handler of the matching route, so its authorization, its checks and its
refusals are the same whichever way the owner decides. ``api.build_router`` carries
:func:`owner_decision_source` for core's ``trading_plugins.owner_decision_sources``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import cache
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter

from tessera_control.trading_plugins import OwnerDecisionSource

_LIST = "/proposals"
_REJECT = "/proposals/{proposal_id}/reject"
_APPROVE = {
    "build": "/builds/{proposal_id}/run",
    "policy": "/policies/{proposal_id}/approve",
    "resolution": "/resolutions/{proposal_id}/approve",
}


def owner_decision_source(
    build_router: Callable[[], APIRouter], prefix: str
) -> OwnerDecisionSource:
    """The source that answers through the handlers of ``build_router()``, built on first use."""

    @cache
    def handlers() -> Mapping[tuple[str, str], Callable[..., Any]]:
        return {
            (method, route.path): route.endpoint
            for route in build_router().routes
            for method in route.methods
        }

    def proposals(*, actor: dict[str, Any], store: Any) -> list[dict[str, Any]]:
        read = handlers()["GET", prefix + _LIST]
        return read(actor=actor, store=store, kind=None, as_of_cursor=None)["proposals"]

    def decide(
        path: str,
        *,
        proposal_id: str,
        expected_digest: str,
        rationale: str | None,
        actor: dict[str, Any],
        key: str,
        store: Any,
    ) -> Any:
        return handlers()["POST", prefix + path](
            proposal_id=proposal_id,
            body=SimpleNamespace(expected_digest=expected_digest, rationale=rationale),
            actor=actor,
            key=key,
            store=store,
        )

    def approve(*, kind: str, **decision: Any) -> Any:
        return decide(_APPROVE[kind], **decision)

    def reject(*, kind: str, **decision: Any) -> Any:
        return decide(_REJECT, **decision)

    return OwnerDecisionSource(
        label="security-master",
        subject_prefix="security_master",
        proposals=proposals,
        approve=approve,
        reject=reject,
    )
