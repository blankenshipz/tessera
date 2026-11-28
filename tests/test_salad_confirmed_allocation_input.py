"""ADR 0226: an input call is served while an allocation change is unconfirmed.

Driven through the real guardian input path (the ``case`` fixture of
``test_salad_input_delivery``: a real safety service, fake provider, signed workload tokens).
"""

from __future__ import annotations

import pytest

pytest.importorskip("cryptography")

from test_salad_input_delivery import ask, case, give, tiny_chunks  # noqa: E402, F401
from test_salad_workload_jwt import signed  # noqa: E402

from tessera_control.salad_safety_service import ALLOCATION_CONFIRM_GAP_SECONDS  # noqa: E402


def test_an_input_call_is_served_while_a_change_is_pending(case):  # noqa: F811
    """ADR 0226 item 5, driven end to end through the real input path: one differing read
    leaves the bound machine's input calls served (its Salad-signed token still names the bound
    machine); a token naming the other machine is still refused; once a second read confirms
    the change, input is refused as before."""
    give(case)
    assert ask(case)["digest"]
    case.provider.machine = "e" * 32  # one read now reports a different machine
    case.clock[0] += 5
    case.service.loop()
    row = case.service._row(case.body["reservation"])
    assert row["allocation_pending"] and not row["allocation_uncertain"] and not row["recovery"]
    # Served while unconfirmed: the manifest and a chunk.
    assert ask(case)["digest"] == case.snapshot.digest
    assert ask(case, "chunk", seq=0)["schema"] == "tessera.input-range.v1"
    # The other machine's own token is refused, as always.
    other = dict(case.payload, sub="e" * 32, salad_machine_id="e" * 32)
    with pytest.raises(ValueError, match="workload_identity_rejected"):
        ask(case, token=signed(case.key, other))
    # A confirming read one poll later: the old path, input refused.
    case.clock[0] += ALLOCATION_CONFIRM_GAP_SECONDS
    case.service.loop()
    assert case.service._row(case.body["reservation"])["allocation_uncertain"] == 1
    with pytest.raises(ValueError):
        ask(case)
