"""The replay ledger: a hash-chained file of every setting tried, weight version and score.

One canonical JSON entry per line, each holding the digest of the one before. It is a sidecar file
owned by this package, not a control-plane table. Reading a file checks the chain and folds every
entry through the same rules that applied when it was written.

* Rules are pinned before the first run starts; pinning one later is refused.
* An attempt is a distinct contestant, settings, pairing (architecture, data, seeds, schedule) and
  initial weights, counted when its run starts, so an abandoned run still counts. Only a rerun
  with all of them unchanged is not a new attempt.
* A contestant recorded as cut by the shift benchmark stays cut in this ledger.
* Entries hold no wall-clock time: any date on or after 2023-01-01 is refused, today's included.

The chain shows edits, not a missing tail or a file rewritten from the start. To catch those, keep
the head digest elsewhere and pass it as ``expected_head``.
"""

from __future__ import annotations

import fcntl
import os
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tessera_trading_replay.records import (
    DATA_LABELS,
    REPLAY_END,
    REPLAY_START,
    ReplayRefused,
    canonical_json,
    check_digest,
    check_fields,
    check_number,
    check_replay_day,
    check_text,
    digest_of,
    frozen_copy,
    labelled,
    parse_json,
    refuse_sealed_dates,
)
from tessera_trading_replay.schedule import EVENTS, RunState

LEDGER_FORMAT = "tessera-trading-replay-ledger-v1"
GENESIS = "0" * 64
# Core's stage-declaration format (``score_terms.declaration_bytes``), reproduced, not imported.
DECLARATION_VERSION = "tessera-stage-declaration-v1"
TRIAL_COUNT = "trial_count"
PAIRING = ("architecture", "data", "seeds", "schedule")
# What makes an attempt distinct; all but the contestant are digests.
ATTEMPT = ("contestant", "settings", *PAIRING, "initial_weights")
VERDICTS = ("admitted_to_season", "not_admitted")
_ENTRY = ("format", "seq", "prev", "kind", "body", "digest")
_BODY = {
    "opened": ("data_label", "locked_plan_digest", "window"),
    "rule_pinned": ("rule", "rule_digest"),
    "run_started": (
        "run_id",
        "contestant",
        "settings",
        "settings_digest",
        "pairing",
        "weights_digest",
    ),
    "predicted": ("run_id", "day", "label_closes", "prediction_digest", "weights_digest"),
    "matured": ("run_id", "day", "decision_day", "outcome_digest"),
    "scored": ("run_id", "day", "decision_day", "scores"),
    "updated": ("run_id", "day", "labels", "sample_weights_digest", "weights_digest"),
    "run_finished": ("run_id", "book", "evidence_digest"),
    "contestant_cut": ("contestant", "verdict_digest"),
    "evaluated": ("candidate_run", "comparator_run", "rule_digest", "verdict", "result_digest"),
}


class ReplayLedger:
    """Use :meth:`create` or :meth:`open`. Every append is written before the call returns."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.head = GENESIS
        self.length = 0
        self.data_label = ""
        self.locked_plan_digest: str | None = None
        self.pinned: dict[str, dict[str, Any]] = {}
        self.runs: dict[str, RunState] = {}
        self.cut: set[str] = set()
        self._attempts: set[tuple[str, ...]] = set()
        self._size = 0
        self._broken = False

    @classmethod
    def create(
        cls, path: Path | str, *, data_label: str, locked_plan_digest: str | None = None
    ) -> ReplayLedger:
        """A new ledger file. ``real`` data needs the digest of its locked plan; the caller is
        responsible for having checked the lock (the CLI does)."""
        ledger = cls(Path(path))
        body = {
            "data_label": data_label,
            "locked_plan_digest": locked_plan_digest,
            "window": [REPLAY_START, REPLAY_END],
        }
        cls(ledger.path)._fold("opened", body)  # refuse before a file exists
        try:
            with ledger.path.open("xb"):
                pass
        except FileExistsError:
            raise ReplayRefused("ledger_exists", f"{ledger.path} already exists") from None
        ledger._append("opened", body)
        return ledger

    @classmethod
    def open(cls, path: Path | str, *, expected_head: str | None = None) -> ReplayLedger:
        """Read and verify a ledger file."""
        ledger = cls(Path(path))
        try:
            content = ledger.path.read_bytes()
        except OSError as error:
            raise ReplayRefused("ledger_unreadable", type(error).__name__) from None
        if not content.endswith(b"\n"):
            raise ReplayRefused("ledger_torn", "the ledger is empty or its last entry is cut off")
        for number, raw in enumerate(content[:-1].split(b"\n")):
            ledger._load(number, raw)
        ledger._size = len(content)
        if expected_head is not None and ledger.head != expected_head:
            raise ReplayRefused("ledger_head_mismatch", "the head is not the expected one")
        return ledger

    def _load(self, number: int, raw: bytes) -> None:
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            raise ReplayRefused("ledger_invalid", f"entry {number} is not ASCII") from None
        entry = check_fields(parse_json(text), f"entry {number}", _ENTRY)
        if canonical_json(entry) != text or entry["format"] != LEDGER_FORMAT:
            raise ReplayRefused("ledger_invalid", f"entry {number} is not a canonical entry")
        claimed = entry.pop("digest")
        if type(entry["seq"]) is not int or entry["seq"] != number or entry["prev"] != self.head:
            raise ReplayRefused("ledger_chain_broken", f"entry {number} does not follow the last")
        if digest_of(entry) != claimed:
            raise ReplayRefused("ledger_chain_broken", f"entry {number} was changed")
        self._fold(entry["kind"], entry["body"])
        self.head, self.length = claimed, number + 1

    def _append(self, kind: str, body: Mapping[str, Any]) -> None:
        body = frozen_copy(body)
        entry = {
            "format": LEDGER_FORMAT,
            "seq": self.length,
            "prev": self.head,
            "kind": kind,
            "body": body,
        }
        entry["digest"] = digest_of(entry)
        line = (canonical_json(entry) + "\n").encode("ascii")
        if self._broken:
            raise ReplayRefused("ledger_write_failed", "an earlier write failed; reopen the ledger")
        with self.path.open("r+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            if handle.seek(0, os.SEEK_END) != self._size:
                raise ReplayRefused("ledger_changed", "another writer changed the ledger")
            self._fold(kind, body)
            try:
                handle.write(line)
                handle.flush()
            except OSError as error:
                self._broken = True
                raise ReplayRefused("ledger_write_failed", type(error).__name__) from None
        self.head, self.length = entry["digest"], self.length + 1
        self._size += len(line)

    # -- the rules every entry obeys, on write and on read -----------------------------------

    def _fold(self, kind: Any, body: Any) -> None:
        if not isinstance(kind, str) or kind not in _BODY:
            raise ReplayRefused("ledger_invalid", f"unknown entry kind {kind!r}")
        body = check_fields(body, kind, _BODY[kind])
        refuse_sealed_dates(body, kind)
        if (kind == "opened") != (not self.data_label):
            raise ReplayRefused("ledger_invalid", "a ledger is opened once, by its first entry")
        if kind in EVENTS:
            self.run(body["run_id"]).apply(kind, body)
        else:
            getattr(self, f"_on_{kind}")(body)

    def _on_opened(self, body: dict[str, Any]) -> None:
        label, plan = body["data_label"], body["locked_plan_digest"]
        if label not in DATA_LABELS:
            raise ReplayRefused("invalid_field", f"data_label must be one of {list(DATA_LABELS)}")
        if body["window"] != [REPLAY_START, REPLAY_END]:
            raise ReplayRefused("invalid_field", "the replay window is fixed")
        if label == "real" and plan is None:
            raise ReplayRefused("locked_plan_required", "a real-data replay needs a locked plan")
        if plan is not None:
            check_digest(plan, "locked_plan_digest")
        self.data_label, self.locked_plan_digest = label, plan

    def _on_rule_pinned(self, body: dict[str, Any]) -> None:
        if self.runs:
            raise ReplayRefused(
                "rule_pinned_too_late", "a rule must be pinned before the first run starts"
            )
        rule, digest = body["rule"], body["rule_digest"]
        if not isinstance(rule, dict) or digest_of(rule) != digest:
            raise ReplayRefused("rule_digest_mismatch", "the rule does not match its digest")
        key = [rule.get(name) for name in ("rule", "candidate", "comparator")]
        if any(
            key == [other.get(name) for name in ("rule", "candidate", "comparator")]
            for other in self.pinned.values()
        ):
            raise ReplayRefused("rule_already_pinned", "this comparison already has a pinned rule")
        self.pinned[digest] = rule

    def _on_run_started(self, body: dict[str, Any]) -> None:
        if not self.pinned:
            raise ReplayRefused(
                "rule_not_pinned", "pin the rule and its margins before the first run"
            )
        contestant = check_text(body["contestant"], "contestant")
        if body["run_id"] != f"run-{len(self.runs) + 1}":
            raise ReplayRefused("ledger_invalid", "run ids must count up")
        if not isinstance(body["settings"], dict):
            raise ReplayRefused("invalid_field", "settings must be an object")
        if digest_of(body["settings"]) != body["settings_digest"]:
            raise ReplayRefused("ledger_invalid", "the settings do not match their digest")
        pairing = check_fields(body["pairing"], "pairing", PAIRING)
        for name in PAIRING:
            check_digest(pairing[name], f"pairing {name}")
        weights = check_digest(body["weights_digest"], "weights_digest")
        self.runs[body["run_id"]] = RunState(
            body["run_id"], contestant, body["settings_digest"], pairing, weights
        )
        # In the order of ATTEMPT. The run's own weights digest moves on; this keeps the first one.
        self._attempts.add(
            (contestant, body["settings_digest"], *(pairing[name] for name in PAIRING), weights)
        )

    def _on_run_finished(self, body: dict[str, Any]) -> None:
        run = self.run(body["run_id"])
        run.finish(body["book"])
        if run.evidence_digest != body["evidence_digest"]:
            raise ReplayRefused("ledger_invalid", "the evidence digest does not match the run")

    def _on_contestant_cut(self, body: dict[str, Any]) -> None:
        check_digest(body["verdict_digest"], "verdict_digest")
        self.cut.add(check_text(body["contestant"], "contestant"))

    def _on_evaluated(self, body: dict[str, Any]) -> None:
        candidate = self.finished_run(body["candidate_run"])
        self.finished_run(body["comparator_run"])
        check_digest(body["result_digest"], "result_digest")
        rule_digest = check_digest(body["rule_digest"], "rule_digest")
        if rule_digest not in self.pinned or body["verdict"] not in VERDICTS:
            raise ReplayRefused("ledger_invalid", "an evaluation needs a pinned rule and a verdict")
        if body["verdict"] == "admitted_to_season" and candidate.contestant in self.cut:
            raise ReplayRefused("eliminated_contestant", "a cut contestant cannot be admitted")

    # -- reading -----------------------------------------------------------------------------

    def run(self, run_id: Any) -> RunState:
        if not isinstance(run_id, str) or run_id not in self.runs:
            raise ReplayRefused("unknown_run", f"the ledger has no run {run_id!r}")
        return self.runs[run_id]

    def finished_run(self, run_id: Any) -> RunState:
        run = self.run(run_id)
        if not run.finished:
            raise ReplayRefused("run_unfinished", f"{run_id} is not finished")
        return run

    def attempts(self) -> dict[str, Any]:
        """Distinct attempts (see ``ATTEMPT``), in total and for each contestant."""
        by_contestant = Counter(attempt[0] for attempt in self._attempts)
        return {
            "total": len(self._attempts),
            "by_contestant": dict(sorted(by_contestant.items())),
        }

    def configurations(self) -> list[list[str]]:
        """The attempts themselves: sorted rows, each in the order of ``ATTEMPT``."""
        return [list(attempt) for attempt in sorted(self._attempts)]

    def trial_declaration(self, name: str, rule_id: str, stage_key: str) -> dict[str, Any]:
        """The attempts as the ``trial_count`` stage declaration core reads for the deflated Sharpe.

        ``declaration`` has exactly core's keys. ``configurations_tried`` is the attempts total and
        ``configurations_digest`` is the sha256 of the canonical JSON of :meth:`configurations`.
        The stage must output the bytes of ``declaration_json`` and nothing else, not even a final
        newline: ``declaration_digest`` is their sha256. The labels, ``ledger_head`` and
        ``configurations`` sit beside the declaration because core refuses unknown keys in it.
        """
        configurations = self.configurations()
        if not configurations:
            raise ReplayRefused("no_attempts", "the ledger has no started run, so nothing to count")
        declaration = {
            "version": DECLARATION_VERSION,
            "kind": TRIAL_COUNT,
            "name": check_text(name, "name"),
            "rule_id": check_text(rule_id, "rule_id"),
            "stage_key": check_text(stage_key, "stage_key"),
            "configurations_tried": len(configurations),
            "configurations_digest": digest_of(configurations),
        }
        return labelled(
            {
                "declaration": declaration,
                "declaration_json": canonical_json(declaration),
                "declaration_digest": digest_of(declaration),
                "configurations": configurations,
                "ledger_head": self.head,
                "locked_plan_digest": self.locked_plan_digest,
            },
            self.data_label,
        )

    def summary(self) -> dict[str, Any]:
        return {
            "head": self.head,
            "entries": self.length,
            "locked_plan_digest": self.locked_plan_digest,
            "pinned_rules": sorted(self.pinned),
            "attempts": self.attempts(),
            "cut": sorted(self.cut),
            "runs": [
                {
                    "run_id": run.run_id,
                    "contestant": run.contestant,
                    "settings_digest": run.settings_digest,
                    "scored_days": len(run.scores),
                    "updates": run.updates,
                    "finished": run.finished,
                }
                for run in self.runs.values()
            ],
        }

    # -- writing -----------------------------------------------------------------------------

    def pin_rule(self, rule: Mapping[str, Any]) -> str:
        """Record a rule and its margins. ``rules.pin`` checks the rule first; use that."""
        digest = digest_of(rule)
        self._append("rule_pinned", {"rule": rule, "rule_digest": digest})
        return digest

    def start_run(
        self,
        *,
        contestant: str,
        settings: Mapping[str, Any],
        pairing: Mapping[str, str],
        weights_digest: str,
    ) -> str:
        run_id = f"run-{len(self.runs) + 1}"
        self._append(
            "run_started",
            {
                "run_id": run_id,
                "contestant": contestant,
                "settings": settings,
                "settings_digest": digest_of(settings),
                "pairing": pairing,
                "weights_digest": weights_digest,
            },
        )
        return run_id

    def predict(self, run_id: str, day: str, label_closes: str, prediction: Any) -> str:
        """Fingerprint a prediction. Only its digest is stored."""
        refuse_sealed_dates(prediction, "prediction")
        digest = digest_of(prediction)
        self._append(
            "predicted",
            {
                "run_id": run_id,
                "day": day,
                "label_closes": label_closes,
                "prediction_digest": digest,
                "weights_digest": self.run(run_id).weights_digest,
            },
        )
        return digest

    def mature(self, run_id: str, day: str, decision_day: str, outcome: Any) -> None:
        refuse_sealed_dates(outcome, "outcome")
        self._append(
            "matured",
            {
                "run_id": run_id,
                "day": day,
                "decision_day": decision_day,
                "outcome_digest": digest_of(outcome),
            },
        )

    def score(self, run_id: str, day: str, decision_day: str, scores: Mapping[str, float]) -> None:
        self._append(
            "scored",
            {"run_id": run_id, "day": day, "decision_day": decision_day, "scores": scores},
        )

    def update(
        self, run_id: str, day: str, *, weights_digest: str, sample_weights: Mapping[str, float]
    ) -> None:
        """Record a new weight version and the sample weights, one for each label used."""
        if not isinstance(sample_weights, Mapping) or not sample_weights:
            raise ReplayRefused("invalid_field", "sample_weights must map labels to weights")
        weights = {
            check_replay_day(label, "update label"): check_number(value, "sample weight", low=0.0)
            for label, value in sample_weights.items()
        }
        self._append(
            "updated",
            {
                "run_id": run_id,
                "day": day,
                "labels": sorted(weights),
                "sample_weights_digest": digest_of(weights),
                "weights_digest": weights_digest,
            },
        )

    def finish_run(self, run_id: str, *, book: Mapping[str, float] | None = None) -> str:
        """Close a run. ``book`` is the policy engine's ``turnover`` and ``max_drawdown`` (a
        positive size) for it. Returns the digest of the run's evidence."""
        run = self.run(run_id)
        # Finish a copy first: the digest covers the book as it will be stored.
        trial = RunState(**{**vars(run)})
        trial.finish(frozen_copy(book))
        self._append(
            "run_finished",
            {"run_id": run_id, "book": trial.book, "evidence_digest": trial.evidence_digest},
        )
        return trial.evidence_digest

    def record_cut(self, contestant: str, verdict_digest: str) -> None:
        if contestant not in self.cut:
            self._append(
                "contestant_cut", {"contestant": contestant, "verdict_digest": verdict_digest}
            )

    def record_evaluation(self, body: Mapping[str, Any]) -> None:
        self._append("evaluated", body)
