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

A request with ``mode`` or ``connector_ids`` derives a v2 set: the same cuts once per
connector, named ``<role>:<lock_id>@<connector_id>``, each stored with its ``mode``. Any other
request derives the v1 set, with the digest, names and stored bytes it always had.

A plan whose ``data_contract`` sets ``test_lookback_sessions`` bounds each ``test`` cut below:
``event_floor`` is the lock key that many sessions before the fold's first test key. A lock key
is one of the fold's own keys (train, purged, embargo or test), not any pinned session: the
pinned sessions may start before the fold, and a test cut never reaches past the first lock key.
``check_sessions`` holds a fold's keys to be every session between its first and last, so
counting lock keys counts sessions.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any

from .fold_input_tail import label_limit, policy_tail_days

PLAN_VERSION = "tessera-fold-cut-plan-v1"
PLAN_VERSION_V2 = "tessera-fold-cut-plan-v2"
MODES = ("vintages", "latest")
DEFAULT_MODE = "latest"  # what executing a cut request without a mode does
MAX_CONNECTORS = 8
ROLES = ("train", "test", "pre_test", "sealed")
DEFAULT_ROLES = ("train", "test", "sealed")

FOLD_CUT_LOCK_NOT_POLICY_FOLD = "fold_cut_lock_not_policy_fold"
FOLD_CUT_SESSIONS_MISMATCH = "fold_cut_sessions_mismatch"
FOLD_CUT_SESSIONS_UNPINNED = "fold_cut_sessions_unpinned"
FOLD_CUT_REACHES_SEALED_WINDOW = "fold_cut_reaches_sealed_window"
FOLD_CUT_SEALED_INCOMPLETE = "fold_cut_sealed_incomplete"
FOLD_CUT_PRE_TEST_REACHES_TEST = "fold_cut_pre_test_reaches_test"
FOLD_CUT_MODE_REQUIRED = "fold_cut_mode_required"
FOLD_CUT_MODE_INVALID = "fold_cut_mode_invalid"
FOLD_CUT_LATEST_REASON_REQUIRED = "fold_cut_latest_reason_required"
FOLD_CUT_CONNECTORS_INVALID = "fold_cut_connectors_invalid"
FOLD_CUT_BEFORE_COVERAGE_START = "fold_cut_before_coverage_start"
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


def _lookback_floor(members: Mapping[str, Any], first_test: str, lookback: int | None):
    """The lock key ``lookback`` sessions before ``first_test``, or the first lock key when
    fewer precede it; None without a look-back."""
    if lookback is None:
        return None
    before = sorted(
        {key for name in _FOLD_PARTITIONS for key in members.get(name, ()) if key < first_test}
    )
    return [*before, first_test][-(lookback + 1) :][0]


def check_coverage_start(
    locks: Sequence[Mapping[str, Any]],
    connectors: Sequence[str],
    coverage_starts: Mapping[str, str | None],
) -> None:
    """No fold trains before a connector's declared first covered day. A connector with no
    ``coverage_start`` declares nothing and is not checked; a malformed one is refused."""
    for name in connectors:
        start = coverage_starts.get(name)
        if start is None:
            continue
        try:
            valid = date.fromisoformat(start).isoformat() == start
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise FoldCutRefused(
                FOLD_CUT_BEFORE_COVERAGE_START,
                f"connector {name}: coverage_start {start!r} is not a UTC day",
            )
        for lock in locks:
            first = min(lock["members"]["train"])
            if first < start:
                raise FoldCutRefused(
                    FOLD_CUT_BEFORE_COVERAGE_START,
                    f"split lock {lock['lock_id']}: train key {first} is before connector "
                    f"{name}'s coverage starts ({start})",
                )


def _fold_cuts(
    lock: Mapping[str, Any],
    roles: Sequence[str],
    sessions: Sequence[str],
    policy: Mapping[str, Any],
    lookback: int | None = None,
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
        floor = _lookback_floor(members, test[0], lookback)
        tail = policy.get("test_input_tail_days")
        if tail is None:
            if last >= sealed_start:
                raise FoldCutRefused(
                    FOLD_CUT_REACHES_SEALED_WINDOW,
                    f"split lock {lock_id}: test key {last} is in the sealed window",
                )
            cuts.append(
                _cut(f"test:{lock_id}", "test", lock_id, test_end, last, last,
                     declared_test_input=True, event_floor=floor)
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
                    event_floor=floor,
                )
            )
    return cuts


def is_v2(request: Mapping[str, Any]) -> bool:
    return request.get("mode") is not None or request.get("connector_ids") is not None


def is_segmented(request: Mapping[str, Any], data_contract: Mapping[str, Any] | None) -> bool:
    """Whether the set's cuts are segmented: as the request's ``format`` says, else, for a v2
    request, as the plan's ``data_contract`` declares in ``cut_format``."""
    chosen = request.get("format")
    if chosen is None and is_v2(request):
        chosen = (data_contract or {}).get("cut_format")
    return chosen == "segmented"


def check_mode(request: Mapping[str, Any], data_contract: Mapping[str, Any] | None) -> None:
    """The request's ``mode`` and ``allow_latest_reason`` against the locked plan's
    ``data_contract`` (None when the plan declares none, which requires nothing)."""
    mode, reason = request.get("mode"), request.get("allow_latest_reason")
    if mode is None and data_contract is not None:
        raise FoldCutRefused(
            FOLD_CUT_MODE_REQUIRED, "the plan declares a data_contract, so mode must be given"
        )
    if mode is not None and mode not in MODES:
        raise FoldCutRefused(FOLD_CUT_MODE_INVALID, f"mode {mode!r} is not one of {MODES}")
    if reason is not None and mode != "latest":
        raise FoldCutRefused(
            FOLD_CUT_MODE_INVALID, "allow_latest_reason is taken only with mode latest"
        )
    given = isinstance(reason, str) and bool(reason.strip())
    if mode == "latest" and not given and (data_contract is not None or reason is not None):
        raise FoldCutRefused(
            FOLD_CUT_LATEST_REASON_REQUIRED,
            "mode latest needs a non-empty allow_latest_reason",
        )


def request_connectors(connector_id: str | None, request: Mapping[str, Any]) -> list[str]:
    """The set's connectors, sorted. ``connector_id`` may accompany ``connector_ids`` only as
    one of them, and then changes nothing."""
    listed = request.get("connector_ids")
    if listed is None:
        if not connector_id:
            raise FoldCutRefused(FOLD_CUT_CONNECTORS_INVALID, "no connector is named")
        return [connector_id]
    if (
        isinstance(listed, str)
        or not isinstance(listed, Sequence)
        or not 1 <= len(listed) <= MAX_CONNECTORS
        or not all(isinstance(name, str) and name for name in listed)
        or len(set(listed)) != len(listed)
    ):
        raise FoldCutRefused(
            FOLD_CUT_CONNECTORS_INVALID,
            f"connector_ids must be 1 to {MAX_CONNECTORS} distinct connector ids",
        )
    if connector_id is not None and connector_id not in listed:
        raise FoldCutRefused(
            FOLD_CUT_CONNECTORS_INVALID, f"connector_id {connector_id} is not in connector_ids"
        )
    return sorted(listed)


def _connector_fields(
    connectors: Sequence[str], request: Mapping[str, Any]
) -> dict[str, dict[str, list[str]]]:
    """Each connector's non-empty per-role ``fields``. With ``connector_ids`` the request keys
    them by connector; with ``connector_id`` alone they are that connector's."""
    fields = request.get("fields") or {}
    if request.get("connector_ids") is None:
        fields = {connectors[0]: fields}
    unknown = sorted(set(fields) - set(connectors))
    if unknown:
        raise FoldCutRefused(
            FOLD_CUT_CONNECTORS_INVALID,
            f"fields must be keyed by connector; {unknown[0]!r} is not in connector_ids",
        )
    out: dict[str, dict[str, list[str]]] = {}
    for name in connectors:
        by_role = fields.get(name) or {}
        if not isinstance(by_role, Mapping) or set(by_role) - set(ROLES):
            raise FoldCutRefused(
                FOLD_CUT_CONNECTORS_INVALID, f"fields of {name} must map roles to field names"
            )
        chosen = {role: list(names) for role, names in by_role.items() if names is not None}
        if chosen:
            out[name] = chosen
    return out


def cut_name(role: str, lock_id: str | None, connector_id: str | None = None) -> str:
    """A cut's name; ``connector_id`` is given for a v2 cut only."""
    name = role if lock_id is None else f"{role}:{lock_id}"
    return name if connector_id is None else f"{name}@{connector_id}"


def derive(
    *,
    connector_id: str | None = None,
    module_id: str,
    sessions: Sequence[str],
    sessions_pin: str,
    policy: Mapping[str, Any],
    locks: Sequence[Mapping[str, Any]],
    request: Mapping[str, Any],
    data_contract: Mapping[str, Any] | None = None,
    coverage_starts: Mapping[str, str | None] | None = None,
) -> dict[str, Any]:
    """The fold-cut set: ``plan_digest``, ``sessions_sha256`` and the ordered ``cuts``.

    ``policy`` holds ``holdout_window`` ``(S0, S1)``, ``label_horizon_sessions``,
    ``first_test_day`` and ``test_input_tail_days`` (None without a tail). Each lock holds
    ``lock_id``, ``membership_digest``, ``members`` (partition to keys), ``record`` (its
    policy record) and optionally ``train_end``/``test_end`` (the fold window admission
    reads). ``request`` is the validated body. ``data_contract`` is the locked plan's, or None
    when it declares none. ``coverage_starts`` maps each connector id to its class's
    ``coverage_start`` day, or None when it has none. A v2 set's cuts also hold
    ``connector_id``, and the set holds its ``connector_ids`` and ``mode`` for
    ``stored_request``. A set of segmented cuts holds ``format``, which its digest binds; an
    inline set does not. Raises ``FoldCutRefused``."""
    check_mode(request, data_contract)
    v2 = is_v2(request)
    connectors = request_connectors(connector_id, request)
    roles = ordered_roles(request.get("roles"))
    first_test_day = policy["first_test_day"]
    sealed_start, sealed_end = policy["holdout_window"]
    ordered = sorted(
        locks, key=lambda lock: (lock["record"].get("test_start", ""), lock["lock_id"])
    )
    lookback = (data_contract or {}).get("test_lookback_sessions")
    cuts: list[dict[str, Any]] = []
    for lock in ordered:
        cuts.extend(_fold_cuts(lock, roles, sessions, policy, lookback))
    if "train" in roles:
        check_coverage_start(ordered, connectors, coverage_starts or {})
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
    if v2:
        cuts = [
            {**cut, "name": cut_name(cut["role"], cut["lock_id"], name), "connector_id": name}
            for cut in cuts
            for name in connectors
        ]
    digest = sessions_sha256(sessions)
    plan_policy: dict[str, Any] = {
        "holdout_window": [sealed_start, sealed_end],
        "label_horizon_sessions": policy["label_horizon_sessions"],
        "first_test_day": first_test_day,
    }
    if policy.get("test_input_tail_days") is not None:
        plan_policy["test_input_tail_days"] = policy["test_input_tail_days"]
    plan_request: dict[str, Any] = {"roles": roles}
    mode = request.get("mode") or DEFAULT_MODE
    if v2:
        plan_request["mode"] = mode
        if request.get("allow_latest_reason") is not None:
            plan_request["allow_latest_reason"] = request["allow_latest_reason"]
        connector_fields = _connector_fields(connectors, request)
        if connector_fields:
            plan_request["fields"] = connector_fields
    elif request.get("fields"):
        plan_request["fields"] = dict(request["fields"])
    for name in ("entities", "recorded_by", "last_key_fields"):
        if request.get(name) is not None:
            plan_request[name] = request[name]
    if request.get("require_last_key"):
        plan_request["require_last_key"] = True
    segmented = is_segmented(request, data_contract)
    if segmented:
        plan_request["format"] = "segmented"
    payload = {
        "version": PLAN_VERSION_V2 if v2 else PLAN_VERSION,
        **({"connector_ids": connectors} if v2 else {"connector_id": connector_id}),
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
    derived = {"plan_digest": plan_digest_of(payload), "sessions_sha256": digest, "cuts": cuts}
    if v2:
        derived.update(connector_ids=connectors, mode=mode)
    if segmented:
        derived["format"] = "segmented"
    return derived


def stored_request(
    derived: Mapping[str, Any], cut: Mapping[str, Any], request: Mapping[str, Any]
) -> dict[str, Any]:
    """The ordinary ``cut`` request stored for one derived cut: only non-null keys, plus
    ``fold_cut``, which lets the read rebuild the cut without reading a lock or a plan. A v2
    cut also stores its ``mode`` and, in ``fold_cut``, every connector of its set. Only a
    segmented cut stores its ``format``."""
    connectors = derived.get("connector_ids")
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
    if connectors is not None:
        fold_cut["connector_ids"] = list(connectors)
        if request.get("allow_latest_reason") is not None:
            fold_cut["allow_latest_reason"] = request["allow_latest_reason"]
    stored: dict[str, Any] = {
        "connector_id": request["connector_id"] if connectors is None else cut["connector_id"],
        "kind": "as_of_cut",
        "as_of": cut["as_of"],
        "event_bound": cut["event_bound"],
        "fold_cut": fold_cut,
    }
    if cut["event_floor"] is not None:
        stored["event_floor"] = cut["event_floor"]
    if connectors is None:
        fields = (request.get("fields") or {}).get(cut["role"])
    else:
        stored["mode"] = derived["mode"]
        by_connector = _connector_fields(connectors, request)
        fields = by_connector.get(cut["connector_id"], {}).get(cut["role"])
    if fields is not None:
        stored["fields"] = list(fields)
    for name in ("entities", "recorded_by"):
        if request.get(name) is not None:
            stored[name] = request[name]
    if derived.get("format") is not None:
        stored["format"] = derived["format"]
    return stored


def cut_from_request(stored: Mapping[str, Any]) -> dict[str, Any]:
    """Rebuild a derived cut's public fields from its stored request."""
    fold_cut = stored["fold_cut"]
    role, lock_id = fold_cut["role"], fold_cut.get("lock_id")
    connector = stored["connector_id"] if "connector_ids" in fold_cut else None
    return {
        "name": cut_name(role, lock_id, connector),
        "role": role,
        "lock_id": lock_id,
        "as_of": stored["as_of"],
        "event_bound": stored["event_bound"],
        "event_floor": stored.get("event_floor"),
        "ceiling": fold_cut.get("ceiling"),
        "declared_test_input": bool(fold_cut.get("declared_test_input", False)),
        "clamped_by_sealed_window": bool(fold_cut.get("clamped_by_sealed_window", False)),
        "last_key": fold_cut["last_key"],
        **({} if connector is None else {"connector_id": connector}),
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


def _connector(cut: Mapping[str, Any]) -> str:
    return cut.get("connector_id", "")


def read_set(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The verifying read over a set's stored rows (each with ``request``, ``status``,
    ``result``, ``id``, ``request_digest``, ``created_at``): one cut per slot
    ``(role, lock_id, connector_id)``, its best row, per-cut checks and ``complete``. A v2 set
    also lists as ``missing`` every connector's cut that has no stored row; it is complete only
    when none is missing."""
    slots: dict[tuple[str, str | None, str | None], list[Mapping[str, Any]]] = {}
    for row in rows:
        fold_cut = row["request"]["fold_cut"]
        slot = (fold_cut["role"], fold_cut.get("lock_id"), row["request"].get("connector_id"))
        slots.setdefault(slot, []).append(row)
    first = rows[0]["request"]["fold_cut"]
    connectors = first.get("connector_ids")
    missing = sorted(
        cut_name(role, lock_id, name)
        for role, lock_id in {slot[:2] for slot in slots}
        for name in connectors or ()
        if (role, lock_id, name) not in slots
    )
    cuts, complete = [], not missing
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
            bound = ("as_of", "event_bound", "event_floor")
            detail = "the manifest's as_of, event_bound and event_floor are the request's"
            if connectors is not None:
                bound = ("mode", *bound)
                detail = "the manifest's mode, as_of, event_bound and event_floor are the request's"
            checks.append(
                {
                    "code": FOLD_CUT_MANIFEST_MISMATCH,
                    "ok": all(manifest.get(key) == stored.get(key) for key in bound),
                    "detail": detail,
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
    # then sealed. A lock's earliest as_of orders the folds, as its test start does. A v2
    # slot's cuts are in connector order.
    order = {role: index for index, role in enumerate(ROLES)}
    lock_key: dict[str, str] = {}
    for cut in cuts:
        if cut["lock_id"] is not None:
            current = lock_key.get(cut["lock_id"])
            lock_key[cut["lock_id"]] = min(cut["as_of"], current or cut["as_of"])
    cuts.sort(
        key=lambda cut: (
            (0, lock_key[cut["lock_id"]], cut["lock_id"], order[cut["role"]], _connector(cut))
            if cut["lock_id"] is not None
            else (1, "", "", order[cut["role"]], _connector(cut))
        )
    )
    return {
        "plan_digest": first["plan_digest"],
        "sessions_sha256": first["sessions_sha256"],
        "cuts": cuts,
        "complete": complete,
        **({} if connectors is None else {"missing": missing}),
    }
