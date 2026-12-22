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
"""

from __future__ import annotations

import functools
import json
import os
import uuid
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, ClassVar, Literal

from tessera_trading.delisting import RESOLVER_DEFAULT_DIGEST, policy_file_digest

from tessera_control.connector_kit import (
    Connector,
    ConnectorError,
    FetchContext,
    Observation,
    RawPayload,
    ingest,
    utc_now,
)
from tessera_control.sealed_windows import ReadCeiling, read_ceiling
from tessera_control.store import Conflict
from tessera_control.trading_plugins import locked_plan_extension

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
    ):
        """``plan_pin`` returns the ``delisting_policy_ref`` of the Trading module's locked plan,
        or ``None`` when no locked plan is configured (see ``locked_plan_pin``). ``ceiling``
        returns the first sealed window over ``SEALED_SOURCES`` (see ``sealed_ceiling``); every
        caller that has a control database must pass it."""
        require_trading_scope()
        self.storage = storage
        self._plan_pin = plan_pin
        self._ceiling = ceiling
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
        heads["proposals"] = digest(self._journal())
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
        found = next(iter(reversed(self.storage.custody(cid).ingests())), None)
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
            **{k: audit[k] for k in ("clamped_by_sealed_window",) if k in audit},
        }

    # -- proposals ---------------------------------------------------------------------------

    def _journal_path(self) -> Path:
        root = Path(self.storage.custody(REVIEW_CONNECTOR_ID).root)
        root.mkdir(parents=True, exist_ok=True)
        return root / PROPOSALS

    def _journal(self) -> list[dict[str, Any]]:
        path = self._journal_path()
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]

    def _append(self, entry: Mapping[str, Any]) -> None:
        with self._journal_path().open("a", encoding="utf-8") as handle:
            handle.write(canonical(entry) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def proposals(self, kind: str | None = None) -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for entry in self._journal():
            if entry["event"] == "proposed":
                found[entry["id"]] = {**entry["proposal"], "status": "proposed"}
            elif entry["id"] in found:
                found[entry["id"]] |= {
                    "status": entry["status"],
                    "decided_at": entry["at"],
                    "decided_by": entry["by"],
                    "result": entry.get("result"),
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
    ) -> dict[str, Any]:
        if kind not in PROPOSAL_KINDS:
            raise SecmasterError("proposal_invalid", f"kind must be one of {PROPOSAL_KINDS}")
        try:
            content = self._check_proposal(kind, dict(body))
        except SecmasterError:
            raise
        except ValueError as error:
            raise SecmasterError("proposal_invalid", str(error).splitlines()[0]) from None
        wanted = digest({"kind": kind, "body": content})
        if idempotency_key is not None:
            for item in self.proposals():
                if item.get("idempotency_key") == idempotency_key and item["proposed_by"] == by:
                    if item["digest"] != wanted:
                        raise SecmasterError(
                            "idempotency_key_reused", "that key was used for a different proposal"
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
        }
        self._append({"event": "proposed", "id": proposal["id"], "proposal": proposal})
        return {**proposal, "status": "proposed"}

    def _check_proposal(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        if kind == "build":
            unknown = set(body) - {"vendor", "edgar"}
            if unknown or not body:
                raise SecmasterError("proposal_invalid", "a build names vendor and/or edgar")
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

    def _decide(
        self, proposal_id: str, expected_digest: str, *, by: str, status: str, result: Any = None
    ) -> None:
        self._append(
            {
                "event": "decided",
                "id": proposal_id,
                "status": status,
                "by": by,
                "at": self.clock(),
                "digest": expected_digest,
                "result": result,
            }
        )

    def _pending(self, proposal_id: str, expected_digest: str, kind: str | None = None):
        proposal = self.proposal(proposal_id)
        if proposal["status"] != "proposed":
            raise SecmasterError("proposal_not_pending", f"{proposal_id} is {proposal['status']}")
        if proposal["digest"] != expected_digest:
            raise SecmasterError("proposal_digest_stale", "expected_digest does not match")
        if kind is not None and proposal["kind"] != kind:
            raise SecmasterError("proposal_kind_mismatch", f"{proposal_id} is a {proposal['kind']}")
        return proposal

    def withdraw(self, proposal_id: str, expected_digest: str, *, by: str) -> dict[str, Any]:
        proposal = self._pending(proposal_id, expected_digest)
        if proposal["proposed_by"] != by:
            raise SecmasterError("proposal_not_yours", "only the proposer withdraws")
        self._decide(proposal_id, expected_digest, by=by, status="withdrawn")
        return self.proposal(proposal_id)

    # -- owner decisions ---------------------------------------------------------------------

    def reject(self, proposal_id: str, expected_digest: str, *, by: str) -> dict[str, Any]:
        self._pending(proposal_id, expected_digest)
        self._decide(proposal_id, expected_digest, by=by, status="rejected")
        return self.proposal(proposal_id)

    def run_build(
        self, body: Mapping[str, Any], *, by: str, proposal: tuple[str, str] | None = None
    ) -> dict[str, Any]:
        """Owner: ingest the named sources, then materialize the master."""
        if proposal is not None:
            body = self._pending(*proposal, kind="build")["body"]
        else:
            body = self._check_proposal("build", dict(body))
        reports = {}
        for key, cid in (("vendor", VENDOR_CONNECTOR_ID), ("edgar", EDGAR_CONNECTOR_ID)):
            if key not in body:
                continue
            settings = self._settings(cid)
            if settings is None:
                raise SecmasterError(
                    "connector_not_configured", f"the operator config does not list {cid}"
                )
            connector = self._factory(cid, settings)
            report = ingest(
                connector,
                body[key],
                log=self.log(cid),
                custody=self.storage.custody(cid),
                clock=self.clock,
                full_file=(key == "vendor"),
            )
            reports[cid] = report.to_json()
        reports[MASTER_CONNECTOR_ID] = self.materialize()
        status = (
            "failed" if any(r.get("status") == "halted" for r in reports.values()) else "succeeded"
        )
        if proposal is not None:
            self._decide(
                proposal[0],
                proposal[1],
                by=by,
                status=status,
                result={k: v.get("status") for k, v in reports.items()},
            )
        return {"status": status, "reports": reports}

    def materialize(self) -> dict[str, Any]:
        master = self._master(None)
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
    ) -> dict[str, Any]:
        if proposal is not None:
            content = self._pending(*proposal, kind="policy")["body"]
        policy = policy_from(dict(content or DEFAULT_POLICY.content()))
        report = self._review(
            {
                "kind": "policy",
                "policy": policy.content(),
                "policy_digest": policy.digest,
                "decided_by": by,
                "rationale": rationale,
                "proposal_id": proposal[0] if proposal else None,
            }
        )
        if proposal is not None:
            self._decide(*proposal, by=by, status="approved", result={"policy_ref": policy.ref})
        return {"policy_ref": policy.ref, "report": report}

    def resolve_item(
        self,
        *,
        by: str,
        item_id: str | None = None,
        values: Mapping[str, Any] | None = None,
        proposal: tuple[str, str] | None = None,
        rationale: str | None = None,
    ) -> dict[str, Any]:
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
        report = self._review(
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
            }
        )
        if proposal is not None:
            self._decide(*proposal, by=by, status="approved", result={"item_id": event.item_id})
        return {"item_id": event.item_id, "security_id": security.security_id, "report": report}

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
