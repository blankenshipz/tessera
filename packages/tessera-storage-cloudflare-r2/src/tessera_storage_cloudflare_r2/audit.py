"""What a replica audit found in the bucket, and the proof a deletion needs.

An audit lists the objects under one storage's prefix and asks for each one's headers; it never
downloads an object. ``R2DatedDataStorage.delete`` removes a key only when such a report names
it and the object is still the one the audit saw. That makes a deletion a decision about
something somebody looked at, above all the copies of a connector whose licence label has
become licensed since they were made.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class ReplicaAuditEntry:
    key: str
    size: int
    sha256: str | None
    etag: str | None
    kind: str  # log, custody, cut, file, fileset, staging or other
    connector_id: str | None
    # Whether the data is licensed *now*. None: not known (a cut with no readable local
    # manifest, or an object outside the layout). An unknown connector counts as licensed.
    licensed: bool | None
    # The headers agree with the listing and, for a raw payload, with the digest in its key.
    intact: bool
    # From the object's own metadata: stored under the licensed opt-in, and with which labels.
    licensed_basis: str | None = None
    licence_labels: tuple[str, ...] = ()

    def matches(self, info: Any) -> bool:
        return (info.size, info.sha256, info.etag) == (self.size, self.sha256, self.etag)


@dataclass(frozen=True)
class ReplicaAuditReport:
    """``token`` ties the report to one bucket, prefix and set of entries; a report that was
    changed, or made for another storage, does not verify."""

    prefix: str
    audited_at: str
    entries: tuple[ReplicaAuditEntry, ...]
    # Raw payloads the local index names that the bucket does not hold.
    missing: tuple[str, ...]
    token: str = ""

    @property
    def licensed(self) -> tuple[ReplicaAuditEntry, ...]:
        """The copies whose data is licensed now. Without the opt-in none should be there."""
        return tuple(entry for entry in self.entries if entry.licensed)

    @property
    def licensed_without_opt_in(self) -> tuple[ReplicaAuditEntry, ...]:
        """The licensed copies that were not stored under the opt-in."""
        return tuple(entry for entry in self.licensed if entry.licensed_basis is None)

    def entry(self, key: str) -> ReplicaAuditEntry | None:
        return next((entry for entry in self.entries if entry.key == key), None)

    def seal(self, identity: str) -> str:
        body = json.dumps([identity, {**asdict(self), "token": ""}], sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()

    def verifies(self, identity: str) -> bool:
        return hmac.compare_digest(self.token, self.seal(identity))

    def to_json(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "entries": [asdict(entry) for entry in self.entries],
            "licensed_objects": len(self.licensed),
            "licensed_without_opt_in": len(self.licensed_without_opt_in),
            "missing": list(self.missing),
            "objects": len(self.entries),
        }
