"""The security master service: build, read, propose and owner decisions over dated rows.

Storage is the platform's ``DatedDataStorage`` (one hash-chained log and one raw custody per
connector id), so the hash chain, releases and cuts apply to every fact:

* ``trading.secmaster.vendor``: vendor lifecycle facts (``vendor.py``);
* ``trading.secmaster.edgar``: EDGAR filer history and parsed deal terms (``edgar.py``);
* ``trading.secmaster.review``: owner decisions (resolutions, policy approvals), each a
  dated row whose ``known_at`` is the decision time, with the decision JSON in custody;
* ``trading.secmaster.master``: the materialized master written by a build (cut-able).

Agents read and propose; proposals go to an append-only ``proposals.jsonl`` in the review
connector's custody directory. Only the owner runs a build, approves a policy, resolves a
review item or rejects a proposal. This module does not authenticate: the API layer does,
with the platform's data scopes and owner rule.

Sealed windows (ADR 0345): these reads open connector logs directly, so they enforce the date
seal themselves, for every principal. When a locked plan seals any log in ``SEALED_SOURCES``,
every read is built from facts dated before the first sealed day (``master.sealed_from``) and
says so in ``clamped_by_sealed_window``, whatever it found; one dated on or after that day is
refused with ``sealed_window_refused``, as is a report that spans whole vendor files. Builds
and owner decisions still write the full record; the seal is on reads.

Decisions (run a build, approve a policy, resolve an item, approve a resolution, reject,
withdraw) read and append ``proposals.jsonl`` under one lock shared by every process. A
decision made with an idempotency key stores its response, so a retry gets that response. A
build is claimed in the journal before it fetches anything and holds ``secmaster-build.lock``
while it runs: an open claim whose lock is free belongs to a process that died, its outcome is
unknown, and it is never run again automatically. An approval or resolution journals its intent
before it writes the review log; the next decision settles an intent left open by a crash. No
decision writes while the control state is held after a restore.

A build can also be decided under a delegation (``delegated.py``). Core records that decision
first and passes its id here: the claim carries the id, so it is applied at most once, and an id
closed with ``delegated_intent_closed`` is never applied.
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import os
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, ClassVar, Literal

from tessera_trading.delisting import RESOLVER_DEFAULT_DIGEST, policy_file_digest

from tessera_control.connector_kit import (
    ROLLBACK_FAILED,
    Connector,
    ConnectorError,
    FetchContext,
    Observation,
    RawPayload,
    ingest,
    recover_log,
    utc_now,
)
from tessera_control.dated_rows import parse_utc
from tessera_control.sealed_windows import ReadCeiling, read_ceiling
from tessera_control.store import Conflict
from tessera_control.trading_plugins import control_state_held, locked_plan_extension

from ._scope import (
    CONNECTOR_IDS,
    DATA_CLASS,
    EDGAR_CONNECTOR_ID,
    LICENCE_LABEL,
    MASTER_CONNECTOR_ID,
    MODULE_SCOPE,
    REVIEW_CONNECTOR_ID,
    TRADING_MODULE_ID,
    VENDOR_CONNECTOR_ID,
    canonical,
    day_time,
    digest,
    require_trading_scope,
)
from .edgar import EdgarFilingsConnector
from .identity import IdentityRule, IdentityRuleError, resolve_identity_rule
from .identity_feed import DECISIONS as IDENTITY_DECISIONS
from .identity_feed import IdentityGuard, IdentityRefused, piece_actions
from .identity_feed import append_resolution as append_identity_resolution
from .identity_feed import exclusions as identity_exclusions
from .identity_feed import read_report as read_identity_report
from .identity_feed import read_resolutions as read_identity_resolutions
from .identity_feed import write_report as write_identity_report
from .master import SecurityMaster
from .policy import BUILTIN_POLICIES, DEFAULT_POLICY, FinalReturnPolicy, policy_from, resolve_policy
from .returns import HistoricalDataPrices, final_return
from .vendor import VendorLifecycleConnector

PROPOSALS = "proposals.jsonl"
BUILD_LOCK = "secmaster-build.lock"
BUILD_SOURCES = (("vendor", VENDOR_CONNECTOR_ID), ("edgar", EDGAR_CONNECTOR_ID))
SOURCE_CLASSES: dict[str, type[Connector]] = {
    VENDOR_CONNECTOR_ID: VendorLifecycleConnector,
    EDGAR_CONNECTOR_ID: EdgarFilingsConnector,
}
MAX_BUILD_BYTES = 2**40
PROPOSAL_KINDS = ("build", "resolution", "policy")
HISTORICALDATA_ARCHIVE_ID = "trading.historicaldata.archive"
# A window on any of these seals the reads here: the master's own logs, and the vendor's bars,
# whose first and last closes, spans and delisting dates the vendor lifecycles restate.
SEALED_SOURCES = (*CONNECTOR_IDS, HISTORICALDATA_ARCHIVE_ID, "trading.historicaldata.http")
RESOLUTION_KEYS = frozenset(
    {
        "reason",
        "consideration",
        "cash_per_share",
        "exchange_ratio",
        "acquirer_security",
        "final_price",
        "distribution_ratio",
        "accepted",
    }
)


class SecmasterError(ValueError):
    """A refusal with a machine code prefix (``code: detail``)."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code


class NotFoundError(SecmasterError):
    pass


# -- locks shared by threads and processes -------------------------------------------------


class _JournalLock:
    """An exclusive ``flock`` plus a thread lock. The thread that holds it may take it again."""

    def __init__(self, path: Path):
        self._path = path
        self._thread = threading.RLock()
        self._depth = 0
        self._handle: Any = None

    @contextmanager
    def held(self) -> Iterator[None]:
        with self._thread:
            if self._depth == 0:
                handle = self._path.open("a")
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                except BaseException:
                    handle.close()
                    raise
                self._handle = handle
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0:
                    self._handle.close()  # closing the descriptor releases the flock
                    self._handle = None


class _BuildLock:
    """Held for as long as a build runs; never waited for. The kernel drops it with the process,
    so a free lock next to an open build claim means that build died."""

    def __init__(self, path: Path):
        self._path = path
        self._thread = threading.Lock()
        self._handle: Any = None

    def try_acquire(self) -> bool:
        if not self._thread.acquire(blocking=False):
            return False
        handle = None
        try:
            handle = self._path.open("a")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException as error:
            if handle is not None:
                handle.close()
            self._thread.release()
            if isinstance(error, BlockingIOError):
                return False
            raise
        self._handle = handle
        return True

    def release(self) -> None:
        handle, self._handle = self._handle, None
        try:
            handle.close()
        finally:
            self._thread.release()


_locks_guard = threading.Lock()
_journal_locks: dict[str, _JournalLock] = {}
_build_locks: dict[str, _BuildLock] = {}


def _shared_lock(pool: dict[str, Any], kind: Callable[[Path], Any], path: Path) -> Any:
    resolved = path.resolve()
    with _locks_guard:
        return pool.setdefault(str(resolved), kind(resolved))


def _open_claims(entries: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The build claims with no recorded outcome."""
    found: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if entry["event"] == "build_claimed":
            found[entry["claim_id"]] = dict(entry)
        else:
            found.pop(entry.get("claim_id") or "", None)
    return list(found.values())


def _open_intents(entries: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The review-log decisions that were intended and neither recorded nor abandoned."""
    found: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if entry["event"] == "decision_intended":
            found[entry["intent_id"]] = dict(entry)
        else:
            found.pop(entry.get("intent_id") or "", None)
    return list(found.values())


def _finished_reports(entries: Iterable[Mapping[str, Any] | None]) -> list[dict[str, Any]]:
    """The ingest reports among readable journal entries, oldest first."""
    return [
        dict(entry)
        for entry in entries
        if entry is not None
        and entry.get("event", "finished") == "finished"
        and entry.get("status") in ("appended", "unchanged", "halted")
    ]


def _unreadable_since(lines: Iterable[Mapping[str, Any] | None], at: str) -> bool:
    """Whether an unreadable ingest journal line may have been written at ``at`` or later. The
    journal is in writing order, so one followed by an older entry was not."""
    since = parse_utc(at)
    for line in reversed(list(lines)):
        if line is None:
            return True
        written = line.get("recorded_at" if line.get("event") == "started" else "finished_at")
        if isinstance(written, str) and parse_utc(written) < since:
            return False
    return False


def _request_digest(command: str, target: str | None, **fields: Any) -> str:
    return digest({"command": command, "target": target, "request": fields})


def _plain(response: Mapping[str, Any]) -> dict[str, Any]:
    """The response as the journal stores it, so a first answer equals its replay."""
    return json.loads(canonical(response))


class _ByteLimit:
    """Stops a build whose sources together deliver more bytes than its proposal declared. The
    payload that passes the limit is not kept, and its source writes no rows."""

    def __init__(self, limit: int):
        self._limit = limit
        self._used = 0

    def on(self, connector: Connector) -> None:
        fetch = connector.fetch

        def limited(request: Mapping[str, Any], context: FetchContext) -> Iterator[RawPayload]:
            for payload in fetch(request, context):
                self._used += len(payload.content)
                if self._used > self._limit:
                    raise ConnectorError(f"the build passed its max_bytes of {self._limit}")
                yield payload

        connector.fetch = limited  # type: ignore[method-assign]


# -- internal connectors (not entry points) ------------------------------------------------


class _JsonPayloadConnector(Connector):
    """Feeds one prepared JSON document through the kit (custody, chain, releases)."""

    known_at_basis = "source"
    licence_label = LICENCE_LABEL
    module_scope: ClassVar[str] = MODULE_SCOPE
    data_class: ClassVar[str] = DATA_CLASS
    reference_scheme: ClassVar[str] = ""

    def __init__(self, document: Mapping[str, Any], reference: str):
        self._content = canonical(document).encode("ascii")
        self._reference = f"{self.reference_scheme}{reference}"

    def fetch(self, request: Mapping[str, Any], context: FetchContext) -> Iterable[RawPayload]:
        yield RawPayload(self._reference, self._content, context.now(), "application/json")

    def public_config(self) -> Mapping[str, Any]:
        return {"data_class": DATA_CLASS, "module_scope": MODULE_SCOPE, "experimental": True}


class ReviewConnector(_JsonPayloadConnector):
    """An owner decision. ``known_at`` is the decision time (the payload download)."""

    connector_id = REVIEW_CONNECTOR_ID
    connector_version = "1"
    known_at_basis = "retrieved"
    reference_scheme = "secmaster-review:"

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        document = json.loads(payload.content)
        attrs = tuple(
            sorted(
                {
                    "decided_by": str(document.get("decided_by", ""))[:256],
                    "rationale": str(document.get("rationale") or "")[:256],
                    "proposal_id": str(document.get("proposal_id") or ""),
                }.items()
            )
        )
        attrs = tuple((k, v) for k, v in attrs if v)
        if document["kind"] == "resolution":
            yield Observation(
                f"secmaster:{document['security_id']}",
                "review.resolution",
                day_time(document["date"]),
                canonical({"kind": document["item_kind"], **document["values"]}),
                dimension=document["item_id"],
                attributes=attrs,
            )
        elif document["kind"] == "policy":
            yield Observation(
                "secmaster:policy",
                "policy.approved",
                day_time(payload.retrieved_at[:10]),
                canonical(document["policy"]),
                dimension=document["policy_digest"],
                attributes=attrs,
            )
        else:
            raise ConnectorError("unknown review decision kind")


class MasterConnector(_JsonPayloadConnector):
    """A build's materialized master: one row per derived fact, at its evidence time."""

    connector_id = MASTER_CONNECTOR_ID
    connector_version = "1"
    reference_scheme = "secmaster-build:"

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        document = json.loads(payload.content)
        for security in document["securities"]:
            entity = f"secmaster:{security['security_id']}"
            known = security["known_at"]
            yield Observation(
                entity,
                "security.anchor",
                day_time(security["listing"]["start"]),
                security["anchor"],
                source_known_at=known,
                attributes=(("confidence", security["vendor_confidence"]),),
            )
            if security["cik"]:
                yield Observation(
                    entity,
                    "security.cik",
                    day_time(security["listing"]["start"]),
                    security["cik"],
                    source_known_at=known,
                    attributes=(("confidence", security["cik_confidence"]),),
                )
            for interval in security["tickers"]:
                yield Observation(
                    entity,
                    "security.ticker",
                    day_time(interval["start"]),
                    interval["end"] or "",
                    dimension=interval["symbol"],
                    source_known_at=interval["known_at"],
                    attributes=(
                        ("cite", interval["cite"][:256]),
                        ("confidence", interval["confidence"]),
                    ),
                )
            for event in security["events"]:
                yield Observation(
                    entity,
                    f"event.{event['kind']}",
                    day_time(event["date"]),
                    canonical(event["details"])[:4096],
                    dimension=event["item_id"],
                    source_known_at=event["known_at"],
                    attributes=tuple(
                        sorted(
                            {
                                "cite": (event["cites"][0] if event["cites"] else "")[:256],
                                "confidence": event["confidence"],
                                "needs_review": "true" if event["needs_review"] else "false",
                            }.items()
                        )
                    ),
                )


# -- the service ---------------------------------------------------------------------------


class SecmasterService:
    def __init__(
        self,
        storage: Any,
        *,
        settings: Callable[[str], Mapping[str, Any] | None] = lambda _cid: None,
        clock: Callable[[], str] = utc_now,
        connector_factory: Callable[[str, Mapping[str, Any]], Connector] | None = None,
        plan_pin: Callable[[], Mapping[str, Any] | None] = lambda: None,
        ceiling: Callable[[], ReadCeiling | None] = lambda: None,
        restore_hold: Callable[[], bool] | None = None,
    ):
        """``plan_pin`` returns the ``delisting_policy_ref`` of the Trading module's locked plan,
        or ``None`` when no locked plan is configured (see ``locked_plan_pin``). ``ceiling``
        returns the first sealed window over ``SEALED_SOURCES`` (see ``sealed_ceiling``); every
        caller that has a control database must pass it. So must it pass ``restore_hold``, which
        says whether decisions are disabled after a restore (see ``restore_hold_active``)."""
        require_trading_scope()
        self.storage = storage
        self._plan_pin = plan_pin
        self._ceiling = ceiling
        self._restore_hold = restore_hold
        self._settings = settings
        self.clock = clock
        self._factory = connector_factory or _default_factory

    # -- logs --------------------------------------------------------------------------------

    def log(self, connector_id: str):
        return self.storage.log(connector_id)

    def _maybe(self, connector_id: str):
        has = getattr(self.storage, "has_log", None)
        if has is not None and not has(connector_id):
            return None
        return self.storage.log(connector_id)

    def revision(self) -> str:
        heads = {
            cid: (log.head_digest if (log := self._maybe(cid)) is not None else None)
            for cid in (
                VENDOR_CONNECTOR_ID,
                EDGAR_CONNECTOR_ID,
                REVIEW_CONNECTOR_ID,
                MASTER_CONNECTOR_ID,
                HISTORICALDATA_ARCHIVE_ID,
            )
        }
        entries, live = self._journal_view()
        heads["proposals"] = digest(entries)
        if _open_claims(entries):  # a build that dies changes the answers, not the journal
            heads["open_build"] = "running" if live else "outcome_unknown"
        try:  # a lock that seals a source moves the cursor; without one nothing changes
            sealed = self._sealed()
        except SecmasterError as error:
            heads["sealed_from"] = error.code
        else:
            if sealed is not None:
                heads["sealed_from"] = sealed.start
        return "rev_" + digest(heads)[:32]

    # -- the date seal (ADR 0345) ------------------------------------------------------------

    def _sealed(self) -> ReadCeiling | None:
        try:
            return self._ceiling()
        except Conflict as error:  # plan_seal_unreadable: refuse, never read as unsealed
            code, _, detail = str(error).partition(": ")
            raise SecmasterError(code, detail) from None

    def _check_day(self, on: str) -> None:
        sealed = self._sealed()
        refused = None if sealed is None else sealed.refusal(on)
        if refused is not None:
            code, _, detail = refused.partition(": ")
            raise SecmasterError(code, detail)

    def _refuse_whole_file_report(self, what: str) -> None:
        sealed = self._sealed()
        if sealed is not None:
            raise SecmasterError(
                "sealed_window_refused",
                f"{what} describes whole vendor files, and a locked plan seals their days "
                f"{sealed.start} to {sealed.end}",
            )

    @staticmethod
    def _clamp_note(master: SecurityMaster) -> dict[str, Any]:
        if master.sealed_from is None:
            return {}
        return {"clamped_by_sealed_window": {"facts_dated_before": master.sealed_from}}

    # -- policies ----------------------------------------------------------------------------

    def approved_policies(self, as_of: str | None = None) -> list[dict[str, Any]]:
        review = self._maybe(REVIEW_CONNECTOR_ID)
        if review is None:
            return []
        out = []
        for view in review.as_of(as_of or "2999-12-31T23:59:59Z", fields=["policy.approved"]):
            policy = policy_from(json.loads(str(view.row.value)))
            out.append(
                {
                    "policy_ref": policy.ref,
                    "approved_known_at": view.row.known_at,
                    "policy": policy.content(),
                }
            )
        return sorted(out, key=lambda item: item["approved_known_at"])

    def approved_policy_by_digest(self, pinned: str, as_of: str | None = None) -> FinalReturnPolicy:
        """The owner-approved policy whose content digests to ``pinned`` (D-2, D-3, D-6).

        Only owner approvals in the review log count; built-in policies are not a pool here.
        The digest is recomputed from the stored bytes and from the parsed content, and both
        must equal the pin and the ``policy_digest`` stored with the approval.
        """
        if pinned == RESOLVER_DEFAULT_DIGEST or pinned == DEFAULT_POLICY.digest:
            raise SecmasterError(
                "policy_is_resolver_default",
                "the pin names the built-in textbook-default policy; an owner-chosen policy "
                "needs its own policy_id",
            )
        review = self._maybe(REVIEW_CONNECTOR_ID)
        found = None
        if review is not None:
            for view in review.as_of(as_of or "2999-12-31T23:59:59Z", fields=["policy.approved"]):
                raw = str(view.row.value)
                stored = view.row.dimension
                recomputed = policy_file_digest(raw.encode("utf-8"))
                if pinned not in (stored, recomputed):
                    continue
                policy = policy_from(json.loads(raw))
                if not (stored == recomputed == policy.digest == pinned):
                    raise SecmasterError(
                        "policy_digest_mismatch",
                        f"the plan pins {pinned}; the approval stores {stored}, its content "
                        f"digests to {recomputed}",
                    )
                found = policy
        if found is None:
            raise SecmasterError("policy_unpinned", f"no owner-approved policy digests to {pinned}")
        return found

    def final_return_pinned(
        self, sid: str, as_of: str | None, pin: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        """The final return under the plan's ``delisting_policy_ref`` (D-1).

        The policy is found by digest among owner-approved policies only, and
        ``accept_assumed`` comes from the pin, never from the caller. The result echoes the
        digest used so a mismatch with the plan is visible.
        """
        pinned = str((pin or {}).get("policy_digest") or "")
        if not pinned:
            raise SecmasterError("policy_unpinned", "the plan pins no delisting policy digest")
        policy = self.approved_policy_by_digest(pinned, as_of)
        result = self._final_return(sid, as_of, policy, (pin or {}).get("accept_assumed") is True)
        return result | {"policy_digest": policy.digest, "policy_ref": policy.ref}

    def policy(self, ref: str | None, as_of: str | None = None) -> FinalReturnPolicy:
        """The policy a ``name@digest`` ref pins, from built-in and approved policies.

        ``ref=None`` falls back to the latest approved policy, or the built-in default when
        none is approved (D-4). Only master builds, audits and other reads that produce no
        return use that fallback; a final return never does (``final_return`` requires a ref
        or a plan pin, and ``final_return_pinned`` resolves owner approvals only).
        """
        known = {p["policy_ref"]: policy_from(p["policy"]) for p in self.approved_policies(as_of)}
        if ref is None:
            if not known:
                return DEFAULT_POLICY
            return policy_from(self.approved_policies(as_of)[-1]["policy"])
        try:
            return resolve_policy(ref, known)
        except ValueError as error:
            code, _, detail = str(error).partition(": ")
            raise SecmasterError(code, detail) from None

    def policies(self) -> dict[str, Any]:
        approved = self.approved_policies()
        return {
            "default_ref": DEFAULT_POLICY.ref,
            "builtin": [
                {"policy_ref": ref, "policy": p.content()}
                for ref, p in sorted(BUILTIN_POLICIES.items())
            ],
            "approved": approved,
            "current_ref": approved[-1]["policy_ref"] if approved else None,
            "proposed": [p for p in self.proposals(kind="policy") if p["status"] == "proposed"],
        }

    # -- reads -------------------------------------------------------------------------------

    def master(
        self,
        as_of: str | None = None,
        policy: FinalReturnPolicy | None = None,
        identity_rule: IdentityRule | None = None,
    ) -> SecurityMaster:
        """The master a read answers from: clamped to before the first sealed day, if any."""
        sealed = self._sealed()
        return self._master(
            as_of, policy, identity_rule, sealed_from=None if sealed is None else sealed.start
        )

    def _master(
        self,
        as_of: str | None = None,
        policy: FinalReturnPolicy | None = None,
        identity_rule: IdentityRule | None = None,
        *,
        sealed_from: str | None = None,
    ) -> SecurityMaster:
        """Unclamped by default: only for a build or an owner decision, never for an answer."""
        return SecurityMaster.from_logs(
            vendor=self._maybe(VENDOR_CONNECTOR_ID),
            edgar=self._maybe(EDGAR_CONNECTOR_ID),
            review=self._maybe(REVIEW_CONNECTOR_ID),
            as_of=as_of,
            policy=policy or self.policy(None, as_of),
            identity_rule=identity_rule or resolve_identity_rule(None),
            sealed_from=sealed_from,
        )

    def universe(self, on: str, as_of: str | None = None) -> dict[str, Any]:
        self._check_day(on)
        master = self.master(as_of)
        members = master.universe(on)
        return {
            "on": on,
            "as_of": as_of,
            "count": len(members),
            "securities": [
                {
                    "security_id": s.security_id,
                    "ticker": s.ticker_on(on),
                    "name": s.name,
                    "exchange": s.exchange,
                    "listing": {"start": s.start, "end": s.end},
                    "status_on_date": "listed",
                }
                for s in members
            ],
            **self._clamp_note(master),
        }

    def resolve(self, ticker: str, on: str, as_of: str | None = None) -> dict[str, Any]:
        self._check_day(on)
        master = self.master(as_of)
        found = master.resolve(ticker, on)
        return {
            "ticker": ticker.upper(),
            "on": on,
            "as_of": as_of,
            "matches": [s.summary() for s in found],
            "ambiguous": len(found) > 1,
            **self._clamp_note(master),
        }

    def security(self, sid: str, as_of: str | None = None) -> dict[str, Any]:
        master = self.master(as_of)
        try:
            security = master.get(sid)
        except KeyError as error:
            raise NotFoundError("security_unknown", str(error)) from None
        return {
            "as_of": as_of,
            **security.summary(),
            "events": [e.to_json() for e in sorted(security.events, key=lambda e: (e.day, e.kind))],
            **self._clamp_note(master),
        }

    def final_return(
        self,
        sid: str,
        as_of: str | None = None,
        policy_ref: str | None = None,
        accept_assumed: bool | None = None,
        plan_pin_digest: str | None = None,
    ) -> dict[str, Any]:
        """The final return of an ended security under a digest-pinned policy.

        When the Trading module has a locked plan, its ``delisting_policy_ref`` decides: the
        policy is resolved by digest from owner-approved policies only, a ``policy_ref`` or
        ``plan_pin_digest`` naming another digest is refused (``policy_digest_mismatch``), and
        ``accept_assumed`` comes from the plan only (a differing request value is refused).

        Without a locked plan, ``plan_pin_digest`` resolves the same way (with
        ``accept_assumed`` from the request); otherwise ``policy_ref`` is required and may
        name a built-in. That path is diagnostic only and, like every output here, is flagged
        experimental. An ``assumed`` value is withheld (``needs_review``) unless accepted.
        """
        pin = self._plan_pin()
        if pin is not None:
            pinned = str(pin.get("policy_digest") or "")
            for named in (
                plan_pin_digest,
                (policy_ref or "").partition("@")[2] if policy_ref else None,
            ):
                if named and named != pinned:
                    raise SecmasterError(
                        "policy_digest_mismatch",
                        f"the locked plan pins {pinned}; the request names {named}",
                    )
            planned = pin.get("accept_assumed") is True
            if accept_assumed is not None and accept_assumed != planned:
                raise SecmasterError(
                    "accept_assumed_not_planned",
                    f"the locked plan sets accept_assumed={str(planned).lower()}",
                )
            return self.final_return_pinned(sid, as_of, pin) | {"plan_bound": True}
        if plan_pin_digest:
            unbound = {"policy_digest": plan_pin_digest, "accept_assumed": bool(accept_assumed)}
            return self.final_return_pinned(sid, as_of, unbound) | {
                "plan_bound": False,
                "diagnostic_only": True,
            }
        if not policy_ref:
            raise SecmasterError(
                "policy_ref_required",
                "name the delisting policy the plan pins (name@digest); there is no default",
            )
        policy = self.policy(policy_ref, as_of)
        return self._final_return(sid, as_of, policy, bool(accept_assumed)) | {
            "policy_digest": policy.digest,
            "plan_bound": False,
            "diagnostic_only": True,
        }

    def _final_return(
        self, sid: str, as_of: str | None, policy: FinalReturnPolicy, accept_assumed: bool
    ) -> dict[str, Any]:
        master = self.master(as_of, policy)
        if sid not in master.securities:
            raise NotFoundError("security_unknown", f"no security {sid} as of {as_of or 'now'}")
        guard = self._identity_guard(master)
        prices = HistoricalDataPrices(self._maybe(HISTORICALDATA_ARCHIVE_ID), guard=guard)
        result = final_return(master, sid, policy=policy, prices=prices, guard=guard)
        result |= self._clamp_note(master)
        if result.get("status") == "assumed" and not accept_assumed:
            return result | {
                "status": "needs_review",
                "needs_review": True,
                "final_return": None,
                "withheld_assumed_return": result["final_return"],
                "notes": [*result.get("notes", []), "assumed_value_withheld"],
            }
        return result

    def audit(self, as_of: str | None = None) -> dict[str, Any]:
        master = self.master(as_of)
        report = master.audit()
        report.pop("review_queue")
        return report | self._clamp_note(master)

    def vendor_defects(
        self, as_of: str | None = None, rule_ref: str | None = None
    ) -> dict[str, Any]:
        """The vendor defect report: every file the identity rule flagged, with reason codes,
        gap rows and the action taken (split / excluded / needs_review), under the rule's
        digest. ``rule_ref`` pins the rule (``{rule_id}-v{version}@{sha256}``); None uses the
        built-in rule, whose ref the report states. Refused under a sealed window."""
        self._refuse_whole_file_report("the defect report")
        return self._defects(as_of, rule_ref)

    def _defects(self, as_of: str | None, rule_ref: str | None) -> dict[str, Any]:
        try:
            rule = resolve_identity_rule(rule_ref)
        except IdentityRuleError as error:
            code, _, detail = str(error).partition(": ")
            raise SecmasterError(code, detail) from None
        return self._master(as_of, identity_rule=rule).defect_report()

    def review_queue(self, as_of: str | None = None) -> dict[str, Any]:
        master = self.master(as_of)
        queue = master.review_queue()
        return {
            "as_of": as_of,
            "count": len(queue),
            "items": queue,
            **self._clamp_note(master),
        }

    def _last_ingest(self, cid: str, *, clamped: bool) -> dict[str, Any] | None:
        # Damaged journal lines must not hide the status; the next ingest reports them.
        reports = _finished_reports(self.storage.custody(cid).readable_journal())
        found = reports[-1] if reports else None
        if found is None or not clamped:
            return found
        # Payload references name the filings and files that were read; an error quotes them.
        return {k: v for k, v in found.items() if k not in ("payloads", "error")}

    def status(self) -> dict[str, Any]:
        sealed = self._sealed()
        logs = {}
        for cid in (
            VENDOR_CONNECTOR_ID,
            EDGAR_CONNECTOR_ID,
            REVIEW_CONNECTOR_ID,
            MASTER_CONNECTOR_ID,
        ):
            log = self._maybe(cid)
            logs[cid] = (
                None
                if log is None
                else {
                    "rows": len(log),
                    "head": log.head_digest,
                    "knowable_through": log.knowable_through(),
                    "last_ingest": self._last_ingest(cid, clamped=sealed is not None),
                }
            )
        audit = self.audit()
        unknown = self._unknown_builds()
        decisions = self._unknown_decisions(clamped=sealed is not None)
        return {
            "logs": logs,
            "policy": {
                "current_ref": self.policies()["current_ref"],
                "default_ref": DEFAULT_POLICY.ref,
            },
            "coverage": {
                k: audit[k]
                for k in (
                    "securities",
                    "listed",
                    "delistings",
                    "delistings_classified_share",
                    "mergers",
                    "mergers_with_terms_share",
                    "needs_review",
                )
            },
            "pending_proposals": sum(1 for p in self.proposals() if p["status"] == "proposed"),
            **(
                {"unknown_outcome_builds": {"count": len(unknown), "builds": unknown}}
                if unknown
                else {}
            ),
            **(
                {"unknown_outcome_decisions": {"count": len(decisions), "decisions": decisions}}
                if decisions
                else {}
            ),
            **{k: audit[k] for k in ("clamped_by_sealed_window",) if k in audit},
        }

    # -- proposals ---------------------------------------------------------------------------

    def _journal_path(self) -> Path:
        root = Path(self.storage.custody(REVIEW_CONNECTOR_ID).root)
        root.mkdir(parents=True, exist_ok=True)
        return root / PROPOSALS

    def _journal_lock(self):
        path = self._journal_path()
        lock = _shared_lock(_journal_locks, _JournalLock, path.with_name(path.name + ".lock"))
        return lock.held()

    def _build_lock(self) -> _BuildLock:
        return _shared_lock(_build_locks, _BuildLock, self._journal_path().with_name(BUILD_LOCK))

    def _journal(self) -> list[dict[str, Any]]:
        path = self._journal_path()
        if not path.exists():
            return []
        *lines, tail = path.read_bytes().split(b"\n")
        entries = [json.loads(line) for line in lines if line]
        if tail:  # no newline: an append still being written, or cut short by a crash
            try:
                entries.append(json.loads(tail))
            except ValueError:
                pass
        return entries

    def _append(self, *entries: Mapping[str, Any]) -> None:
        """Append and fsync. The caller holds the journal lock."""
        data = "".join(canonical(entry) + "\n" for entry in entries).encode("ascii")
        with self._journal_path().open("a+b") as handle:
            self._repair_tail(handle)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())

    @staticmethod
    def _repair_tail(handle: Any) -> None:
        """Finish or drop a last line without a newline, so the next entry starts its own."""
        size = handle.seek(0, os.SEEK_END)
        if size == 0:
            return
        handle.seek(size - 1)
        if handle.read(1) == b"\n":
            return
        handle.seek(0)
        content = handle.read()
        start = content.rfind(b"\n") + 1
        try:
            json.loads(content[start:])
        except ValueError:
            handle.truncate(start)
        else:
            handle.write(b"\n")

    def _journal_view(self) -> tuple[list[dict[str, Any]], bool]:
        """The journal, and whether the build it shows as open is still running.

        A decision holds the journal lock from its intent to its record, so an intent that is
        still open once this has the lock belongs to a decision that stopped part way.

        The build lock is only tried under the journal lock. A build takes its lock before it
        writes its claim and frees it after it writes its outcome, so an open claim with a free
        lock is a build that died."""
        entries = self._journal()
        if not _open_claims(entries) and not _open_intents(entries):
            return entries, False
        with self._journal_lock():
            entries = self._journal()
            if not _open_claims(entries):
                return entries, False
            lock = self._build_lock()
            if not lock.try_acquire():
                return entries, True
            lock.release()
            return entries, False

    def proposals(self, kind: str | None = None) -> list[dict[str, Any]]:
        entries, live = self._journal_view()
        found: dict[str, dict[str, Any]] = {}
        for entry in entries:
            if entry["event"] == "proposed":
                found[entry["id"]] = {**entry["proposal"], "status": "proposed"}
            elif entry["event"] == "decided" and entry["id"] in found:
                found[entry["id"]] |= {
                    "status": entry["status"],
                    "decided_at": entry["at"],
                    "decided_by": entry["by"],
                    "result": entry.get("result"),
                }
                if "delegation_id" in entry:
                    found[entry["id"]]["delegation_id"] = entry["delegation_id"]
            elif entry["event"] == "build_outcome_unknown" and entry["proposal_id"] in found:
                found[entry["proposal_id"]] |= {
                    "status": "outcome_unknown",
                    "reconciliation": entry["reconciliation"],
                }
        for claim in [] if live else _open_claims(entries):
            if claim["proposal_id"] in found:
                found[claim["proposal_id"]] |= {
                    "status": "outcome_unknown",
                    "reconciliation": self._reconciliation(claim, entries),
                }
        for intent in _open_intents(entries):
            if intent["proposal_id"] not in found:
                continue
            state, _ = self._intent_outcome(intent)
            if state != "not_applied":
                found[intent["proposal_id"]] |= {
                    "status": "outcome_unknown",
                    "reconciliation": {
                        "intent_id": intent["intent_id"],
                        "command": intent["command"],
                        "state": state,
                    },
                }
        items = list(found.values())
        return [p for p in items if kind is None or p["kind"] == kind]

    def proposal(self, proposal_id: str) -> dict[str, Any]:
        for item in self.proposals():
            if item["id"] == proposal_id:
                return item
        raise NotFoundError("proposal_unknown", f"no proposal {proposal_id}")

    def propose(
        self,
        kind: Literal["build", "resolution", "policy"],
        body: Mapping[str, Any],
        *,
        by: str,
        rationale: str | None = None,
        idempotency_key: str | None = None,
        agent_run: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """``agent_run``: the identity of the agent run that proposes, when one does. It is kept
        with the proposal, so that no run of the same tree decides it under a delegation."""
        if kind not in PROPOSAL_KINDS:
            raise SecmasterError("proposal_invalid", f"kind must be one of {PROPOSAL_KINDS}")
        try:
            content = self._check_proposal(kind, dict(body))
        except SecmasterError:
            raise
        except ValueError as error:
            raise SecmasterError("proposal_invalid", str(error).splitlines()[0]) from None
        wanted = digest({"kind": kind, "body": content})
        with self._journal_lock():
            if idempotency_key is not None:
                for item in self.proposals():
                    if item.get("idempotency_key") == idempotency_key and item["proposed_by"] == by:
                        if item["digest"] != wanted:
                            raise SecmasterError(
                                "idempotency_key_reused",
                                "that key was used for a different proposal",
                            )
                        return item
            proposal = {
                "idempotency_key": idempotency_key,
                "id": "smp_" + uuid.uuid4().hex,
                "kind": kind,
                "body": content,
                "digest": wanted,
                "proposed_by": by,
                "proposed_at": self.clock(),
                "rationale": rationale,
                **({} if agent_run is None else {"agent_run": dict(agent_run)}),
            }
            self._append({"event": "proposed", "id": proposal["id"], "proposal": proposal})
            return {**proposal, "status": "proposed"}

    def _check_proposal(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        if kind == "build":
            if set(body) - {"vendor", "edgar", "max_bytes"} or not {"vendor", "edgar"} & set(body):
                raise SecmasterError("proposal_invalid", "a build names vendor and/or edgar")
            if "max_bytes" in body and not (
                type(body["max_bytes"]) is int and 1 <= body["max_bytes"] <= MAX_BUILD_BYTES
            ):
                raise SecmasterError("proposal_invalid", "max_bytes is a positive whole number")
            if "vendor" in body:
                VendorLifecycleConnector.request_model.model_validate(body["vendor"])
            if "edgar" in body:
                EdgarFilingsConnector.request_model.model_validate(body["edgar"])
            return body
        if kind == "policy":
            return policy_from(body.get("policy", body)).content()
        item_id, values = body.get("item_id"), body.get("values")
        if not isinstance(item_id, str) or not isinstance(values, dict) or not values:
            raise SecmasterError("proposal_invalid", "a resolution names item_id and values")
        bad = set(values) - RESOLUTION_KEYS
        if bad:
            raise SecmasterError("proposal_invalid", f"unknown resolution keys {sorted(bad)}")
        return {"item_id": item_id, "values": values}

    # -- decisions ---------------------------------------------------------------------------

    def _held(self) -> bool:
        if self._restore_hold is None:
            return False
        try:
            return bool(self._restore_hold())
        except Exception:  # noqa: BLE001 - an unreadable hold counts as held
            return True

    def _refuse_if_held(self) -> None:
        if self._held():
            raise SecmasterError(
                "restore_hold",
                "control state is held after restore; trading data decisions are disabled",
            )

    def _replay(
        self, command: str, request_digest: str, *, by: str, key: str | None
    ) -> dict[str, Any] | None:
        """The response stored for this caller's key, or None when the request is new (or is a
        build whose claim is still open). The caller holds the journal lock."""
        if key is None:
            return None
        response = None
        claims = set()
        entries = self._journal()
        for entry in entries:
            if entry.get("idempotency_key") != key or entry.get("by") != by:
                continue
            if entry["event"] == "decision_intended":
                continue  # its record holds the key; one that was dropped leaves the key free
            if (entry["command"], entry["request_digest"]) != (command, request_digest):
                raise SecmasterError(
                    "idempotency_conflict", "that key was used for a different decision"
                )
            if entry["event"] == "build_claimed":
                claims.add(entry["claim_id"])
            response = entry.get("response", response)
        if response is not None:
            return response
        for entry in entries:
            if entry["event"] == "build_outcome_unknown" and entry["claim_id"] in claims:
                raise self._outcome_unknown(entry["reconciliation"])
        return None

    def _record(
        self,
        command: str,
        request_digest: str,
        *,
        by: str,
        key: str | None,
        at: str,
        response: Mapping[str, Any],
        proposal: tuple[str, str] | None = None,
        status: str,
        result: Any = None,
        intent_id: str | None = None,
    ) -> None:
        """Journal a decision. ``intent_id`` closes the intent it was journaled under."""
        entry: dict[str, Any] = {
            "command": command,
            "request_digest": request_digest,
            "status": status,
            "by": by,
            "at": at,
            "result": result,
        }
        if key is not None:
            entry |= {"idempotency_key": key, "response": response}
        if intent_id is not None:
            entry["intent_id"] = intent_id
        if proposal is not None:
            entry |= {"event": "decided", "id": proposal[0], "digest": proposal[1]}
        elif key is not None or intent_id is not None:
            entry |= {"event": "decision_recorded", "id": "smd_" + uuid.uuid4().hex}
        else:
            return
        self._append(entry)

    # -- decisions that write the review log ---------------------------------------------------

    def _decide_in_review_log(
        self,
        command: str,
        request_digest: str,
        document: Mapping[str, Any],
        known: Mapping[str, Any],
        *,
        by: str,
        key: str | None,
        proposal: tuple[str, str] | None,
        result: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Journal the intent, write the review log, then record the decision. ``known`` is the
        response without its report. The caller holds the journal lock.

        If this stops after the intent, ``_settle`` finds out from the review custody whether
        the row landed. The intent's id in the document makes the payload this intent's own."""
        intent_id = "smi_" + uuid.uuid4().hex
        document = {**document, "intent_id": intent_id}
        self._refuse_if_held()
        self._append(
            {
                "event": "decision_intended",
                "id": intent_id,
                "intent_id": intent_id,
                "command": command,
                "request_digest": request_digest,
                "idempotency_key": key,
                "by": by,
                "at": self.clock(),
                "proposal_id": proposal[0] if proposal else None,
                "expected_digest": proposal[1] if proposal else None,
                "document": document,
                "payload_sha256": hashlib.sha256(canonical(document).encode("ascii")).hexdigest(),
                "review_head": self._stored_head(REVIEW_CONNECTOR_ID),
                "response_fields": known,
                "result": result,
            }
        )
        response = _plain({**known, "report": self._review(document)})
        self._record(
            command,
            request_digest,
            by=by,
            key=key,
            at=self.clock(),
            response=response,
            proposal=proposal,
            status="approved",
            result=result,
            intent_id=intent_id,
        )
        return response

    def _intent_outcome(
        self, intent: Mapping[str, Any], *, recover: bool = False
    ) -> tuple[Literal["applied", "not_applied", "unclear"], dict[str, Any] | None]:
        """Whether an open intent reached the review log, and its ingest report if one was kept.
        ``recover`` first runs the log recovery (it writes); a read leaves it off."""
        try:
            return self._find_intent(intent, recover=recover)
        except Exception:  # noqa: BLE001 - custody or a log that cannot be read proves nothing
            return "unclear", None

    def _find_intent(self, intent: Mapping[str, Any], *, recover: bool):
        custody = self.storage.custody(REVIEW_CONNECTOR_ID)
        log = self._maybe(REVIEW_CONNECTOR_ID)
        if not recover or log is None:
            return self._read_intent(intent, log, custody)
        with log.locked():
            recover_log(log, custody)
            return self._read_intent(intent, log, custody)

    def _read_intent(self, intent: Mapping[str, Any], log: Any, custody: Any):
        """The outcome that the review log and its custody show now. Unreadable journal lines
        count only when nothing readable settles the intent."""
        sha = intent["payload_sha256"]
        lines = custody.readable_journal()
        entries = [line for line in lines if line is not None]
        finished = _finished_reports(entries)
        reports = [r for r in finished if any(p["sha256"] == sha for p in r.get("payloads", ()))]
        for report in reports:
            if report["status"] in ("appended", "unchanged"):
                return "applied", report
        if reports:
            states = {self._halted_outcome(r, log, entries, intent["review_head"]) for r in reports}
            for state in ("applied", "unclear"):
                if state in states:
                    return state, None
            return "not_applied", None
        if not (Path(custody.root) / "raw" / sha[:2] / sha).exists():
            return "not_applied", None
        # The payload was kept but the ingest has no readable report: it stopped part way, or an
        # unreadable line holds its report.
        if log is not None and self._landed(intent, log, entries, finished):
            return "applied", None
        return ("unclear" if _unreadable_since(lines, intent["at"]) else "not_applied"), None

    @staticmethod
    def _halted_outcome(
        report: Mapping[str, Any],
        log: Any,
        entries: Iterable[Mapping[str, Any]],
        review_head: str | None,
    ) -> Literal["applied", "not_applied", "unclear"]:
        """What a halted ingest left in the log. A report that says its rollback failed does not
        settle that; the log and a later ``recover_log`` do."""
        incidents = report.get("incidents") or ()
        if "halted_no_rows_written" in incidents:
            return "not_applied"
        if ROLLBACK_FAILED not in incidents or log is None:
            return "unclear"
        own = [e for e in entries if e.get("ingest_id") == report["ingest_id"]]
        if any(e.get("event") == "partial_batch_rolled_back" for e in own):
            return "not_applied"
        started = next((e for e in own if e.get("event") == "started"), None)
        if started is None:
            head = log.head_digest if len(log) else None
            return "not_applied" if head == review_head else "unclear"
        if started["log_head_after"] in log.chain_heads():
            return "applied"  # every row was written; only the confirmation failed
        # At the head the batch started from, none of its rows are in the log.
        return "not_applied" if log.head_digest == started["log_head_before"] else "unclear"

    @staticmethod
    def _landed(
        intent: Mapping[str, Any],
        log: Any,
        entries: Iterable[Mapping[str, Any]],
        finished: Iterable[Mapping[str, Any]],
    ) -> bool:
        """Whether a batch started for this intent, and never reported, is whole in the log. An
        earlier decision can share the clock reading: it has a report, or ends at the head the
        intent started from."""
        reported = {report["ingest_id"] for report in finished}
        since = parse_utc(intent["at"])
        heads = log.chain_heads()
        return any(
            entry["log_head_after"] in heads
            for entry in entries
            if entry.get("event") == "started"
            and entry["connector"]["connector_id"] == REVIEW_CONNECTOR_ID
            and entry["ingest_id"] not in reported
            and entry["log_head_after"] != intent["review_head"]
            and parse_utc(entry["started_at"]) >= since
        )

    def _unknown_decisions(self, *, clamped: bool) -> list[dict[str, Any]]:
        """Interrupted approvals and resolutions that landed or may have, not yet settled."""
        entries, _ = self._journal_view()
        found = []
        for intent in _open_intents(entries):
            state, _ = self._intent_outcome(intent)
            if state == "not_applied":
                continue
            item = {k: intent[k] for k in ("intent_id", "command", "proposal_id", "by", "at")}
            if not clamped:  # it names the review item or the policy
                item["result"] = intent["result"]
            found.append(item | {"state": state})
        return found

    def _settle(
        self, command: str, request_digest: str, *, by: str, key: str | None
    ) -> dict[str, Any] | None:
        """Finish recording the open intents that reached the review log and drop those that did
        not. Returns the recorded response when one was this very request. The caller holds the
        journal lock, so every open intent belongs to a decision that stopped."""
        replay = None
        for intent in _open_intents(self._journal()):
            self._refuse_if_held()
            state, report = self._intent_outcome(intent, recover=True)
            if state == "unclear":
                raise self._intent_unknown(intent)
            if state == "not_applied":
                self._append(
                    {
                        "event": "decision_intent_abandoned",
                        "id": intent["intent_id"],
                        "intent_id": intent["intent_id"],
                        "command": intent["command"],
                        "proposal_id": intent["proposal_id"],
                        "by": by,
                        "at": self.clock(),
                    }
                )
                continue
            response = _plain({**intent["response_fields"], "report": report})
            named = intent["proposal_id"]
            self._record(
                intent["command"],
                intent["request_digest"],
                by=intent["by"],
                key=intent["idempotency_key"],
                at=intent["at"],
                response=response,
                proposal=None if named is None else (named, intent["expected_digest"]),
                status="approved",
                result=intent["result"],
                intent_id=intent["intent_id"],
            )
            same = (intent["command"], intent["request_digest"], intent["by"])
            if same == (command, request_digest, by) and key in (None, intent["idempotency_key"]):
                replay = response
        return replay

    @staticmethod
    def _intent_unknown(found: Mapping[str, Any]) -> SecmasterError:
        return SecmasterError(
            "outcome_unknown",
            f"{found['command']} {found['intent_id']} stopped before its decision was recorded, "
            "and its outcome is not settled; read the proposal and the review log",
        )

    def _pending(self, proposal_id: str, expected_digest: str, kind: str | None = None):
        proposal = self.proposal(proposal_id)
        if proposal["status"] not in ("proposed", "outcome_unknown"):
            raise SecmasterError("proposal_not_pending", f"{proposal_id} is {proposal['status']}")
        if proposal["digest"] != expected_digest:
            raise SecmasterError("proposal_digest_stale", "expected_digest does not match")
        if kind is not None and proposal["kind"] != kind:
            raise SecmasterError("proposal_kind_mismatch", f"{proposal_id} is a {proposal['kind']}")
        if proposal["status"] == "outcome_unknown":
            found = proposal["reconciliation"]
            raise (self._intent_unknown if "intent_id" in found else self._outcome_unknown)(found)
        if any(c["proposal_id"] == proposal_id for c in _open_claims(self._journal())):
            raise SecmasterError("build_in_progress", f"{proposal_id} is being built")
        return proposal

    def _close(
        self,
        command: str,
        status: str,
        proposal_id: str,
        expected_digest: str,
        *,
        by: str,
        rationale: str | None,
        key: str | None,
    ) -> dict[str, Any]:
        """Withdraw or reject: a decision that only changes the proposal's status."""
        self._refuse_if_held()
        wanted = _request_digest(
            command, proposal_id, expected_digest=expected_digest, rationale=rationale
        )
        with self._journal_lock():
            self._settle(command, wanted, by=by, key=key)
            replay = self._replay(command, wanted, by=by, key=key)
            if replay is not None:
                return replay
            proposal = self._pending(proposal_id, expected_digest)
            if command == "withdraw" and proposal["proposed_by"] != by:
                raise SecmasterError("proposal_not_yours", "only the proposer withdraws")
            at = self.clock()
            response = _plain(
                {
                    **proposal,
                    "status": status,
                    "decided_at": at,
                    "decided_by": by,
                    "result": None,
                }
            )
            self._refuse_if_held()
            self._record(
                command,
                wanted,
                by=by,
                key=key,
                at=at,
                response=response,
                proposal=(proposal_id, expected_digest),
                status=status,
            )
            return response

    def withdraw(
        self,
        proposal_id: str,
        expected_digest: str,
        *,
        by: str,
        rationale: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._close(
            "withdraw",
            "withdrawn",
            proposal_id,
            expected_digest,
            by=by,
            rationale=rationale,
            key=idempotency_key,
        )

    # -- owner decisions ---------------------------------------------------------------------

    def reject(
        self,
        proposal_id: str,
        expected_digest: str,
        *,
        by: str,
        rationale: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._close(
            "reject",
            "rejected",
            proposal_id,
            expected_digest,
            by=by,
            rationale=rationale,
            key=idempotency_key,
        )

    def run_build(
        self,
        body: Mapping[str, Any],
        *,
        by: str,
        proposal: tuple[str, str] | None = None,
        rationale: str | None = None,
        idempotency_key: str | None = None,
        delegated: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Owner: ingest the named sources, then materialize the master. ``delegated`` names the
        recorded decision when the build runs under a delegation (``apply_delegated``).

        One build runs at a time (``build_in_progress``). A build that stopped without recording
        its outcome is reported (``outcome_unknown``) and never run again by itself: the owner
        reads the reconciliation and asks for a new build."""
        self._refuse_if_held()
        wanted = _request_digest(
            "run_build",
            proposal[0] if proposal else None,
            expected_digest=proposal[1] if proposal else None,
            body=None if proposal else dict(body),
            rationale=rationale,
            **({} if delegated is None else {"decision_id": delegated["decision_id"]}),
        )
        lock = self._build_lock()
        with self._journal_lock():
            self._settle("run_build", wanted, by=by, key=idempotency_key)
            replay = self._replay("run_build", wanted, by=by, key=idempotency_key)
            if replay is not None:
                return replay
            if not lock.try_acquire():
                raise SecmasterError("build_in_progress", "another build is running")
            try:
                claim, content, connectors = self._claim_build(
                    body,
                    by=by,
                    proposal=proposal,
                    request_digest=wanted,
                    key=idempotency_key,
                    delegated=delegated,
                )
            except BaseException:
                lock.release()
                raise
        try:
            return self._run_claimed(claim, content, connectors)
        finally:
            lock.release()

    def _claim_build(
        self,
        body: Mapping[str, Any],
        *,
        by: str,
        proposal: tuple[str, str] | None,
        request_digest: str,
        key: str | None,
        delegated: Mapping[str, Any] | None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Connector]]:
        """Check everything that can refuse, then journal the claim. The caller holds the
        journal lock and the build lock, so any claim still open belongs to a dead process."""
        entries = self._journal()
        dead = _open_claims(entries)
        if dead:
            self._refuse_if_held()
            found = [self._reconciliation(claim, entries) for claim in dead]
            self._append(
                *(self._unknown_entry(c, r, by=by) for c, r in zip(dead, found, strict=True))
            )
            raise self._outcome_unknown(found[-1])
        if proposal is not None:
            content = self._pending(*proposal, kind="build")["body"]
        else:
            content = self._check_proposal("build", dict(body))
        under = {} if delegated is None else self._delegated_claim(delegated, entries)
        limit = _ByteLimit(content["max_bytes"]) if "max_bytes" in content else None
        connectors = {}
        for name, cid in BUILD_SOURCES:
            if name not in content:
                continue
            settings = self._settings(cid)
            if settings is None:
                raise SecmasterError(
                    "connector_not_configured", f"the operator config does not list {cid}"
                )
            connectors[name] = self._factory(cid, settings)
            if limit is not None:
                limit.on(connectors[name])
        claim_id = "smb_" + uuid.uuid4().hex
        claim = {
            "event": "build_claimed",
            "id": claim_id,
            "claim_id": claim_id,
            "command": "run_build",
            "proposal_id": proposal[0] if proposal else None,
            "expected_digest": proposal[1] if proposal else None,
            "claimed_digest": digest({"kind": "build", "body": content}),
            "request_digest": request_digest,
            "idempotency_key": key,
            "sources": sorted(connectors),
            "by": by,
            "at": self.clock(),
            "pre_claim_heads": {cid: self._stored_head(cid) for cid in CONNECTOR_IDS},
            **under,
        }
        self._refuse_if_held()
        self._append(claim)
        return claim, content, connectors

    def _run_claimed(
        self,
        claim: Mapping[str, Any],
        content: Mapping[str, Any],
        connectors: Mapping[str, Connector],
    ) -> dict[str, Any]:
        """Run a claimed build and record its outcome. The caller holds the build lock."""
        try:
            reports = {}
            for name, cid in BUILD_SOURCES:
                if name not in connectors:
                    continue
                self._refuse_if_held()
                report = ingest(
                    connectors[name],
                    content[name],
                    log=self.log(cid),
                    custody=self.storage.custody(cid),
                    clock=self.clock,
                    full_file=(name == "vendor"),
                )
                reports[cid] = report.to_json()
            self._refuse_if_held()
            # A delegated build uses the policy it was judged under, whatever is approved since.
            policy = self.policy(claim["policy_ref"]) if "policy_ref" in claim else None
            reports[MASTER_CONNECTOR_ID] = self.materialize(policy)
            halted = any(r.get("status") == "halted" for r in reports.values())
            response = _plain({"status": "failed" if halted else "succeeded", "reports": reports})
            with self._journal_lock():
                self._refuse_if_held()
                self._append(*self._completion(claim, response))
            return response
        except BaseException as error:
            if isinstance(error, SecmasterError) and error.code == "restore_hold":
                raise  # nothing more is written; the claim stays open
            self._refuse_if_held()
            found = self._record_unknown(claim, error)
            if not isinstance(error, Exception):
                raise
            raise self._outcome_unknown(found) from error

    def _completion(
        self, claim: Mapping[str, Any], response: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        """The entries that close a claim. Either one closes it, and the first holds the
        response, so an append cut short between them loses nothing."""
        shared = {
            "claim_id": claim["claim_id"],
            "status": response["status"],
            "by": claim["by"],
            "at": self.clock(),
            "result": {cid: r.get("status") for cid, r in response["reports"].items()},
            **{k: claim[k] for k in ("decision_id", "delegation_id") if k in claim},
        }
        first = {"command": claim["command"], "request_digest": claim["request_digest"]}
        if claim["idempotency_key"] is not None:
            first |= {"idempotency_key": claim["idempotency_key"], "response": response}
        completed = {
            **shared,
            "event": "build_completed",
            "id": claim["claim_id"],
            "proposal_id": claim["proposal_id"],
        }
        if claim["proposal_id"] is None:
            return [completed | first]
        decided = {
            **shared,
            **first,
            "event": "decided",
            "id": claim["proposal_id"],
            "digest": claim["expected_digest"],
        }
        return [decided, completed]

    # -- builds decided under a delegation -----------------------------------------------------

    def _delegated_claim(
        self, delegated: Mapping[str, Any], entries: Iterable[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """What the claim of a delegated build adds. The caller holds the journal lock, which
        closing an intent and approving a policy also take."""
        ident = delegated["decision_id"]
        if any(
            e["event"] == "delegated_intent_closed" and e["decision_id"] == ident for e in entries
        ):
            raise SecmasterError("delegated_intent_closed", f"{ident} was closed and never applied")
        policy = self.policy(None)
        if policy.digest != delegated["policy_digest"]:
            raise SecmasterError(
                "delegated_policy_changed", "the final-return policy in force has changed"
            )
        return {
            "decision_id": ident,
            "delegation_id": delegated["delegation_id"],
            "policy_ref": policy.ref,
        }

    def delegated_facts(self, proposal_id: str) -> dict[str, Any]:
        """What a delegation is judged on, from the stored proposal, the connectors' own declared
        costs and the policy a build would use now."""
        proposal = self.proposal(proposal_id)
        body = proposal["body"] if proposal["kind"] == "build" else {}
        sources = tuple(cid for name, cid in BUILD_SOURCES if name in body)
        return {
            "proposal_id": proposal["id"],
            "digest": proposal["digest"],
            "kind": proposal["kind"],
            "status": proposal["status"],
            "proposed_by": proposal["proposed_by"],
            "proposed_in": proposal.get("agent_run"),
            "connectors": sources,
            "max_bytes": body.get("max_bytes"),
            "cost_cents": sum(SOURCE_CLASSES[cid].limits.cost_cents_per_run for cid in sources),
            "policy_digest": self.policy(None).digest,
        }

    def delegated_outcome(self, decision_id: str, proposal_id: str) -> dict[str, Any]:
        """What the journal shows for one recorded decision: ``state`` is ``not_reached``,
        ``running``, ``applied``, ``unknown``, ``not_applied`` or ``abandoned``. It writes
        nothing."""
        entries, live = self._journal_view()
        claim = None
        for entry in entries:
            if entry.get("decision_id") != decision_id:
                continue
            if entry["event"] == "delegated_intent_closed":
                return {"state": "abandoned", "code": "delegated_intent_closed",
                        "detail": f"closed before it was applied: {entry['reason']}"}  # fmt: skip
            if entry["event"] == "build_claimed":
                claim = entry
            elif entry["event"] in ("decided", "build_completed"):
                result = {"status": entry["status"], "logs": entry["result"]}
                return {"state": "applied", "result": result}
        if claim is None:
            status = self.proposal(proposal_id)["status"]
            if status == "proposed":
                return {"state": "not_reached"}
            return {"state": "not_applied", "code": "proposal_not_pending",
                    "detail": f"the proposal is already {status}"}  # fmt: skip
        if live and any(c["claim_id"] == claim["claim_id"] for c in _open_claims(entries)):
            return {"state": "running", "detail": "the build is running"}
        return {"state": "unknown", "code": "outcome_unknown",
                "detail": "the build stopped without recording its outcome and is not run again; "
                "read the proposal's reconciliation"}  # fmt: skip

    def apply_delegated(self, decision: Mapping[str, Any]) -> dict[str, Any]:
        """Run the build of a recorded decision, at most once per ``decision_id``."""
        return self.run_build(
            {},
            by=decision["principal_id"],
            proposal=(decision["proposal_id"], decision["proposal_digest"]),
            idempotency_key=decision["decision_id"],
            delegated=decision,
        )

    def abandon_delegated(self, decision: Mapping[str, Any], reason: str) -> dict[str, Any]:
        """Close a decision that never reached a claim, so that it is never applied. One that did
        is left as it is; the answer is its outcome either way."""
        self._refuse_if_held()
        ident, proposal_id = decision["decision_id"], decision["proposal_id"]
        with self._journal_lock():
            if self.delegated_outcome(ident, proposal_id)["state"] == "not_reached":
                self._refuse_if_held()
                self._append(
                    {
                        "event": "delegated_intent_closed",
                        "id": ident,
                        "decision_id": ident,
                        "delegation_id": decision["delegation_id"],
                        "proposal_id": proposal_id,
                        "reason": reason,
                        "by": decision["principal_id"],
                        "at": self.clock(),
                    }
                )
            return self.delegated_outcome(ident, proposal_id)

    # -- builds whose outcome is unknown -----------------------------------------------------

    def _stored_head(self, cid: str) -> str | None:
        log = self._maybe(cid)
        return log.head_digest if log is not None and len(log) else None

    def _reconciliation(
        self, claim: Mapping[str, Any], entries: Iterable[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """What is stored now against what the claim recorded. It shows which logs moved, not
        that the build finished: other writers (an owner resolution) move the review log."""
        logs = {}
        for cid, before in claim["pre_claim_heads"].items():
            try:
                stored = self._stored_head(cid)
            except Exception:  # noqa: BLE001 - a damaged log must not hide the report
                stored = "unreadable"
            logs[cid] = {"pre_claim": before, "stored": stored, "changed": stored != before}
        stored_digest = next(
            (
                e["proposal"]["digest"]
                for e in entries
                if e["event"] == "proposed" and e["id"] == claim["proposal_id"]
            ),
            None,
        )
        return {
            "claim_id": claim["claim_id"],
            "proposal_id": claim["proposal_id"],
            "claimed_at": claim["at"],
            "claimed_by": claim["by"],
            "claimed_digest": claim["claimed_digest"],
            "stored_proposal_digest": stored_digest,
            "sources": claim["sources"],
            "logs": logs,
            "changed_logs": sorted(cid for cid, log in logs.items() if log["changed"]),
        }

    def _unknown_entry(
        self,
        claim: Mapping[str, Any],
        reconciliation: Mapping[str, Any],
        *,
        by: str,
        error: BaseException | None = None,
    ) -> dict[str, Any]:
        return {
            "event": "build_outcome_unknown",
            "id": claim["claim_id"],
            "claim_id": claim["claim_id"],
            "proposal_id": claim["proposal_id"],
            "by": by,
            "at": self.clock(),
            "error": None if error is None else type(error).__name__,
            "reconciliation": reconciliation,
        }

    def _record_unknown(self, claim: Mapping[str, Any], error: BaseException) -> dict[str, Any]:
        """Close the claim of a build that raised. If even that cannot be written, the claim
        stays open and the next build reconciles it."""
        with self._journal_lock():
            entries = self._journal()
            found = self._reconciliation(claim, entries)
            if any(c["claim_id"] == claim["claim_id"] for c in _open_claims(entries)):
                try:
                    self._append(self._unknown_entry(claim, found, by=claim["by"], error=error))
                except OSError:
                    pass
        return found

    @staticmethod
    def _outcome_unknown(reconciliation: Mapping[str, Any]) -> SecmasterError:
        changed = ", ".join(reconciliation["changed_logs"]) or "none"
        return SecmasterError(
            "outcome_unknown",
            f"build {reconciliation['claim_id']} stopped without recording its outcome; logs "
            f"changed since it was claimed: {changed}. It is not run again automatically",
        )

    def _unknown_builds(self) -> list[dict[str, Any]]:
        """Builds with an unknown outcome since the last one that succeeded."""
        entries, live = self._journal_view()
        found: list[dict[str, Any]] = []
        for entry in entries:
            if entry["event"] == "build_outcome_unknown":
                found.append(entry["reconciliation"])
            elif entry["event"] == "build_completed" and entry["status"] == "succeeded":
                found.clear()
        if not live:
            found += [self._reconciliation(claim, entries) for claim in _open_claims(entries)]
        return found

    def materialize(self, policy: FinalReturnPolicy | None = None) -> dict[str, Any]:
        master = self._master(None, policy)
        heads = {
            cid: (log.head_digest if (log := self._maybe(cid)) else None)
            for cid in (VENDOR_CONNECTOR_ID, EDGAR_CONNECTOR_ID, REVIEW_CONNECTOR_ID)
        }
        document = {
            "version": "secmaster-build-v1",
            "inputs": heads,
            "policy_ref": master.policy.ref,
            "securities": [
                {**s.summary(), "events": [e.to_json() for e in s.events]}
                for _, s in sorted(master.securities.items())
            ],
        }
        connector = MasterConnector(document, digest(heads)[:16])
        report = ingest(
            connector,
            {},
            log=self.log(MASTER_CONNECTOR_ID),
            custody=self.storage.custody(MASTER_CONNECTOR_ID),
            clock=self.clock,
        )
        return report.to_json()

    def approve_policy(
        self,
        *,
        by: str,
        proposal: tuple[str, str] | None = None,
        content: Mapping[str, Any] | None = None,
        rationale: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._refuse_if_held()
        wanted = _request_digest(
            "approve_policy",
            proposal[0] if proposal else None,
            expected_digest=proposal[1] if proposal else None,
            content=None if proposal or content is None else dict(content),
            rationale=rationale,
        )
        with self._journal_lock():
            replay = self._settle("approve_policy", wanted, by=by, key=idempotency_key)
            if replay is None:
                replay = self._replay("approve_policy", wanted, by=by, key=idempotency_key)
            if replay is not None:
                return replay
            if proposal is not None:
                content = self._pending(*proposal, kind="policy")["body"]
            policy = policy_from(dict(content or DEFAULT_POLICY.content()))
            return self._decide_in_review_log(
                "approve_policy",
                wanted,
                {
                    "kind": "policy",
                    "policy": policy.content(),
                    "policy_digest": policy.digest,
                    "decided_by": by,
                    "rationale": rationale,
                    "proposal_id": proposal[0] if proposal else None,
                },
                {"policy_ref": policy.ref},
                by=by,
                key=idempotency_key,
                proposal=proposal,
                result={"policy_ref": policy.ref},
            )

    def resolve_item(
        self,
        *,
        by: str,
        item_id: str | None = None,
        values: Mapping[str, Any] | None = None,
        proposal: tuple[str, str] | None = None,
        rationale: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Owner: resolve a review item directly, or approve a proposed resolution."""
        self._refuse_if_held()
        command = "approve_resolution" if proposal else "resolve_item"
        wanted = _request_digest(
            command,
            proposal[0] if proposal else item_id,
            expected_digest=proposal[1] if proposal else None,
            values=None if proposal else values,
            rationale=rationale,
        )
        with self._journal_lock():
            replay = self._settle(command, wanted, by=by, key=idempotency_key)
            if replay is None:
                replay = self._replay(command, wanted, by=by, key=idempotency_key)
            if replay is not None:
                return replay
            if proposal is not None:
                body = self._pending(*proposal, kind="resolution")["body"]
            else:
                body = self._check_proposal("resolution", {"item_id": item_id, "values": values})
            master = self._master(None)
            target = None
            for security in master.securities.values():
                for event in security.events:
                    if event.item_id == body["item_id"]:
                        target = (security, event)
            if target is None:
                raise NotFoundError("review_item_unknown", f"no review item {body['item_id']}")
            security, event = target
            return self._decide_in_review_log(
                command,
                wanted,
                {
                    "kind": "resolution",
                    "security_id": security.security_id,
                    "item_id": event.item_id,
                    "item_kind": event.kind,
                    "date": event.day,
                    "values": body["values"],
                    "decided_by": by,
                    "rationale": rationale,
                    "proposal_id": proposal[0] if proposal else None,
                },
                {"item_id": event.item_id, "security_id": security.security_id},
                by=by,
                key=idempotency_key,
                proposal=proposal,
                result={"item_id": event.item_id},
            )

    def _review(self, document: Mapping[str, Any]) -> dict[str, Any]:
        connector = ReviewConnector(document, digest(document)[:16])
        report = ingest(
            connector,
            {},
            log=self.log(REVIEW_CONNECTOR_ID),
            custody=self.storage.custody(REVIEW_CONNECTOR_ID),
            clock=self.clock,
        )
        if report.status == "halted":
            raise SecmasterError("review_not_recorded", report.error or "halted")
        return report.to_json()

    # -- the vendor identity check, stored and resolved (identity_feed.py) -------------------

    def _identity_root(self) -> Path:
        return Path(self.storage.custody(REVIEW_CONNECTOR_ID).root)

    def _identity_guard(self, master: SecurityMaster) -> IdentityGuard | None:
        """None only when no vendor data is present (then there is no vendor close to guard)."""
        if self._maybe(VENDOR_CONNECTOR_ID) is None:
            return None
        root = self._identity_root()
        return IdentityGuard(read_identity_report(root), read_identity_resolutions(root), master)

    def identity_check(
        self, as_of: str | None = None, rule_ref: str | None = None, *, by: str
    ) -> dict[str, Any]:
        """Run the identity rule and store its defect report as the one the return path
        checks. Owner path (CLI); the report holds no prices but stays on the instance. Under a
        sealed window it is stored the same (the return path needs it) but only its digests
        and counts are returned."""
        report = self._defects(as_of, rule_ref)
        sealed = self._sealed()
        write_identity_report(self._identity_root(), report, by=by, at=self.clock())
        return {
            "report_digest": report["report_digest"],
            "rule_ref": report["rule_ref"],
            "rule_digest": report["rule_digest"],
            "files_scanned": report["files_scanned"],
            "files_flagged": report["files_flagged"],
            "by_action": report["by_action"],
            "report": report if sealed is None else None,
        }

    def identity_resolve(
        self,
        *,
        by: str,
        piece: str,
        decision: str,
        report_digest: str,
        rationale: str | None = None,
    ) -> dict[str, Any]:
        """Record an owner decision on one flagged vendor piece, pinned to the stored report's
        digest. A digest that is not the stored report's is refused as stale."""
        if decision not in IDENTITY_DECISIONS:
            raise SecmasterError("identity_decision_invalid", f"one of {IDENTITY_DECISIONS}")
        root = self._identity_root()
        report = read_identity_report(root)
        if report is None:
            raise SecmasterError("identity_check_missing", "run secmaster identity-check first")
        if report_digest != report["report_digest"]:
            raise SecmasterError(
                "identity_report_stale",
                f"the stored identity report is {report['report_digest']}, not {report_digest}",
            )
        if piece not in piece_actions(report):
            raise SecmasterError("identity_piece_unknown", f"the report flags no piece {piece}")
        entry = {
            "piece": piece,
            "decision": decision,
            "report_digest": report_digest,
            "by": by,
            "at": self.clock(),
            "rationale": rationale,
        }
        append_identity_resolution(root, entry)
        return entry

    def identity_exclusions(self) -> dict[str, Any]:
        """What code outside the security master must drop or keep apart (identity_feed).
        Refused under a sealed window: read it before locking the plan."""
        self._refuse_whole_file_report("the identity exclusions list")
        root = self._identity_root()
        try:
            return identity_exclusions(read_identity_report(root), read_identity_resolutions(root))
        except IdentityRefused as error:
            raise SecmasterError(error.code, error.detail) from None


EXPERIMENTAL_NOTE = (
    "EXPERIMENTAL: the security master has known identity, merger-terms and lifecycle defects. "
    "Its output is not research-grade and must not count toward any experiment or gate."
)


def flagged(result: Any) -> Any:
    """Mark a security-master result experimental (every output carries the flag, even one
    that already said ``experimental: False``)."""
    if isinstance(result, dict):
        return {**result, "experimental": True, "experimental_note": EXPERIMENTAL_NOTE}
    return result


def _experimental_output(method):
    @functools.wraps(method)
    def wrapper(*args, **kwargs):
        return flagged(method(*args, **kwargs))

    return wrapper


for _name in (
    "universe",
    "resolve",
    "security",
    "final_return",
    "final_return_pinned",
    "audit",
    "vendor_defects",
    "identity_check",
    "identity_resolve",
    "identity_exclusions",
    "review_queue",
    "status",
    "policies",
    "proposal",
    "propose",
    "withdraw",
    "reject",
    "run_build",
    "materialize",
    "approve_policy",
    "resolve_item",
):
    setattr(SecmasterService, _name, _experimental_output(getattr(SecmasterService, _name)))


def _default_factory(connector_id: str, settings: Mapping[str, Any]) -> Connector:
    if connector_id == VENDOR_CONNECTOR_ID:
        return VendorLifecycleConnector.from_operator(settings, {})
    if connector_id == EDGAR_CONNECTOR_ID:
        return EdgarFilingsConnector.from_operator(settings, {})
    raise SecmasterError("connector_unknown", connector_id)


def sealed_ceiling(database_path: Any) -> ReadCeiling | None:
    """The first sealed window over ``SEALED_SOURCES`` on this instance (ADR 0345)."""
    return read_ceiling(database_path, SEALED_SOURCES)


def restore_hold_active(database_path: Any) -> bool:
    """Whether this instance's control state is held after a restore. Without a control database
    there is nothing to hold; one that cannot be read counts as held."""
    return control_state_held(database_path)


def locked_plan_pin(database_path: Any) -> Mapping[str, Any] | None:
    """The ``delisting_policy_ref`` of the Trading module's locked plan, read the way core's
    ``plan_scoring_terms`` reads the plan; ``None`` when the module's config binds no plan
    (``data_only`` included).

    A config that names a plan which cannot be read (superseded, missing) refuses rather than
    falling back to caller-chosen terms.
    """
    try:
        extension = locked_plan_extension(database_path, TRADING_MODULE_ID)
    except Conflict as error:
        code, _, detail = str(error).partition(": ")
        raise SecmasterError(code, detail) from None
    if extension is None:
        return None
    pin = extension.get("delisting_policy_ref")
    if not isinstance(pin, Mapping):
        raise SecmasterError("policy_unpinned", "the locked plan has no delisting_policy_ref")
    return dict(pin)
