"""HTTP routes of the durable agent memory records (``agent_memory_records``).

The owner and the project's enrolled agents read, write and archive records (the store checks the
agent's scope); editing as the owner, pinning and deleting text are the owner's.
"""

from typing import Annotated

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import JSONResponse

from .agent_memory_records import (
    MAX_LISTED,
    ArchiveMemory,
    Kind,
    MemoryRefused,
    OwnerEditMemory,
    PatchMemory,
    Status,
    WriteMemory,
)
from .agent_talk import AGENT_PATTERN
from .external_agent_api import Actor, Key
from .route_access import declare_routes

router = APIRouter()
RECORDS = "/projects/{project_id}/memory-records"
RECORD = RECORDS + "/{memory_id}"
MemoryPath = Annotated[str, Path(min_length=1, max_length=128)]
Filter = Annotated[str | None, Query(min_length=1, max_length=200)]
Limit = Annotated[int, Query(ge=1, le=MAX_LISTED)]
Cursor = Annotated[str | None, Query(min_length=1, max_length=400)]
Offset = Annotated[int, Query(ge=0, le=2**63 - 1)]


def _store(request: Request):
    return request.app.state.agent_memory_records


def _answer(command, *args):
    """Run a command; its refusals carry the current revision or the quota beside the code."""
    try:
        status, response = command(*args)
    except MemoryRefused as refusal:
        return JSONResponse(
            status_code=409,
            content={"detail": str(refusal), "code": refusal.code, **refusal.extra},
        )
    return JSONResponse(status_code=status, content=response)


@router.get(RECORDS)
def list_records(
    project_id: str,
    request: Request,
    actor: Actor,
    kind: Kind | None = None,
    status: Status | None = None,
    tag: Filter = None,
    subject: Filter = None,
    subject_ref: Filter = None,
    author_agent: Annotated[str | None, Query(pattern=AGENT_PATTERN)] = None,
    pinned: bool | None = None,
    query: Filter = None,
    limit: Limit = 50,
    offset: Offset = 0,
    cursor: Cursor = None,
):
    """``subject`` is the name the context search uses for ``subject_ref``; give either."""
    return _store(request).list_records(
        actor,
        project_id,
        kind=kind,
        status=status,
        tag=tag,
        subject_ref=subject if subject is not None else subject_ref,
        author_agent=author_agent,
        pinned=pinned,
        query=query,
        limit=limit,
        offset=offset,
        cursor=cursor,
    )


@router.post(RECORDS)
def write_record(project_id: str, body: WriteMemory, request: Request, actor: Actor, key: Key):
    """Create a record, or change the one ``memory_id`` names at ``expected_revision``."""
    return _answer(_store(request).write, actor, project_id, key, body)


@router.get(RECORD)
def read_record(
    project_id: str,
    memory_id: MemoryPath,
    request: Request,
    actor: Actor,
    include_revisions: bool = False,
):
    return _store(request).read(actor, project_id, memory_id, include_revisions=include_revisions)


@router.patch(RECORD)
def update_record(
    project_id: str,
    memory_id: MemoryPath,
    body: PatchMemory,
    request: Request,
    actor: Actor,
    key: Key,
):
    return _answer(_store(request).update, actor, project_id, memory_id, key, body)


@router.post(RECORD + "/archive")
def archive_record(
    project_id: str,
    memory_id: MemoryPath,
    body: ArchiveMemory,
    request: Request,
    actor: Actor,
    key: Key,
):
    return _answer(_store(request).archive, actor, project_id, memory_id, key, body)


@router.post(RECORD + "/owner-edit")
def owner_edit_record(
    project_id: str,
    memory_id: MemoryPath,
    body: OwnerEditMemory,
    request: Request,
    actor: Actor,
    key: Key,
):
    return _answer(_store(request).owner_edit, actor, project_id, memory_id, key, body)


@router.delete(RECORD)
def delete_record(
    project_id: str,
    memory_id: MemoryPath,
    request: Request,
    actor: Actor,
    key: Key,
    expected_revision: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
):
    """Clear the record's text. With ``expected_revision``, only at that revision."""
    return _answer(_store(request).delete, actor, project_id, memory_id, key, expected_revision)


@router.get(RECORD + "/revisions")
def record_revisions(
    project_id: str,
    memory_id: MemoryPath,
    request: Request,
    actor: Actor,
    limit: Limit = MAX_LISTED,
    offset: Offset = 0,
):
    return _store(request).revisions(actor, project_id, memory_id, limit=limit, offset=offset)


declare_routes(
    router,
    {
        f"GET {RECORDS}": "read",
        f"POST {RECORDS}": "propose",
        f"GET {RECORD}": "read",
        f"PATCH {RECORD}": "propose",
        f"POST {RECORD}/archive": "propose",
        f"GET {RECORD}/revisions": "read",
        # The owner's own controls; no agent, worker or loop credential reaches these.
        f"POST {RECORD}/owner-edit": "owner",
        f"DELETE {RECORD}": "owner",
    },
)
