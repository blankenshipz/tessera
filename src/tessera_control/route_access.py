"""Route access table: which kind of principal each control-API route is for.

Every route is classified by an explicit declaration next to its router (``declare_routes``),
never by matching path patterns. The permission words are the agent tool manifest's:

``read``
    Reads. Any authenticated control principal, subject to the module's own scope, tenant and
    project checks.
``propose``
    Writes that add a proposal, a request or a record without granting authority (submit a
    campaign, add a note, request a review). Agents may call them within their scopes.
``decide_delegated``
    A decision a non-owner principal may make only under a recorded delegation or pairing (an
    owner-signed approval delegation, a smoke approver's paired campaign). The module checks the
    delegation; the table only says the route is not owner-only.
``owner``
    Owner-only. Admitted when the authenticated credential is the root ``local_owner`` or an
    enrolled ``human_session`` that is not an external-agent or smoke-approver credential.
    Agent, worker, external-scope, loop and run credentials are refused before the handler runs
    with ``{"detail", "code": "owner_route_denied"}``. Request headers never change the answer.
``worker``
    Execution-plane routes authenticated with a worker-audience credential (or a ticket a worker
    issued). Control credentials never reach them.
``public``
    No credential (liveness and readiness).

The module imports nothing from the app, so the agent tool registry can read the table from a
built app without starting it (``access_table(app)``). A route without a declaration is treated
as ``owner`` at request time (fail closed), and ``tests/test_owner_routes_principal.py`` fails
until it is classified.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from typing import Any, Literal, get_args

Permission = Literal["read", "propose", "decide_delegated", "owner", "worker", "public"]
PERMISSIONS: frozenset[str] = frozenset(get_args(Permission))
ACCESS_ATTRIBUTE = "tessera_access"

OWNER_ROUTE_DENIED = "owner_route_denied"
AUTOMATION_LABEL_NOT_OWNER = "automation_label_not_owner"


def _route_methods(route: Any) -> set[str]:
    methods = getattr(route, "methods", None)
    if methods:
        return {method.upper() for method in methods if method.upper() != "HEAD"}
    return {"WS"} if hasattr(route, "path") and hasattr(route, "endpoint") else set()


def _concrete(routes: Iterable[Any]) -> Iterator[Any]:
    for route in routes:
        if hasattr(route, "original_router") or not hasattr(route, "endpoint"):
            continue  # an included router (declared in its own module) or a mount
        yield route


def declare_routes(router: Any, table: Mapping[str, str]) -> Mapping[str, str]:
    """Classify the routes ``router`` itself defines: ``{"METHOD /path": permission}``.

    Every key must name a route of this router and every value must be a known permission;
    otherwise this raises ``ValueError`` at import time. Completeness (no route left out) is
    checked by the route-table sweep test, not here, so an unclassified route stays reachable
    for owners only instead of breaking the service.
    """
    by_key: dict[str, list[Any]] = {}
    for route in _concrete(router.routes):
        for method in _route_methods(route):
            by_key.setdefault(f"{method} {route.path}", []).append(route)
    for key, permission in table.items():
        if permission not in PERMISSIONS:
            raise ValueError(f"Unknown route permission {permission!r} for {key}.")
        routes = by_key.get(key)
        if not routes:
            raise ValueError(f"Route access declared for {key}, which this router does not define.")
        for route in routes:
            access = dict(getattr(route, ACCESS_ATTRIBUTE, None) or {})
            access[key.split(" ", 1)[0]] = permission
            setattr(route, ACCESS_ATTRIBUTE, access)
    return table


def route_permission(route: Any, method: str) -> str | None:
    """The declared permission for one method of a route, or None when undeclared."""
    access = getattr(route, ACCESS_ATTRIBUTE, None) or {}
    return access.get(method.upper())


def iter_routes(routes: Iterable[Any], prefix: str = "") -> Iterator[tuple[str, Any]]:
    """Every concrete route with its full path, descending into included routers and mounts."""
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            context = getattr(route, "include_context", None)
            yield from iter_routes(inner.routes, prefix + (getattr(context, "prefix", "") or ""))
        elif hasattr(route, "routes") and hasattr(route, "path") and not hasattr(route, "endpoint"):
            yield from iter_routes(route.routes, prefix + route.path)
        elif hasattr(route, "endpoint"):
            yield prefix + route.path, route


def access_table(app: Any) -> dict[tuple[str, str], str | None]:
    """``{(method, canonical path): permission or None}`` for every route of a built app."""
    table: dict[tuple[str, str], str | None] = {}
    for path, route in iter_routes(app.routes):
        for method in sorted(_route_methods(route)):
            table.setdefault((method, path), route_permission(route, method))
    return table


def unclassified(app: Any) -> list[tuple[str, str]]:
    """Routes with no declaration (each one is a test failure and owner-only at request time)."""
    return sorted(key for key, permission in access_table(app).items() if permission is None)
