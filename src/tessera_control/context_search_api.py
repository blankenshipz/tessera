"""HTTP route of the project context search (``context_index``).

The owner and the project's enrolled agents search with the same access as the memory records
(``loop:pause`` for an agent). A source an agent's enrolment does not cover is left out and named in
``withheld``; it is never a refusal. A search writes nothing to the control database, except that
the owner may ask for the project to be indexed again first (``rebuild``).
"""

import json
from typing import Annotated

from fastapi import APIRouter, Query, Request

from .agent_talk import AGENT_PATTERN, AgentTalkStore
from .context_index import MAX_QUERY_CHARS, ContextIndex, Filters, SourceKind
from .external_agent_api import Actor
from .route_access import declare_routes
from .store import _connected

router = APIRouter()
SEARCH = "/projects/{project_id}/context-search"
MAX_LISTED = 100
Name = Annotated[str | None, Query(min_length=1, max_length=64)]
Filter = Annotated[str | None, Query(min_length=1, max_length=200)]
Time = Annotated[str | None, Query(min_length=1, max_length=40)]


class ContextSearchStore(AgentTalkStore):
    def __init__(self, state_dir, index: ContextIndex | None = None):
        super().__init__(state_dir)
        self.index = index or ContextIndex(self.database_path)

    def _rebuild(self, principal, project_id) -> bool:
        """Index the project again for its owner; for anyone else do nothing."""
        with _connected(self.database_path) as connection:
            actor = self._actor(connection, principal)
            self._authorize(connection, actor, project_id)
            return actor["role"] == "human" and self.index.rebuild(
                connection, actor["org_id"], project_id
            )

    def search(
        self, principal, project_id, query="", filters=None, *, limit=20, offset=0, rebuild=False
    ):
        rebuilt = rebuild and self._rebuild(principal, project_id)

        def reader(connection, actor):
            actions = ()
            if actor["role"] == "agent":
                enrolled = self._scope(connection, actor, "loop:pause")
                actions = json.loads(enrolled["actions_json"])
            found = self.index.search(
                connection, actor, project_id, query, filters,
                actions=actions, limit=limit, offset=offset,
            )  # fmt: skip
            return {**found, "rebuilt": rebuilt}

        return self._reader(
            principal, project_id, lambda c, a: self._authorize(c, a, project_id), reader
        )


@router.get(SEARCH)
def context_search(
    project_id: str,
    request: Request,
    actor: Actor,
    q: Annotated[str, Query(max_length=MAX_QUERY_CHARS)] = "",
    source_kind: SourceKind | None = None,
    kind: Name = None,
    status: Name = None,
    tag: Filter = None,
    subject: Filter = None,
    agent: Annotated[str | None, Query(pattern=AGENT_PATTERN)] = None,
    since: Time = None,
    until: Time = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LISTED)] = 20,
    offset: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    rebuild: bool = False,
):
    """Every word of ``q`` must be found; without ``q``, the newest documents."""
    filters = Filters(
        source_kind=source_kind, kind=kind, status=status, tag=tag, subject=subject, agent=agent,
        since=since, until=until,
    )  # fmt: skip
    return request.app.state.context_search.search(
        actor, project_id, q, filters, limit=limit, offset=offset, rebuild=rebuild
    )


declare_routes(router, {f"GET {SEARCH}": "read"})
