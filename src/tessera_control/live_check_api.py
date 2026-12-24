"""Read-only checks of a running control API: health, OpenAPI document and authentication.

Only GET requests are sent. The credential is sent only after the server has refused a missing
and an invalid one the way the control API does.
"""

from __future__ import annotations

import tempfile
import warnings
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .live_check import Probe, ProbeError, Report, clean, describe

INVALID_BEARER = "tessera-check-deliberately-invalid"
_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})


def check_url(report: Report, url: str) -> str | None:
    """The origin when it may be used, by the same rules as the MCP server's configuration."""
    from tessera_mcp.config import Config

    try:
        if "@" in url or any(ord(c) <= 32 or ord(c) >= 127 for c in url):
            raise ValueError("Control endpoint must be an http(s) origin without credentials")
        config = Config(url.rstrip("/"), Path("unused"), "unused", "unused")
        _ = urlsplit(url).port  # ValueError when it is not a port number
    except ValueError as error:
        known = str(error).startswith(("Control endpoint", "Remote control"))
        report.fail(
            "api.url",  # the value itself is not shown: it may hold a password
            str(error) if known else "The control URL is not a valid URL",
            "Use http://127.0.0.1:PORT for a local control API or https://HOST for a remote one.",
        )
        return None
    report.passed("api.url", config.endpoint)
    return config.endpoint


def openapi_problems(document: Any) -> list[str]:
    """What is wrong with an OpenAPI document (empty when nothing is)."""
    if not isinstance(document, dict):
        return ["it is not a JSON object"]
    problems = []
    if not str(document.get("openapi", "")).startswith("3."):
        problems.append("it declares no OpenAPI 3 version")
    paths = document.get("paths")
    if not isinstance(paths, dict) or not paths:
        problems.append("it has no paths")
        paths = {}
    unresolved = sorted({ref for ref in _refs(document) if not _resolves(document, ref)})
    if unresolved:
        problems.append(f"{len(unresolved)} unresolved $ref: {describe(unresolved[:5])}")
    ids = Counter(
        operation["operationId"]
        for item in paths.values()
        if isinstance(item, dict)
        for method, operation in item.items()
        if method in _METHODS
        and isinstance(operation, dict)
        and isinstance(operation.get("operationId"), str)
    )
    repeated = sorted(name for name, count in ids.items() if count > 1)
    if repeated:
        problems.append(f"{len(repeated)} repeated operationId: {describe(repeated[:5])}")
    return problems


def _refs(document: Any) -> set[str]:
    found: set[str] = set()
    queue = [document]
    while queue:
        node = queue.pop()
        if isinstance(node, dict):
            if isinstance(node.get("$ref"), str):
                found.add(node["$ref"])
            queue.extend(node.values())
        elif isinstance(node, list):
            queue.extend(node)
    return found


def _resolves(document: Any, ref: str) -> bool:
    if ref == "#":
        return True
    if not ref.startswith("#/"):
        return False  # the document must stand alone
    node = document
    for part in unquote(ref[2:]).split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return False
    return True


def generate_openapi() -> dict[str, Any]:
    """This installation's schema, from an app on a throwaway state directory."""
    from .api import create_app
    from .store import initialize_state

    with tempfile.TemporaryDirectory() as scratch, warnings.catch_warnings():
        warnings.simplefilter("ignore")  # repeated operation ids are reported as a problem
        state = Path(scratch) / "state"
        initialize_state(state)
        return create_app(state).openapi()


def check_generated_openapi(report: Report, why: str) -> None:
    try:
        document = generate_openapi()
    except Exception as error:  # noqa: BLE001 - reported by class; the text may name local paths
        report.warn(
            "api.openapi",
            f"not checked: {why}, and generating the schema in process failed "
            f"({type(error).__name__})",
            "Run the check from a complete Tessera installation with a writable temp directory.",
        )
        return
    _report_openapi(report, document, f"generated in process from this installation ({why})")


def _report_openapi(report: Report, document: Any, source: str) -> None:
    problems = openapi_problems(document)
    if problems:
        report.fail(
            "api.openapi",
            f"schema {source}: {'; '.join(problems)}",
            "The schema and the routes disagree; check for a mixed or partial installation.",
        )
    else:
        report.passed("api.openapi", f"schema {source}: {len(document['paths'])} paths")


def _check_openapi(report: Report, probe: Probe) -> None:
    try:
        reply = probe.get("/openapi.json")
        document = reply.json()
    except ProbeError as error:
        report.fail("api.openapi", f"GET /openapi.json: {error.message}", error.hint)
        return
    if reply.status == 404:
        check_generated_openapi(report, "the server does not serve it, which is the default")
    elif reply.status == 200:
        _report_openapi(report, document, "served at /openapi.json")
    else:
        report.fail(
            "api.openapi",
            f"GET /openapi.json: HTTP {reply.status}, expected 404 or 200",
            "See api.ready and the control API's log.",
        )


def _check_health(report: Report, probe: Probe, id: str, path: str, value: str) -> bool:
    """Whether the server answered at all."""
    try:
        reply = probe.get(path)
        body = reply.json()
    except ProbeError as error:
        report.fail(id, f"GET {path}: {error.message}", error.hint)
        return error.reached
    state = body.get("status") if isinstance(body, dict) else None
    if reply.status == 200 and state == value:
        found = body.get("warnings")
        if isinstance(found, list) and found:
            report.warn(
                id,
                f"GET {path}: {value}, with {len(found)} warning(s): "
                f"{describe([str(item) for item in found[:5]])}",
                "The control API is up but a requested setting is not in effect; see its log.",
            )
        else:
            report.passed(id, f"GET {path}: HTTP 200, status {value}")
    elif reply.status == 503 and isinstance(body, dict):
        report.fail(
            id,
            f"GET {path}: HTTP 503, reason {clean(body.get('reason', 'not given'))}",
            "The process is up but not ready; wait for startup to finish, then see its log.",
        )
    else:
        report.fail(
            id,
            f"GET {path}: HTTP {reply.status} without status {value!r}",
            "Check that --control-url is the Tessera control API and not another service.",
        )
    return True


def _check_refusal(report: Report, probe: Probe, id: str, what: str, token: str | None) -> bool:
    try:
        reply = probe.get("/me", token=token)
        body = reply.json()
    except ProbeError as error:
        report.fail(id, f"GET /me with {what}: {error.message}", error.hint)
        return False
    if reply.status != 401:
        report.fail(
            id,
            f"GET /me with {what}: HTTP {reply.status}, expected 401",
            "The API is not ready; see api.ready."
            if reply.status == 503
            else "Requests may not be authenticated here; check what serves this address.",
        )
        return False
    scheme = reply.headers.get("www-authenticate", "").split(" ")[0].rstrip(",").lower()
    if scheme != "bearer" or not isinstance(body, dict) or not isinstance(body.get("detail"), str):
        report.fail(
            id,
            f"GET /me with {what}: HTTP 401 without the Bearer challenge or a JSON detail",
            "A proxy may be answering or removing headers; check the control API directly.",
        )
        return False
    report.passed(id, f"GET /me with {what}: HTTP 401, Bearer challenge")
    return True


def _check_credential(report: Report, probe: Probe, token: str, destination: str | None) -> None:
    id, path = "auth.credential", "/me"
    try:
        reply = probe.get(path, token=token)
        if reply.status == 403:
            # /me is refused to an enrolled external agent by design; this is its own read.
            path = "/external-agent/status"
            reply = probe.get(path, token=token, destination=destination)
        body = reply.json()
    except ProbeError as error:
        report.fail(id, f"GET {path} with the credential: {error.message}", error.hint)
        return
    if reply.status != 200 or not isinstance(body, dict):
        report.fail(
            id,
            f"GET {path} with the credential: HTTP {reply.status}, expected 200 and a JSON object",
            {
                401: "The credential is unknown, expired or revoked; issue or renew it.",
                403: "The credential may not read its own status. For an enrolled external agent, "
                "give the destination it is bound to with --destination.",
            }.get(reply.status, "See api.ready and the control API's log."),
        )
        return
    facts = [
        f"{name} {clean(body[name])}"
        for name in ("kind", "role", "audience", "expires_at")
        if isinstance(body.get(name), str)
    ]
    actions = body.get("actions")
    if isinstance(actions, list):
        facts.append(f"scopes {describe([str(action) for action in actions[:50]])}")
    report.passed(id, f"GET {path}: HTTP 200" + (f"; {'; '.join(facts)}" if facts else ""))


def check_api(
    report: Report, probe: Probe, *, token: str | None, destination: str | None, no_token: str
) -> bool:
    """Run every network check. Returns whether the server may be sent the credential.

    ``no_token`` says why there is no token (a report line is written only when it is not
    empty; an unusable credential file has already been reported)."""
    if not _check_health(report, probe, "api.live", "/health/live", "live"):
        # Every other request would wait for the same failure.
        for id in ("api.health", "api.ready", "auth.missing", "auth.invalid", "auth.credential"):
            report.warn(id, "not checked: the server did not answer", "Fix api.live first.")
        check_generated_openapi(report, "the server did not answer")
        return False
    _check_health(report, probe, "api.health", "/health", "ok")
    _check_health(report, probe, "api.ready", "/health/ready", "ready")
    _check_openapi(report, probe)
    missing = _check_refusal(report, probe, "auth.missing", "no credential", None)
    invalid = _check_refusal(report, probe, "auth.invalid", "an invalid credential", INVALID_BEARER)
    trusted = missing and invalid
    if token is None:
        if no_token:
            report.warn(
                "auth.credential",
                f"not checked: {no_token}",
                "Give --token-file FILE (owner-only file) to check a credential.",
            )
    elif not trusted:
        report.warn(
            "auth.credential",
            "not checked: the credential was not sent, because this server did not refuse bad "
            "credentials as the control API does",
            "Fix auth.missing and auth.invalid first.",
        )
    else:
        _check_credential(report, probe, token, destination)
    return trusted
