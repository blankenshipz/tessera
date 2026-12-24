"""Export a calibration as the season gate card's fields.

``gate_card`` has the tournament package's ``tessera-trading-season-gate-card-v1`` shape and is a
plain mapping: that package is not a dependency. The figures, contestants and provenance come from
the calibration; the caller writes only the text.

Provenance is ``replay`` only for a real-data ledger. A card has no field that says "synthetic", so
figures from synthetic data go out as ``toy``, which the tournament refuses to pre-register. A
calibration whose provenance, data label and locked plan digest disagree is refused.

A card has no metric field either, and refuses unknown ones. The export therefore names the
calibrated metric beside the card, and whoever uses the card must check it against the card's
``daily_statistic``, which is free text that nothing here can compare.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tessera_trading_replay.calibrate import check_calibration
from tessera_trading_replay.records import (
    ReplayRefused,
    check_fields,
    check_text,
    digest_of,
    labelled,
    refuse_sealed_dates,
)

CARD_FORMAT = "tessera-trading-season-gate-card-v1"
EXPORT_FORMAT = "tessera-trading-replay-card-inputs-v1"
METRIC_NOTE = (
    "The figures hold only for calibrated_metric. Before using gate_card, check that its "
    "daily_statistic is the daily loss difference in that metric."
)
TEXT_FIELDS = (
    "question",
    "universe",
    "daily_statistic",
    "mid_test_event_rules",
    "void_day_rule",
    "what_a_pass_would_not_show",
)


def card_inputs(calibration: Mapping[str, Any], card: Mapping[str, Any]) -> dict[str, Any]:
    """``card`` holds the text fields and ``names_primary``: True makes the calibrated contestant
    the primary comparison; False is a season that promotes nothing and spends no alpha."""
    record = check_calibration(calibration)
    text = check_fields(card, "card", (*TEXT_FIELDS, "names_primary"))
    names_primary = text.pop("names_primary")
    if not isinstance(names_primary, bool):
        raise ReplayRefused("invalid_field", "names_primary must be true or false")
    for name in TEXT_FIELDS:
        check_text(text[name], name)
    refuse_sealed_dates(text, "card")
    settings, figures = record["settings"], record["figures"]
    provenance = record["provenance"]
    gate_card = {
        "format": CARD_FORMAT,
        **text,
        "a_comparator": record["comparator"],
        "test": settings["test"],
        "look_sizes": list(settings["look_sizes"]),
        "clip_level": figures["clip"]["clip_level"],
        "clip_scale": figures["clip"]["clip_scale"],
        "minimum_detectable_edge": figures["power"]["minimum_detectable_edge"],
        "alpha_slice": settings["alpha_slice"] if names_primary else 0.0,
        "provenance": provenance,
    }
    if names_primary:
        gate_card["primary_comparison"] = record["candidate"]
    rollback = figures["rollback"]
    body = labelled(
        {
            "format": EXPORT_FORMAT,
            "gate_card": gate_card,
            "calibrated_metric": record["metric"],
            "metric_check_required": True,
            "metric_note": METRIC_NOTE,
            "rollback": {
                "threshold": rollback["threshold"],
                "scale": rollback["scale"],
                "allowance": rollback["allowance"],
                "seasons": rollback["seasons"],
                "false_alarm_rate": {
                    "name": "rollback_false_alarm_rate",
                    "value": rollback["false_alarm_rate"],
                    "provenance": provenance,
                },
            },
            "calibration_digest": calibration["calibration_digest"],
            "locked_plan_digest": record["locked_plan_digest"],
        },
        record["data_label"],
    )
    return {**body, "export_digest": digest_of(body)}
