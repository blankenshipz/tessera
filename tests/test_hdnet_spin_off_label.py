"""A spin-off day is never clean: the vendor's row has no value for the distributed shares, so the
return omits it. Synthetic prices only."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-historicaldata" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tessera_trading_historicaldata import (  # noqa: E402
    LabelFreezeRefused,
    PriceDay,
    audit_corporate_actions,
    require_label_freezable,
    row_exclusion_declaration,
    total_return,
)
from tessera_trading_historicaldata.integrity import COUNTED, EXCLUDING, RULE_ID  # noqa: E402

D1, D2, D3 = "2026-06-01", "2026-06-02", "2026-06-03"
DOWNLOAD = "2026-06-05T12:00:00Z"
SPIN = "ADJ:SPIN:3:4"


def _days(first, last, *, halted=None, **event):
    days = [PriceDay("lc:a", D1, *first, DOWNLOAD), PriceDay("lc:a", D3, *last, DOWNLOAD, **event)]
    return days if halted is None else [*days, PriceDay("lc:a", D2, **halted)]


def _codes(report):
    return [finding.code for finding in report.findings]


def test_the_rule_has_a_new_version_and_the_code_excludes():
    assert RULE_ID == "hdnet-ca-integrity-v2"
    assert "ca_spin_value_omitted" in EXCLUDING and "ca_spin_value_omitted" in COUNTED


def test_a_matching_spin_off_is_excluded_and_its_provisional_label_is_refused():
    report = audit_corporate_actions(_days((100.0, 75.0), (75.0, 75.0), dividend_type=SPIN))
    assert _codes(report) == ["ca_spin_value_omitted"]
    assert report.counts["ca_spin_value_omitted"] == 1
    assert report.findings[0].event_factor == pytest.approx(4 / 3)
    assert report.excluded == (("lc:a", D3),) and not report.is_clean("lc:a", D3)
    assert total_return(100.0, 75.0, None, None, SPIN) == pytest.approx(-0.25)  # the wrong label
    with pytest.raises(LabelFreezeRefused):
        require_label_freezable(report, "lc:a", D3, "2026-06-10")
    declaration = row_exclusion_declaration(report, name="ca", stage_key="fold0")
    assert (declaration["rule_id"], declaration["excluded_rows"]) == (RULE_ID, 1)


@pytest.mark.parametrize(
    ("first_adj", "event"),
    [
        (75.0 * 0.99, {"dividend": 1.0, "dividend_type": f"CD+{SPIN}"}),
        (37.5, {"split": "1:2", "dividend_type": SPIN}),
    ],
)
def test_a_spin_off_beside_another_event_is_excluded(first_adj, event):
    last = 75.0 if "split" not in event else 37.5
    report = audit_corporate_actions(_days((100.0, first_adj), (last, last), **event))
    assert _codes(report) == ["ca_spin_value_omitted"]


def test_a_spin_off_carried_from_an_unpriced_day_excludes_the_next_priced_day():
    days = _days((100.0, 75.0), (75.0, 75.0), halted={"dividend_type": SPIN})
    report = audit_corporate_actions(days)
    assert _codes(report) == ["ca_spin_value_omitted"]
    assert report.excluded == (("lc:a", D3),)
    assert report.findings[0].detail == f"carried from {D2}"


def test_a_spin_off_whose_factor_does_not_match_stays_a_mismatch():
    report = audit_corporate_actions(_days((100.0, 100.0), (75.0, 75.0), dividend_type=SPIN))
    assert _codes(report) == ["ca_ratio_mismatch"]
