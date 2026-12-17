"""Pure checks for queue explanations and evidence boundaries."""

from typing import Any

import pytest

from lido_csm_mcp.queue_diagnosis import at_share_limit, classify_deposit_queue_diagnosis

MODULE = {
    "status": "ACTIVE",
    "stake_share_limit_pct": 8.0,
    "active_share_pct": 1.0,
    "depositable_validators": 5,
}
OPERATOR = {
    "node_operator_id": 0,
    "bond_excess_or_deficit_wei": "0",
    "unbonded_keys": 0,
    "depositable_keys": 2,
}


def diagnose(
    module: dict[str, Any] | None = MODULE,
    operator: dict[str, Any] | None = None,
    available: int = 32 * 10**18,
) -> dict[str, Any]:
    return classify_deposit_queue_diagnosis(
        buffered_wei=32 * 10**18,
        depositable_wei=available,
        unfinalized_wq_wei=64 * 10**18 if available == 0 else 0,
        target_module=module,
        operator_summary=operator,
    )


@pytest.mark.parametrize("operator", [None, OPERATOR])
def test_ready_is_scoped_to_checked_inputs(operator: dict[str, Any] | None) -> None:
    diag = diagnose(operator=operator)
    assert diag["status"] == "READY_FOR_DEPOSITS"
    assert diag["operator_assessment"] == (
        "NOT_CHECKED" if operator is None else "NO_CONSTRAINT_DETECTED"
    )
    assert diag["constraints"] == {"protocol": [], "module": [], "operator": []}
    assert diag["estimated_wait_time"] is None
    assert diag["summary"] and diag["next_steps"]
    assert "activation" in " ".join(diag["limitations"])


def test_independent_constraints_survive_together() -> None:
    diag = diagnose(
        module={
            **MODULE,
            "depositable_validators": 0,
            "top_up_queue": {"enabled": True, "length": 32, "limit": 32},
        },
        operator={
            **OPERATOR,
            "depositable_keys": 0,
            "unbonded_keys": 1,
            "bond_excess_or_deficit_wei": "-1",
        },
        available=0,
    )
    assert diag["status"] == "BLOCKED_OR_WAITING"
    assert diag["operator_assessment"] == "REVIEW_REQUIRED"
    assert diag["constraints"] == {
        "protocol": ["WITHDRAWAL_QUEUE_ABSORBING_BUFFER"],
        "module": ["TOP_UP_QUEUE_FULL"],
        "operator": ["OPERATOR_BOND_DEFICIT_OR_UNBONDED", "OPERATOR_NO_DEPOSITABLE_KEYS"],
    }
    assert diag["codes"] == [code for codes in diag["constraints"].values() for code in codes]
    assert len(diag["reasons"]) == len(diag["codes"])


@pytest.mark.parametrize(
    "module, operator, code",
    [
        (None, OPERATOR, "MODULE_DATA_UNAVAILABLE"),
        ({"status": "ACTIVE"}, OPERATOR, "MODULE_DATA_UNAVAILABLE"),
        (MODULE, {"node_operator_id": 0}, "OPERATOR_DATA_UNAVAILABLE"),
    ],
)
def test_incomplete_snapshot_cannot_report_ready(
    module: dict[str, Any] | None, operator: dict[str, Any], code: str
) -> None:
    diag = diagnose(module, operator)
    assert diag["status"] == "BLOCKED_OR_WAITING"
    assert diag["codes"] == [code]
    if code == "OPERATOR_DATA_UNAVAILABLE":
        assert diag["operator_assessment"] == "UNKNOWN"


def test_integer_share_limit_check_takes_precedence_over_rounded_percentage() -> None:
    rounded = {**MODULE, "active_share_pct": 8.0}
    assert diagnose(rounded)["codes"] == ["MODULE_AT_SHARE_LIMIT"]
    assert diagnose({**rounded, "at_share_limit": False})["codes"] == []


def test_operator_can_be_clear_even_when_protocol_is_short_by_one_wei() -> None:
    diag = diagnose(operator=OPERATOR, available=32 * 10**18 - 1)
    assert diag["operator_assessment"] == "NO_CONSTRAINT_DETECTED"
    assert diag["codes"] == ["INSUFFICIENT_DEPOSITABLE_ETHER"]
    assert "31.999999999999999999" in diag["reasons"][0]


@pytest.mark.parametrize(
    "length, limit, full", [("9", "32", False), ("10", "9", True), (9, "9", True)]
)
def test_queue_counts_compare_numerically(length: str | int, limit: str, full: bool) -> None:
    queue = {"enabled": True, "length": length, "limit": limit}
    diag = diagnose({**MODULE, "depositable_validators": 0, "top_up_queue": queue})
    assert ("TOP_UP_QUEUE_FULL" in diag["codes"]) is full


def test_withdrawal_reason_preserves_one_wei_difference() -> None:
    diag = classify_deposit_queue_diagnosis(
        buffered_wei=10**18, depositable_wei=0, unfinalized_wq_wei=10**18 + 1, target_module=MODULE
    )
    assert "1.000000000000000001 ETH" in diag["reasons"][0]


def test_stake_just_below_cap_rounds_to_cap_but_remains_eligible() -> None:
    assert not at_share_limit(799_999, 10_000_000, 800)
    assert at_share_limit(800_000, 10_000_000, 800)
    assert at_share_limit(0, 0, 0)
    assert not at_share_limit(0, 0, 800)


@pytest.mark.parametrize(
    "fields, expected",
    [
        ({}, "UNKNOWN"),
        ({"withdrawal_credentials_type": 1}, "NOT_APPLICABLE"),
        ({"top_up_queue": {"enabled": False}}, "DISABLED"),
        ({"top_up_queue": {"enabled": True, "limit": 2}}, "UNKNOWN"),
        ({"top_up_queue": {"enabled": True, "limit": 2, "length": 2}}, "FULL"),
        ({"top_up_queue": {"enabled": True, "limit": 2, "length": 1}}, "AVAILABLE"),
    ],
)
def test_top_up_status_is_independent_of_initial_deposits(
    fields: dict[str, Any], expected: str
) -> None:
    diag = diagnose({**MODULE, **fields})
    assert diag["top_up_queue_status"] == expected
    assert diag["status"] == "READY_FOR_DEPOSITS"
