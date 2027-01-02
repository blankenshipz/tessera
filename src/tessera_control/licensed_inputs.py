"""Keep licensed data off rented compute the owner did not approve (ADR 0245, 0354, 0358).

Licensed data (a vendor's or per-series terms) may be computed on by the operator's own machine,
and on rented compute only where the owner opted in for that licence. The provider's custody tier
(``ProviderDescriptor.custody_tier``) decides:

* ``operator_host`` (the operator's own machine) is admitted before any label or policy is read;
* ``operator_dedicated`` (a rented machine only the operator administers) and
  ``third_party_shared`` (Salad and every other third party) are admitted only when every licensed
  label has an owner-approved licence policy whose ``compute_tiers`` names that very tier; naming
  one never admits the other. Otherwise they are refused before any lease or grant, with
  ``licensed_tier_refused`` (dedicated) or ``licensed_input_refused`` (shared);
* an unregistered provider has no tier and is refused, whatever a policy says.

Only the policy opts in: no provider trust setting or licence-label allowlist does. But the policy
does not replace them. On rented compute, every licensed label a policy admits, connector-declared
ones included, must also be one the provider's trust entry may receive (``allowed_license_labels``,
ADR 0113); this module checks that right after the policies. The other trust checks run later.
``unknown-lineage`` names no licence, so no policy can cover it, and it is refused on all rented
compute.

**What is licensed.** A label is licensed when either

* a connector declared it for rows in a dated-rows cut snapshot (``dated-rows.json``
  ``sources[].licence_label``) and it is not in ``PUBLIC_LICENCE_LABELS``; or
* a snapshot or output carries it (ADR 0113 labels, or ``unknown-lineage``) and it is not in
  ``PUBLIC_LICENCE_LABELS``. Every non-public label is licensed whether or not the owner has
  a licence policy on record for it: a policy (``storage_licence_policies``) governs where
  the data may be *placed* and *computed on*, never whether it is licensed.

An input whose lineage cannot be read is licensed (``unknown-lineage``): the check fails
closed, never open.

Labels flow through lineage exactly as ADR 0113 labels do (``license_labels``), so a derived
output, a rerun of a pinned folder (reused stage outputs are artifact inputs) and a campaign
that consumes another campaign's output all carry the licence of what they read.

**Where it is enforced** (each refusal carries ``code = "licensed_input_refused"``, or
``"licensed_tier_refused"`` for a dedicated machine no policy covers):

* ``CampaignStore.check_stage_inputs``, first: submit, approve, the runner's reserve and
  every placement candidate. It raises ``LicensedInputRefused`` (a ``LicenseRefused``), so
  placement records the permanent ``license_label`` skip and never leases;
* ``provider_trust.provider_admits``: the runner's input check before the lease and the
  re-admission of every retry attempt (checkpoint retries included), data tickets on issue
  and on every pull, and workload-route admission. It raises ``LicensedSnapshotRefused`` (a
  ``DataClassRefused``), which those callers already treat as "input not admitted".

A label the policies admit but the trust entry does not list is refused at the same two places as
any ADR 0113 label refusal, without those codes: a plain ``LicenseRefused`` for a stage, a plain
``DataClassRefused`` for a snapshot.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from typing import Any

from . import license_labels
from .campaign_store import LicenseRefused
from .data_class import DataClassRefused
from .licensed_labels import is_licensed_label

LICENSED_INPUT_REFUSED = "licensed_input_refused"
LICENSED_TIER_REFUSED = "licensed_tier_refused"
_DEDICATED = "operator_dedicated"
_BY_POLICY = frozenset({_DEDICATED, "third_party_shared"})  # tiers an approved policy can admit
_CUT_MANIFEST = "dated-rows.json"


def _tier(provider_id: str | None) -> str | None:
    from .provider_trust import custody_tier_of

    return custody_tier_of(provider_id)


def provider_may_receive_licensed(
    provider_id: str | None,
    labels: Iterable[str] | None = None,
    *,
    connection: sqlite3.Connection | None = None,
    org_id: str | None = None,
) -> bool:
    """Whether the provider may compute on data under the licensed ``labels``. Fail closed.

    The operator's own host may, and that is answered before labels or policies are read.
    Rented compute, dedicated or shared, may only when every label's approved policy in
    ``org_id`` names its tier; without labels, a connection and an organization that cannot be
    shown. An unregistered provider may not, nor may any label that names no licence."""
    tier = _tier(provider_id)
    if tier == "operator_host":
        return True
    if tier not in _BY_POLICY or connection is None or org_id is None:
        return False
    from .licensed_admission import policy_allows_tier

    named = sorted(set(labels or ()))
    if not named or license_labels.RESERVED & set(named):
        return False
    return all(policy_allows_tier(connection, label, tier, org_id) for label in named)


def cut_source_labels(connection: sqlite3.Connection, snapshot_id: str) -> frozenset[str]:
    """Licence labels connectors declared for the rows of a dated-rows cut snapshot, inline or
    chunked. A listed manifest that cannot be read is ``unknown-lineage``, never unlabelled."""
    from .cut_manifest_reader import CutManifestUnreadable, read_cut_manifest
    from .dated_rows import CUT_VERSION

    unknown = frozenset({license_labels.UNKNOWN_LINEAGE})
    try:
        raw = read_cut_manifest(connection, snapshot_id, _CUT_MANIFEST)
    except CutManifestUnreadable:
        return unknown
    if raw is None:
        return frozenset()
    try:
        document = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return unknown  # unreadable: fail closed
    sources = document.get("sources") if isinstance(document, dict) else None
    # A v1 manifest may omit its sources; any later version must state them.
    later = isinstance(document, dict) and document.get("version", CUT_VERSION) != CUT_VERSION
    if later and not sources:
        return unknown
    if sources is None:
        return frozenset()
    if not isinstance(sources, list):
        return unknown
    found: set[str] = set()
    for source in sources:
        label = source.get("licence_label") if isinstance(source, dict) else None
        if not isinstance(label, str) or (later and not label):
            return unknown
        found.add(label)
    return frozenset(found)


def _snapshot_labeller(connection: sqlite3.Connection, snapshot_id: str) -> frozenset[str]:
    """ADR 0113 labels plus connector-declared licensed labels (tagged so the two sources stay
    distinguishable: a declared label counts as licensed on its own)."""
    labels = set(license_labels.snapshot_labels(connection, snapshot_id))
    for label in cut_source_labels(connection, snapshot_id):
        if label == license_labels.UNKNOWN_LINEAGE or is_licensed_label(label):
            labels.add(_DECLARED + label)
    return frozenset(labels)


_DECLARED = "declared:"


def _licensed(labels: frozenset[str]) -> list[str]:
    out = set()
    for label in labels:
        name = label.removeprefix(_DECLARED)
        if is_licensed_label(name):
            out.add(name)
    return sorted(out)


def snapshot_licensed_labels(connection: sqlite3.Connection, snapshot_id: str) -> list[str]:
    return _licensed(_snapshot_labeller(connection, snapshot_id))


def stage_licensed_labels(
    connection: sqlite3.Connection, spec: Any, stage_key: str, org_id: str, project_id: str
) -> list[str]:
    """Licensed labels any input of the stage carries, through lineage. An input whose
    lineage cannot be resolved carries ``unknown-lineage``, which is licensed; a declared but
    unreadable cut source is licensed too."""
    by_input = license_labels.effective_labels(
        connection,
        spec,
        stage_key,
        org_id=org_id,
        project_id=project_id,
        snapshot_labeller=_snapshot_labeller,
    )
    found: set[str] = set()
    for labels in by_input.values():
        found |= labels
    return _licensed(frozenset(found))


def _refusal(provider_id: str | None, labels: list[str], where: str) -> tuple[str, str]:
    """``(code, message)`` for a refused provider, by its custody tier."""
    carries = f"{where} carries licensed data (licence labels {labels})"
    tier = _tier(provider_id)
    if tier == _DEDICATED:
        return LICENSED_TIER_REFUSED, (
            f"{LICENSED_TIER_REFUSED}: {carries}; provider {provider_id!r} is a dedicated rented "
            "machine, which needs an owner-approved licence policy naming operator_dedicated in "
            "compute_tiers for every one of those labels"
        )
    if tier is None:
        return LICENSED_INPUT_REFUSED, (
            f"{LICENSED_INPUT_REFUSED}: {carries}; provider {provider_id!r} is not registered, "
            "so no licence policy or trust setting admits it"
        )
    return LICENSED_INPUT_REFUSED, (
        f"{LICENSED_INPUT_REFUSED}: {carries}; provider {provider_id!r} is third-party or shared "
        "compute such as Salad, which needs an owner-approved licence policy naming "
        "third_party_shared in compute_tiers for every one of those labels; no trust setting "
        "replaces it"
    )


def _readable_snapshot_labels(connection: sqlite3.Connection, snapshot_id: str) -> list[str]:
    """``snapshot_licensed_labels``, with labels that cannot be read as ``unknown-lineage``."""
    try:
        return snapshot_licensed_labels(connection, snapshot_id)
    except (sqlite3.OperationalError, TimeoutError):
        raise  # busy, locked or out of time: transient, the caller retries
    except Exception:  # noqa: BLE001 - unreadable labels fail closed, never open
        return [license_labels.UNKNOWN_LINEAGE]


def _allowlist_refusal(
    connection: sqlite3.Connection, provider_id: str | None, labels: list[str]
) -> str | None:
    """Why the provider's trust entry does not let it receive these licensed labels, or None.

    For rented providers whose policies admit the labels. The later ADR 0113 checks read recorded
    labels only and not on every path, so connector-declared ones are checked here."""
    from .provider_trust import current_policy

    try:
        return license_labels.license_refusal(str(provider_id), labels, current_policy(connection))
    except (sqlite3.OperationalError, TimeoutError):
        raise  # transient, as above
    except Exception:  # noqa: BLE001 - an unreadable trust setting is a refusal, never an admit
        return (
            f"the licence labels provider {provider_id!r} may receive could not be determined "
            f"(the inputs carry {labels}); refused (fail closed)"
        )


def _snapshot_org(connection: sqlite3.Connection, snapshot_id: str) -> str | None:
    row = connection.execute(
        "SELECT p.org_id FROM source_snapshots s JOIN projects p ON p.id = s.project_id "
        "WHERE s.id = ?",
        (snapshot_id,),
    ).fetchone()
    return None if row is None else row[0]


class LicensedInputRefused(LicenseRefused):
    """A stage's inputs are licensed and its provider may not compute on them."""

    def __init__(
        self, message: str = "", labels: Iterable[str] = (), code: str = LICENSED_INPUT_REFUSED
    ) -> None:
        super().__init__(message, labels)
        self.code = code


class LicensedSnapshotRefused(DataClassRefused):
    """A snapshot input is licensed and the receiving provider may not compute on it."""

    def __init__(self, message: str, labels: list[str], code: str = LICENSED_INPUT_REFUSED):
        super().__init__(message, admit_class=None, data_class=None)
        self.labels = labels
        self.code = code


def require_snapshot_allowed(
    connection: sqlite3.Connection, provider_id: str | None, snapshot_id: str
) -> None:
    """Called first in ``provider_trust.provider_admits``."""
    if provider_may_receive_licensed(provider_id):
        return
    labels = _readable_snapshot_labels(connection, snapshot_id)
    if not labels:
        return
    if not provider_may_receive_licensed(
        provider_id, labels, connection=connection, org_id=_snapshot_org(connection, snapshot_id)
    ):
        code, message = _refusal(provider_id, labels, "the input snapshot")
        raise LicensedSnapshotRefused(message, labels, code)
    reason = _allowlist_refusal(connection, provider_id, labels)
    if reason:
        raise DataClassRefused(reason)


def require_stage_allowed(
    connection: sqlite3.Connection, stage: Any, spec: Any, scope: tuple[str, str] | None
) -> None:
    """Called first in ``CampaignStore.check_stage_inputs``. Without the spec (a caller that
    checks one stage alone), snapshot inputs are still checked directly."""
    provider_id = stage.provider
    if provider_may_receive_licensed(provider_id):
        return
    found: set[str] = set()
    for source in stage.inputs:
        if source.kind == "snapshot":
            found |= set(_readable_snapshot_labels(connection, source.snapshot_id))
    if spec is not None and scope is not None:
        try:
            found |= set(stage_licensed_labels(connection, spec, stage.key, scope[0], scope[1]))
        except sqlite3.OperationalError:
            raise  # busy or locked: transient, the caller retries
        except Exception:  # noqa: BLE001 - unreadable lineage fails closed, never open
            found.add(license_labels.UNKNOWN_LINEAGE)
    labels = sorted(found)
    if not labels:
        return
    # The caller's organization, else that of the snapshots checked above when they share one.
    if scope is not None:
        orgs = {scope[0]}
    else:
        orgs = {
            _snapshot_org(connection, source.snapshot_id)
            for source in stage.inputs
            if source.kind == "snapshot"
        }
    org_id = orgs.pop() if len(orgs) == 1 else None
    if not provider_may_receive_licensed(provider_id, labels, connection=connection, org_id=org_id):
        code, message = _refusal(provider_id, labels, f"stage {stage.key!r}")
        raise LicensedInputRefused(message, labels, code)
    reason = _allowlist_refusal(connection, provider_id, labels)
    if reason:
        raise LicenseRefused(f"Stage {stage.key!r}: {reason}", labels)


__all__ = [
    "LICENSED_INPUT_REFUSED",
    "LICENSED_TIER_REFUSED",
    "LicensedInputRefused",
    "LicensedSnapshotRefused",
    "cut_source_labels",
    "provider_may_receive_licensed",
    "require_snapshot_allowed",
    "require_stage_allowed",
    "snapshot_licensed_labels",
    "stage_licensed_labels",
]
