"""Run taint (T1 to T5) and the involvement matrix for MCP calls.

Implements §4.3 and §4.4 of the MCP connector hub specification as pure functions. The control
plane sets and reads the labels; nothing here trusts a model or an agent host to report them.
Labels only accumulate: every helper unions and none removes. A label that cannot be read becomes
``MALFORMED_LABEL``, which counts as both untrusted and private, so damage never clears taint.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .mcp_effects import (
    INVALID_RECORD,
    ApproverKind,
    ConnectorKind,
    DataClassOut,
    EffectClass,
    InvolvementLevel,
    Outcome,
    PrincipalKind,
    parse_connector_kind,
    parse_data_class_out,
    parse_effect_class,
    parse_involvement,
    parse_principal_kind,
)

TAINTED_RUN = "tainted_run"
MEMORY_WRITE_TAINTED = "memory_write_tainted"
DATA_CLASS_REFUSED = "data_class_refused"

EXT_UNTRUSTED = "ext_untrusted"
EXT_PRIVATE_PREFIX = "ext_private:"
MALFORMED_LABEL = "ext_malformed"

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_REGISTRY_PERMISSIONS = frozenset({"read", "propose", "decide_delegated", "owner"})


def valid_identifier(value: Any) -> bool:
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


# -- labels ----------------------------------------------------------------------------------


def _label(value: Any) -> str:
    if isinstance(value, str):
        if value in (EXT_UNTRUSTED, MALFORMED_LABEL):
            return value
        if value.startswith(EXT_PRIVATE_PREFIX) and valid_identifier(
            value.removeprefix(EXT_PRIVATE_PREFIX)
        ):
            return value
    return MALFORMED_LABEL


def normalize_labels(labels: Any) -> frozenset[str]:
    """The supplied labels, with anything unreadable (``None`` included) as malformed taint."""
    if not isinstance(labels, set | frozenset | list | tuple):
        return frozenset({MALFORMED_LABEL})
    return frozenset(_label(value) for value in labels)


def inherit_labels(*sources: Any) -> frozenset[str]:
    """The union of every source's labels (§4.4 "Inherited").

    The one operation for a new result in a run, a subtask of a labelled parent, a summary of
    labelled history, and reading a note or memory value a labelled run wrote.
    """
    return frozenset().union(*(normalize_labels(source) for source in sources))


def private_label(connection_id: Any) -> str:
    """The ``ext_private`` label of a connection; malformed taint if the id is unusable."""
    if not valid_identifier(connection_id):
        return MALFORMED_LABEL
    return EXT_PRIVATE_PREFIX + connection_id


def result_data_class(principal_kind: Any, data_class_out: Any) -> DataClassOut | None:
    """The class of a result: anything read through a personal connection is private."""
    declared, kind = parse_data_class_out(data_class_out), parse_principal_kind(principal_kind)
    if declared is None or kind is None:
        return None
    return DataClassOut.PRIVATE if kind is PrincipalKind.USER_DELEGATED else declared


def result_labels(connection_id: Any, principal_kind: Any, data_class_out: Any) -> frozenset[str]:
    """The labels one external MCP result adds to its run root. All of them are untrusted."""
    labels = {EXT_UNTRUSTED}
    # An unreadable class or principal kind is labelled private, never assumed harmless.
    if result_data_class(principal_kind, data_class_out) in (None, DataClassOut.PRIVATE):
        labels.add(private_label(connection_id))
    return frozenset(labels)


def is_tainted(labels: Any) -> bool:
    return bool(normalize_labels(labels))


def has_untrusted(labels: Any) -> bool:
    return not normalize_labels(labels).isdisjoint({EXT_UNTRUSTED, MALFORMED_LABEL})


def taint_sources(labels: Any) -> tuple[str, ...]:
    """What an approval card lists as the sources of taint (T1), in a stable order."""
    return tuple(sorted(normalize_labels(labels)))


# -- T1 to T5 --------------------------------------------------------------------------------


def taint_approval_rules(labels: Any, effect: Any, connection_id: Any) -> tuple[str, ...]:
    """Which of T1 and T2 make this MCP call need human approval; empty when neither does.

    T2 compares connections, not connectors: a label names the connection the private data came
    from, and another connection of the same connector may reach another account.
    """
    found = normalize_labels(labels)
    if not has_untrusted(found):
        return ()
    rules = []
    if parse_effect_class(effect) is not EffectClass.READ_ONLY:
        rules.append("T1")
    private = {label for label in found if label != EXT_UNTRUSTED}
    if MALFORMED_LABEL in found or (private and private != {private_label(connection_id)}):
        rules.append("T2")
    return tuple(rules)


def honours_delegation_pin(labels: Any) -> bool:
    """T3: a tainted run's ``DelegationPin`` is not honoured."""
    return not is_tainted(labels)


def delegated_tool_refusal(permission: Any, labels: Any) -> str | None:
    """T3: why a tainted run may not call a registry tool with this permission, or ``None``."""
    if not isinstance(permission, str) or permission not in _REGISTRY_PERMISSIONS:
        return INVALID_RECORD
    if permission == "decide_delegated" and not honours_delegation_pin(labels):
        return TAINTED_RUN
    return None


def memory_write_refusal(labels: Any) -> str | None:
    """T4: ``write_memory`` from a tainted run is refused until memory records carry labels."""
    return MEMORY_WRITE_TAINTED if is_tainted(labels) else None


def note_labels(labels: Any) -> frozenset[str]:
    """T4: ``write_note`` stays allowed; these are the labels its readers inherit."""
    return normalize_labels(labels)


def data_class_refusal(data_class: Any, admitted_classes: Any) -> str | None:
    """T5: why a result of this class may not be written to a destination, or ``None``.

    ``admitted_classes`` is the destination's policy. A missing or unreadable policy admits
    nothing, and so does one that names a class this module does not know.
    """
    parsed = parse_data_class_out(data_class)
    if parsed is None or not isinstance(admitted_classes, set | frozenset | list | tuple):
        return DATA_CLASS_REFUSED
    admitted = [parse_data_class_out(value) for value in admitted_classes]
    return DATA_CLASS_REFUSED if None in admitted or parsed not in admitted else None


# -- involvement matrix (§4.3) ---------------------------------------------------------------


@dataclass(frozen=True)
class Ruling:
    outcome: Outcome
    approver: ApproverKind | None = None


ALLOWED = Ruling(Outcome.ALLOW)
REFUSED = Ruling(Outcome.REFUSE)
OWNER_APPROVAL = Ruling(Outcome.REQUIRE_APPROVAL, ApproverKind.OWNER)
DELEGATOR_APPROVAL = Ruling(Outcome.REQUIRE_APPROVAL, ApproverKind.DELEGATOR)


def approval_by(kind: PrincipalKind) -> Ruling:
    """Only the person a personal connection belongs to approves its use (§3.4)."""
    return DELEGATOR_APPROVAL if kind is PrincipalKind.USER_DELEGATED else OWNER_APPROVAL


def strictest(rulings: Iterable[Ruling]) -> Ruling:
    """The least permissive ruling; refused when there is none."""
    return min(rulings, key=lambda ruling: ruling.outcome, default=REFUSED)


def involvement_ruling(
    effect: Any,
    principal_kind: Any,
    level: Any,
    *,
    connector_kind: Any,
    labels: Any,
    owner_relaxed: bool = False,
    on_behalf_of_delegator: bool = False,
    unattended_granted: bool = False,
) -> Ruling:
    """One cell of the §4.3 matrix. Unknown input is refused.

    ``owner_relaxed`` is the owner's per-tool relaxation: it matters only for ``write_external``
    on a service connection of a catalog connector, at ``autonomous``, in an untainted run.
    ``on_behalf_of_delegator`` and ``unattended_granted`` describe a user-delegated call and are
    ignored for a service account.
    """
    effect_class, kind = parse_effect_class(effect), parse_principal_kind(principal_kind)
    involvement, connector = parse_involvement(level), parse_connector_kind(connector_kind)
    if effect_class is None or kind is None or involvement is None or connector is None:
        return REFUSED
    if kind is PrincipalKind.USER_DELEGATED:
        if connector is ConnectorKind.CUSTOM:
            return REFUSED  # not available in v1 (§2.1, §3.2)
        return _delegated_ruling(
            effect_class,
            involvement,
            on_behalf=on_behalf_of_delegator is True,
            unattended=unattended_granted is True,
        )
    if effect_class is EffectClass.READ_ONLY:
        return OWNER_APPROVAL if involvement is InvolvementLevel.HANDS_ON else ALLOWED
    # A custom connector's writes are never auto-approved (§2.1), idempotent ones included.
    automatic = (
        involvement is InvolvementLevel.AUTONOMOUS
        and connector is ConnectorKind.CATALOG
        and not is_tainted(labels)
    )
    if automatic and effect_class is EffectClass.WRITE_IDEMPOTENT:
        return ALLOWED
    if automatic and effect_class is EffectClass.WRITE_EXTERNAL and owner_relaxed is True:
        return ALLOWED
    return OWNER_APPROVAL


def _delegated_ruling(
    effect: EffectClass, level: InvolvementLevel, *, on_behalf: bool, unattended: bool
) -> Ruling:
    if effect is EffectClass.DESTRUCTIVE_OR_FINANCIAL:
        return REFUSED  # not available in v1 (§3.2), whoever would approve
    if effect is not EffectClass.READ_ONLY:
        return DELEGATOR_APPROVAL if on_behalf else REFUSED
    if not on_behalf and not unattended:
        return REFUSED
    if level is InvolvementLevel.HANDS_ON:
        return DELEGATOR_APPROVAL
    # The matrix names unattended reads only under ``autonomous``.
    if level is InvolvementLevel.ESCALATION and not on_behalf:
        return DELEGATOR_APPROVAL
    return ALLOWED
