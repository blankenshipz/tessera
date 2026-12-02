"""Keep licensed data off shared compute (platform storage; ADR 0245).

Licensed data (a vendor's or per-series terms) may be computed on only by the operator's own
capacity: a provider registered here whose descriptor declares ``third_party`` false. Salad
and every other third-party or unregistered provider is refused, before any lease or grant,
whatever the provider trust setting or licence-label allowlist says. This is a hard rule,
not a trust level: no setting lifts it.

**What is licensed.** A label is licensed when either

* a connector declared it for rows in a dated-rows cut snapshot (``dated-rows.json``
  ``sources[].licence_label``) and it is not in ``PUBLIC_LICENCE_LABELS``; or
* a snapshot or output carries it (ADR 0113 labels) and the owner has a licence policy on
  record for it (``storage_licence_policies``, any status: a label that was ever under a
  licence stays licensed).

Labels flow through lineage exactly as ADR 0113 labels do (``license_labels``), so a derived
output, a rerun of a pinned folder (reused stage outputs are artifact inputs) and a campaign
that consumes another campaign's output all carry the licence of what they read.

**Where it is enforced** (each refusal carries ``code = "licensed_input_refused"``):

* ``CampaignStore.check_stage_inputs``, first: submit, approve, the runner's reserve and
  every placement candidate. It raises ``LicensedInputRefused`` (a ``LicenseRefused``), so
  placement records the permanent ``license_label`` skip and never leases;
* ``provider_trust.provider_admits``: the runner's input check before the lease and the
  re-admission of every retry attempt (checkpoint retries included), data tickets on issue
  and on every pull, and workload-route admission. It raises ``LicensedSnapshotRefused`` (a
  ``DataClassRefused``), which those callers already treat as "input not admitted".
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import license_labels
from .campaign_store import LicenseRefused
from .data_class import DataClassRefused
from .licensed_labels import is_licensed_label

LICENSED_INPUT_REFUSED = "licensed_input_refused"
_CUT_MANIFEST = "dated-rows.json"


def provider_may_receive_licensed(provider_id: str | None) -> bool:
    """Only the operator's own capacity (registered, ``third_party`` false). Fail closed."""
    if not provider_id:
        return False
    from .provider_trust import _operator_owned

    return _operator_owned(provider_id)


def cut_source_labels(connection: sqlite3.Connection, snapshot_id: str) -> frozenset[str]:
    """Licence labels connectors declared for the rows of a dated-rows cut snapshot."""
    row = connection.execute(
        "SELECT content FROM snapshot_files WHERE snapshot_id=? AND relative_path=?",
        (snapshot_id, _CUT_MANIFEST),
    ).fetchone()
    if row is None or row[0] is None:
        return frozenset()
    raw = row[0]
    try:
        document = json.loads(raw if isinstance(raw, str) else bytes(raw))
    except (TypeError, ValueError):
        return frozenset({license_labels.UNKNOWN_LINEAGE})  # unreadable: fail closed
    sources = document.get("sources") if isinstance(document, dict) else None
    if sources is None:
        return frozenset()
    if not isinstance(sources, list):
        return frozenset({license_labels.UNKNOWN_LINEAGE})
    found: set[str] = set()
    for source in sources:
        label = source.get("licence_label") if isinstance(source, dict) else None
        if not isinstance(label, str):
            return frozenset({license_labels.UNKNOWN_LINEAGE})
        found.add(label)
    return frozenset(found)


def _policy_labels(connection: sqlite3.Connection) -> frozenset[str]:
    try:
        rows = connection.execute(
            "SELECT DISTINCT licence_label FROM storage_licence_policies"
        ).fetchall()
    except sqlite3.OperationalError as error:
        if "no such table" in str(error):
            return frozenset()  # a database before the platform storage migration
        raise
    return frozenset(row[0] for row in rows)


def _snapshot_labeller(connection: sqlite3.Connection, snapshot_id: str) -> frozenset[str]:
    """ADR 0113 labels plus connector-declared licensed labels (tagged so the two sources stay
    distinguishable: a declared label counts as licensed on its own)."""
    labels = set(license_labels.snapshot_labels(connection, snapshot_id))
    for label in cut_source_labels(connection, snapshot_id):
        if label == license_labels.UNKNOWN_LINEAGE or is_licensed_label(label):
            labels.add(_DECLARED + label)
    return frozenset(labels)


_DECLARED = "declared:"


def _licensed(labels: frozenset[str], policies: frozenset[str]) -> list[str]:
    out = set()
    for label in labels:
        if label.startswith(_DECLARED):
            out.add(label.removeprefix(_DECLARED))
        elif label in policies:
            out.add(label)
    return sorted(out)


def snapshot_licensed_labels(connection: sqlite3.Connection, snapshot_id: str) -> list[str]:
    return _licensed(_snapshot_labeller(connection, snapshot_id), _policy_labels(connection))


def stage_licensed_labels(
    connection: sqlite3.Connection, spec: Any, stage_key: str, org_id: str, project_id: str
) -> list[str]:
    """Licensed labels any input of the stage carries, through lineage. An input whose
    lineage cannot be resolved adds nothing here (``unknown-lineage`` is the trust and
    licence-label guards' concern); a declared but unreadable cut source is licensed."""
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
    return _licensed(frozenset(found), _policy_labels(connection))


def _message(provider_id: str | None, labels: list[str], where: str) -> str:
    return (
        f"{LICENSED_INPUT_REFUSED}: {where} carries licensed data (licence labels {labels}); "
        f"licensed data is computed on only by the operator's own capacity, never on "
        f"third-party or shared compute such as Salad, so provider {provider_id!r} is refused "
        "under any trust setting"
    )


class LicensedInputRefused(LicenseRefused):
    """A stage's inputs are licensed and its provider is not the operator's own capacity."""

    code = LICENSED_INPUT_REFUSED


class LicensedSnapshotRefused(DataClassRefused):
    """A snapshot input is licensed and the receiving provider is not the operator's own."""

    code = LICENSED_INPUT_REFUSED

    def __init__(self, message: str, labels: list[str]):
        super().__init__(message, admit_class=None, data_class=None)
        self.labels = labels


def require_snapshot_allowed(
    connection: sqlite3.Connection, provider_id: str | None, snapshot_id: str
) -> None:
    """Called first in ``provider_trust.provider_admits``."""
    if provider_may_receive_licensed(provider_id):
        return
    labels = snapshot_licensed_labels(connection, snapshot_id)
    if labels:
        raise LicensedSnapshotRefused(_message(provider_id, labels, "the input snapshot"), labels)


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
            found |= set(snapshot_licensed_labels(connection, source.snapshot_id))
    if spec is not None and scope is not None:
        try:
            found |= set(stage_licensed_labels(connection, spec, stage.key, scope[0], scope[1]))
        except sqlite3.OperationalError:
            raise  # busy or locked: transient, the caller retries
        except Exception:  # noqa: BLE001 - an unreadable lineage keeps the direct check above
            pass
    labels = sorted(found)
    if labels:
        raise LicensedInputRefused(_message(provider_id, labels, f"stage {stage.key!r}"), [*labels])


__all__ = [
    "LICENSED_INPUT_REFUSED",
    "LicensedInputRefused",
    "LicensedSnapshotRefused",
    "cut_source_labels",
    "provider_may_receive_licensed",
    "require_snapshot_allowed",
    "require_stage_allowed",
    "snapshot_licensed_labels",
    "stage_licensed_labels",
]
