"""Submit a campaign and ask for its delegated approval without the owner credential (ADR 0272).

``tessera campaign launch`` is the client side of an owner-signed launch plan. It uses two
non-owner credentials: one submits the spec, a different one asks for a delegated approval
under the named delegation. The platform then decides from the delegation's written terms
(the launch plan's exact digests and counts, the ceiling, the caps) and the self-approval rule;
this command decides nothing itself.

Before anything is sent, each credential is checked with the control plane (``GET /me``, or the
enrolled external agent's own status read): a root owner credential, a person's session or any
human-role credential is refused with exit 78 and a fixed reason code, never the token. The two
files must hold different tokens, because a submitter may never approve its own campaign (the
server refuses that too). No automation or delegation label is sent: those are owner labels and
grant nothing.
"""

from __future__ import annotations

import json
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .agent_credential_guard import (
    EXIT_CREDENTIAL_REFUSED,
    AgentCredentialRefused,
    check_agent_credential,
)

SAME_CREDENTIAL = "submitter_and_approver_same_credential"
DESTINATION_HEADER = "X-Agent-Destination"

Transport = Callable[..., tuple[int, Any]]


class AgentTransport:
    """(method, path, body, key) -> (status, json-or-None) with one non-owner credential and no
    owner identity headers. Relays control's refusal bodies (reason codes, never secrets)."""

    def __init__(self, origin: str, authorization: str, destination: str | None = None):
        import urllib.request

        from .agent_research_review import _NoRedirect

        self.origin = origin
        self.authorization = authorization
        self.destination = destination
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def __call__(self, method, path, body=None, key=None):
        import urllib.error
        import urllib.request

        from .agent_research_review import transport_error, transport_timeout

        headers = {"Authorization": self.authorization, "Content-Type": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        if self.destination:
            headers[DESTINATION_HEADER] = self.destination
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.origin + path, data=data, headers=headers, method=method
        )
        timeout = transport_timeout(method)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return response.status, json.loads(response.read(8 * 1024 * 1024))
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.loads(error.read(65536))
            except ValueError:
                return error.code, None
        except Exception as error:
            raise transport_error(
                error, timeout=timeout, mutating=method != "GET", key=key
            ) from None


class _Whoami:
    """``check_agent_credential``'s ``call``: a GET that raises unless it answered 2xx."""

    def __init__(self, transport: Transport):
        self.transport = transport

    def call(self, method: str, path: str):
        status, body = self.transport(method, path, None, None)
        if not 200 <= status < 300:
            raise RuntimeError("whoami refused")
        return body


def _refused(code: str) -> int:
    print(json.dumps({"error": "credential_refused", "code": code}), file=sys.stderr)
    return EXIT_CREDENTIAL_REFUSED


def launch(
    *,
    project_id: str,
    spec: dict[str, Any],
    delegation_id: str,
    submit_authorization: str,
    approve_authorization: str,
    transport_factory: Callable[[str], Transport],
    key: str | None = None,
) -> int:
    """Check both credentials, submit, then ask for the delegated approval. Prints one JSON
    object; returns 0 when approved, 1 when control refused a step, 78 for a credential refusal.
    ``transport_factory(authorization)`` builds the client for one credential."""
    from .campaign_models import SubmitCampaign
    from .campaign_salad_retry_default import request_payload

    if submit_authorization == approve_authorization:
        return _refused(SAME_CREDENTIAL)
    submitter = transport_factory(submit_authorization)
    approver = transport_factory(approve_authorization)
    try:
        check_agent_credential(_Whoami(submitter))
        check_agent_credential(_Whoami(approver))
    except AgentCredentialRefused as refused:
        return _refused(refused.code)
    if not key:
        # Printed so a retry reuses it: the submit and the approval then replay, never repeat.
        key = "launch-" + uuid.uuid4().hex
        print(f"idempotency-key: {key}", file=sys.stderr)
    body = request_payload(SubmitCampaign(spec=spec))
    project = quote(project_id, safe="")
    status, submitted = submitter("POST", f"/projects/{project}/campaigns", body, f"{key}-submit")
    if not (200 <= status < 300 and isinstance(submitted, dict) and submitted.get("id")):
        print(json.dumps({"step": "submit", "status": status, "body": submitted}, sort_keys=True))
        return 1
    campaign = quote(submitted["id"], safe="")
    request = {
        "delegation_id": delegation_id,
        "expected_revision": submitted["revision"],
        "expected_spec_digest": submitted["spec_digest"],
    }
    status, approved = approver(
        "POST", f"/campaigns/{campaign}/delegated-approval", request, f"{key}-approve"
    )
    ok = 200 <= status < 300
    print(
        json.dumps(
            {
                "step": "approved" if ok else "approval_refused",
                "campaign_id": submitted["id"],
                "spec_digest": submitted["spec_digest"],
                "status": status,
                "body": approved,
            },
            sort_keys=True,
        )
    )
    return 0 if ok else 1


def run_launch(arguments: Any, transport_factory: Callable[..., Transport] | None = None) -> int:
    """The ``tessera campaign launch`` entry point."""
    from .agent_research_review import (
        ReviewError,
        control_origin,
        error_payload,
        read_owner_header,
    )

    try:
        origin = control_origin(arguments.control_url)
        submit_authorization = read_owner_header(arguments.submit_header)
        approve_authorization = read_owner_header(arguments.approve_header)
        spec = json.loads(Path(arguments.spec).read_text(encoding="utf-8"))
    except ReviewError as error:
        print(json.dumps(error_payload(error)), file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(json.dumps({"error": f"Invalid campaign spec: {type(error).__name__}"}))
        return 1
    destination = getattr(arguments, "agent_destination", None)

    def build(authorization: str) -> Transport:
        if transport_factory is not None:
            return transport_factory(origin, authorization)
        return AgentTransport(origin, authorization, destination)

    try:
        return launch(
            project_id=arguments.project_id,
            spec=spec,
            delegation_id=arguments.delegation_id,
            submit_authorization=submit_authorization,
            approve_authorization=approve_authorization,
            transport_factory=build,
            key=getattr(arguments, "idempotency_key", None),
        )
    except ReviewError as error:
        print(json.dumps(error_payload(error)), file=sys.stderr)
        return 1
    except ValueError as error:  # a spec the submit model refuses
        print(json.dumps({"error": f"Invalid campaign spec: {type(error).__name__}"}))
        return 1
