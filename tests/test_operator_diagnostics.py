"""Operator diagnostics use exact amounts and the current on-chain roles."""

import pytest

from lido_csm_mcp.abi import ZERO_ADDRESS
from lido_csm_mcp.operator_diagnostics import (
    assess_bond,
    claim_permissions,
    describe_account_roles,
)


@pytest.mark.parametrize(
    "margin, shares, status",
    [
        (-1, 0, "BOND_DEFICIT"),
        (0, 0, "AT_REQUIREMENT"),
        (1, 0, "EXCESS_BOND"),
        (10**18, 1, "EXCESS_BOND"),
    ],
)
def test_margin_and_claimable_shares_are_independent(margin: int, shares: int, status: str) -> None:
    result = assess_bond(
        excess_or_deficit_wei=margin,
        locked_wei=0,
        locked_expired=None,
        bond_debt_wei=0,
        claimable_shares=shares,
    )
    assert result["status"] == status
    assert result["has_deficit"] is (margin < 0)
    assert result["has_claimable_bond"] is (shares > 0)
    assert result["has_active_lock"] is False
    assert result["has_bond_debt"] is False


@pytest.mark.parametrize(
    "expired, debt, active, has_debt",
    [(False, 1, True, True), (True, 1, False, True), (None, None, None, None)],
)
def test_lock_and_debt_survive_deficit(
    expired: bool | None, debt: int | None, active: bool | None, has_debt: bool | None
) -> None:
    result = assess_bond(
        excess_or_deficit_wei=-1,
        locked_wei=1,
        locked_expired=expired,
        bond_debt_wei=debt,
        claimable_shares=0,
    )
    assert result["has_deficit"] is True
    assert result["has_active_lock"] is active
    assert result["has_bond_debt"] is has_debt
    steps = " ".join(result["next_steps"]).lower()
    assert "lock" in steps and "debt" in steps


@pytest.mark.parametrize("extended", [True, False])
@pytest.mark.parametrize(
    "pending_manager, pending_rewards", [(False, False), (True, False), (False, True)]
)
def test_only_current_roles_determine_owner(
    extended: bool, pending_manager: bool, pending_rewards: bool
) -> None:
    manager, reward, proposed = ("0x" + digit * 40 for digit in "123")
    roles = describe_account_roles(
        {
            "manager": manager,
            "reward": reward,
            "extended_manager_permissions": extended,
            "proposed_manager": proposed if pending_manager else ZERO_ADDRESS,
            "proposed_reward": proposed if pending_rewards else ZERO_ADDRESS,
        }
    )
    assert roles["owner_role"] == ("MANAGER_ADDRESS" if extended else "REWARDS_ADDRESS")
    assert roles["owner_address"] == (manager if extended else reward)
    assert roles["pending_manager_change"] is pending_manager
    assert roles["pending_rewards_change"] is pending_rewards


def test_assess_bond_exposes_optional_bond_curve_id() -> None:
    without_curve = assess_bond(
        excess_or_deficit_wei=0,
        locked_wei=0,
        locked_expired=False,
        bond_debt_wei=0,
        claimable_shares=0,
    )
    assert "bond_curve_id" not in without_curve

    with_curve = assess_bond(
        excess_or_deficit_wei=0,
        locked_wei=0,
        locked_expired=False,
        bond_debt_wei=0,
        claimable_shares=0,
        bond_curve_id=2,
    )
    assert with_curve["bond_curve_id"] == 2


def test_claim_permissions_three_state_explanation() -> None:
    manager = "0x1111111111111111111111111111111111111111"
    reward = "0x2222222222222222222222222222222222222222"
    custom = "0x3333333333333333333333333333333333333333"
    addresses = {"manager": manager, "reward": reward, "extended_manager_permissions": False}

    # State 1: non-zero custom claimer
    with_custom = claim_permissions(addresses, custom)
    assert with_custom["custom_rewards_claimer"] == custom
    assert with_custom["custom_claimer_checked"] is True
    assert with_custom["eligible_callers"] == [reward, manager, custom]
    assert with_custom["explanation"] == (
        f"Manager, Rewards, and the configured custom rewards claimer ({custom}) "
        "may initiate claims regardless of extended manager permissions. "
        "Proceeds always go to Rewards."
    )

    # State 2: confirmed zero custom claimer
    confirmed_zero = claim_permissions(addresses, ZERO_ADDRESS)
    assert confirmed_zero["custom_rewards_claimer"] is None
    assert confirmed_zero["custom_claimer_checked"] is True
    assert confirmed_zero["eligible_callers"] == [reward, manager]
    assert confirmed_zero["explanation"] == (
        "Manager and Rewards may initiate claims (no custom rewards claimer is set). "
        "Proceeds always go to Rewards."
    )

    # State 3: custom claimer check unavailable (None)
    unchecked = claim_permissions(addresses, None)
    assert unchecked["custom_rewards_claimer"] is None
    assert unchecked["custom_claimer_checked"] is False
    assert unchecked["eligible_callers"] == [reward, manager]
    assert unchecked["explanation"] == (
        "Manager and Rewards may initiate claims; custom rewards claimer status "
        "could not be checked on-chain so eligible_callers may be incomplete. "
        "Proceeds always go to Rewards."
    )
