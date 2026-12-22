"""The stored identity report, owner resolutions pinned to it, and the guard on returns.

``master.py`` applies the identity rule on every build and ``defect_report()`` states what it
found. This module makes that report a checked step (change 2, part b):

- ``identity-report.json`` in review custody is the report the owner last ran
  (``secmaster identity-check``). It holds dates, row counts, reason codes and ids, never
  prices, but it is derived from licensed files: it stays on the instance.
- ``identity-resolutions.jsonl`` holds owner decisions on flagged pieces
  (``secmaster identity-resolve``): ``same_security`` (the piece is one security after all)
  or ``exclude``. Each decision names the report digest it was made against; one made
  against another report is stale and ignored.
- ``IdentityGuard`` is what the price/return path consults. With vendor data present and no
  report (or a report under another rule) it refuses with ``identity_check_missing``; a
  piece the rule flagged for review and no current resolution covers refuses with
  ``identity_unresolved``; an excluded piece with ``identity_excluded``.
- ``exclusions(report, resolutions)`` gives code outside the security master (which reads
  vendor bars directly) the vendor entities and day ranges to drop or keep apart. The
  platform cannot force that code to use it.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from ._scope import canonical

IDENTITY_REPORT = "identity-report.json"
IDENTITY_RESOLUTIONS = "identity-resolutions.jsonl"
DECISIONS = ("same_security", "exclude")
EXCLUSIONS_VERSION = "tessera-secmaster-identity-exclusions-v1"


class IdentityRefused(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


# -- custody files -------------------------------------------------------------------------


def write_report(root: Path, report: Mapping[str, Any], *, by: str, at: str) -> dict[str, Any]:
    entry = {"checked_by": by, "checked_at": at, "report": dict(report)}
    root.mkdir(parents=True, exist_ok=True)
    path = root / IDENTITY_REPORT
    tmp = path.with_suffix(".tmp")
    tmp.write_text(canonical(entry) + "\n", "utf-8")
    os.replace(tmp, path)
    return entry


def read_report(root: Path) -> dict[str, Any] | None:
    path = root / IDENTITY_REPORT
    if not path.exists():
        return None
    return json.loads(path.read_text("utf-8"))["report"]


def append_resolution(root: Path, entry: Mapping[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with (root / IDENTITY_RESOLUTIONS).open("a", encoding="utf-8") as handle:
        handle.write(canonical(dict(entry)) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_resolutions(root: Path) -> list[dict[str, Any]]:
    path = root / IDENTITY_RESOLUTIONS
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


# -- what the report says about each piece --------------------------------------------------


def current_resolutions(
    report: Mapping[str, Any] | None, resolutions: Iterable[Mapping[str, Any]]
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """(piece -> latest resolution made against this report, stale resolutions)."""
    pinned = (report or {}).get("report_digest")
    current: dict[str, dict[str, Any]] = {}
    stale: list[dict[str, Any]] = []
    for entry in resolutions:
        if pinned is not None and entry.get("report_digest") == pinned:
            current[entry["piece"]] = dict(entry)
        else:
            stale.append(dict(entry))
    return current, stale


def piece_actions(report: Mapping[str, Any]) -> dict[str, set[str]]:
    """piece entity -> the actions of the findings that touch it. A price jump at a gap the
    rule split on is explained by the split, so it does not hold the pieces for review."""
    out: dict[str, set[str]] = {}
    for file in report.get("files", []):
        for piece in file.get("pieces", []):
            out.setdefault(piece["entity"], set())
        split_gaps = {
            (f.get("gap") or {}).get("cite")
            for f in file.get("findings", [])
            if f["code"] == "identity_split"
        }
        for finding in file.get("findings", []):
            if (
                finding["code"] == "price_jump_across_gap"
                and (finding.get("gap") or {}).get("cite") in split_gaps
            ):
                continue
            for entity in finding.get("pieces", []):
                out.setdefault(entity, set()).add(finding["action"])
    return out


def _blocked(actions: set[str], resolution: Mapping[str, Any] | None) -> str | None:
    if "excluded" in actions or (resolution or {}).get("decision") == "exclude":
        return "identity_excluded"
    if "needs_review" in actions and (resolution or {}).get("decision") != "same_security":
        return "identity_unresolved"
    return None


def exclusions(
    report: Mapping[str, Any] | None, resolutions: Iterable[Mapping[str, Any]] = ()
) -> dict[str, Any]:
    """Vendor entities and day ranges to drop (``drop``) or keep as separate series
    (``segments``: pieces of one file never chained to each other), under the stored report
    and the resolutions made against it. Raises ``identity_check_missing`` without a report."""
    if report is None:
        raise IdentityRefused("identity_check_missing", "run secmaster identity-check first")
    current, stale = current_resolutions(report, resolutions)
    actions = piece_actions(report)
    drop: list[dict[str, Any]] = []
    segments: list[dict[str, Any]] = []
    for file in report.get("files", []):
        for piece in file.get("pieces", []):
            row = {
                "vendor_entity": file["lifecycle"],
                "piece": piece["entity"],
                "first_trade_date": piece.get("first_trade_date"),
                "last_trade_date": piece.get("last_trade_date"),
                "security_id": piece.get("security_id"),
            }
            code = _blocked(actions.get(piece["entity"], set()), current.get(piece["entity"]))
            if code is not None:
                drop.append(row | {"code": code})
            elif len(file.get("pieces", [])) > 1:
                segments.append(row)
    return {
        "version": EXCLUSIONS_VERSION,
        "report_digest": report["report_digest"],
        "rule_ref": report["rule_ref"],
        "rule_digest": report["rule_digest"],
        "drop": drop,
        "segments": segments,
        "stale_resolutions": [
            {"piece": s.get("piece"), "report_digest": s.get("report_digest")} for s in stale
        ],
    }


class IdentityGuard:
    """Refuses prices and returns for a security built from a piece the identity check has
    not cleared. ``report`` is the stored report (None: the check was never run)."""

    def __init__(
        self,
        report: Mapping[str, Any] | None,
        resolutions: Iterable[Mapping[str, Any]],
        master: Any,
    ):
        self.report = report
        self.master = master
        self.current, self.stale = current_resolutions(report, resolutions)
        self.actions = piece_actions(report) if report is not None else {}
        self.files = {file["lifecycle"] for file in (report or {}).get("files", [])}

    def refusal(self, security: Any) -> tuple[str, str] | None:
        if self.report is None:
            return ("identity_check_missing", "no identity report: run secmaster identity-check")
        if self.report.get("rule_digest") != self.master.identity_rule.digest:
            return ("identity_check_missing", "the stored identity report used another rule")
        rule = self.master.identity_rule
        for lc in security.lifecycles:
            known = self.actions.get(lc.entity)
            if known is None and self.master.sealed_from and lc.source_entity in self.files:
                # The report has the file, split otherwise than the date seal shows it.
                known = {rule.action(flag) for flag in lc.flags}
            if known is None:
                if lc.flags or lc.excluded:  # flagged by data newer than the stored report
                    return (
                        "identity_check_missing",
                        f"the stored report predates {lc.public_entity}",
                    )
                continue
            actions = set(known)
            if lc.excluded:
                actions.add("excluded")
            code = _blocked(actions, self.current.get(lc.entity))
            if code is not None:
                return (code, f"vendor piece {lc.public_entity}")
        return None

    def require(self, security: Any) -> None:
        found = self.refusal(security)
        if found is not None:
            raise IdentityRefused(*found)
