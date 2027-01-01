"""The opt-in for licensed data in a private bucket: what it needs and what may use it.

Off by default: licensed and unclassifiable data stays on the host. With
``allow_licensed_data: true`` and ``bucket_access: "private"`` data under a *known* licence label
may be stored. Two things never change:

* data that cannot be classified stays local. The opt-in is a decision about licences the
  operator knows; a connector that does not load, or a cut that does not say where its rows came
  from, names none, so nobody decided anything about it;
* the bucket must be private. R2's S3 API cannot say whether a bucket has a public ``r2.dev``
  address or a custom domain, so the operator declares it. What the API can show, that the
  bucket refuses a request without a signature, is checked before licensed data moves.
"""

from __future__ import annotations

import re
from typing import Any

from tessera_control.licensed_labels import is_licensed_label
from tessera_control.storage_provider_kit import StorageUnavailable, declared_licence_label

# Metadata of an object stored under the opt-in. Labels go here, never into a key.
BASIS_META = "tessera-licensed-storage"
BASIS = "operator-opt-in"
LABELS_META = "tessera-licence-labels"
_LABEL = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MAX_LABELS = 32  # keeps the metadata under the store's 2 KiB

Labels = tuple[str, ...]  # the licensed labels data carries; empty: it is not licensed


def check_opt_in(allow_licensed_data: bool, bucket_access: str | None) -> bool:
    """The opt-in, or ``StorageUnavailable`` when it lacks the private-bucket declaration."""
    if type(allow_licensed_data) is not bool:
        raise StorageUnavailable("cloudflare.r2 allow_licensed_data must be true or false")
    if allow_licensed_data and bucket_access != "private":
        raise StorageUnavailable(
            'cloudflare.r2 allow_licensed_data needs bucket_access "private": the operator must '
            "declare that the bucket has no public address"
        )
    return allow_licensed_data


def connector_labels(connector_id: str) -> Labels | None:
    """The installed connector's label when it is licensed, ``()`` when it is not, and None when
    it cannot be classified (unknown, broken, or a malformed label)."""
    try:
        label = declared_licence_label(connector_id)
    except Exception:  # noqa: BLE001 - unclassifiable data is never replicated
        return None
    if not is_licensed_label(label):
        return ()
    return (label,) if _LABEL.fullmatch(label) else None


def source_labels(document: Any) -> Labels | None:
    """The licensed labels of a cut manifest: what each source recorded and what its connector
    declares now. None when any of it is missing, malformed or unclassifiable."""
    sources = document.get("sources") if isinstance(document, dict) else None
    if not isinstance(sources, list) or not sources:
        return None
    found: set[str] = set()
    for source in sources:
        cid = source.get("connector_id") if isinstance(source, dict) else None
        label = source.get("licence_label") if isinstance(source, dict) else None
        if not isinstance(cid, str) or not isinstance(label, str) or not _LABEL.fullmatch(label):
            return None
        declared = connector_labels(cid)
        if declared is None:
            return None
        found.update(declared)
        if is_licensed_label(label):
            found.add(label)
    return tuple(sorted(found)) if len(found) <= MAX_LABELS else None


def provenance(labels: Labels) -> dict[str, str]:
    """Object metadata for data stored under the opt-in."""
    return {BASIS_META: BASIS, LABELS_META: ",".join(labels)}
