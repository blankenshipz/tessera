"""Point-in-time availability for campaign inputs (ADR 0192, ADR 0199).

``available_at`` is the earliest UTC instant the bytes or a named feature could
have been known. It is optional and omitted from dumps when absent so existing
declarations keep their shape and digest. Admission (submit, approve, delegated
approve, standing start) refuses a campaign whose ``as_of`` is earlier than a
dataset snapshot input's ``available_at`` (``check_spec_availability``).
A stage bound to a walk-forward fold lock is also bounded by the fold's training
end, with no exemption for a holdout input: the plan-pinned sealed holdout
snapshot is governed by ``campaign_holdout``, not by this module.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import StringConstraints

from .store import Conflict

AVAILABLE_AT_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"
AvailableAt = Annotated[str, StringConstraints(pattern=AVAILABLE_AT_PATTERN)]


def parse_available_at(value: str | None) -> datetime | None:
    """The UTC instant of an ``available_at`` text, or None when absent."""
    if value is None:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise ValueError("available_at must be a real UTC time like 2026-12-01T09:00:00Z") from None


def check_available_at(
    available_at: str | None,
    as_of: str,
    *,
    name: str = "feature",
) -> None:
    """Refuse a feature or snapshot used before it was available."""
    instant = parse_available_at(available_at)
    cutoff = parse_available_at(as_of)
    if cutoff is None:
        raise ValueError("as_of must be a real UTC time like 2026-12-01T09:00:00Z")
    if instant is not None and instant > cutoff:
        raise ValueError(f"{name} used before it was available")


def check_features_available(features: Iterable[Any], as_of: str) -> None:
    """Refuse any feature or declaration used before its ``available_at``.

    Each item is a ``(name, available_at)`` pair, a mapping, or an object with
    optional ``available_at`` and ``name`` attributes. Items with no
    ``available_at`` are allowed (unknown is not treated as a future time).
    """
    for item in features:
        name, available_at = _feature_available_at(item)
        check_available_at(available_at, as_of, name=name)


def _feature_available_at(item: Any) -> tuple[str, str | None]:
    if isinstance(item, tuple) and len(item) == 2:
        name, available_at = item
        return (str(name), available_at)
    if isinstance(item, Mapping):
        raw_name = item.get("name") or item.get("id") or "feature"
        return (str(raw_name), item.get("available_at"))
    raw_name = getattr(item, "name", None) or getattr(item, "id", None) or "feature"
    return (str(raw_name), getattr(item, "available_at", None))


# -- admission: the as-of check on a campaign's dataset snapshot inputs (ADR 0192) ---------

INPUT_NOT_YET_AVAILABLE = "input_not_yet_available"
AS_OF_REQUIRED = "as_of_required"
AVAILABLE_AT_REQUIRED = "available_at_required"
LOOKAHEAD_CHECK = "lookahead_reidentification"


class AvailabilityRefused(Conflict, ValueError):  # noqa: N818 - matches Conflict naming
    """A spec uses an input before its ``available_at`` (409 at the API).

    ``code`` is stable; the message names the input."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


DATED_ROWS_INVALID = "dated_rows_invalid"
# L-1: a declared ``available_at`` that is not a real UTC time (not "not yet available").
AVAILABLE_AT_INVALID = "available_at_invalid"
# H-1: strict mode refuses an input kind whose availability it cannot derive.
INPUT_KIND_REFUSED = "input_kind_refused"
# H-1: a prior campaign's output whose source spec declares no (or a later) point in time.
INPUT_LINEAGE_UNDECLARED = "input_lineage_undeclared"
# H-2: the campaign reasons past the start of its bound plan's test window.
AS_OF_AFTER_PLAN_TEST_START = "as_of_after_plan_test_start"
PLAN_UNRESOLVABLE = "plan_unresolvable"
# H-2: an input of a walk-forward fold stage was available after the fold's training end.
AS_OF_AFTER_FOLD_TRAIN_END = "as_of_after_fold_train_end"
# A declared test-window input of a fold stage was available after the fold's test end, or the
# fold's test end cannot be read.
AS_OF_AFTER_FOLD_TEST_END = "as_of_after_fold_test_end"
# A stage that declares test inputs feeds, through stage inputs, a different single-lock stage.
TEST_INPUT_FEEDS_FOLD = "test_input_feeds_fold"
# A strict campaign whose module declares a split policy reasons past the sealed window's start.
AS_OF_AFTER_SEALED_WINDOW_START = "as_of_after_sealed_window_start"
# In such a campaign, a stage with no fold bound holds an input available after the first test day.
INPUT_AFTER_PLAN_TEST_START = "input_after_plan_test_start"
# A test input offered under a plan's test-input tail is a dated-rows cut whose snapshot holds
# another file besides dated-rows.json and dated-rows.jsonl; that file has no event bound.
TEST_INPUT_SNAPSHOT_NOT_BARE_CUT = "test_input_snapshot_not_bare_cut"

MAX_LINEAGE_DEPTH = 16


def snapshot_available_at(connection, snapshot_id: str) -> str | None:
    """The retained dataset snapshot's ``available_at``, or None when it declares none.

    A ``dataset-manifest.json`` gives one declared instant for the whole snapshot (ADR
    0192). A dated-rows snapshot (``dated-rows.json`` plus ``dated-rows.jsonl``, ADR 0199)
    carries per-row ``known_at`` times; its availability is re-derived from the rows: a cut
    is available at its ``as_of`` (and is refused if any row is known later), and a full
    log export at the latest time any row reveals. When both are present the later instant
    wins. A snapshot with neither file is unchanged: None. A declared value that is not a
    real UTC time refuses with ``available_at_invalid`` (L-1). Dated-rows files must be inline
    snapshot files: a snapshot that lists them but stores either one chunked, or lists only
    one of them, refuses with ``dated_rows_invalid`` in every mode (L-2), unless
    ``dated_rows_segments`` answers for the manifest (a segmented cut)."""
    import json

    from . import dated_rows_segments
    from .cut_manifest_reader import CutManifestUnreadable
    from .dated_rows import CUT_MANIFEST, CUT_ROWS, DatedRowError, cut_available_at

    rows = dict(
        connection.execute(
            "SELECT relative_path, content FROM snapshot_files WHERE snapshot_id=? AND "
            "relative_path IN ('dataset-manifest.json', ?, ?)",
            (snapshot_id, CUT_MANIFEST, CUT_ROWS),
        ).fetchall()
    )
    try:
        manifest = _verified_cut_manifest(connection, snapshot_id)
    except CutManifestUnreadable as failure:
        raise AvailabilityRefused(DATED_ROWS_INVALID, str(failure)) from None
    segmented = (
        None
        if manifest is None
        else dated_rows_segments.available_at(connection, snapshot_id, manifest)
    )
    listed = _listed_dated_rows_files(connection, snapshot_id)
    if segmented is None and listed - set(rows):
        # L-2: dated-rows files must be inline. A chunked (over 16 MiB) or partial dated-rows
        # snapshot is refused in every mode rather than read as undeclared.
        raise AvailabilityRefused(
            DATED_ROWS_INVALID,
            f"snapshot {snapshot_id!r}: dated-rows files must be stored inline; cut smaller",
        )
    found: list[str] = []
    raw = rows.get("dataset-manifest.json")
    if raw is not None:
        try:
            value = json.loads(raw if isinstance(raw, str) else bytes(raw))
        except (TypeError, ValueError):
            value = None
        if isinstance(value, dict) and value.get("available_at") is not None:
            found.append(_valid(value["available_at"], snapshot_id))
    if segmented is not None:
        found.append(_valid(segmented, snapshot_id))
    elif CUT_MANIFEST in rows:
        rows_bytes = rows.get(CUT_ROWS)
        try:
            derived = cut_available_at(
                _as_bytes(rows[CUT_MANIFEST]),
                None if rows_bytes is None else _as_bytes(rows_bytes),
            )
        except DatedRowError as failure:
            raise AvailabilityRefused(
                DATED_ROWS_INVALID, f"snapshot {snapshot_id!r}: {failure}"
            ) from None
        if derived is not None:
            found.append(_valid(derived, snapshot_id))
    if not found:
        return None
    return max(found, key=parse_available_at)


def _verified_cut_manifest(connection, snapshot_id: str) -> bytes | None:
    """The snapshot's cut manifest through the shared reader, or None when it holds none or its
    inventory cannot say what the file must be; the callers' v1 rules then decide alone, as
    before the reader existed. A stored file that does not match its inventory raises."""
    from .cut_manifest_reader import CutManifestUnreadable, read_cut_manifest

    try:
        return read_cut_manifest(connection, snapshot_id)
    except CutManifestUnreadable as failure:
        if failure.inventory:
            return None
        raise


def _listed_dated_rows_files(connection, snapshot_id: str) -> set[str]:
    """Dated-rows paths the snapshot's manifest lists, inline or chunked."""
    import json

    from .dated_rows import CUT_MANIFEST, CUT_ROWS

    try:
        row = connection.execute(
            "SELECT manifest_json FROM source_snapshots WHERE id=?", (snapshot_id,)
        ).fetchone()
    except sqlite3.OperationalError:
        return set()
    if row is None:
        return set()
    try:
        entries = json.loads(row[0]).get("entries", [])
    except (TypeError, ValueError, AttributeError):
        return set()
    paths = {entry.get("relative_path") for entry in entries if isinstance(entry, Mapping)}
    return paths & {CUT_MANIFEST, CUT_ROWS}


def _snapshot_paths(connection, snapshot_id: str) -> set[str] | None:
    """Every path the snapshot holds: its ``snapshot_files`` rows and its manifest's entries
    (chunked files live only in the manifest). None when the manifest cannot be read (no
    ``source_snapshots`` table or row, no ``entries`` list, or an entry without a string
    path), so a caller comparing against an exact set refuses. A real store never takes that
    path: both tables are created together, ``snapshot_files`` references the snapshot row,
    and every stored manifest carries ``entries``."""
    import json

    paths = {
        row[0]
        for row in connection.execute(
            "SELECT relative_path FROM snapshot_files WHERE snapshot_id=?", (snapshot_id,)
        )
    }
    try:
        row = connection.execute(
            "SELECT manifest_json FROM source_snapshots WHERE id=?", (snapshot_id,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    try:
        entries = json.loads(row[0])["entries"]
    except (TypeError, ValueError, KeyError):
        return None
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("relative_path"), str):
            return None
        paths.add(entry["relative_path"])
    return paths


def _valid(value: Any, snapshot_id: str) -> str:
    if isinstance(value, str):
        try:
            parse_available_at(value)
            return value
        except ValueError:
            pass
    raise AvailabilityRefused(
        AVAILABLE_AT_INVALID,
        f"snapshot {snapshot_id!r} declares an available_at that is not a real UTC time",
    )


def _as_bytes(raw: Any) -> bytes:
    return raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)


def _instant(text: str) -> datetime:
    parsed = parse_available_at(text)
    assert parsed is not None
    return parsed


def check_spec_availability(connection, spec: Any, required_checks: Iterable[str] = ()) -> None:
    """Refuse a spec that uses an input before it was available.

    With an ``as_of`` on the spec, every input whose availability is known and later than
    ``as_of`` is refused: a snapshot by its declaration or dated rows, a prior campaign's
    output (``artifact``) by its source spec's ``as_of``.

    A pinned module that requires ``lookahead_reidentification`` narrows this (strict):

    * the spec must carry ``as_of``;
    * every snapshot input must declare ``available_at``;
    * every ``artifact`` input's source campaign must declare an ``as_of`` no later than this
      one, and its own inputs must pass the strict check, recursively through lineage (H-1);
    * ``public_artifact``, an unresolved ``receipt_output`` and any unknown kind are refused,
      since nothing declares when their bytes were knowable (H-1);
    * when the module's instance config binds a locked plan (``experiment_ref``) and the module
      declares a split policy, ``as_of`` must not be after the first day of the policy's sealed
      window (``as_of_after_sealed_window_start``); with no declared split policy, ``as_of``
      must not be after the plan's first test day (``as_of_after_plan_test_start``) (H-2).

    Each input is capped by its stage (change plan, 12.1); an input available after its cap is
    refused:

    1. a fold stage (one ``split_lock_id``), an input not in ``test_inputs``: the fold's
       training end (``as_of_after_fold_train_end``);
    2. a fold stage, an input in ``test_inputs``: the fold's test end, read from the stored
       lock (``as_of_after_fold_test_end``);
    3. a stage feeding a fold or lock-set stage through stage inputs, every input: the earliest
       bound of the stages it feeds (``as_of_after_fold_train_end``, or the test-end code when
       the bound is a lock set's; a single-lock stage keeps its own training end rather than
       a lock set's bound, and so do the stages upstream of it);
    4. a lock-set stage (``split_lock_ids``), every non-stage input: the first test day, the
       earlier of the plan's and its locks' earliest test key (``as_of_after_fold_test_end``);
       an aggregating stage reads fold outputs, not raw test-period rows (review F2-M1);
    5. any other stage, in a strict campaign whose module declares a split policy, every
       non-stage input: the plan's first test day (``input_after_plan_test_start``).

    A stage that declares ``test_inputs`` must not feed, through any chain of stage inputs,
    another single-lock stage (``test_input_feeds_fold``); it may feed a lock-set stage or a
    stage with no lock. There is no date exemption: the plan-pinned sealed holdout snapshot is
    governed by ``campaign_holdout``. Without ``as_of`` and without such a module, nothing
    changes. Availability here is declared by uploads and
    specs, not proven by a control-plane-held log.

    Two seams: ``holdout_admission`` may exempt a planned holdout spec from the sealed-window
    ceiling and rule 5 only, and ``data_contract_checks`` runs last.

    Before any of it, with or without ``as_of``, a spec whose module's locked plan sets a term
    core does not enforce yet is refused (``plan_enforcement``)."""
    from . import data_contract_checks, holdout_admission
    from .plan_enforcement import plan_enforcement_problem

    unenforced = plan_enforcement_problem(connection, getattr(spec, "module_id", None))
    if unenforced is not None:
        raise AvailabilityRefused(*unenforced)
    as_of = getattr(spec, "as_of", None)
    strict = LOOKAHEAD_CHECK in set(required_checks)
    if as_of is None:
        if strict:
            raise AvailabilityRefused(AS_OF_REQUIRED, "the pinned module requires as_of")
        return
    exempt = strict and holdout_admission.exemption_applies(connection, spec)
    unbound_cap, sealed_start = (
        _check_plan_window(connection, spec, as_of, exempt=exempt) if strict else (None, None)
    )
    _check_inputs(
        connection,
        spec,
        as_of,
        strict=strict,
        seen=set(),
        depth=0,
        unbound_cap=unbound_cap,
        sealed_start=sealed_start,
    )
    data_contract_checks.check_spec(connection, spec)


def _check_inputs(
    connection,
    spec: Any,
    as_of: str,
    *,
    strict: bool,
    seen: set,
    depth: int,
    unbound_cap: str | None = None,
    sealed_start: str | None = None,
):
    from .campaign_models import (
        ArtifactSource,
        PublicArtifactSource,
        ReceiptOutputSource,
        SnapshotSource,
        StageOutputSource,
        StageSource,
    )

    stages = tuple(getattr(spec, "stages", ()))
    _check_test_input_feeds(stages)
    bounds = _fold_bounds(connection, stages, unbound_cap)
    for stage in stages:
        fold_end = bounds.get(stage.key)
        gate = getattr(stage, "gate_evidence", None)
        test_inputs = set(getattr(gate, "test_inputs", None) or ())
        for item in getattr(stage, "inputs", ()) or ():
            name = getattr(item, "name", "?")
            if isinstance(item, StageOutputSource | StageSource):
                continue  # derived inside this campaign from inputs checked here
            if isinstance(item, SnapshotSource):
                available_at = snapshot_available_at(connection, item.snapshot_id)
                if available_at is None and strict:
                    raise AvailabilityRefused(
                        AVAILABLE_AT_REQUIRED, f"input {name!r} declares no available_at"
                    )
            elif isinstance(item, ArtifactSource):
                available_at = _artifact_as_of(
                    connection, item, as_of, strict=strict, seen=seen, depth=depth
                )
            elif isinstance(item, PublicArtifactSource | ReceiptOutputSource):
                if strict:
                    raise AvailabilityRefused(
                        INPUT_KIND_REFUSED,
                        f"input {name!r} ({item.kind}) declares no point in time; a module "
                        "requiring lookahead_reidentification refuses it",
                    )
                continue
            else:
                if strict:
                    raise AvailabilityRefused(
                        INPUT_KIND_REFUSED, f"input {name!r} has an unknown kind"
                    )
                continue
            if available_at is None:
                continue
            if _instant(available_at) > _instant(as_of):
                raise AvailabilityRefused(
                    INPUT_NOT_YET_AVAILABLE,
                    f"input {name!r} is available at {available_at}, after as_of {as_of}",
                )
            # Only a plan declaring a test-input tail lets as_of pass the sealed window start
            # (_check_plan_window); an input available after it must then be an admitted
            # event-bounded test input, everything else is refused as before.
            past_sealed = sealed_start is not None and _instant(available_at) > _instant(
                f"{sealed_start}T00:00:00Z"
            )
            if past_sealed and name not in test_inputs:
                raise _after_sealed_start(stage.key, name, available_at, sealed_start)
            if name in test_inputs:
                # A declared test input is capped by its own fold's test end, read from the
                # stored lock, not by the training end (12.1, row 2).
                window = _lock_window(connection, gate.split_lock_id, stage.key)
                if window is None:
                    raise AvailabilityRefused(
                        AS_OF_AFTER_FOLD_TEST_END,
                        f"stage {stage.key!r} declares test input {name!r}, but the stage's "
                        "lock is not a policy fold",
                    )
                test_end = window[1]
                admitted = _instant(available_at) > test_end[0] and _tail_admits(
                    connection,
                    spec,
                    item,
                    gate.split_lock_id,
                    stage.key,
                    _instant(available_at),
                    test_end[0],
                    sealed_start,
                )
                if past_sealed and not admitted:
                    raise _after_sealed_start(stage.key, name, available_at, sealed_start)
                if _instant(available_at) > test_end[0] and not admitted:
                    raise AvailabilityRefused(
                        AS_OF_AFTER_FOLD_TEST_END,
                        f"stage {stage.key!r} test input {name!r} is available at "
                        f"{available_at}, after the fold's test end {test_end[1]}",
                    )
                continue
            if fold_end is not None and _instant(available_at) > fold_end[0]:
                feeds = (
                    f" (it feeds gate stage {fold_end[2]!r})" if fold_end[2] != stage.key else ""
                )
                if fold_end[3] == "test":
                    raise AvailabilityRefused(
                        AS_OF_AFTER_FOLD_TEST_END,
                        f"stage {stage.key!r}{feeds} input {name!r} is available at "
                        f"{available_at}, after the first test day {fold_end[1]} of its lock "
                        "set; an aggregating stage reads fold outputs, not raw test rows",
                    )
                raise AvailabilityRefused(
                    AS_OF_AFTER_FOLD_TRAIN_END,
                    f"stage {stage.key!r}{feeds} input {name!r} is available at "
                    f"{available_at}, after the fold's training end {fold_end[1]}",
                )
            if (
                fold_end is None
                and unbound_cap is not None
                and _instant(available_at) > _instant(f"{unbound_cap}T00:00:00Z")
            ):
                # 12.1, row 5: a stage with no fold bound may not hold test-year rows.
                raise AvailabilityRefused(
                    INPUT_AFTER_PLAN_TEST_START,
                    f"stage {stage.key!r} has no fold lock; input {name!r} is available at "
                    f"{available_at}, after the plan's first test day {unbound_cap}",
                )


def _after_sealed_start(
    stage_key: str, name: str, available_at: str, sealed_start: str
) -> AvailabilityRefused:
    return AvailabilityRefused(
        AS_OF_AFTER_SEALED_WINDOW_START,
        f"stage {stage_key!r} input {name!r} is available at {available_at}, after the sealed "
        f"window's first day {sealed_start}; only an admitted event-bounded test input may be",
    )


def _plan_declared_tail(connection, spec: Any) -> tuple[int, int] | None:
    """``(tail_days, label_horizon_sessions)`` the spec's module plan declares, read directly
    from the module's ``split_policy`` hook (not from any caller-built split lock), or None.

    Fail closed: no module, no hook, no enabled config, a hook that raises or a malformed
    tail all give None, so no lock's tail is honoured and no ceiling moves."""
    from .fold_input_tail import declared_plan_tail
    from .research_experiments import locked_experiment_extension
    from .research_module_state import enabled_rows
    from .research_modules import get_module

    module_id = getattr(spec, "module_id", None)
    if module_id is None:
        return None
    try:
        hook = getattr(get_module(module_id).target, "split_policy", None)
        config = next(
            (
                row["config"]
                for row in enabled_rows(connection)
                if row["module_id"] == module_id and row["enabled"]
            ),
            None,
        )
        if not callable(hook) or config is None:
            return None

        def resolve(experiment_id: str, content_digest: str, namespace: str) -> dict:
            return locked_experiment_extension(connection, experiment_id, content_digest, namespace)

        policy = hook(config, resolve=resolve)
        if not isinstance(policy, Mapping) or policy.get("kind") != "purged_walk_forward":
            return None
        return declared_plan_tail(policy)
    except Exception:  # noqa: BLE001 - a plan that cannot be read declares no tail
        return None


def _tail_admits(
    connection,
    spec: Any,
    item: Any,
    lock_id: str,
    stage_key: str,
    available_at: datetime,
    test_end: datetime,
    sealed_start: str | None,
) -> bool:
    """Whether a test input available after its fold's test end is admitted under the plan's
    test-input tail (docs/decisions/0348-event-bounded-cuts-and-test-input-tail.md).

    False (today's refusal) when the lock declares no tail, the module's plan does not declare
    the same tail (a lock alone cannot grant one), or the input is not an event-bounded
    dated-rows cut. A cut declaring an event bound whose snapshot holds any other file
    refuses with ``test_input_snapshot_not_bare_cut``; an unbounded cut keeps today's
    refusal whatever else its snapshot holds. A tail above ``MAX_TAIL_DAYS``, or a lock tail,
    bound, lock or snapshot file list that cannot be read refuses with
    ``as_of_after_fold_test_end``; a bound reaching the sealed window refuses with
    ``as_of_after_sealed_window_start``."""
    from . import dated_rows_segments
    from .campaign_models import SnapshotSource
    from .cut_manifest_reader import CutManifestUnreadable
    from .dated_rows import CUT_MANIFEST, CUT_ROWS, DatedRowError, cut_event_coverage
    from .fold_input_tail import MAX_TAIL_DAYS, label_limit, policy_tail_days, tail_refusal

    name = getattr(item, "name", "?")
    partitions = _lock_partitions(connection, lock_id, stage_key)
    record = dict(entry.partition("=")[::2] for entry in _partition_keys(partitions.get("policy")))
    try:
        tail = policy_tail_days(record)
    except ValueError as error:
        raise AvailabilityRefused(
            AS_OF_AFTER_FOLD_TEST_END, f"stage {stage_key!r}: {error}"
        ) from None
    if tail is None or record.get("kind") != "purged_walk_forward":
        return False
    if not isinstance(item, SnapshotSource):
        return False
    plan = _plan_declared_tail(connection, spec)
    if plan is None or plan[0] != tail:
        return False  # the plan declares no tail, or a different one: the lock's is ignored
    if tail > MAX_TAIL_DAYS:
        raise AvailabilityRefused(
            AS_OF_AFTER_FOLD_TEST_END,
            f"stage {stage_key!r}: the declared tail {tail} exceeds {MAX_TAIL_DAYS} days",
        )
    paths = _snapshot_paths(connection, item.snapshot_id)
    if paths is None:
        raise AvailabilityRefused(
            AS_OF_AFTER_FOLD_TEST_END,
            f"stage {stage_key!r} test input {name!r}: the snapshot's file list cannot be read",
        )
    if CUT_MANIFEST not in paths:
        return False  # not a dated-rows cut: today's refusal
    try:
        manifest = _verified_cut_manifest(connection, item.snapshot_id)
        segmented = (
            None
            if manifest is None
            else dated_rows_segments.bare_cut_paths(connection, item.snapshot_id, manifest)
        )
        cut = {CUT_MANIFEST, CUT_ROWS} if segmented is None else set(segmented)
        if not paths >= cut:
            return False
        if manifest is None:
            # The inventory lists the file without pinning it: the inline row, as before.
            row = connection.execute(
                "SELECT content FROM snapshot_files WHERE snapshot_id=? AND relative_path=?",
                (item.snapshot_id, CUT_MANIFEST),
            ).fetchone()
            if row is None:
                return False
            manifest = _as_bytes(row[0])
        claim = cut_event_coverage(manifest)
    except (CutManifestUnreadable, DatedRowError) as error:
        raise AvailabilityRefused(
            AS_OF_AFTER_FOLD_TEST_END, f"stage {stage_key!r} test input {name!r}: {error}"
        ) from None
    if claim is None:
        return False  # no event bound, whatever else the snapshot holds: today's refusal
    if paths != cut:
        extra = sorted(paths - cut)
        raise AvailabilityRefused(
            TEST_INPUT_SNAPSHOT_NOT_BARE_CUT,
            f"stage {stage_key!r} test input {name!r} holds {extra[0]!r}: an event-bounded test "
            f"input's snapshot holds only {CUT_MANIFEST} and {CUT_ROWS}; any other file has no "
            "event bound",
        )
    try:
        limit = label_limit(
            _partition_keys(partitions.get("test")),
            _partition_keys(partitions.get("embargo")),
            # The plan's horizon bounds the label limit; a lock may only purge more.
            min(int(record["label_horizon"]), plan[1]),
        )
        refusal = tail_refusal(
            available_at=available_at,
            test_end=test_end,
            tail_days=tail,
            event_bound=claim[0],
            limit=limit,
            sealed_start=sealed_start,
        )
    except (KeyError, ValueError) as error:
        raise AvailabilityRefused(
            AS_OF_AFTER_FOLD_TEST_END, f"stage {stage_key!r} test input {name!r}: {error}"
        ) from None
    if refusal is None:
        return True
    code = AS_OF_AFTER_SEALED_WINDOW_START if refusal[0] == "sealed" else AS_OF_AFTER_FOLD_TEST_END
    raise AvailabilityRefused(code, f"stage {stage_key!r} test input {name!r}: {refusal[1]}")


def _check_test_input_feeds(stages: tuple) -> None:
    """12.1 rule 2: a stage declaring ``test_inputs`` must not reach, as an upstream stage,
    a different stage that carries a single split lock. Otherwise one fold's test rows could
    enter another fold's training through an output. Reads no lock, so it holds whatever the
    lock is."""
    from .campaign_models import StageOutputSource, StageSource

    by_key = {stage.key: stage for stage in stages}
    for stage in stages:
        gate = getattr(stage, "gate_evidence", None)
        if gate is None or getattr(gate, "split_lock_id", None) is None:
            continue
        stack, seen = [stage.key], set()
        while stack:
            key = stack.pop()
            if key in seen or key not in by_key:
                continue
            seen.add(key)
            upstream = by_key[key]
            upstream_gate = getattr(upstream, "gate_evidence", None)
            if key != stage.key and getattr(upstream_gate, "test_inputs", None):
                raise AvailabilityRefused(
                    TEST_INPUT_FEEDS_FOLD,
                    f"stage {key!r} declares test inputs and feeds fold stage {stage.key!r}",
                )
            for item in getattr(upstream, "inputs", ()) or ():
                if isinstance(item, StageOutputSource | StageSource):
                    stack.append(item.stage)


def _fold_bounds(
    connection, stages: tuple, first_test_day: str | None = None
) -> dict[str, tuple[datetime, str, str, str]]:
    """Each stage's bound as ``(instant, text, origin stage key, kind)``: its own (a fold's
    training end, or a lock set's first test day), and the earliest of every bound stage it
    feeds, through any chain of stage inputs (review F-M2). A stage-output input is derived from
    its upstream stage's inputs, so those inputs are bound too. Nothing is exempt."""
    from .campaign_models import StageOutputSource, StageSource

    by_key = {stage.key: stage for stage in stages}
    bounds: dict[str, tuple[datetime, str, str, str]] = {}
    for stage in stages:
        own = _stage_bound(connection, stage, first_test_day)
        if own is None:
            continue
        origin = (own[0], own[1], stage.key, own[2])
        stack, seen = [stage.key], set()
        if stage.key not in bounds or origin[0] < bounds[stage.key][0]:
            bounds[stage.key] = origin
        while stack:
            key = stack.pop()
            if key in seen or key not in by_key:
                continue
            seen.add(key)
            for item in getattr(by_key[key], "inputs", ()) or ():
                if not isinstance(item, StageOutputSource | StageSource):
                    continue
                if item.stage not in by_key:
                    continue
                if origin[3] == "test" and _has_single_lock(by_key[item.stage]):
                    # A fold stage keeps its own training end; the lock set's first-test-day
                    # cap binds the stages with no lock between it and the aggregator only.
                    continue
                current = bounds.get(item.stage)
                if current is None or origin[0] < current[0]:
                    bounds[item.stage] = origin
                stack.append(item.stage)
    return bounds


def _has_single_lock(stage: Any) -> bool:
    evidence = getattr(stage, "gate_evidence", None)
    return evidence is not None and getattr(evidence, "split_lock_ids", None) is None


def _artifact_as_of(connection, item: Any, as_of: str, *, strict, seen, depth) -> str | None:
    """The source campaign's ``as_of`` for a prior-output input; strict re-checks its lineage."""
    from .campaign_models import parse_spec_json

    row = connection.execute(
        "SELECT spec_json FROM campaigns WHERE id=?", (item.campaign_id,)
    ).fetchone()
    source = None
    if row is not None:
        try:
            source = parse_spec_json(row[0])
        except ValueError:
            source = None
    source_as_of = getattr(source, "as_of", None)
    if source_as_of is None:
        if strict:
            raise AvailabilityRefused(
                INPUT_LINEAGE_UNDECLARED,
                f"input {item.name!r}: source campaign {item.campaign_id!r} declares no as_of",
            )
        return None
    if strict and item.campaign_id not in seen:
        if depth >= MAX_LINEAGE_DEPTH:
            raise AvailabilityRefused(
                INPUT_LINEAGE_UNDECLARED, f"input {item.name!r}: lineage is too deep to check"
            )
        seen.add(item.campaign_id)
        # A prior campaign's output is dated as a whole by its source as_of, which the
        # consuming stage's own cap checks; the source's stages are not capped again here.
        _check_inputs(
            connection,
            source,
            source_as_of,
            strict=True,
            seen=seen,
            depth=depth + 1,
            unbound_cap=None,
        )
    return source_as_of


def _stage_bound(
    connection, stage: Any, first_test_day: str | None = None
) -> tuple[datetime, str, str] | None:
    """A stage's own bound from its split lock(s), as ``(instant, text, kind)``.

    A single-lock stage: the fold's training end (kind ``"train"``); None when the stage binds
    no lock or its lock is not a policy fold. A stage bound to a lock set (``split_lock_ids``):
    the first test day, the earlier of the plan's (``first_test_day``, when known) and the
    earliest test key of its locks (kind ``"test"``; review F2-M1): an honest aggregator reads
    fold outputs through stage inputs, never raw test-period rows. Every lock in the set must be
    a policy fold, else the stage is refused. Day keys end at the next midnight UTC after the
    last key; timestamp keys at the last key. A bound lock that cannot be found is refused,
    not read as no bound (review R-11)."""
    evidence = getattr(stage, "gate_evidence", None)
    if evidence is None:
        return None
    if getattr(evidence, "split_lock_ids", None) is None:
        window = _lock_window(connection, evidence.split_lock_id, stage.key)
        if window is None:
            return None
        return (window[0][0], window[0][1], "train")
    starts = []
    if first_test_day is not None:
        starts.append(_instant(f"{first_test_day}T00:00:00Z"))
    for lock_id in evidence.lock_ids:
        window = _lock_window(connection, lock_id, stage.key, with_test_start=True)
        if window is None:
            raise AvailabilityRefused(
                AS_OF_AFTER_FOLD_TEST_END,
                f"stage {stage.key!r}: split lock {lock_id!r} in its lock set is not a policy fold",
            )
        starts.append(window[2])
    first = min(starts)
    return (first, first.strftime("%Y-%m-%dT%H:%M:%SZ"), "test")


_Window = tuple[tuple[datetime, str], tuple[datetime, str]]


def _lock_window(connection, lock_id: str, stage_key: str, *, with_test_start: bool = False) -> Any:
    """One split lock's fold window as ``((train_end, text), (test_end, text))``.

    None when the lock is not a policy fold. Day keys end at the next midnight UTC after the
    last key of the partition; timestamp keys at the last key. A lock that is not recorded is
    refused (``plan_unresolvable``); a fold with no readable training end or test end is
    refused rather than read as unbounded. With ``with_test_start`` the fold's first test
    instant (the first test key; a day key at its midnight UTC) is appended."""
    from datetime import timedelta

    partitions = _lock_partitions(connection, lock_id, stage_key)
    policy = _partition_keys(partitions.get("policy"))
    record = dict(entry.partition("=")[::2] for entry in policy)
    if record.get("kind") != "purged_walk_forward":
        return None
    train = sorted(_partition_keys(partitions.get("train")))
    last = train[-1] if train else record.get("test_start", "")
    try:
        if len(last) == 10:
            day = datetime.strptime(last, "%Y-%m-%d").replace(tzinfo=UTC)
            train_end = day + (timedelta(days=1) if train else timedelta(0))
        else:
            train_end = _instant(last)
    except (ValueError, AssertionError):
        raise AvailabilityRefused(
            AS_OF_AFTER_FOLD_TRAIN_END, f"stage {stage_key!r}: the fold has no readable train end"
        ) from None
    test = sorted(_partition_keys(partitions.get("test")))
    try:
        if not test:
            raise ValueError("no test keys")
        if len(test[-1]) == 10:
            test_end = datetime.strptime(test[-1], "%Y-%m-%d").replace(tzinfo=UTC)
            test_end += timedelta(days=1)
        else:
            test_end = _instant(test[-1])
    except (ValueError, AssertionError):
        raise AvailabilityRefused(
            AS_OF_AFTER_FOLD_TEST_END, f"stage {stage_key!r}: the fold has no readable test end"
        ) from None
    window: _Window = (
        (train_end, train_end.strftime("%Y-%m-%dT%H:%M:%SZ")),
        (test_end, test_end.strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    if not with_test_start:
        return window
    try:
        if len(test[0]) == 10:
            test_start = datetime.strptime(test[0], "%Y-%m-%d").replace(tzinfo=UTC)
        else:
            test_start = _instant(test[0])
    except (ValueError, AssertionError):
        raise AvailabilityRefused(
            AS_OF_AFTER_FOLD_TEST_END,
            f"stage {stage_key!r}: the fold has no readable test start",
        ) from None
    return (*window, test_start)


def _lock_partitions(connection, lock_id: str, stage_key: str) -> Any:
    """A recorded split lock's partitions (name to keys); an unrecorded lock is refused."""
    import json

    try:
        row = connection.execute(
            "SELECT partitions_json FROM gate_split_locks WHERE id=?", (lock_id,)
        ).fetchone()
    except sqlite3.OperationalError:  # no gate-evidence tables: the lock cannot exist
        row = None
    if row is None:
        raise AvailabilityRefused(
            PLAN_UNRESOLVABLE,
            f"stage {stage_key!r}: split lock {lock_id!r} is not recorded",
        )
    partitions = json.loads(row[0])
    if not isinstance(partitions, Mapping):
        # The platform stores a summary list in ``partitions_json``; the member keys live in
        # ``gate_split_lock_members`` (one row per partition and key).
        grouped: dict[str, list[str]] = {}
        for partition, member_key in connection.execute(
            "SELECT partition, member_key FROM gate_split_lock_members WHERE lock_id=?",
            (lock_id,),
        ):
            grouped.setdefault(partition, []).append(member_key)
        partitions = grouped
    return partitions


def _partition_keys(value: Any) -> list[str]:
    if isinstance(value, Mapping):
        value = value.get("keys", ())
    return [key for key in value or () if isinstance(key, str)]


def _bound_plan_test_days(connection, module_id: str) -> list[str] | None:
    """The test days (``dates.test_dates``) of the locked plan the module's instance config
    binds (``experiment_ref``), or None when the config binds no plan. A bound plan that
    cannot be read is refused (``plan_unresolvable``)."""
    import json

    from .research_experiments import check_experiment_binding
    from .research_module_state import get_state

    state = get_state(connection, module_id)
    config = (state or {}).get("config") or {}
    ref = config.get("experiment_ref") if isinstance(config, Mapping) else None
    if not isinstance(ref, str) or "@" not in ref:
        return None
    experiment_id, digest = ref.split("@", 1)
    try:
        version = check_experiment_binding(connection, experiment_id, digest)
        dates = json.loads(version["content_json"]).get("dates") or {}
    except (Conflict, ValueError, TypeError) as error:
        raise AvailabilityRefused(
            PLAN_UNRESOLVABLE, f"the module's bound plan cannot be read: {error}"
        ) from None
    return [str(day) for day in dates.get("test_dates") or []]


def _first_test_day(days: list[str], policy: Mapping) -> str:
    """The cap for stages with no fold bound: the earliest of the plan's test days and
    January 1 of the policy's first test year."""
    return min([*days, f"{min(policy['test_years']):04d}-01-01"])


def plan_first_test_day(connection, module_id: str) -> str:
    """The plan's first test day (``YYYY-MM-DD``): the cap ``_check_plan_window`` returns for
    stages with no fold bound. Fails closed with ``plan_unresolvable`` when no plan is bound,
    the plan cannot be read or the module declares no split policy (ADR 0342)."""
    days = _bound_plan_test_days(connection, module_id)
    if days is None:
        raise AvailabilityRefused(
            PLAN_UNRESOLVABLE, f"module {module_id!r} binds no locked plan (experiment_ref)"
        )
    policy = _declared_policy(connection, module_id, gated=True)
    if policy is None:
        raise AvailabilityRefused(
            PLAN_UNRESOLVABLE, f"module {module_id!r} declares no split policy"
        )
    return _first_test_day(days, policy)


def _check_plan_window(
    connection, spec: Any, as_of: str, *, exempt: bool = False
) -> tuple[str | None, str | None]:
    """H-2: a locked plan bound through the module's instance config bounds ``as_of``.

    With a declared split policy, ``as_of`` may reach the first day of its sealed window (plus
    the test-input tail the plan itself declares, if any), and the plan's first
    test day (``YYYY-MM-DD``) is returned as the cap for stages with no fold
    bound, with the sealed window's first day. Without one, ``as_of`` may not pass the first
    test day and ``(None, None)`` is returned (no cap). An ``exempt`` spec
    (``holdout_admission``) needs a readable policy but gets neither the ceiling nor the cap."""
    module_id = getattr(spec, "module_id", None)
    if module_id is None:
        return None, None
    days = _bound_plan_test_days(connection, module_id)
    if days is None:
        return None, None
    gated = any(getattr(stage, "gate_evidence", None) for stage in getattr(spec, "stages", ()))
    policy = _declared_policy(connection, module_id, gated=gated)
    if policy is not None:
        first_day = _first_test_day(days, policy)
        sealed = _sealed_window_start(policy)
        if exempt:
            return None, None
        if _instant(as_of) > _instant(f"{sealed}T00:00:00Z") and not _within_tail(
            connection, spec, as_of, sealed
        ):
            raise AvailabilityRefused(
                AS_OF_AFTER_SEALED_WINDOW_START,
                f"as_of {as_of} is after the sealed window's first day {sealed}",
            )
        return first_day, sealed
    if not days:
        return None, None
    first_day = min(days)
    if _instant(as_of) > _instant(f"{first_day}T00:00:00Z"):
        raise AvailabilityRefused(
            AS_OF_AFTER_PLAN_TEST_START,
            f"as_of {as_of} is after the bound plan's first test day {first_day}",
        )
    return None, None


def _within_tail(connection, spec: Any, as_of: str, sealed: str) -> bool:
    """Whether ``as_of`` is within sealed start + the test-input tail the module's plan
    declares (docs/decisions/0348-event-bounded-cuts-and-test-input-tail.md); False with no
    declared tail or one above ``MAX_TAIL_DAYS``. Reads no split lock."""
    from datetime import timedelta

    from .fold_input_tail import MAX_TAIL_DAYS

    plan = _plan_declared_tail(connection, spec)
    if plan is None or plan[0] > MAX_TAIL_DAYS:
        return False
    tail = plan[0]
    return _instant(as_of) <= _instant(f"{sealed}T00:00:00Z") + timedelta(days=tail)


def _sealed_window_start(policy: Mapping) -> str:
    """The first day of the declared sealed window; a policy without one fails closed."""
    try:
        first = policy["holdout_window"][0]
        datetime.strptime(first, "%Y-%m-%d")
    except Exception:  # noqa: BLE001 - an unreadable window leaves no ceiling; refuse
        raise AvailabilityRefused(
            PLAN_UNRESOLVABLE, "the module's declared split policy names no sealed window"
        ) from None
    return first


def _declared_policy(connection, module_id: str, *, gated: bool) -> dict | None:
    """The module's declared split policy (its ``split_policy`` hook, read through the
    locked plan), or None for a module that declares no split policy. A plan the
    hook cannot read is refused rather than skipped (review F-M2); so is a module that cannot
    be found when a stage carries ``gate_evidence`` (review R-10)."""
    from .research_modules import get_module
    from .research_split_checks import RequiredCheckRefused, declared_split_policy

    try:
        hook = getattr(get_module(module_id).target, "split_policy", None)
    except Exception as error:  # noqa: BLE001 - an unregistered module declares nothing
        if gated:
            raise AvailabilityRefused(
                PLAN_UNRESOLVABLE,
                f"module {module_id!r} of a gate stage cannot be resolved: {error!r}",
            ) from None
        return None
    if not callable(hook):
        return None
    try:
        policy = declared_split_policy(connection, module_id)
    except RequiredCheckRefused as error:
        raise AvailabilityRefused(
            PLAN_UNRESOLVABLE, f"the module's declared split policy cannot be read: {error}"
        ) from None
    return policy
