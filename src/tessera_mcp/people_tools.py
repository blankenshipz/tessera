"""Owner-only MCP tools to enrol and renew short-lived people (``--person-enrollment-tool``).

Run as a separate operator server with the OWNER's own credential file. The control API still
decides: it accepts these calls only from the owner, so any other credential gets a 403 that is
passed through unchanged.

Secret handling: ``tessera_enroll_person`` generates the new person's bearer token itself, writes
it durably to ``credential_path`` as an ``Authorization: Bearer`` header file (mode 0600, created
exclusively) and only then sends it to the control API, so a lost answer never loses the token.
The token is never part of a tool result or an error message. A definite refusal of the first
attempt deletes the file. When the outcome is unknown the file is kept, and replaying the same
idempotency key and arguments within this server process sends the identical request (the token in
that file, the original expiry). Replaying a completed call returns the stored ids with
``credential_written: false``. After a restart a replay is refused because the path already exists
(never overwritten): revoke the person if ``tessera_list_people`` shows them, and enrol again.
"""

import hashlib
import os
import secrets
import stat
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field, StringConstraints

from tessera_mcp.client import ControlClient, ControlError, ControlOutcomeUnknown, segment

Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
ValidHours = Annotated[int, Field(strict=True, ge=1, le=168)]


def _expiry(valid_hours: int) -> str:
    moment = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=valid_hours)
    return moment.isoformat().replace("+00:00", "Z")


def _check_target(credential_path: str) -> str:
    if not credential_path or "\x00" in credential_path:
        raise ValueError("credential_path is invalid")
    path = os.path.abspath(credential_path)
    directory = os.path.dirname(path)
    try:
        info = os.stat(directory)
    except OSError:
        raise ValueError("credential_path directory must already exist") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022:
        raise ValueError("credential_path directory must not be group or world writable")
    if os.path.lexists(path):
        raise ValueError("credential_path already exists; refusing to overwrite")
    return path


def _write_header(path: str, token: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as stream:
            fd = -1
            stream.write(f"Authorization: Bearer {token}\n")
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        if fd != -1:
            os.close(fd)
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _read_token(path: str, token_sha256: str) -> str:
    """The token this process wrote to ``path``, or a refusal if the file is not that file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as stream:
            token = stream.read(4096).removeprefix("Authorization: Bearer ").removesuffix("\n")
    except (OSError, ValueError):
        token = ""
    if _sha256(token) != token_sha256:
        raise ValueError(
            "The credential file of this enrolment is missing or changed, so it cannot be "
            "replayed; nothing was sent. If tessera_list_people shows the person, revoke that "
            "credential, then enrol again with a new key and path (a renewal cannot recover a "
            "token)."
        )
    return token


@dataclass
class _Enrolment:
    """One idempotency key's enrolment in this process (never the token itself)."""

    arguments: tuple[str, str, int]  # label, path, valid_hours
    expires_at: str
    token_sha256: str
    in_flight: bool = True
    result: dict[str, Any] | None = None


def register_person_enrollment_tools(server: FastMCP, client: ControlClient) -> None:
    write = ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False
    )
    read = ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
    )
    enrolments: dict[str, _Enrolment] = {}
    renewals: dict[str, tuple[str, int, str]] = {}  # key -> person, hours, expiry already sent

    @server.tool(annotations=write)
    async def tessera_enroll_person(
        label: Label,
        credential_path: str,
        valid_hours: ValidHours = 72,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Enrol a short-lived person (the owner's credential only).

        Generates the person's token here, writes it to `credential_path` (mode 0600, created
        exclusively, never overwritten; the directory must exist and not be group/world writable)
        and then sends it to the control API. The result has only ids, label, expiry and the
        path, never the token. If control refuses, the file is deleted. If the outcome is unknown
        the file is kept and the error names it and the idempotency key: repeat the identical
        call with that key to finish. If that is not possible, revoke the person and enrol again;
        a renewal cannot recover a lost token. A replay of a completed call returns the stored
        ids with `credential_written: false`; a key reused with other arguments is refused.
        """
        key = idempotency_key or "enroll-person-" + uuid.uuid4().hex
        arguments = (label, os.path.abspath(credential_path), valid_hours)
        known = enrolments.get(key)
        if known is not None:
            if known.arguments != arguments:
                raise ValueError(
                    "This idempotency key was used with a different label, credential_path or "
                    "valid_hours; nothing was sent."
                )
            if known.result is not None:
                return {**known.result, "credential_written": False}
            if known.in_flight:
                raise ValueError("This enrolment is still in progress; nothing was sent.")
            token = _read_token(arguments[1], known.token_sha256)
            known.in_flight = True
            enrolment = known
        else:
            _check_target(credential_path)
            token = secrets.token_urlsafe(32)
            enrolment = _Enrolment(arguments, _expiry(valid_hours), _sha256(token))
            try:
                _write_header(arguments[1], token)
            except OSError:
                raise ValueError(
                    "The credential file could not be written; nothing was sent."
                ) from None
            enrolments[key] = enrolment
        path = arguments[1]
        try:
            stored = await client._request(
                "POST",
                "/people",
                body={"token": token, "label": label, "expires_at": enrolment.expires_at},
                key=key,
            )
            if not isinstance(stored, dict):
                raise ControlOutcomeUnknown(key)
        except ControlOutcomeUnknown as unknown:
            cause = "no usable answer" if unknown.status is None else f"HTTP {unknown.status}"
            raise ControlError(
                f"Outcome unknown ({cause}): the person may be enrolled. The credential file was "
                f"kept at {path}. Repeat the identical call with idempotency_key {key} while this "
                "server runs to finish; nobody is enrolled twice. Otherwise, if "
                "tessera_list_people shows the person, revoke that credential and enrol again (a "
                "renewal cannot recover a token). No automatic retry"
            ) from None
        except (ControlError, ValueError) as refused:
            if known is not None:
                # This refusal says nothing about the earlier attempt, which may have enrolled
                # the person: its only token stays on disk.
                raise ControlError(
                    f"{refused}. An earlier attempt with this key still has an unknown outcome, "
                    f"so the credential file was kept at {path}. If tessera_list_people shows the "
                    "person, revoke that credential and enrol again"
                ) from None
            del enrolments[key]
            try:
                os.unlink(path)
            except OSError:
                raise ControlError(
                    f"{refused}. Nobody was enrolled, but the unused credential file at {path} "
                    "could not be deleted; delete it"
                ) from None
            raise
        finally:
            enrolment.in_flight = False
        result = {
            name: stored.get(name)
            for name in (
                "principal_id",
                "credential_id",
                "label",
                "role",
                "kind",
                "expires_at",
                "enrolled_by_principal_id",
            )
        }
        result["credential_path"] = path
        result["credential_written"] = True
        enrolment.result = result
        return result

    @server.tool(annotations=read)
    async def tessera_list_people(offset: int = 0, limit: int = 20) -> dict[str, Any]:
        """List enrolled people (the owner's credential only)."""
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("Pagination requires offset >= 0 and limit 1-100")
        return await client._request("GET", f"/people?offset={offset}&limit={limit}")

    @server.tool(annotations=write)
    async def tessera_renew_person(
        principal_id: str,
        valid_hours: ValidHours = 72,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Renew a person's expiry to now + valid_hours (the owner's credential only)."""
        key = idempotency_key or "renew-person-" + uuid.uuid4().hex
        # A replay after a lost answer must send the expiry of the first attempt.
        person, hours, expires_at = renewals.get(
            key, (principal_id, valid_hours, _expiry(valid_hours))
        )
        if (person, hours) != (principal_id, valid_hours):
            raise ValueError(
                "This idempotency key was used with a different principal_id or valid_hours; "
                "nothing was sent."
            )
        try:
            return await client._request(
                "POST",
                f"/people/{segment(principal_id)}/renew",
                body={"expires_at": expires_at},
                key=key,
            )
        except ControlOutcomeUnknown:
            renewals[key] = (principal_id, valid_hours, expires_at)
            raise
