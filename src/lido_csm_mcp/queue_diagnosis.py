"""Explain initial CSM deposits using only the observed queue snapshot."""

from __future__ import annotations

from typing import Any

from .abi import wei_to_eth_decimal


def at_share_limit(stake: int, total: int, limit_bp: int) -> bool:
    """Compare stake units before rounding percentages for display."""
    return limit_bp == 0 or (total > 0 and stake * 10_000 >= total * limit_bp)


def _top_up_status(module: dict[str, Any] | None) -> str:
    if not module:
        return "UNKNOWN"
    if module.get("withdrawal_credentials_type") == 1:
        return "NOT_APPLICABLE"
    queue = module.get("top_up_queue") or {}
    if queue.get("enabled") is False:
        return "DISABLED"
    length, limit = queue.get("length"), queue.get("limit")
    if not queue.get("enabled") or length is None or limit is None or int(limit) <= 0:
        return "UNKNOWN"
    return "FULL" if int(length) >= int(limit) else "AVAILABLE"


def _module_findings(module: dict[str, Any] | None, top_up_status: str) -> dict[str, str]:
    """Keep each queue code paired with the observation supporting it."""
    if not module:
        return {"MODULE_DATA_UNAVAILABLE": "No matching module was found in StakingRouter."}

    findings = {}
    status = module.get("status")
    limit = module.get("stake_share_limit_pct")
    share = module.get("active_share_pct")
    keys = module.get("depositable_validators")
    if None in (status, limit, share, keys):
        findings["MODULE_DATA_UNAVAILABLE"] = "Some module deposit data is unavailable."
    if status is not None and status != "ACTIVE":
        findings["MODULE_NOT_ACTIVE"] = f"StakingRouter reports module status {status}."
    # Only legacy snapshots need a comparison of the displayed percentages.
    at_limit = module.get("at_share_limit")
    if at_limit is None and limit is not None and share is not None:
        at_limit = float(share) >= float(limit)
    if at_limit and limit is not None and share is not None:
        findings["MODULE_AT_SHARE_LIMIT"] = (
            f"The module has reached its stake share limit ({share}% of stake, {limit}% cap)."
        )
    if keys is not None and int(keys) == 0:
        if top_up_status == "FULL":
            queue = module["top_up_queue"]
            length, capacity = queue["length"], queue["limit"]
            findings["TOP_UP_QUEUE_FULL"] = (
                f"The top-up queue is full ({length}/{capacity}). "
                "The module also reports zero keys available for initial deposits. "
                "These observations alone do not identify the cause of an individual delay."
            )
        else:
            findings["NO_DEPOSITABLE_KEYS_IN_MODULE"] = (
                "The module reports zero keys available for initial deposits."
            )
    return findings


def _operator_findings(operator: dict[str, Any]) -> dict[str, str]:
    findings = {}
    op_id = operator.get("node_operator_id")
    balance = operator.get("bond_excess_or_deficit_wei")
    unbonded = operator.get("unbonded_keys")
    keys = operator.get("depositable_keys")
    if None in (op_id, balance, unbonded, keys):
        findings["OPERATOR_DATA_UNAVAILABLE"] = "Some operator deposit data is unavailable."
    issues = []
    if balance is not None and int(balance) < 0:
        issues.append("a bond deficit")
    if unbonded is not None and int(unbonded) > 0:
        issues.append(f"unbonded keys ({unbonded})")
    if issues:
        findings["OPERATOR_BOND_DEFICIT_OR_UNBONDED"] = (
            "The operator has " + " and ".join(issues) + "."
        )
    if keys is not None and int(keys) == 0:
        findings["OPERATOR_NO_DEPOSITABLE_KEYS"] = (
            "The operator has no keys eligible for an initial deposit."
        )
    return findings


def classify_deposit_queue_diagnosis(
    *,
    buffered_wei: int,
    depositable_wei: int,
    unfinalized_wq_wei: int,
    target_module: dict[str, Any] | None,
    operator_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Describe constraints by scope without predicting allocation or activation times."""
    protocol = {}
    if depositable_wei == 0 and unfinalized_wq_wei > buffered_wei:
        protocol["WITHDRAWAL_QUEUE_ABSORBING_BUFFER"] = (
            f"Unfinalized withdrawals ({wei_to_eth_decimal(unfinalized_wq_wei):,f} ETH) exceed "
            f"the protocol buffer ({wei_to_eth_decimal(buffered_wei):,f} ETH). "
            "No ETH is available for deposits."
        )
    elif depositable_wei < 32 * 10**18:
        protocol["INSUFFICIENT_DEPOSITABLE_ETHER"] = (
            f"The protocol has {wei_to_eth_decimal(depositable_wei):,f} ETH available, "
            "below the 32 ETH needed for an initial deposit."
        )

    top_up_status = _top_up_status(target_module)
    module = _module_findings(target_module, top_up_status)
    operator = _operator_findings(operator_summary) if operator_summary is not None else {}
    groups = {"protocol": protocol, "module": module, "operator": operator}
    findings = {code: reason for group in groups.values() for code, reason in group.items()}
    scopes = [name for name, group in groups.items() if group]
    summary = (
        "Initial deposit checks need attention at these levels (" + ", ".join(scopes) + ")."
        if scopes
        else "No initial deposit constraint was detected in the checked data."
    )

    steps = []
    if operator_summary is None:
        assessment = "NOT_CHECKED"
        summary += " Individual operator eligibility was not checked."
        steps.append("Run queue-diag with your operator ID to check bond and key eligibility.")
    elif "OPERATOR_DATA_UNAVAILABLE" in operator:
        assessment = "UNKNOWN"
        steps.append("Retry the operator query before assessing eligibility.")
    elif operator:
        assessment = "REVIEW_REQUIRED"
        if "OPERATOR_BOND_DEFICIT_OR_UNBONDED" in operator:
            steps.append("Review your bond and unbonded keys in the operator report.")
        if "OPERATOR_NO_DEPOSITABLE_KEYS" in operator:
            steps.append("Compare added, vetted and already deposited keys in the operator report.")
    else:
        assessment = "NO_CONSTRAINT_DETECTED"
    if "MODULE_DATA_UNAVAILABLE" in module:
        steps.append("Verify the network and module address, then retry.")
    elif protocol or module:
        steps.append("Recheck the protocol buffer and module conditions as deposits progress.")
    steps.append("Check #cs-announcements for temporary deposit routing priorities.")

    offchain_note = (
        "The Lido Depositor Bot sets temporary routing priorities off-chain. "
        "The snapshot cannot confirm those priorities."
    )
    return {
        "status": "BLOCKED_OR_WAITING" if findings else "READY_FOR_DEPOSITS",
        "codes": list(findings),
        "reasons": list(findings.values()) or [summary],
        "offchain_note": offchain_note,
        "summary": summary,
        "constraints": {name: list(group) for name, group in groups.items()},
        "operator_assessment": assessment,
        "top_up_queue_status": top_up_status,
        "next_steps": steps,
        "estimated_wait_time": None,
        "limitations": [
            "Initial deposits, validator activation and later top-ups are separate stages. "
            "Queue conditions cannot predict timing for an individual validator.",
            "Report top-up capacity and initial deposit availability separately. "
            "This snapshot does not establish a causal link between them.",
            "Off-chain deposit routing priorities can change.",
        ],
    }
