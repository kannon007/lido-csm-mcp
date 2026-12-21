"""Read-only explanations of a CSM operator snapshot."""

from typing import Any

from .abi import ZERO_ADDRESS, is_zero_address, wei_to_eth_decimal


def assess_bond(
    *,
    excess_or_deficit_wei: int,
    locked_wei: int,
    locked_expired: bool | None,
    bond_debt_wei: int | None,
    claimable_shares: int,
    bond_curve_id: int | None = None,
) -> dict[str, Any]:
    """Classify the bond margin independently of locks, debt and claimable shares."""
    next_steps = []
    if excess_or_deficit_wei < 0:
        status = "BOND_DEFICIT"
        summary = "Bond is below the current requirement."
        next_steps.append("Compare the shortfall with the required bond and unbonded key count.")
    elif excess_or_deficit_wei > 0:
        status = "EXCESS_BOND"
        summary = "Bond exceeds the current requirement."
    else:
        status = "AT_REQUIREMENT"
        summary = "Bond exactly meets the current requirement."

    active_lock: bool | None = False
    if locked_wei > 0:
        if locked_expired is None:
            active_lock = None
            next_steps.append("A lock is recorded. Check its expiry in the CSM widget.")
        elif locked_expired:
            next_steps.append("The recorded lock has expired. Review the remaining lock record.")
        else:
            active_lock = True
            next_steps.append("Review the active bond lock amount and expiry.")

    if bond_debt_wei is None:
        next_steps.append("Bond debt is unknown. Check the CSM widget.")
    elif bond_debt_wei > 0:
        next_steps.append("Review outstanding bond debt and its effect on future rewards.")

    if claimable_shares > 0:
        summary += " Accounting reports claimable bond shares."
    else:
        summary += " Accounting reports no claimable bond shares."
    if excess_or_deficit_wei > 0 or claimable_shares > 0:
        next_steps.append("Check the rewards report for the net amount after fee splits.")

    assessment: dict[str, Any] = {
        "status": status,
        "has_deficit": excess_or_deficit_wei < 0,
        "has_active_lock": active_lock,
        "has_bond_debt": None if bond_debt_wei is None else bond_debt_wei > 0,
        "has_claimable_bond": claimable_shares > 0,
        "summary": summary,
        "next_steps": next_steps,
    }
    if bond_curve_id is not None:
        assessment["bond_curve_id"] = bond_curve_id
    return assessment


def claim_permissions(addresses: dict[str, Any], custom: str | None) -> dict[str, Any]:
    """A missing optional read differs from a confirmed zero custom claimer."""
    callers = [addresses["reward"], addresses["manager"]]
    has_custom = custom is not None and not is_zero_address(custom)
    if has_custom:
        assert custom is not None
        callers.append(custom)
        explanation = (
            f"Manager, Rewards, and the configured custom rewards claimer ({custom}) "
            "may initiate claims regardless of extended manager permissions. "
            "Proceeds always go to Rewards."
        )
    elif custom is None:
        explanation = (
            "Manager and Rewards may initiate claims; custom rewards claimer status "
            "could not be checked on-chain so eligible_callers may be incomplete. "
            "Proceeds always go to Rewards."
        )
    else:
        explanation = (
            "Manager and Rewards may initiate claims (no custom rewards claimer is set). "
            "Proceeds always go to Rewards."
        )
    return {
        "recipient": addresses["reward"],
        "eligible_callers": list(dict.fromkeys(callers)),
        "custom_rewards_claimer": custom if has_custom else None,
        "custom_claimer_checked": custom is not None,
        "explanation": explanation,
    }


def describe_account_roles(addresses: dict[str, Any]) -> dict[str, Any]:
    """Resolve ownership from current roles, independent of pending changes or eligibility."""
    extended = addresses["extended_manager_permissions"]
    owner = "Manager" if extended else "Rewards"
    return {
        "owner_role": "MANAGER_ADDRESS" if extended else "REWARDS_ADDRESS",
        "owner_address": addresses["manager" if extended else "reward"],
        "pending_manager_change": not is_zero_address(addresses["proposed_manager"]),
        "pending_rewards_change": not is_zero_address(addresses["proposed_reward"]),
        "explanation": [
            "The Manager manages validator keys. The Rewards address receives payouts.",
            f"The {owner} address owns this operator and handles operator type claims.",
            "Check ICS or IDVTC eligibility separately in the official CSM widget.",
        ],
    }


def _as_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped.isascii():
            if stripped.isdigit() or (stripped[0] == "-" and stripped[1:].isdigit()):
                return int(stripped)
    return None


def classify_operator_health(operator_data: dict[str, Any]) -> dict[str, Any]:
    """Classify a CSM node operator's health into ACTION_REQUIRED, WARNING, or HEALTHY."""
    alerts: list[str] = []
    has_action_required = False
    has_warning = False

    unbonded_to_eject = _as_optional_int(operator_data.get("unbonded_keys_to_eject")) or 0
    raw_total_added = _as_optional_int(operator_data.get("total_added_keys"))
    raw_total_deposited = _as_optional_int(operator_data.get("total_deposited_keys"))
    if raw_total_added is not None and raw_total_deposited is not None:
        non_deposited = max(0, raw_total_added - raw_total_deposited)
        active_to_eject = max(0, unbonded_to_eject - non_deposited)
    else:
        active_to_eject = unbonded_to_eject

    if active_to_eject > 0:
        has_action_required = True
        alerts.append(
            f"{active_to_eject} unbonded key(s) queued for ejection. Review bond and key status."
        )

    unbonded_keys = _as_optional_int(operator_data.get("unbonded_keys_count")) or 0
    if unbonded_keys > 0:
        has_action_required = True
        alerts.append(f"{unbonded_keys} unbonded key(s) detected. Review the bond requirement.")

    stuck_validators = _as_optional_int(operator_data.get("stuck_validators_count")) or 0
    if stuck_validators > 0:
        has_action_required = True
        alerts.append(f"{stuck_validators} stuck validator(s) detected. Review validator status.")

    deficit_wei = _as_optional_int(operator_data.get("bond_excess_or_deficit_wei"))
    if deficit_wei is not None:
        if deficit_wei < 0:
            has_action_required = True
            alerts.append(f"Bond deficit of {wei_to_eth_decimal(-deficit_wei):f} ETH.")
    else:
        deficit_eth = operator_data.get("bond_excess_or_deficit_eth")
        if (
            isinstance(deficit_eth, (int, float))
            and not isinstance(deficit_eth, bool)
            and deficit_eth < 0
        ):
            has_action_required = True
            alerts.append(f"Bond deficit of {abs(deficit_eth):.6f} ETH.")

    bond_debt_wei = _as_optional_int(operator_data.get("bond_debt_wei", 0))
    if bond_debt_wei is None:
        has_warning = True
        alerts.append("Bond debt could not be checked.")
    elif bond_debt_wei > 0:
        has_action_required = True
        alerts.append(f"Active bond debt of {wei_to_eth_decimal(bond_debt_wei):f} ETH.")

    locked_bond_wei = _as_optional_int(operator_data.get("locked_bond_wei")) or 0
    if locked_bond_wei > 0:
        locked_until = operator_data.get("locked_bond_until", 0)
        locked_expired = operator_data.get("locked_bond_expired")
        locked_eth_str = format(wei_to_eth_decimal(locked_bond_wei), "f")
        if locked_expired is None:
            has_warning = True
            alerts.append(f"Lock expiry unavailable for {locked_eth_str} ETH of recorded bond.")
        elif locked_expired:
            has_warning = True
            alerts.append(
                f"Expired locked bond ({locked_eth_str} ETH, expired at timestamp "
                f"{locked_until}) can be removed to free bond."
            )
        else:
            has_action_required = True
            alerts.append(
                f"Locked bond penalty active ({locked_eth_str} ETH locked until "
                f"timestamp {locked_until})."
            )

    proposed_manager = operator_data.get("proposed_manager_address", ZERO_ADDRESS)
    if not is_zero_address(proposed_manager):
        has_warning = True
        alerts.append(f"Pending manager address change to {proposed_manager}.")

    proposed_reward = operator_data.get("proposed_reward_address", ZERO_ADDRESS)
    if not is_zero_address(proposed_reward):
        has_warning = True
        alerts.append(f"Pending reward address change to {proposed_reward}.")

    total_added = _as_optional_int(operator_data.get("total_added_keys")) or 0
    total_vetted = _as_optional_int(operator_data.get("total_vetted_keys")) or 0
    if total_added > total_vetted:
        has_warning = True
        alerts.append(
            f"{total_added - total_vetted} added key(s) not yet vetted "
            f"({total_vetted}/{total_added} vetted)."
        )

    target_limit_mode = _as_optional_int(operator_data.get("target_limit_mode")) or 0
    if target_limit_mode > 0:
        has_warning = True
        target_limit = _as_optional_int(operator_data.get("target_limit")) or 0
        alerts.append(
            f"Target validator limit active (mode={target_limit_mode}, limit={target_limit})."
        )

    if has_action_required:
        status = "ACTION_REQUIRED"
    elif has_warning:
        status = "WARNING"
    else:
        status = "HEALTHY"

    return {"status": status, "alerts": alerts}
