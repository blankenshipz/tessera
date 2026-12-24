"""Submit a finished run's returns to the control plane as a gate score.

Two requests, in order: ``POST /attempt-programs/{id}/scores/compute``, then
``POST /attempt-programs/{id}/scores`` with the compute's ``result_digest`` as
``expected_result_digest``, so that what is recorded is what was computed.

Before either, ``periods.json`` must be the file ``run.json`` names, in the canonical bytes core
hashes; otherwise ``score_output_unbound``, the code core uses. That check only catches a changed
or mixed-up local copy. Core makes the decision that counts: it binds the returns to an output of
the campaign's verified receipt.

A refused compute is not free: core records every gate compute made after the plan resolved. So
nothing here retries. The request carries the returns and the campaign only; cost, bootstrap and
evidence class are the locked plan's, and a plan that needs evidence series or declarations is
refused by core with its own code.

The connection follows ``tessera owner``: a loopback control URL, and an owner header file
(``Authorization: Bearer ...``) that only its owner can read. Core's client is not part of its
plugin surface, so this is a small one of its own. No message contains the credential.
"""

from __future__ import annotations

import json
import os
import re
import stat
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from tessera_trading.scoring import periods_digest

from .errors import SCORE_OUTPUT_UNBOUND, StrategyError
from .returns_writer import PERIODS_FILE, RUN_FILE, RUN_FORMAT, check_period_count

INVALID_SCORE_REQUEST = "invalid_score_request"
OWNER_HEADER_INVALID = "owner_header_invalid"
CONTROL_UNREACHABLE = "control_unreachable"
CONTROL_OUTCOME_UNKNOWN = "control_outcome_unknown"
CONTROL_REFUSED = "control_refused"  # a refusal whose body has no code
CONTROL_BAD_RESPONSE = "control_bad_response"

LABEL_ENV = "TESSERA_AUTOMATION_LABEL"
DELEGATION_ENV = "TESSERA_DELEGATION_REF"
DEFAULT_LABEL = "tessera-cli:trading-strategy-score"
TIMEOUT_SECONDS = 60  # above control's own 45 s lock wait

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_PROGRAM_ID = re.compile(r"rprog_[0-9a-f]{32}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CODE = re.compile(r"[a-z][a-z0-9_]{2,63}")

# (method, path, body, idempotency key or None) -> (status, parsed JSON or None)
Transport = Callable[[str, str, dict[str, Any], "str | None"], "tuple[int, Any]"]


@dataclass(frozen=True)
class BoundReturns:
    """The rows of a ``periods.json`` whose digest is the one its run recorded."""

    periods: list[dict[str, Any]]
    digest: str


def _unbound(detail: str) -> StrategyError:
    return StrategyError(SCORE_OUTPUT_UNBOUND, detail)


def read_bound_returns(outputs_dir: str | Path) -> BoundReturns:
    """The returns of a stage output directory, refused unless ``run.json`` names their bytes."""
    root = Path(outputs_dir)
    try:
        run = json.loads((root / RUN_FILE).read_bytes())
        data = (root / PERIODS_FILE).read_bytes()
    except (OSError, ValueError) as error:
        raise _unbound(f"{RUN_FILE} and {PERIODS_FILE} could not both be read") from error
    named = run.get("outputs") if isinstance(run, dict) else None
    if not isinstance(named, dict) or run.get("format") != RUN_FORMAT:
        raise _unbound(f"{RUN_FILE} is not a {RUN_FORMAT}")
    digest = sha256(data).hexdigest()
    if digest != named.get(PERIODS_FILE):
        raise _unbound(f"{PERIODS_FILE} has digest {digest}, which is not the one {RUN_FILE} names")
    try:
        periods = json.loads(data)
        canonical = periods_digest(periods)
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise _unbound(f"{PERIODS_FILE} is not a list of period returns") from error
    if canonical != digest:
        # Core hashes the rows it parses, so other bytes could never match the receipt.
        raise _unbound(f"{PERIODS_FILE} is not in the canonical form core hashes")
    check_period_count(len(periods))
    return BoundReturns(periods, digest)


def _printable(value: str) -> bool:
    return bool(value) and len(value) <= 128 and value.isascii() and value.isprintable()


def _post(transport: Transport, path: str, body: dict[str, Any], key: str | None) -> dict:
    status, answer = transport("POST", path, body, key)
    if 200 <= status < 300:
        if isinstance(answer, dict):
            return answer
        if key is None:
            raise StrategyError(CONTROL_BAD_RESPONSE, f"HTTP {status} without a JSON object")
    if key is not None and (status >= 500 or 200 <= status < 300):
        raise StrategyError(
            CONTROL_OUTCOME_UNKNOWN,
            f"HTTP {status}; the score may have been recorded, so read the program's scores "
            f"before trying again (idempotency key {key})",
        )
    refusal = answer if isinstance(answer, dict) else {}
    code, detail = refusal.get("code"), refusal.get("detail")
    if not (isinstance(code, str) and _CODE.fullmatch(code)):
        code = CONTROL_REFUSED
    text = " ".join(detail.split())[:1000] if isinstance(detail, str) else "no detail given"
    raise StrategyError(code, f"{text} (HTTP {status} from {path})")


def submit_score(
    returns: BoundReturns,
    *,
    program_id: str,
    campaign_id: str,
    idempotency_key: str,
    transport: Transport,
) -> dict[str, Any]:
    """Compute the gate score, then record it, and return the recorded score's identity.

    A refusal is a :class:`StrategyError` with the control plane's own code; after a refused
    compute nothing is recorded as a score.
    """
    if not _PROGRAM_ID.fullmatch(program_id):
        raise StrategyError(INVALID_SCORE_REQUEST, "a program id is rprog_ and 32 hex digits")
    if not 1 <= len(campaign_id) <= 200:
        raise StrategyError(INVALID_SCORE_REQUEST, "a campaign id has 1 to 200 characters")
    if not _printable(idempotency_key) or " " in idempotency_key:
        raise StrategyError(
            INVALID_SCORE_REQUEST, "an idempotency key is 1 to 128 printable ASCII characters"
        )
    path = f"/attempt-programs/{program_id}/scores"
    body = {"role": "gate", "campaign_id": campaign_id, "periods": returns.periods}
    computed = _post(transport, f"{path}/compute", body, None)
    result_digest = computed.get("result_digest")
    if not (isinstance(result_digest, str) and _SHA256.fullmatch(result_digest)):
        raise StrategyError(CONTROL_BAD_RESPONSE, "the compute named no result_digest")
    recorded = _post(
        transport, path, body | {"expected_result_digest": result_digest}, idempotency_key
    )
    if recorded.get("result_digest") != result_digest or not isinstance(recorded.get("id"), str):
        raise StrategyError(
            CONTROL_BAD_RESPONSE, "the recorded score is not the computed one; read it back"
        )
    return {
        "program_id": program_id,
        "campaign_id": campaign_id,
        "periods_digest": returns.digest,
        "compute_id": computed.get("compute_id"),
        "score_id": recorded["id"],
        "result_digest": result_digest,
        "n_trials": recorded.get("n_trials"),
        "result": recorded.get("result"),
    }


def _origin(value: str) -> str:
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
    except ValueError:
        host = port = None
    if (
        port is None
        or host not in _LOOPBACK
        or url.scheme != "http"
        or url.username
        or url.password
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
    ):
        raise StrategyError(
            INVALID_SCORE_REQUEST, "the control URL must be a loopback http://HOST:PORT origin"
        )
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def _authorization(path: str | Path) -> str:
    """The header value of an owner header file, by the rules of ``tessera owner``, except that
    a service manager's root-owned credential is not accepted."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077
                or info.st_size > 65536
            ):
                raise StrategyError(
                    OWNER_HEADER_INVALID, "it must be a private regular file owned by you"
                )
            text = stream.read(65537).decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        raise StrategyError(OWNER_HEADER_INVALID, "the file could not be read") from None
    name, _, value = text.partition(": ")
    if name != "Authorization" or not value.startswith("Bearer ") or not value.isprintable():
        raise StrategyError(OWNER_HEADER_INVALID, "it is not one Authorization: Bearer line")
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_arguments: Any) -> None:
        return None


class ControlTransport:
    """The real transport: one request per call, to loopback, with no proxy and no redirect."""

    def __init__(self, control_url: str, owner_header: str | Path) -> None:
        self._origin = _origin(control_url)
        self._headers = {
            "Content-Type": "application/json",
            # Marks the act as automation; core grants nothing for it.
            "X-Tessera-Automation": os.environ.get(LABEL_ENV) or DEFAULT_LABEL,
        }
        if os.environ.get(DELEGATION_ENV):
            self._headers["X-Tessera-Delegation"] = os.environ[DELEGATION_ENV]
        if not all(_printable(value) for value in self._headers.values()):
            raise StrategyError(
                INVALID_SCORE_REQUEST, f"{LABEL_ENV} or {DELEGATION_ENV} is not a printable label"
            )
        self._headers["Authorization"] = _authorization(owner_header)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def __call__(
        self, method: str, path: str, body: dict[str, Any], key: str | None
    ) -> tuple[int, Any]:
        headers = self._headers if key is None else self._headers | {"Idempotency-Key": key}
        request = urllib.request.Request(
            self._origin + path, data=json.dumps(body).encode(), headers=headers, method=method
        )
        try:
            with self._opener.open(request, timeout=TIMEOUT_SECONDS) as response:
                return response.status, _json(response.read(_MAX_RESPONSE_BYTES))
        except urllib.error.HTTPError as error:
            with error:
                return error.code, _json(error.read(65536))
        except Exception as error:  # noqa: BLE001 - only the kind is reported, never the request
            cause = getattr(error, "reason", None)
            kind = type(cause if isinstance(cause, BaseException) else error).__name__
            if isinstance(cause, ConnectionRefusedError):
                detail = "the control service is not running or refuses connections"
            elif key is None:
                detail = f"no answer ({kind}); the compute may have been recorded"
            else:
                raise StrategyError(
                    CONTROL_OUTCOME_UNKNOWN,
                    f"no answer ({kind}); the score may have been recorded, so read the "
                    f"program's scores before trying again (idempotency key {key})",
                ) from None
            raise StrategyError(CONTROL_UNREACHABLE, detail) from None


def _json(data: bytes) -> Any:
    try:
        return json.loads(data)
    except ValueError:
        return None
