"""Public fold-cut builder: derive every cut of a walk-forward plan (ADR 0342).

Pure functions over plain data. The store reads the facts (the locked plan's split policy,
its test-input tail and first test day, the plan's pinned inputs and the stored split locks)
and passes them here; nothing in this module opens a connection or imports the app.

For each fold lock the builder derives a ``train`` and a ``test`` cut, and once per set a
``pre_test`` and a ``sealed`` cut, each with its ``as_of`` and ``event_bound`` computed from
the lock and the plan, never typed by hand:

* ``train``: ``as_of`` is the fold's training end (the next midnight UTC after the last
  train key), ``event_bound`` the last train key;
* ``test`` with no plan tail: ``as_of`` is the fold's test end, ``event_bound`` the last test
  key; with a plan tail of ``T`` days: ``as_of`` is test end + ``T`` days and ``event_bound``
  the fold's label limit (``fold_input_tail.label_limit``, the call admission makes), clamped
  to the last session before the sealed window;
* ``pre_test``: ``as_of`` is 00:00 UTC of the plan's first test day, ``event_bound`` the
  caller's ``pre_test_last`` session before it;
* ``sealed``: ``as_of`` is the caller's ``sealed_as_of``, rows between ``event_floor`` (the
  sealed start) and ``event_bound`` (the sealed end).

``plan_digest`` binds the facts the cuts derive from and the cuts themselves, not the plan's
content digest, so a re-lock that only adds the sealed snapshot pin keeps it (ADR 0342).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any

from .fold_input_tail import label_limit, policy_tail_days

PLAN_VERSION = "tessera-fold-cut-plan-v1"
ROLES = ("train", "test", "pre_test", "sealed")
DEFAULT_ROLES = ("train", "test", "sealed")

FOLD_CUT_LOCK_NOT_POLICY_FOLD = "fold_cut_lock_not_policy_fold"
FOLD_CUT_SESSIONS_MISMATCH = "fold_cut_sessions_mismatch"
FOLD_CUT_SESSIONS_UNPINNED = "fold_cut_sessions_unpinned"
FOLD_CUT_REACHES_SEALED_WINDOW = "fold_cut_reaches_sealed_window"
FOLD_CUT_SEALED_INCOMPLETE = "fold_cut_sealed_incomplete"
FOLD_CUT_PRE_TEST_REACHES_TEST = "fold_cut_pre_test_reaches_test"
FOLD_CUT_LAST_KEY_MISSING = "fold_cut_last_key_missing"  # a read check, not an HTTP code
FOLD_CUT_MANIFEST_MISMATCH = "fold_cut_manifest_mismatch"
FOLD_CUT_AVAILABILITY_MISMATCH = "fold_cut_availability_mismatch"

_FOLD_PARTITIONS = ("train", "test", "embargo", "purged")


class FoldCutRefused(ValueError):  # noqa: N818 - a refusal carrying a stable code
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def sessions_canonical_bytes(sessions: Sequence[str]) -> bytes:
    """The canonical sessions file: a compact JSON array of days plus one newline. The
    delivered sessions file must be exactly these bytes for its plan pin to match."""
    return (json.dumps(list(sessions), separators=(",", ":")) + "\n").encode("ascii")


def sessions_sha256(sessions: Sequence[str]) -> str:
    return hashlib.sha256(sessions_canonical_bytes(sessions)).hexdigest()


def plan_digest_of(payload: Mapping[str, Any]) -> str:
    """``store.canonical_digest`` (same encoding), kept here so this module stays pure."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def next_midnight(day: str) -> str:
    return (date.fromisoformat(day) + timedelta(days=1)).isoformat() + "T00:00:00Z"


def _shift(instant: str, days: int) -> str:
    moment = datetime.strptime(instant, "%Y-%m-%dT%H:%M:%SZ") + timedelta(days=days)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def ordered_roles(roles: Sequence[str] | None) -> list[str]:
    chosen = set(DEFAULT_ROLES if roles is None else roles)
    return [role for role in ROLES if role in chosen]


def check_pin(sessions: Sequence[str], sessions_pin: str, pinned: Mapping[str, str]) -> str:
    """The sessions digest, if the plan pins exactly it under ``sessions_pin``."""
    digest = sessions_sha256(sessions)
    if sessions_pin not in pinned:
        raise FoldCutRefused(
            FOLD_CUT_SESSIONS_UNPINNED, f"the plan pins no input named {sessions_pin!r}"
        )
    if pinned[sessions_pin] != digest:
        raise FoldCutRefused(
            FOLD_CUT_SESSIONS_UNPINNED,
            f"the sessions digest {digest} is not the plan's pin {sessions_pin!r}",
        )
    return digest


def check_lock_tail(lock_id: str, record: Mapping[str, str], plan_tail: int | None) -> None:
    """A lock's declared tail must equal the plan's (both absent, or the same days)."""
    try:
        tail = policy_tail_days(record)
    except ValueError as error:
        raise FoldCutRefused(
            FOLD_CUT_LOCK_NOT_POLICY_FOLD, f"split lock {lock_id}: {error}"
        ) from None
    if tail != plan_tail:
        raise FoldCutRefused(
            FOLD_CUT_LOCK_NOT_POLICY_FOLD,
            f"split lock {lock_id} declares tail {tail}, the plan declares {plan_tail}",
        )


def check_sessions(
    sessions: Sequence[str],
    locks: Sequence[Mapping[str, Any]],
    *,
    roles: Sequence[str],
    holdout_window: tuple[str, str],
    pre_test_last: str | None,
) -> None:
    """The sessions agree with every lock and with the requested roles, else
    ``fold_cut_sessions_mismatch``."""
    known = set(sessions)
    for lock in locks:
        lock_id, members = lock["lock_id"], lock["members"]
        for name, keys in members.items():
            if name == "policy":
                continue
            missing = sorted(key for key in keys if key not in known)
            if missing:
                raise FoldCutRefused(
                    FOLD_CUT_SESSIONS_MISMATCH,
                    f"split lock {lock_id}: {name} key {missing[0]} is not a session",
                )
        used = sorted({key for name in _FOLD_PARTITIONS for key in members.get(name, ())})
        if used:
            span = [day for day in sessions if used[0] <= day <= used[-1]]
            if span != used:
                raise FoldCutRefused(
                    FOLD_CUT_SESSIONS_MISMATCH,
                    f"split lock {lock_id} does not hold every session between its first and "
                    "last fold key",
                )
    if "sealed" in roles and not any(
        holdout_window[0] <= day <= holdout_window[1] for day in sessions
    ):
        raise FoldCutRefused(FOLD_CUT_SESSIONS_MISMATCH, "no session lies inside the sealed window")
    if "pre_test" in roles and pre_test_last not in known:
        raise FoldCutRefused(
            FOLD_CUT_SESSIONS_MISMATCH, f"pre_test_last {pre_test_last} is not a session"
        )


def _lock_label_horizon(lock_id: str, record: Mapping[str, str]) -> int:
    try:
        return int(record["label_horizon"])
    except (KeyError, ValueError):
        raise FoldCutRefused(
            FOLD_CUT_LOCK_NOT_POLICY_FOLD, f"split lock {lock_id} declares no label horizon"
        ) from None


def _cut(name, role, lock_id, as_of, event_bound, last_key, **extra) -> dict[str, Any]:
    return {
        "name": name,
        "role": role,
        "lock_id": lock_id,
        "as_of": as_of,
        "event_bound": event_bound,
        "event_floor": extra.get("event_floor"),
        "ceiling": extra.get("ceiling", as_of),
        "declared_test_input": extra.get("declared_test_input", False),
        "clamped_by_sealed_window": extra.get("clamped", False),
        "last_key": last_key,
    }


def _fold_cuts(
    lock: Mapping[str, Any],
    roles: Sequence[str],
    sessions: Sequence[str],
    policy: Mapping[str, Any],
) -> list[dict[str, Any]]:
    lock_id, members = lock["lock_id"], lock["members"]
    sealed_start = policy["holdout_window"][0]
    train, test = sorted(members.get("train", ())), sorted(members.get("test", ()))
    if not train or not test:
        raise FoldCutRefused(
            FOLD_CUT_LOCK_NOT_POLICY_FOLD, f"split lock {lock_id} has no train or no test keys"
        )
    cuts = []
    if "train" in roles:
        last = train[-1]
        as_of = next_midnight(last)
        if lock.get("train_end") is not None and as_of != lock["train_end"]:
            raise FoldCutRefused(
                FOLD_CUT_LOCK_NOT_POLICY_FOLD,
                f"split lock {lock_id}: training end {as_of} is not the fold's own",
            )
        if last >= sealed_start:
            raise FoldCutRefused(
                FOLD_CUT_REACHES_SEALED_WINDOW,
                f"split lock {lock_id}: train key {last} is in the sealed window",
            )
        cuts.append(_cut(f"train:{lock_id}", "train", lock_id, as_of, last, last))
    if "test" in roles:
        last = test[-1]
        test_end = next_midnight(last)
        if lock.get("test_end") is not None and test_end != lock["test_end"]:
            raise FoldCutRefused(
                FOLD_CUT_LOCK_NOT_POLICY_FOLD,
                f"split lock {lock_id}: test end {test_end} is not the fold's own",
            )
        tail = policy.get("test_input_tail_days")
        if tail is None:
            if last >= sealed_start:
                raise FoldCutRefused(
                    FOLD_CUT_REACHES_SEALED_WINDOW,
                    f"split lock {lock_id}: test key {last} is in the sealed window",
                )
            cuts.append(
                _cut(f"test:{lock_id}", "test", lock_id, test_end, last, last,
                     declared_test_input=True)
            )  # fmt: skip
        else:
            horizon = min(
                _lock_label_horizon(lock_id, lock["record"]), policy["label_horizon_sessions"]
            )
            try:
                limit = label_limit(test, sorted(members.get("embargo", ())), horizon)
            except ValueError as error:
                raise FoldCutRefused(
                    FOLD_CUT_LOCK_NOT_POLICY_FOLD, f"split lock {lock_id}: {error}"
                ) from None
            bound, clamped = limit.date().isoformat(), False
            if bound >= sealed_start:
                before = [day for day in sessions if day < sealed_start]
                if not before or before[-1] < last:
                    raise FoldCutRefused(
                        FOLD_CUT_REACHES_SEALED_WINDOW,
                        f"split lock {lock_id}: its test keys reach the sealed window",
                    )
                bound, clamped = before[-1], True
            last_key = max(day for day in sessions if day <= bound)
            cuts.append(
                _cut(
                    f"test:{lock_id}",
                    "test",
                    lock_id,
                    _shift(test_end, tail),
                    bound,
                    last_key,
                    declared_test_input=True,
                    clamped=clamped,
                )
            )
    return cuts


def derive(
    *,
    connector_id: str,
    module_id: str,
    sessions: Sequence[str],
    sessions_pin: str,
    policy: Mapping[str, Any],
    locks: Sequence[Mapping[str, Any]],
    request: Mapping[str, Any],
) -> dict[str, Any]:
    """The fold-cut set: ``plan_digest``, ``sessions_sha256`` and the ordered ``cuts``.

    ``policy`` holds ``holdout_window`` ``(S0, S1)``, ``label_horizon_sessions``,
    ``first_test_day`` and ``test_input_tail_days`` (None without a tail). Each lock holds
    ``lock_id``, ``membership_digest``, ``members`` (partition to keys), ``record`` (its
    policy record) and optionally ``train_end``/``test_end`` (the fold window admission
    reads). ``request`` is the validated body. Raises ``FoldCutRefused``."""
    roles = ordered_roles(request.get("roles"))
    first_test_day = policy["first_test_day"]
    sealed_start, sealed_end = policy["holdout_window"]
    ordered = sorted(
        locks, key=lambda lock: (lock["record"].get("test_start", ""), lock["lock_id"])
    )
    cuts: list[dict[str, Any]] = []
    for lock in ordered:
        cuts.extend(_fold_cuts(lock, roles, sessions, policy))
    if "pre_test" in roles:
        last = request["pre_test_last"]
        if last >= first_test_day:
            raise FoldCutRefused(
                FOLD_CUT_PRE_TEST_REACHES_TEST,
                f"pre_test_last {last} is not before the plan's first test day {first_test_day}",
            )
        if last >= sealed_start:
            raise FoldCutRefused(
                FOLD_CUT_REACHES_SEALED_WINDOW,
                f"pre_test_last {last} is in or after the sealed window",
            )
        cuts.append(_cut("pre_test", "pre_test", None, f"{first_test_day}T00:00:00Z", last, last))
    if "sealed" in roles:
        as_of = request["sealed_as_of"]
        if as_of < next_midnight(sealed_end):
            raise FoldCutRefused(
                FOLD_CUT_SEALED_INCOMPLETE,
                f"sealed_as_of {as_of} is before the sealed window ends ({sealed_end})",
            )
        inside = [day for day in sessions if sealed_start <= day <= sealed_end]
        cuts.append(
            _cut("sealed", "sealed", None, as_of, sealed_end, inside[-1],
                 event_floor=sealed_start, ceiling=None)
        )  # fmt: skip
    digest = sessions_sha256(sessions)
    plan_policy: dict[str, Any] = {
        "holdout_window": [sealed_start, sealed_end],
        "label_horizon_sessions": policy["label_horizon_sessions"],
        "first_test_day": first_test_day,
    }
    if policy.get("test_input_tail_days") is not None:
        plan_policy["test_input_tail_days"] = policy["test_input_tail_days"]
    plan_request: dict[str, Any] = {"roles": roles}
    if request.get("fields"):
        plan_request["fields"] = dict(request["fields"])
    for name in ("entities", "recorded_by", "last_key_fields"):
        if request.get(name) is not None:
            plan_request[name] = request[name]
    if request.get("require_last_key"):
        plan_request["require_last_key"] = True
    payload = {
        "version": PLAN_VERSION,
        "connector_id": connector_id,
        "module_id": module_id,
        "sessions_sha256": digest,
        "sessions_pin": sessions_pin,
        "policy": plan_policy,
        "locks": [
            {"lock_id": lock["lock_id"], "membership_digest": lock["membership_digest"]}
            for lock in ordered
        ],
        "request": plan_request,
        "cuts": [
            {
                key: cut[key]
                for key in (
                    "name",
                    "role",
                    "lock_id",
                    "as_of",
                    "event_bound",
                    "event_floor",
                    "last_key",
                )
                if cut[key] is not None
            }  # fmt: skip
            for cut in cuts
        ],
    }
    return {"plan_digest": plan_digest_of(payload), "sessions_sha256": digest, "cuts": cuts}


def stored_request(
    derived: Mapping[str, Any], cut: Mapping[str, Any], request: Mapping[str, Any]
) -> dict[str, Any]:
    """The ordinary ``cut`` request stored for one derived cut: only non-null keys, plus
    ``fold_cut``, which lets the read rebuild the cut without reading a lock or a plan."""
    fold_cut: dict[str, Any] = {
        "plan_digest": derived["plan_digest"],
        "role": cut["role"],
        "last_key": cut["last_key"],
        "sessions_sha256": derived["sessions_sha256"],
    }
    if cut["lock_id"] is not None:
        fold_cut["lock_id"] = cut["lock_id"]
    if cut["ceiling"] is not None:
        fold_cut["ceiling"] = cut["ceiling"]
    if cut["declared_test_input"]:
        fold_cut["declared_test_input"] = True
    if cut["clamped_by_sealed_window"]:
        fold_cut["clamped_by_sealed_window"] = True
    if request.get("require_last_key"):
        fold_cut["require_last_key"] = True
    if request.get("last_key_fields") is not None:
        fold_cut["last_key_fields"] = list(request["last_key_fields"])
    stored: dict[str, Any] = {
        "connector_id": request["connector_id"],
        "kind": "as_of_cut",
        "as_of": cut["as_of"],
        "event_bound": cut["event_bound"],
        "fold_cut": fold_cut,
    }
    if cut["event_floor"] is not None:
        stored["event_floor"] = cut["event_floor"]
    fields = (request.get("fields") or {}).get(cut["role"])
    if fields is not None:
        stored["fields"] = list(fields)
    for name in ("entities", "recorded_by"):
        if request.get(name) is not None:
            stored[name] = request[name]
    return stored


def cut_from_request(stored: Mapping[str, Any]) -> dict[str, Any]:
    """Rebuild a derived cut's public fields from its stored request."""
    fold_cut = stored["fold_cut"]
    role, lock_id = fold_cut["role"], fold_cut.get("lock_id")
    return {
        "name": role if lock_id is None else f"{role}:{lock_id}",
        "role": role,
        "lock_id": lock_id,
        "as_of": stored["as_of"],
        "event_bound": stored["event_bound"],
        "event_floor": stored.get("event_floor"),
        "ceiling": fold_cut.get("ceiling"),
        "declared_test_input": bool(fold_cut.get("declared_test_input", False)),
        "clamped_by_sealed_window": bool(fold_cut.get("clamped_by_sealed_window", False)),
        "last_key": fold_cut["last_key"],
    }


def last_key_covered(stored: Mapping[str, Any], status: str, result: Mapping | None) -> bool:
    """Whether an executed cut holds a row dated on or after its last key: every field in
    ``last_key_fields`` when given (``field_last_dates``), else the cut's
    ``row_date_coverage.last``. False until the cut has succeeded."""
    if status != "succeeded" or not isinstance(result, Mapping):
        return False
    fold_cut = stored["fold_cut"]
    last_key = fold_cut["last_key"]
    fields = fold_cut.get("last_key_fields")
    if fields:
        dates = result.get("field_last_dates") or {}
        return all(isinstance(dates.get(name), str) and dates[name] >= last_key for name in fields)
    coverage = result.get("row_date_coverage") or {}
    last = coverage.get("last")
    return isinstance(last, str) and last[:10] >= last_key


_STATUS_RANK = {"succeeded": 4, "running": 3, "proposed": 2, "failed": 1, "rejected": 0}


def read_set(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The verifying read over a set's stored rows (each with ``request``, ``status``,
    ``result``, ``id``, ``request_digest``, ``created_at``): one cut per slot
    ``(role, lock_id)``, its best row, per-cut checks and ``complete``."""
    slots: dict[tuple[str, str | None], list[Mapping[str, Any]]] = {}
    for row in rows:
        fold_cut = row["request"]["fold_cut"]
        slots.setdefault((fold_cut["role"], fold_cut.get("lock_id")), []).append(row)
    first = rows[0]["request"]["fold_cut"]
    cuts, complete = [], True
    for members in slots.values():
        best = max(
            members,
            key=lambda row: (_STATUS_RANK.get(row["status"], -1), row["created_at"], row["id"]),
        )
        stored, status, result = best["request"], best["status"], best.get("result")
        covered = last_key_covered(stored, status, result)
        checks = []
        if status == "succeeded" and isinstance(result, Mapping):
            manifest = result.get("manifest") or {}
            checks.append(
                {
                    "code": FOLD_CUT_MANIFEST_MISMATCH,
                    "ok": all(
                        manifest.get(key) == stored.get(key)
                        for key in ("as_of", "event_bound", "event_floor")
                    ),
                    "detail": "the manifest's as_of, event_bound and event_floor are the request's",
                }
            )
            checks.append(
                {
                    "code": FOLD_CUT_AVAILABILITY_MISMATCH,
                    "ok": result.get("available_at") == stored["as_of"],
                    "detail": "the executed cut's available_at is its as_of",
                }
            )
            if stored["fold_cut"].get("require_last_key"):
                checks.append(
                    {
                        "code": FOLD_CUT_LAST_KEY_MISSING,
                        "ok": covered,
                        "detail": f"a row is dated on or after the last key "
                        f"{stored['fold_cut']['last_key']}",
                    }
                )
        complete = complete and status == "succeeded" and all(c["ok"] for c in checks)
        result_map = result if isinstance(result, Mapping) else {}
        cuts.append(
            {
                **cut_from_request(stored),
                "request_id": best["id"],
                "request_digest": best["request_digest"],
                "status": status,
                "available_at": result_map.get("available_at") if status == "succeeded" else None,
                "row_date_coverage": result_map.get("row_date_coverage")
                if status == "succeeded"
                else None,
                "last_key_covered": covered,
                "checks": checks,
                "request_count": len(members),
            }
        )
    # As derived: each lock's cuts (locks in fold order, train before test), then pre_test,
    # then sealed. A lock's earliest as_of orders the folds, as its test start does.
    order = {role: index for index, role in enumerate(ROLES)}
    lock_key: dict[str, str] = {}
    for cut in cuts:
        if cut["lock_id"] is not None:
            current = lock_key.get(cut["lock_id"])
            lock_key[cut["lock_id"]] = min(cut["as_of"], current or cut["as_of"])
    cuts.sort(
        key=lambda cut: (
            (0, lock_key[cut["lock_id"]], cut["lock_id"], order[cut["role"]])
            if cut["lock_id"] is not None
            else (1, "", "", order[cut["role"]])
        )
    )
    return {
        "plan_digest": first["plan_digest"],
        "sessions_sha256": first["sessions_sha256"],
        "cuts": cuts,
        "complete": complete,
    }
