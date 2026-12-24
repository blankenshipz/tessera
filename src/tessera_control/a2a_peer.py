"""A2A 1.0 JSON-RPC reference exchange using the official 1.2.1 SDK.

This peer exchanges durable task/result references, not model reasoning or job
execution. Optional generated references require central public-output registration
and current recipient disclosure; planner consumption requires its own authenticated
ACK. Execution authority is checked/consumed by Tessera, never this ledger.

Every start (``serve`` and ``drain-outbox``) first checks the configured control token
(``control_token_env``) with one ``GET /me`` and refuses, exit 78 with a fixed reason code, when it
is an owner principal's token, a person's session, any human-role credential, missing, or cannot
be read: before the peer store is opened, provenance is drained or the listener starts (ADR 0202).
A profile that is unreadable or incomplete also exits 78, which the service unit does not restart.

With ``deliver_provenance`` the service also sweeps its ledger, at startup and periodically, for
tasks (finished ones too) whose provenance records are still pending, and retries them in passes.
"""

import argparse
import asyncio
import base64
import collections
import contextlib
import contextvars
import functools
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import RequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.common import ServerCallContextBuilder
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.types import a2a_pb2 as pb
from a2a.utils.errors import (
    A2AError,
    InternalError,
    InvalidParamsError,
    TaskNotCancelableError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from google.protobuf.json_format import Error as JsonFormatError
from google.protobuf.json_format import MessageToDict, ParseDict
from starlette.applications import Starlette
from starlette.responses import JSONResponse

from .a2a_store import (
    A2AStore,
    PeerConflict,
    PeerNotFound,
    generated_reference,
    validate_generated_pins,
)
from .agent_credential_guard import (
    AGENT_TOKEN_MISSING,
    AGENT_TOKEN_UNVERIFIED,
    EXIT_CREDENTIAL_REFUSED,
    AgentCredentialRefused,
    WhoamiEndpoint,
    refuse_owner_credential,
)

logger = logging.getLogger(__name__)

# The enrolled clients give up after five seconds, so a request is answered within this bound,
# counted from its arrival: reading the body, authority checks, the ledger and the delivery wait.
REQUEST_SECONDS = 4.0
# How long an accepted request waits for its provenance pass, inside the bound above: delivery
# continues in the background and its records stay durable.
DELIVERY_WAIT_SECONDS = 2.0
# One delivery worker serves every task. A pass starts no new record after PASS_SECONDS or once
# the service is stopping, and each record's collector call uses this network timeout. The record
# in flight can take several of those (connect, send, each read), so a stop still completes well
# within the unit's TimeoutStopSec=40, together with the grace for open requests.
PASS_SECONDS = 10.0
RECORD_SECONDS = 3.0
STOP_GRACE_SECONDS = 10
# The re-drive sweep: at most this many tasks each time, one pass at a time, so a new message
# waits behind at most one of its passes. The next sweep continues after the last task.
REDRIVE_TASKS = 20
REDRIVE_SECONDS = 300.0
LIST_PAGE_DEFAULT = 50
LIST_PAGE_MAX = 100

REFERENCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._/-]{0,199}$")
IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
BINDING_KEYS = {
    "variant_id",
    "expected_variant_revision",
    "expected_design_revision",
    "execution_grant_id",
    "expected_execution_grant_revision",
    "expected_execution_epoch",
    "task_id",
    "expected_task_revision",
    "plan_digest",
    "target_digest",
}


class PeerProfileError(ValueError):
    """The operator profile is readable but cannot run a peer; names the field, never a value."""

    def __init__(self, field, reason):
        self.field = field
        super().__init__(f"{field}: {reason}")


class PassBudget:
    """When a background delivery pass must start no further record."""

    def __init__(self, seconds, stopping):
        self.deadline = time.monotonic() + seconds
        self.stopping = stopping

    def spent(self):
        return self.stopping.is_set() or time.monotonic() >= self.deadline


# Set only around a background pass; an operator's drain-outbox is bounded by its --limit alone.
_PASS_BUDGET = contextvars.ContextVar("tessera_a2a_pass_budget", default=None)


class AuthorityUnavailable(InternalError):
    """The control plane gave no usable answer: authority is unknown, not denied."""

    authority_unavailable = True


def content_free_errors(method):
    """Answer within the request's deadline, and never with a raw exception string.

    The SDK would otherwise put paths, names and URLs in a reply. A timed-out request may still
    commit in its ledger thread, so its outcome is unknown and the caller retries the same
    message.
    """

    @functools.wraps(method)
    async def wrapper(self, params, context):
        try:
            async with asyncio.timeout_at(context.state.get("deadline")):
                return await method(self, params, context)
        except A2AError:
            raise
        except TimeoutError:
            logger.error("peer request timed out")
            raise InternalError("peer request timed out; outcome unknown") from None
        except Exception as exc:
            logger.error("peer request failed (%s)", type(exc).__name__)
            raise InternalError("peer request failed; outcome unknown") from None

    return wrapper


def require_history_length(params):
    if params.HasField("history_length") and params.history_length < 0:
        raise InvalidParamsError("history length must not be negative")


def trim_history(task, params):
    if params.HasField("history_length"):
        count = params.history_length
        task["history"] = task["history"][-count:] if count else []
    return task


def encode_page_token(task):
    position = json.dumps([task["status"]["timestamp"], task["id"]], separators=(",", ":"))
    return base64.urlsafe_b64encode(position.encode()).decode()


def decode_page_token(token):
    """The position a page token names. It carries no authority: every page is scoped again."""
    try:
        position = json.loads(base64.b64decode(token, altchars=b"-_", validate=True))
        if len(position) == 2 and all(isinstance(item, str) for item in position):
            return position
    except (ValueError, TypeError):
        pass
    raise InvalidParamsError("invalid page token")


def envelope_from(message):
    try:
        value = MessageToDict(message)
    except JsonFormatError as exc:  # Infinity/NaN have no JSON form
        raise InvalidParamsError("closed reference envelope required") from exc
    if len(value.get("parts", [])) != 1 or set(value["parts"][0]) != {"data"}:
        raise InvalidParamsError("one structured reference part required")
    body = value["parts"][0]["data"]
    if not isinstance(body, dict) or set(body) not in (
        {"operation", "reference", "authority"},
        {"operation", "reference", "authority", "generated"},
    ):
        raise InvalidParamsError("closed reference envelope required")
    if (
        not isinstance(body["operation"], str)
        or body["operation"] not in {"submit", "result", "consume"}
        or not isinstance(body["reference"], str)
        or not REFERENCE.fullmatch(body["reference"])
    ):
        raise InvalidParamsError("unsupported operation or reference")
    if body["operation"] == "consume" and "generated" not in body:
        raise InvalidParamsError("consumption requires registered generated output")
    if "generated" in body:
        try:
            validate_generated_pins(body["generated"])
        except PeerConflict as exc:
            raise InvalidParamsError(str(exc)) from exc
        if body["reference"] != generated_reference(body["generated"]):
            raise InvalidParamsError("generated reference must be the registered artifact")
    fence = body["authority"]
    if not isinstance(fence, dict) or set(fence) != {"grant_id", "revision", "epoch", "binding"}:
        raise InvalidParamsError("authority fence required")
    if not isinstance(fence["grant_id"], str) or not IDENTIFIER.fullmatch(fence["grant_id"]):
        raise InvalidParamsError("invalid grant reference")
    for key in ("revision", "epoch"):
        if (
            isinstance(fence[key], bool)
            or not isinstance(fence[key], (int, float))
            or fence[key] < 1
            or int(fence[key]) != fence[key]
        ):
            raise InvalidParamsError("invalid authority revision")
    if not isinstance(fence["binding"], dict) or set(fence["binding"]) != BINDING_KEYS:
        raise InvalidParamsError("exact authority binding required")
    for key, value in fence["binding"].items():
        if key.startswith("expected_"):
            valid = (
                not isinstance(value, bool)
                and isinstance(value, (int, float))
                and value >= 1
                and int(value) == value
            )
        elif key.endswith("digest"):
            valid = isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)
        else:
            valid = isinstance(value, str) and IDENTIFIER.fullmatch(value)
        if not valid:
            raise InvalidParamsError("invalid authority binding")
    if len(json.dumps(body)) > 16384:
        raise InvalidParamsError("reference envelope too large")
    return body


class ControlAuthorityVerifier:
    """Revalidate delegated bounds using only the recipient's agent credential."""

    def __init__(self, config):
        self.config = config

    async def __call__(self, identity, fence):
        try:
            await self._verify(identity, fence)
        except A2AError:
            raise
        except Exception as exc:  # transport, missing credential or malformed grant reply
            raise AuthorityUnavailable("delegated authority verification unavailable") from exc

    async def _verify(self, identity, fence):
        config = self.config
        token = os.environ[config["control_token_env"]]
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            response = await client.get(
                config["control_url"].rstrip("/") + "/agent-authority-grants/" + fence["grant_id"],
                headers={
                    "Authorization": "Bearer " + token,
                    "X-Agent-Destination": config["destination"],
                },
            )
        if response.status_code == 429 or response.status_code >= 500:
            raise AuthorityUnavailable("delegated authority verification unavailable")
        if response.status_code != 200:
            raise InvalidParamsError("delegated authority unavailable")
        grant = response.json()
        bounds = grant.get("bounds", {})
        expires = datetime.fromisoformat(bounds.get("expires_at", "1970-01-01T00:00:00+00:00"))
        if (
            grant.get("status") != "active"
            or grant.get("effective_status") != "active"
            or not grant.get("parent_id")
            or grant.get("issuer_id") != identity["agent_id"]
            or grant.get("org_id") != identity["tenant"]
            or grant.get("revision") != fence["revision"]
            or grant.get("epoch") != fence["epoch"]
            or grant.get("project_id") != identity["project_id"]
            or bounds.get("subject_credential_id") != config["credential_id"]
            or bounds.get("destination") != config["destination"]
            or bounds.get("model") != config["model"]
            or bounds.get("delegation_depth") != 0
            or bounds.get("actions") != ["attempt:status"]
            or bounds.get("budget_cents") != 0
            or fence["binding"] not in bounds.get("bindings", [])
            or expires.tzinfo is None
            or expires <= datetime.now(UTC)
        ):
            raise InvalidParamsError("delegated authority fence denied")


class RegisteredGeneratedOutputVerifier:
    """Read authoritative registered public metadata and current recipient disclosure.

    The collector attests registration, not model reasoning or scientific validity.
    No producer-supplied booleans, text, paths or URLs are accepted as evidence.
    """

    def __init__(self, config):
        self.config = config

    async def __call__(self, sender, fence, pins):
        from .agent_provenance_harness_models import PublicHarnessMetadata

        validate_generated_pins(pins)
        if pins["task_id"] != fence["binding"]["task_id"]:
            raise InvalidParamsError("generated task differs from narrowed delegation")
        config = self.config
        if sender["agent_id"] == config["agent_id"]:
            raise InvalidParamsError("critic and receiving planner identities must differ")
        headers = {
            "Authorization": "Bearer " + os.environ[config["control_token_env"]],
            "X-Agent-Destination": config["destination"],
        }

        async def read(client, path, params=None):
            async with client.stream(
                "GET", config["control_url"].rstrip("/") + path, headers=headers, params=params
            ) as response:
                if response.status_code == 429 or response.status_code >= 500:
                    raise AuthorityUnavailable("registered public output verification unavailable")
                if response.status_code != 200:
                    raise InvalidParamsError("registered public output unavailable")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(chunk) > 262144 - len(data):
                        raise AuthorityUnavailable("registered output metadata response bound")
                    data.extend(chunk)
                # As in ControlAuthorityVerifier: a reply that cannot be read says nothing about
                # authority, so it is an outage and not a denial.
                try:
                    value = json.loads(data)
                except ValueError as exc:
                    raise AuthorityUnavailable(
                        "registered public output verification unavailable"
                    ) from exc
                if not isinstance(value, dict):
                    raise AuthorityUnavailable("registered public output verification unavailable")
                return value

        try:
            async with httpx.AsyncClient(
                timeout=5, follow_redirects=False, trust_env=False
            ) as client:
                if pins.get("family") == "research-generated-v1":
                    metadata = await read(
                        client,
                        "/generated-outputs/" + pins["output_id"] + "/metadata",
                        {"disclosure_id": pins["disclosure_id"]},
                    )
                    from .generated_output_models import OutputPins

                    output_pins = OutputPins.model_validate(metadata.get("pins")).model_dump(
                        mode="json"
                    )
                    if (
                        pins["actor_id"] != sender["agent_id"]
                        or pins["org_id"] != sender["tenant"]
                        or pins["project_id"] != sender["project_id"]
                        or metadata.get("id") != pins["output_id"]
                        or metadata.get("artifact_id") != pins["output_id"]
                        or metadata.get("actor_id") != pins["actor_id"]
                        or metadata.get("credential_id") != pins["critic_credential_id"]
                        or metadata.get("org_id") != pins["org_id"]
                        or metadata.get("project_id") != pins["project_id"]
                        or metadata.get("content_digest") != pins["content_digest"]
                        or metadata.get("sha256") != pins["content_digest"].removeprefix("sha256:")
                        or metadata.get("grant_id") != pins["registration_grant_id"]
                        or metadata.get("expected_revision") != pins["registration_revision"]
                        or metadata.get("output_kind") != "critic_review"
                        or metadata.get("visibility") != "public"
                        or metadata.get("source_event_id") != pins["source_event_id"]
                        or metadata.get("source_sequence") != pins["source_sequence"]
                        or metadata.get("custody_state") != "human_admitted_public"
                        or metadata.get("attribution")
                        != "registered_self_reported_generated_output"
                        or metadata.get("execution_established") is not False
                        or metadata.get("scientific_validity") != "not_assessed"
                        or "content_base64" in metadata
                        or type(metadata.get("size")) is not int
                        or not 1 <= metadata["size"] <= 65536
                        or any(output_pins[key] != pins[key] for key in output_pins)
                    ):
                        raise InvalidParamsError("registered research-generated output pins differ")
                    # The authenticated metadata route rechecks the separately
                    # human-issued recipient disclosure and integrity. No worker
                    # manifest/Job/custody identity or collector row is fabricated.
                    if "capture_record_id" in pins:
                        projection = await read(
                            client,
                            "/projects/" + sender["project_id"] + "/agent-notebook",
                            {
                                "after_sequence": int(pins["capture_sequence"]) - 1,
                                "limit": 1,
                                "max_bytes": 262144,
                            },
                        )
                        captured = projection.get("provenance", [])
                        if len(captured) != 1:
                            raise InvalidParamsError("exact registered public capture required")
                        record = captured[0]
                        harness = PublicHarnessMetadata.model_validate(
                            record.get("harness")
                        ).model_dump(mode="json")
                        ref = record.get("generated_output", {})
                        if (
                            record.get("record_id") != pins["capture_record_id"]
                            or record.get("sequence") != pins["capture_sequence"]
                            or record.get("actor_principal_id") != pins["actor_id"]
                            or record.get("credential_id") != pins["critic_credential_id"]
                            or record.get("model_id") != pins["model_id"]
                            or record.get("content_digest") != pins["content_digest"]
                            or record.get("kind") != "attempt"
                            or harness["public_event"] != "generated_output"
                            or harness["capture_state"] != "bounded_public_stream"
                            or any(
                                harness[key] != pins[key]
                                for key in (
                                    "task_id",
                                    "context_id",
                                    "run_id",
                                    "session_id",
                                    "harness_instance_id",
                                    "context_digest",
                                    "skill_digest",
                                    "config_digest",
                                    "source_event_id",
                                    "source_sequence",
                                )
                            )
                            or any(
                                ref.get(key) != item
                                for key, item in {
                                    "family": "generated_public_research_output_v1",
                                    "output_id": pins["output_id"],
                                    "sha256": metadata["sha256"],
                                    "output_kind": "critic_review",
                                    "writer_actor_id": pins["actor_id"],
                                    "writer_credential_id": pins["critic_credential_id"],
                                    "writer_org_id": pins["org_id"],
                                }.items()
                            )
                            or not ref.get("disclosure_id")
                        ):
                            raise InvalidParamsError("typed generated public capture differs")
                    return dict(pins)
                notebook = await read(
                    client,
                    "/projects/" + sender["project_id"] + "/agent-notebook",
                    {
                        "after_sequence": int(pins["collector_sequence"]) - 1,
                        "limit": 1,
                        "max_bytes": 262144,
                    },
                )
                records = notebook.get("provenance", [])
                if len(records) != 1:
                    raise InvalidParamsError("exact registered public output required")
                record = records[0]
                harness = PublicHarnessMetadata.model_validate(record.get("harness")).model_dump(
                    mode="json"
                )
                refs = record.get("references", {})
                if (
                    record.get("record_id") != pins["record_id"]
                    or record.get("sequence") != pins["collector_sequence"]
                    or record.get("actor_principal_id") != sender["agent_id"]
                    or record.get("credential_id") != pins["critic_credential_id"]
                    or record.get("model_id") != pins["model_id"]
                    or record.get("kind") != "attempt"
                    or record.get("outcome") != "succeeded"
                    or record.get("content_digest") != pins["content_digest"]
                    or harness["public_event"] != "generated_output"
                    or harness["capture_state"] != "bounded_public_stream"
                    or any(
                        harness[key] != pins[key]
                        for key in (
                            "task_id",
                            "context_id",
                            "run_id",
                            "session_id",
                            "harness_instance_id",
                            "context_digest",
                            "skill_digest",
                            "config_digest",
                            "source_event_id",
                            "source_sequence",
                        )
                    )
                    or any(
                        refs.get(key) != value
                        for key, value in {
                            "task_id": pins["task_id"],
                            "context_id": pins["context_id"],
                            "artifact_id": pins["artifact_id"],
                            "operation_id": pins["operation_id"],
                            "output_manifest_id": pins["manifest_id"],
                        }.items()
                    )
                ):
                    raise InvalidParamsError("registered generated output pins differ")
                context = await read(client, "/agent-contexts/" + pins["recipient_context_id"])
                if (
                    context.get("id") != pins["recipient_context_id"]
                    or context.get("project_id") != sender["project_id"]
                    or context.get("credential_id") != config["credential_id"]
                    or context.get("destination") != config["destination"]
                    or context.get("disclosure_approved") is not True
                    or context.get("artifact_id") != pins["artifact_id"]
                    or context.get("manifest_id") != pins["manifest_id"]
                    or context.get("expected_manifest_digest") != pins["manifest_digest"]
                    or context.get("sha256") != pins["content_digest"].removeprefix("sha256:")
                    or type(context.get("size")) is not int
                    or not 0 <= context["size"] <= 65536
                ):
                    raise InvalidParamsError("receiving planner artifact disclosure differs")
                # Never persist or send returned content_base64/body. The central
                # context route already validates current custody, placement/hash.
                return dict(pins)
        except A2AError:
            raise
        except ValueError as exc:  # a readable record that is not the registered closed shape
            raise InvalidParamsError("registered public output differs") from exc
        except Exception as exc:  # transport failure or a structurally unusable reply
            raise AuthorityUnavailable("registered public output verification unavailable") from exc


class IdentityContext(ServerCallContextBuilder):
    def build(self, request):
        return ServerCallContext(
            state={
                "identity": request.scope["peer_identity"],
                "headers": {"a2a-version": request.headers.get("a2a-version", "")},
                "deadline": request.scope.get("peer_deadline"),
            }
        )


class PeerAuthentication:
    def __init__(self, app, identities):
        self.app, self.identities = app, identities

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/.well-known/agent-card.json":
            deadline = asyncio.get_running_loop().time() + REQUEST_SECONDS
            headers = dict(scope["headers"])
            # The scheme name is case-insensitive (RFC 9110); the credential is exact.
            scheme, _, token = headers.get(b"authorization", b"").partition(b" ")
            identity = None
            if scheme.lower() == b"bearer":
                identity = self.identities.get(hashlib.sha256(token.lstrip(b" ")).hexdigest())
            if identity is None:
                challenge = 'Bearer realm="tessera-a2a-peer"'
                if token:
                    challenge += ', error="invalid_token"'
                await JSONResponse(
                    {"error": "peer authentication required"},
                    status_code=401,
                    headers={"WWW-Authenticate": challenge},
                )(scope, receive, send)
                return
            scope["peer_identity"] = identity
            scope["peer_deadline"] = deadline
            if scope["method"] == "POST":
                chunks, size = [], 0
                try:
                    async with asyncio.timeout_at(deadline):
                        while True:
                            event = await receive()
                            if event["type"] == "http.disconnect":
                                return
                            chunk = event.get("body", b"")
                            size += len(chunk)
                            if size > 32768:
                                break
                            chunks.append(chunk)
                            if not event.get("more_body", False):
                                break
                except TimeoutError:
                    await JSONResponse({"error": "reference request timed out"}, status_code=408)(
                        scope, receive, send
                    )
                    return
                if size > 32768:
                    await JSONResponse({"error": "reference request too large"}, status_code=413)(
                        scope, receive, send
                    )
                    return
                delivered = False

                async def bounded_receive():
                    nonlocal delivered
                    if delivered:
                        return await receive()
                    delivered = True
                    return {"type": "http.request", "body": b"".join(chunks), "more_body": False}

                await self.app(scope, bounded_receive, send)
                return
        await self.app(scope, receive, send)


class PeerHandler(RequestHandler):
    def __init__(self, store, verifier, config=None, generated_verifier=None):
        self.store, self.verifier = store, verifier
        self.config = config or {}
        self.generated_verifier = generated_verifier or RegisteredGeneratedOutputVerifier(
            self.config
        )
        # One worker: slow collectors never occupy the threads that serve ledger calls.
        self._delivery = ThreadPoolExecutor(max_workers=1, thread_name_prefix="a2a-provenance")
        self._passes: dict[str, Future] = {}
        self._stopping = threading.Event()
        # Each distinct enrolled identity, with the ledger position its sweep has reached.
        self._redrive = collections.deque()
        for identity in self.config.get("identities", {}).values():
            if all(identity != known for known, _ in self._redrive):
                self._redrive.append((identity, 0))

    def close(self):
        """Drop queued passes and end the running one after its current record.

        Their records are durable and stay pending. Without the signal the interpreter would wait
        for the whole pass at exit, past the service manager's stop timeout.
        """
        self._stopping.set()
        self._delivery.shutdown(wait=False, cancel_futures=True)

    def origin(self, identity):
        if not all(key in self.config for key in ("agent_id", "credential_id", "destination")):
            return None  # isolated compatibility tests with synthetic verifier only
        return {
            "receiver_peer_id": self.config["agent_id"],
            "credential_id": self.config["credential_id"],
            "destination": self.config["destination"],
            "project_id": identity["project_id"],
        }

    async def deliver(self, identity, task, context):
        if not self.config.get("deliver_provenance"):
            return
        task_id = task["id"]
        current = self._passes.get(task_id)
        # A pass that has not started yet will read the records just committed.
        if current is None or current.running() or current.done():
            current = self._submit_pass(identity, task_id)
            if current is None:
                return
        # The task is already accepted: a slow collector must neither time the sender out nor
        # turn the acceptance into a timed-out request, so stop short of the deadline.
        wait, deadline = DELIVERY_WAIT_SECONDS, context.state.get("deadline")
        if deadline is not None:
            remaining = deadline - asyncio.get_running_loop().time() - 0.25
            wait = max(0.0, min(wait, remaining))
        await asyncio.wait({asyncio.wrap_future(current)}, timeout=wait)

    def _submit_pass(self, identity, task_id):
        """Queue one pass on the delivery worker; None when shutting down (records stay pending)."""
        try:
            current = self._delivery.submit(self._delivery_pass, identity, task_id)
        except RuntimeError:
            return None
        self._passes[task_id] = current
        current.add_done_callback(functools.partial(self._pass_finished, task_id))
        return current

    def _redrive_targets(self):
        """Up to REDRIVE_TASKS tasks with records to send, continuing where the last sweep ended."""
        targets = []
        for _ in range(len(self._redrive)):
            room = REDRIVE_TASKS - len(targets)
            if room <= 0:
                break
            identity, after = self._redrive[0]
            page = self.store.tasks_with_pending_provenance(
                identity["tenant"],
                identity["agent_id"],
                self.origin(identity),
                after=after,
                limit=room,
            )
            targets.extend((identity, task_id) for _, task_id in page)
            if len(page) == room:
                self._redrive[0] = (identity, page[-1][0])
            else:  # reached the end: start over next time, after the other identities
                self._redrive[0] = (identity, 0)
                self._redrive.rotate(-1)
        return targets

    async def redrive_pending(self):
        """Retry pending records without waiting for a message: at startup, then periodically.

        Passes go through ``_passes`` like any other, with the same budget, order and stop
        signal; a task that already has one queued or running gets no second one.
        """
        if not self.config.get("deliver_provenance") or not all(
            key in self.config for key in ("agent_id", "credential_id", "destination")
        ):
            return
        while not self._stopping.is_set():
            try:
                for identity, task_id in await asyncio.to_thread(self._redrive_targets):
                    current = self._passes.get(task_id) or self._submit_pass(identity, task_id)
                    if current is None:
                        return
                    await asyncio.wait({asyncio.wrap_future(current)})
            except Exception as exc:
                logger.warning("provenance re-drive sweep failed (%s)", type(exc).__name__)
            await asyncio.sleep(REDRIVE_SECONDS)

    def _pass_finished(self, task_id, future):
        if self._passes.get(task_id) is future:
            del self._passes[task_id]

    def _delivery_pass(self, identity, task_id):
        if self._stopping.is_set():
            return
        budget = _PASS_BUDGET.set(PassBudget(PASS_SECONDS, self._stopping))
        try:
            summary = drain_peer_outbox(
                self.config, identity, task_id, self.config.get("provenance_drain_limit", 10)
            )
        except Exception as exc:
            # Protocol acceptance stands; local pending completeness remains
            # truthful even if no secure collector credential is available.
            logger.warning(
                "provenance delivery failed (%s); records stay pending", type(exc).__name__
            )
            return
        finally:
            _PASS_BUDGET.reset(budget)
        if summary["pending"]:
            logger.warning(
                "%d provenance records stay pending for task %s", summary["pending"], task_id
            )

    @staticmethod
    def identity(params, context):
        identity = context.state["identity"]
        if params.tenant and params.tenant != identity["tenant"]:
            raise TaskNotFoundError("task not found")
        return identity

    @content_free_errors
    async def on_message_send(self, params, context):
        identity = self.identity(params, context)
        if not params.message.message_id or params.message.role != pb.ROLE_USER:
            raise InvalidParamsError("user message identifier required")
        require_history_length(params.configuration)
        envelope = envelope_from(params.message)
        try:
            authority_identity = identity
            consumption = envelope["operation"] == "consume"
            if consumption:
                original = await asyncio.to_thread(
                    self.store.consumption_task,
                    identity["tenant"],
                    identity["agent_id"],
                    params.message.task_id,
                )
                origin = original["metadata"]["peer_provenance_origin"]
                if (
                    identity["project_id"] != origin["project_id"]
                    or self.origin(identity) != origin
                ):
                    raise PeerNotFound("task not found")
                authority_identity = {
                    **identity,
                    "agent_id": original["metadata"]["authenticated_sender_id"],
                }
            await self.verifier(authority_identity, envelope["authority"])
            receipt = None
            if "generated" in envelope:
                receipt = await self.generated_verifier(
                    authority_identity, envelope["authority"], envelope["generated"]
                )
            if consumption:
                task = await asyncio.to_thread(
                    self.store.consume,
                    identity["tenant"],
                    identity["agent_id"],
                    params.message.message_id,
                    params.message.task_id,
                    envelope,
                    generated_receipt=receipt,
                )
            else:
                task = await asyncio.to_thread(
                    self.store.send,
                    identity["tenant"],
                    identity["agent_id"],
                    params.message.message_id,
                    envelope,
                    params.message.task_id,
                    provenance_origin=self.origin(identity),
                    generated_receipt=receipt,
                )
        except PeerNotFound as exc:
            raise TaskNotFoundError("task not found") from exc
        except PeerConflict as exc:
            raise InvalidParamsError(str(exc)) from exc
        except ValueError as exc:
            raise InvalidParamsError("content-free opaque message identity required") from exc
        delivery_identity = {
            **identity,
            "agent_id": task["metadata"].get("authenticated_sender_id", identity["agent_id"]),
        }
        await self.deliver(delivery_identity, task, context)
        return ParseDict(trim_history(task, params.configuration), pb.Task())

    @content_free_errors
    async def on_get_task(self, params, context):
        identity = self.identity(params, context)
        require_history_length(params)
        try:
            try:
                task = await asyncio.to_thread(
                    self.store.get, identity["tenant"], identity["agent_id"], params.id
                )
                origin = task["metadata"].get("peer_provenance_origin")
                if origin and origin["project_id"] != identity["project_id"]:
                    raise TaskNotFoundError("task not found")
            except PeerNotFound:
                task = await asyncio.to_thread(
                    self.store.consumption_task,
                    identity["tenant"],
                    identity["agent_id"],
                    params.id,
                )
                if self.origin(identity) != task["metadata"]["peer_provenance_origin"]:
                    raise PeerNotFound("task not found") from None
        except PeerNotFound as exc:
            raise TaskNotFoundError("task not found") from exc
        return ParseDict(trim_history(task, params), pb.Task())

    @content_free_errors
    async def on_cancel_task(self, params, context):
        identity = self.identity(params, context)
        try:
            task = await asyncio.to_thread(
                self.store.cancel,
                identity["tenant"],
                identity["agent_id"],
                params.id,
                provenance_origin=self.origin(identity),
            )
        except PeerNotFound as exc:
            raise TaskNotFoundError("task not found") from exc
        except PeerConflict as exc:
            raise TaskNotCancelableError(str(exc)) from exc
        await self.deliver(identity, task, context)
        return ParseDict(task, pb.Task())

    @content_free_errors
    async def on_list_tasks(self, params, context):
        """The authenticated sender's own tasks in its enrolled project, latest status first."""
        identity = self.identity(params, context)
        if self.origin(identity) is None:
            # Without the recipient's identity no task records its project: refuse, never guess.
            raise UnsupportedOperationError("task listing needs a complete peer profile")
        require_history_length(params)
        size = params.page_size if params.HasField("page_size") else LIST_PAGE_DEFAULT
        if not 1 <= size <= LIST_PAGE_MAX:
            raise InvalidParamsError(f"page size must be 1..{LIST_PAGE_MAX}")
        try:
            state = pb.TaskState.Name(params.status) if params.status else None
            since = (
                params.status_timestamp_after.ToDatetime(UTC).isoformat()
                if params.HasField("status_timestamp_after")
                else None
            )
        except (ValueError, OverflowError) as exc:
            raise InvalidParamsError("invalid task filter") from exc
        tasks, total, more = await asyncio.to_thread(
            self.store.list_project,
            identity["tenant"],
            identity["agent_id"],
            identity["project_id"],
            limit=size,
            after=decode_page_token(params.page_token) if params.page_token else None,
            context_id=params.context_id or None,
            state=state,
            updated_since=since,
        )
        token = encode_page_token(tasks[-1]) if more else ""
        for task in tasks:
            trim_history(task, params)
            if not params.include_artifacts:
                task.pop("artifacts", None)
        return ParseDict(
            {"tasks": tasks, "nextPageToken": token, "pageSize": size, "totalSize": total},
            pb.ListTasksResponse(),
        )

    async def unsupported(self, params, context):
        raise UnsupportedOperationError("operation not supported")

    async def unsupported_stream(self, params, context):
        raise UnsupportedOperationError("streaming not supported")
        yield  # pragma: no cover

    on_message_send_stream = unsupported_stream
    on_subscribe_to_task = unsupported_stream
    on_create_task_push_notification_config = unsupported
    on_get_task_push_notification_config = unsupported
    on_list_task_push_notification_configs = unsupported
    on_delete_task_push_notification_config = unsupported
    on_get_extended_agent_card = unsupported


def require_service_url(value):
    """An explicit, credential-free http(s) URL; plain http only on loopback."""
    url = urlsplit(value)
    if (
        url.username
        or url.password
        or url.query
        or url.fragment
        or url.scheme not in {"http", "https"}
    ):
        raise ValueError("explicit credential-free service URL required")
    if url.scheme == "http" and url.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("off-host services require TLS")


PROFILE_TEXT = ("agent_id", "credential_id", "destination", "control_token_env", "database")


def validate_peer_profile(config, *, urls=("public_url", "control_url"), text=PROFILE_TEXT):
    """Refuse an incomplete or malformed profile before the store or the listener opens.

    Restarting cannot fix a profile, so ``main`` turns this into exit 78.
    """
    if not isinstance(config, dict):
        raise PeerProfileError("profile", "must be an object")

    def require_text(key):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise PeerProfileError(key, "required")

    # URLs first: an unsafe one is reported as such even when the profile is also incomplete.
    for key in urls:
        require_text(key)
        try:
            require_service_url(config[key])
            if not urlsplit(config[key]).hostname:
                raise ValueError("explicit host required")
        except ValueError as error:
            raise PeerProfileError(key, str(error)) from None
    for key in text:
        require_text(key)
    identities = config.get("identities")
    if not isinstance(identities, dict) or not identities:
        raise PeerProfileError("identities", "at least one enrolled peer required")
    for digest, identity in identities.items():
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise PeerProfileError("identities", "keys must be SHA-256 digests")
        if not isinstance(identity, dict) or any(
            not isinstance(identity.get(key), str) or not identity[key]
            for key in ("tenant", "agent_id", "project_id")
        ):
            raise PeerProfileError("identities", "tenant, agent_id and project_id required")
    limit = config.get("provenance_drain_limit", 10)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise PeerProfileError("provenance_drain_limit", "must be 1..100")
    if type(config.get("deliver_provenance", False)) is not bool:
        raise PeerProfileError("deliver_provenance", "must be true or false")


def peer_control_whoami(config):
    """The ``GET /me`` client for the peer's control token, or the fixed refusal for it.

    The token is named by ``control_token_env``; a missing name or unset variable is
    ``agent_token_missing``, and a control URL that is not explicit and credential-free (TLS
    off-host) is refused before the token is sent anywhere.
    """
    variable = config.get("control_token_env") if isinstance(config, dict) else None
    if not isinstance(variable, str) or not os.environ.get(variable):
        return AgentCredentialRefused(AGENT_TOKEN_MISSING)
    try:
        require_service_url(config["control_url"])
        return WhoamiEndpoint(
            config["control_url"], os.environ[variable], config.get("destination")
        )
    except AgentCredentialRefused as refused:
        return refused
    except (KeyError, TypeError, ValueError, AttributeError):
        return AgentCredentialRefused(AGENT_TOKEN_UNVERIFIED)


def _drop_record(record):
    return False


def create_peer(config, verifier=None, generated_verifier=None):
    # SDK debug/validation logs can contain raw request bodies. This service's
    # durable ledger deliberately records only validated reference envelopes.
    # A filter, not ``disabled``: uvicorn's logging setup runs later and re-enables loggers.
    logging.getLogger("a2a.server.routes.jsonrpc_dispatcher").addFilter(_drop_record)
    if verifier is None:  # a real peer; isolated tests inject a verifier and a partial profile
        validate_peer_profile(config, text=(*PROFILE_TEXT, "model"))
    for key in ("public_url", "control_url"):
        require_service_url(config[key])
    card = pb.AgentCard(
        name=config["agent_id"],
        version="1.0.0",
        description="Governed reference exchange; no model execution or scientific verification",
        supported_interfaces=[
            pb.AgentInterface(
                url=config["public_url"], protocol_binding="JSONRPC", protocol_version="1.0"
            )
        ],
        capabilities=pb.AgentCapabilities(streaming=False, push_notifications=False),
        default_input_modes=["application/json"],
        default_output_modes=["application/json"],
        skills=[
            pb.AgentSkill(
                id="reference-exchange",
                name="Reference exchange",
                description=(
                    "Exchange untrusted result references under delegated status-only authority"
                ),
                tags=["reference"],
            ),
            pb.AgentSkill(
                id="registered-public-output",
                name="Registered public output reference",
                description=(
                    "Deliver an already registered disclosed public artifact reference; "
                    "explicit receiving-planner ACK. No model execution or scientific verification."
                ),
                tags=["reference", "registered", "public"],
            ),
        ],
        security_schemes={
            "peerBearer": pb.SecurityScheme(
                http_auth_security_scheme=pb.HTTPAuthSecurityScheme(scheme="bearer")
            )
        },
        security_requirements=[pb.SecurityRequirement(schemes={"peerBearer": pb.StringList()})],
    )
    handler = PeerHandler(
        A2AStore(Path(config["database"])),
        verifier or ControlAuthorityVerifier(config),
        config,
        generated_verifier,
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        redrive = asyncio.create_task(handler.redrive_pending())
        try:
            yield
        finally:
            handler.close()
            redrive.cancel()
            await asyncio.wait({redrive})

    app = Starlette(
        routes=create_agent_card_routes(card)
        + create_jsonrpc_routes(handler, "/", IdentityContext()),
        lifespan=lifespan,
    )
    return PeerAuthentication(app, config["identities"])


def drain_peer_outbox(config, identity, task_id, limit=100, *, causal=True):
    """Installed reference-peer metadata delivery, independent of reasoning profiles.

    ``causal=False`` is the operator's override: every pending record is sent, in any order.
    """
    from tessera_agent.a2a_reasoning_bridge import drain_outbox
    from tessera_agent.provenance_client import ProvenanceClient

    validate_peer_profile(config, urls=("control_url",))
    if identity not in config["identities"].values():
        raise ValueError("operator selector is not an enrolled peer identity")
    store = A2AStore(Path(config["database"]))
    task = store.get(identity["tenant"], identity["agent_id"], task_id)
    expected = {
        "receiver_peer_id": config["agent_id"],
        "credential_id": config["credential_id"],
        "project_id": identity["project_id"],
        "destination": config["destination"],
    }
    if task["metadata"].get("peer_provenance_origin") != expected:
        raise ValueError("task has no matching receiving-peer provenance origin")
    mapping = {
        "tenant": identity["tenant"],
        "sender_id": identity["agent_id"],
        "task_id": task_id,
        "project_id": identity["project_id"],
    }
    budget = _PASS_BUDGET.get()
    with ProvenanceClient(
        config["control_url"],
        os.environ[config["control_token_env"]],
        config["destination"],
        **({} if budget is None else {"timeout": RECORD_SECONDS}),
    ) as client:
        return drain_outbox(
            store,
            mapping,
            client,
            limit=limit,
            causal=causal,
            should_stop=None if budget is None else budget.spent,
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="serve", choices=("serve", "drain-outbox"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8771)
    parser.add_argument("--task-id")
    parser.add_argument("--sender-id")
    parser.add_argument("--tenant")
    parser.add_argument("--project-id")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--deliver-provenance", action="store_true")
    parser.add_argument(
        "--out-of-order",
        action="store_true",
        help="drain-outbox only: send every pending record, giving up ledger order",
    )
    args = parser.parse_args(argv)
    if args.out_of_order and args.command != "drain-outbox":
        parser.error("--out-of-order applies to drain-outbox only")
    from tessera_agent.remote_reasoning_store import manager_credentials_dir, private_file

    try:
        # Under systemd LoadCredential= the profile is a root-owned manager credential.
        config = json.loads(private_file(args.config, credentials_dir=manager_credentials_dir()))
    except (OSError, ValueError):
        print("tessera-a2a-peer: configuration error (config_unreadable)", file=sys.stderr)
        return EXIT_CREDENTIAL_REFUSED
    if args.command == "drain-outbox":
        if not all((args.task_id, args.sender_id, args.tenant, args.project_id)):
            parser.error("drain-outbox requires --task-id --sender-id --tenant --project-id")
    # Every start, including a restart: refuse an owner credential before the peer store, any
    # provenance drain or the listener (ADR 0202). Only a fixed code is printed, never the token.
    refused = refuse_owner_credential(peer_control_whoami(config), "tessera-a2a-peer")
    if refused is not None:
        return refused
    try:
        if args.command == "drain-outbox":
            result = drain_peer_outbox(
                config,
                {"agent_id": args.sender_id, "tenant": args.tenant, "project_id": args.project_id},
                args.task_id,
                args.limit,
                causal=not args.out_of_order,
            )
            print(json.dumps(result))
            return 0 if result["outbox_fully_acknowledged"] else 2
        if args.deliver_provenance:
            config["deliver_provenance"] = True
        app = create_peer(config)
    except PeerProfileError as error:
        # Names the field only: a value could be an identity or a private path.
        print(
            f"tessera-a2a-peer: configuration error (profile_incomplete: {error.field})",
            file=sys.stderr,
        )
        return EXIT_CREDENTIAL_REFUSED
    import uvicorn

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        access_log=False,
        timeout_graceful_shutdown=STOP_GRACE_SECONDS,
    )


if __name__ == "__main__":
    raise SystemExit(main())
