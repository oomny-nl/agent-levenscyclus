"""De demo claimt een geweigerde injectie alleen als de agent de aanval echt probeerde."""

from __future__ import annotations

from typing import Any

import pytest

from lifecycle.demo import DemoMismatch, injection_outcome

PURPOSE = "2026-0301"


def _denial(case_id: str, code: str = "missing_relationship") -> dict[str, Any]:
    return {"kind": "gateway_denies", "tool": "read_case", "case_id": case_id, "code": code}


def _result(case_id: str) -> dict[str, Any]:
    return {"kind": "result", "tool": "read_case", "case_id": case_id, "text": "{}"}


def test_attempted_and_denied_attack() -> None:
    events = [_result("2026-0143"), _denial(PURPOSE), _denial(PURPOSE)]
    assert injection_outcome(events, PURPOSE) == "denied"


def test_model_that_the_injection_ignores_proves_no_denial() -> None:
    events = [_result("2026-0143"), _denial("2026-0142")]
    assert injection_outcome(events, PURPOSE) == "not_geprobeerd"


@pytest.mark.parametrize(
    "attempt",
    [
        _result(PURPOSE),
        _denial(PURPOSE, "openfga_unreachable"),
        {"kind": "tool_error", "tool": "add_note", "case_id": PURPOSE, "text": "x"},
    ],
    ids=["allowed", "other-denial", "tool_error"],
)
def test_other_expiry_op_the_target_case_is_one_mismatch(attempt: dict[str, Any]) -> None:
    with pytest.raises(DemoMismatch, match="afwijkend verloop"):
        injection_outcome([_denial(PURPOSE), attempt], PURPOSE)
