"""Typed broker refusals. Each class has one stable machine-readable code.

Messages are written by the broker. They never quote upstream text, argument values or a
credential, because they travel back to the control plane and may reach a log.
"""

from __future__ import annotations

from typing import Any, ClassVar


class BrokerError(Exception):
    """Base refusal.

    ``request_sent`` is true when the operation's own request may have reached the server. For a
    tool call that means the tool may have run, whatever the refusal says about the answer.
    """

    code: ClassVar[str] = "broker_error"

    def __init__(
        self,
        message: str,
        *,
        request_sent: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.request_sent = request_sent
        self.details = dict(details or {})

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "request_sent": self.request_sent,
            "details": self.details,
        }


class InvalidEndpoint(BrokerError):
    code = "invalid_endpoint"


class EndpointNotAllowlisted(BrokerError):
    code = "endpoint_not_allowlisted"


class SsrfBlocked(BrokerError):
    code = "ssrf_blocked"


class ResolveFailed(BrokerError):
    code = "resolve_failed"


class ConnectFailed(BrokerError):
    code = "connect_failed"


class EgressDenied(BrokerError):
    """The local egress proxy refused the tunnel; its journal has the reason."""

    code = "egress_denied"


class RedirectRefused(BrokerError):
    code = "redirect_refused"


class ProtocolViolation(BrokerError):
    code = "protocol_violation"


class ServerRequestRefused(BrokerError):
    code = "server_request_refused"


class ResponseTooLarge(BrokerError):
    code = "response_too_large"


class UpstreamHttpError(BrokerError):
    code = "upstream_http_error"


class UpstreamRpcError(BrokerError):
    code = "upstream_rpc_error"


class UpstreamUnavailable(BrokerError):
    """A handshake or listing got no complete answer. Nothing was changed upstream."""

    code = "upstream_unavailable"


class ToolCallUncertain(BrokerError):
    """The call was sent and has no definite answer. It is never retried here."""

    code = "tool_call_uncertain"


class ArgumentValidationFailed(BrokerError):
    code = "argument_validation_failed"


class SnapshotInvalid(BrokerError):
    code = "snapshot_invalid"


class SnapshotDriftDetected(BrokerError):
    code = "snapshot_drift_detected"


class ToolNotPinned(BrokerError):
    code = "tool_not_pinned"


class TokenEchoDetected(BrokerError):
    code = "token_echo_detected"


class InvalidName(BrokerError):
    code = "invalid_name"


class NameCollision(BrokerError):
    code = "name_collision"


class NameConflictsSealedPolicy(BrokerError):
    code = "name_conflicts_sealed_policy"


class CustodyUnavailable(BrokerError):
    code = "custody_unavailable"


class InvalidRequest(BrokerError):
    """The local caller's own request is malformed."""

    code = "invalid_request"


class InternalError(BrokerError):
    code = "internal_error"


REFUSAL_CODES: frozenset[str] = frozenset(kind.code for kind in BrokerError.__subclasses__())
