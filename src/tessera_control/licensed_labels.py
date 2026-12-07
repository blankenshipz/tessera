"""Which licence labels mean *licensed* data (platform storage; ADR 0245).

A connector declares a licence label (``Connector.licence_label``). Most labels name a
licence with obligations (a vendor's terms, per-series terms): that data is **licensed**.
Only the labels below are not: ``unlabelled`` (nothing declared) and labels for data that is
public by law or by its own licence, or synthetic. ``unknown-lineage`` is licensed: data whose
lineage cannot be resolved is treated as if it could be licensed (fail closed).

This set is the single source of truth for both placement (``platform_artifacts_storage``)
and compute admission (``licensed_inputs``). Adding a label here is a reviewed code change.
"""

from __future__ import annotations

from . import license_labels

#: Labels whose data is not licensed. Everything else is.
PUBLIC_LICENCE_LABELS = frozenset(
    {
        license_labels.UNLABELLED,
        "us-gov-public",
        "public-domain",
        "cc0",
        "synthetic",
    }
)


#: A label ending in this suffix marks data whose producer is marked experimental: it may be
#: explored and used in diagnostics, but never as gate evidence (``experimental_inputs``). A
#: producer leaves the class only through a reviewed change of its label, after its calibration
#: sample is signed off. The suffix is a naming rule so core names no optional module.
EXPERIMENTAL_LABEL_SUFFIX = "-experimental"

#: Legacy naming rule: before the experimental suffix existed, an experimental producer labelled
#: its outputs ``<producer>-derived``. Data carrying such a label is still experimental (fail
#: closed). No current label ends in this suffix; a new label must not use it. A naming rule,
#: like the suffix above, so core names no optional module (GB-m2).
LEGACY_EXPERIMENTAL_SUFFIX = "-derived"


def is_licensed_label(label: str) -> bool:
    return label not in PUBLIC_LICENCE_LABELS


def is_experimental_label(label: str) -> bool:
    return label.endswith((EXPERIMENTAL_LABEL_SUFFIX, LEGACY_EXPERIMENTAL_SUFFIX))


__all__ = [
    "EXPERIMENTAL_LABEL_SUFFIX",
    "LEGACY_EXPERIMENTAL_SUFFIX",
    "PUBLIC_LICENCE_LABELS",
    "is_experimental_label",
    "is_licensed_label",
]
