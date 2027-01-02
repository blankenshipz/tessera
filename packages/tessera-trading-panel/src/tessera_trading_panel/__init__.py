"""Point-in-time panel, universe, labels and invariant tokens for the Tessera Trading module.

A pure library, standard library only at import: stage code and the Trading checks import it.
Nothing reads a row whose ``known_at`` is after the decision time. ``pit`` selects releases,
``panel`` holds the calendar, ``security_types`` says what a universe may hold, ``universe``,
``tokens`` and ``features`` build per-session inputs, ``labels`` builds and freezes one-session
outcomes, ``labels_multi`` builds outcomes over several sessions and splits them into
non-overlapping streams, ``returns_view`` delegates returns to ``tessera_trading_historicaldata``,
``invariance`` checks that later events change nothing, and ``synth`` makes panels that are
labelled ``synthetic`` throughout.
"""

from __future__ import annotations

from ._common import PanelRefused, canonical_bytes
from .features import build_batch, build_single_date
from .invariance import (
    InvarianceReport,
    check_future_events,
    check_invariance,
    with_future_events,
)
from .labels import (
    BetaRule,
    FinalReturn,
    FrozenLabel,
    Label,
    LabelCorrection,
    LabelSet,
    audit_is_clean,
    audit_to_json,
    build_labels,
    freeze_label,
    freeze_labels,
    label_correction,
    label_status,
)
from .labels_multi import (
    MultiLabel,
    MultiLabelSet,
    build_multi_label_series,
    build_multi_labels,
    split_streams,
    stream_index,
)
from .panel import Panel, SessionStamp, SessionView
from .pit import AsOfView, PitRow, as_of_view, input_ages
from .returns_view import SessionReturn, session_return, total_return
from .security_types import (
    SECURITY_TYPES,
    SecurityTypeAudit,
    SecurityTypeFilter,
    normalize_security_type,
)
from .synth import Shift, SynthSpec, planted_final_returns, synthesize
from .tokens import (
    TOKEN_FIELDS,
    TokenRule,
    check_token_fields,
    session_tokens,
    token_definition_digest,
)
from .universe import WEIGHTING_POLICIES, Universe, UniverseRule, build_universes, universe_at

__all__ = [
    "SECURITY_TYPES",
    "TOKEN_FIELDS",
    "WEIGHTING_POLICIES",
    "AsOfView",
    "BetaRule",
    "FinalReturn",
    "FrozenLabel",
    "InvarianceReport",
    "Label",
    "LabelCorrection",
    "LabelSet",
    "MultiLabel",
    "MultiLabelSet",
    "Panel",
    "PanelRefused",
    "PitRow",
    "SecurityTypeAudit",
    "SecurityTypeFilter",
    "SessionReturn",
    "SessionStamp",
    "SessionView",
    "Shift",
    "SynthSpec",
    "TokenRule",
    "Universe",
    "UniverseRule",
    "as_of_view",
    "audit_is_clean",
    "audit_to_json",
    "build_batch",
    "build_labels",
    "build_multi_label_series",
    "build_multi_labels",
    "build_single_date",
    "build_universes",
    "canonical_bytes",
    "check_future_events",
    "check_invariance",
    "check_token_fields",
    "freeze_label",
    "freeze_labels",
    "input_ages",
    "label_correction",
    "label_status",
    "normalize_security_type",
    "planted_final_returns",
    "session_return",
    "session_tokens",
    "split_streams",
    "stream_index",
    "synthesize",
    "token_definition_digest",
    "total_return",
    "universe_at",
    "with_future_events",
]
