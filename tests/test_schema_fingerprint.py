"""Guard: the fresh schema may only change together with a migration and version bump.

The backup/restore check compares a backup with the shapes of a fresh schema. If the
fresh schema is edited without a migration that converges older databases, upgraded
databases drift from fresh and can no longer pass that check.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.recovery import _table_shapes
from tessera_control.store import _create_schema

# APPEND-ONLY mapping of schema_version -> fingerprint of the fresh schema shapes.
# Never edit or delete an existing entry. When the fresh schema changes, add a
# migration, bump LATEST_SCHEMA_VERSION, and append the new version's fingerprint.
# A version bump that does not change fresh shapes repeats the previous fingerprint.
FRESH_SCHEMA_FINGERPRINTS: dict[int, str] = {
    78: "07ab61598b1041ef454a78e63da99e2bef135373304293aedc0dfe761a012a63",
    79: "07ab61598b1041ef454a78e63da99e2bef135373304293aedc0dfe761a012a63",
    80: "07ab61598b1041ef454a78e63da99e2bef135373304293aedc0dfe761a012a63",
    81: "5c732e73abdb4b11e331a3815bcb7bc9166521147b9bd764f76b9e3137796235",
    82: "1a91293d2834a440f2d8e12cf9477b243932d258c30ea41bfdee2899ad2d8b5c",
    83: "00e0b5db456f0d3154858f48e44d1007af3086809208a78b4e804df90f774e58",
    84: "df80364488b16eaea806dfa0628fbb040e15b93bc134a88a982043b48bcf0680",
    85: "58416c4abf15a137f53563b40499e1a71554adec447d321a150766d5e13a7a76",
    86: "290302c872a334dff5674e8b49061f1a18a311ce3c2994160c182f65d5cf77cd",
    87: "d2d7885865f3784863bf96e024e9029da9eba4184a5a4627b6b2b6175c5cc8d6",
    88: "6c594f7269327f07bfd78674b5b5fd3014b2ae311459ff0bd04875e659dd5a85",
    89: "6c594f7269327f07bfd78674b5b5fd3014b2ae311459ff0bd04875e659dd5a85",
    90: "b85a81a281bf8aa8a3b38813994c82bb8297d5378122740a462597c6326291a1",
    91: "472cfe6261d136103816f2a0a049eb9367083d9a60d0372a5802d1673aecacff",
    92: "483fa9531c143b634bb244d92f0cc01cce52a3d56500edc83939adcf5cd89fe5",
    # Schema 93 widens a CHECK only; the shapes compared here do not include CHECK text.
    93: "483fa9531c143b634bb244d92f0cc01cce52a3d56500edc83939adcf5cd89fe5",
    94: "6875cb7ca38547f995006500287e31d80e3cc4b7aa4bf58af615d6fd199d24d3",
    95: "2c71fdad298d7e6458a4868f3bfa5634eff2cb0b5271566639e0b7ae70da0f90",
    96: "c6343bde2b09545403f58e8d75252dad271747a57a163650f54f63b7c91fa066",
    # Schema 97 was recorded before it was released and then gained the three store-clock
    # triggers on campaign_salad_stages (its migration re-runs the clock schema, so upgraded
    # databases converge). No release ever carried the earlier value e44b91d3...
    97: "ec2ef1cb101ffafbd757e3c41bed355ded5cc16c9dd182eeacd7b28e2089d41a",
    98: "8c1693ec980a2a28898ca88f5219d1f295ee831834dad6d33d21ab53e852e32a",
    # 99 is the research-module state (ADR 0192) and 100 platform storage (ADR 0245), both
    # renumbered at merge to follow main's released 97 and 98.
    99: "a615711a8391e50ed51a37a23f8400baac0a68e1e17077d910acb4defc5e130c",
    100: "cd206e2104b0a26ada90bb1b9cfb31ac7e0745fd7d55bd3241cca518c1b105f3",
    # 101: campaign_holdout_claims.statistic_json (ADR 0343).
    101: "b1d083b444afc9f1888f91d6a5add5e87e658efb760a3363683f0f290d157525",
    # 102: the gate-compute record (ADR 0344; numbered 101 on its branch).
    102: "b18285edb1c15eb945eb5de42b851caed09b1f933a8f32c5ac333a449afaa629",
    # 103: external snapshot files, cut verifications, sealed-window releases, the holdout
    # release stamp and live-claim index, and the attempt program's slice labels.
    103: "ec90def6e6d3d064c708af81357aac1659255a5f9f194e3fedca6cf5832accde",
    # 104: the owner's inbox state, decision requests, involvement settings and delegated data
    # decisions, and the indexes on agent reports.
    104: "ee46deecb5e4e75cf7cd482a9a2cfd3fbe2c7fea6adc935db8a85d31c93b0d59",
    # 105: agent memory records and their change log, context documents and index cursors.
    105: "0f582b6b07b57016e43a2055da5bb9d4346341d87e23e2ea2e824a5b8a2d9db6",
    # 106: MCP connectors, tool snapshots and policies, connections, grants, sign-ins, call
    # approvals, the call ledger and run taint.
    106: "5837a7479de53e2a75af3294da670559c0494f398488b50d07834dbbadc13506",
    # 107: the domain modules each project uses.
    107: "6dca4485ffb8582a7967fa2d2474349420ff86dd464f827869b4ae9d71ca0b71",
}


def fingerprint(connection: sqlite3.Connection) -> str:
    tables, triggers, objects = _table_shapes(connection)
    canonical = {
        "tables": {name: tables[name] for name in sorted(tables)},
        "triggers": triggers,
        "objects": sorted(objects),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=list)
    return hashlib.sha256(encoded.encode()).hexdigest()


def fresh_schema_fingerprint() -> str:
    connection = sqlite3.connect(":memory:")
    try:
        _create_schema(connection)
        return fingerprint(connection)
    finally:
        connection.close()


def test_fresh_schema_fingerprint_matches_latest_version():
    actual = fresh_schema_fingerprint()
    expected = FRESH_SCHEMA_FINGERPRINTS.get(LATEST_SCHEMA_VERSION)
    assert expected is not None, (
        f"No fingerprint recorded for LATEST_SCHEMA_VERSION={LATEST_SCHEMA_VERSION}. "
        f"Append {LATEST_SCHEMA_VERSION}: {actual!r} to FRESH_SCHEMA_FINGERPRINTS."
    )
    assert actual == expected, (
        "The fresh schema (store._create_schema) changed without a new schema version. "
        "A change to the fresh schema without a new migration and version bump leaves "
        "upgraded databases unable to pass the backup check. Add a migration that "
        "converges old shapes to the new one, bump LATEST_SCHEMA_VERSION, and append "
        f"the new fingerprint {actual!r} for the new version (do not edit old entries)."
    )
