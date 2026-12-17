"""Operator diagnostics use exact amounts and the current on-chain roles."""

import pytest

from lido_csm_mcp.abi import ZERO_ADDRESS
from lido_csm_mcp.operator_diagnostics import assess_bond, describe_account_roles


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
