"""Non-custodial transaction builder for Lido CSM v3 (Safe TX Builder & Foundry cast)."""

from __future__ import annotations

import copy
import json
import logging
import re
import time
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from web3 import Web3

if TYPE_CHECKING:
    from eth_typing import ChecksumAddress

from .abi import (
    ACCOUNTING_WRITE_ABI,
    CSM_WRITE_ABI,
    UINT256_MAX,
    WQ_MAX_STETH_WITHDRAWAL_WEI,
    WQ_MIN_STETH_WITHDRAWAL_WEI,
    ZERO_ADDRESS,
    encode_contract_call_hex,
    eth_to_wei,
    wei_to_eth_str,
)

if TYPE_CHECKING:
    from .client import CSMClient

logger = logging.getLogger("lido_csm_mcp")

_HEX_CALLDATA_RE = re.compile(r"0x([0-9a-fA-F]{2})*")
_TOPUP_ROUNDING_BUFFER_WEI = 10**14  # 0.0001 ETH stETH-share rounding buffer


def _validate_non_negative_int(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{label} must be >= 0, got {value}")
    return value


def _validate_positive_int(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer, got {type(value).__name__}")
    if value <= 0:
        raise ValueError(f"{label} must be > 0, got {value}")
    return value


def _validate_checksum_address(address: str, label: str = "address") -> ChecksumAddress:
    if not isinstance(address, str) or not Web3.is_address(address):
        raise ValueError(f"Invalid Ethereum {label}: {address!r}")
    return Web3.to_checksum_address(address)


def _bytes_to_0x_hex(raw: Any) -> str:
    if isinstance(raw, (bytes, bytearray)):
        return "0x" + bytes(raw).hex()
    if isinstance(raw, str):
        return raw if raw.startswith("0x") else f"0x{raw}"
    return str(raw)


def _validate_hex_calldata(data_hex: str) -> str:
    """Normalize optional leading 0x and strictly validate even-length hex calldata."""
    if not isinstance(data_hex, str):
        raise ValueError(f"Calldata must be a hex string, got {type(data_hex).__name__}")
    if data_hex.startswith(("0x", "0X")):
        normalized = "0x" + data_hex[2:]
    else:
        normalized = "0x" + data_hex
    if not _HEX_CALLDATA_RE.fullmatch(normalized):
        raise ValueError(
            "Invalid hex calldata: must match ^0x([0-9a-fA-F]{2})*$ with no whitespace "
            "or special characters."
        )
    return normalized


def _format_safe_abi_input(inp: dict[str, Any]) -> dict[str, Any]:
    formatted: dict[str, Any] = {
        "internalType": inp.get("internalType", inp["type"]),
        "name": inp.get("name", ""),
        "type": inp["type"],
    }
    if "components" in inp:
        formatted["components"] = [_format_safe_abi_input(c) for c in inp["components"]]
    return formatted


def _abi_to_safe_contract_method(
    abi_list: list[dict[str, Any]],
    fn_name: str,
) -> dict[str, Any]:
    """Build a Safe Transaction Builder `contractMethod` descriptor from a contract ABI."""
    for entry in abi_list:
        if entry.get("type") == "function" and entry.get("name") == fn_name:
            return {
                "inputs": [_format_safe_abi_input(inp) for inp in entry.get("inputs", [])],
                "name": fn_name,
                "payable": entry.get("stateMutability") == "payable",
            }
    raise ValueError(f"Function {fn_name!r} not found in ABI")


def compute_safe_batch_checksum(batch: dict[str, Any]) -> str:
    """Compute Safe Transaction Builder v1.0 deterministic Keccak-256 batch checksum."""
    copied = copy.deepcopy(batch)
    meta = copied.get("meta")
    if isinstance(meta, dict):
        meta["name"] = None
        meta.pop("checksum", None)
    serialized = json.dumps(copied, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = Web3.keccak(text=serialized).hex()
    return digest if digest.startswith("0x") else f"0x{digest}"


def build_safe_tx_batch(
    to: str,
    value_wei: int,
    data_hex: str,
    description: str,
    chain_id: int = 1,
    contract_method: dict[str, Any] | None = None,
    contract_inputs_values: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a Safe Transaction Builder v1.0 JSON batch with deterministic checksum."""
    clean_value = _validate_non_negative_int(value_wei, "value_wei")
    clean_chain_id = _validate_positive_int(chain_id, "chain_id")
    checksum_to = _validate_checksum_address(to, "to")
    clean_hex = _validate_hex_calldata(data_hex)

    batch: dict[str, Any] = {
        "version": "1.0",
        "chainId": str(clean_chain_id),
        "createdAt": int(time.time() * 1000),
        "meta": {
            "name": "lido-csm-mcp",
            "description": description,
            "txBuilderVersion": "1.17.1",
            "createdFromSafeAddress": "",
            "createdFromOwnerAddress": "",
        },
        "transactions": [
            {
                "to": checksum_to,
                "value": str(clean_value),
                "data": clean_hex,
                "contractMethod": contract_method,
                "contractInputsValues": contract_inputs_values,
            }
        ],
    }
    batch["meta"]["checksum"] = compute_safe_batch_checksum(batch)
    return batch


def build_cast_ledger_command(
    to: str,
    value_wei: int,
    data_hex: str,
    chain_id: int = 1,
) -> str:
    """Build a shell-safe Foundry `cast send --ledger` command for offline hardware signing."""
    clean_value = _validate_non_negative_int(value_wei, "value_wei")
    clean_chain_id = _validate_positive_int(chain_id, "chain_id")
    checksum_to = _validate_checksum_address(to, "to")
    clean_hex = _validate_hex_calldata(data_hex)

    cmd = f"cast send --ledger --chain {clean_chain_id} {checksum_to} {clean_hex}"
    if clean_value > 0:
        cmd += f" --value {clean_value}"
    cmd += ' --rpc-url "$ETH_RPC_URL"'
    return cmd


def _parse_legacy_excess_or_deficit_wei(raw_eth: Any) -> int:
    """Fallback conversion for legacy mocks lacking `excess_or_deficit_wei`."""
    dec = Decimal(str(raw_eth).strip())
    if dec == 0:
        return 0
    if dec > 0:
        return eth_to_wei(dec)
    return -eth_to_wei(-dec)


class CSMOpsBuilder:
    """Builds unsigned, eth_call-simulated operational transactions for Lido CSM v3."""

    def __init__(self, client: CSMClient) -> None:
        self._client = client

    def _simulate_call(
        self,
        to: str,
        data_hex: str,
        caller: str,
        value_wei: int = 0,
        use_balance_override: bool = False,
    ) -> dict[str, Any]:
        tx_params: dict[str, Any] = {
            "from": caller,
            "to": to,
            "data": data_hex,
        }
        if value_wei > 0:
            tx_params["value"] = value_wei

        if use_balance_override:
            state_override = {caller: {"balance": hex(value_wei + 10**18)}}
            try:
                raw_result = self._client.eth_call(tx_params, "latest", state_override)
                return {
                    "ok": True,
                    "caller": caller,
                    "state_override_used": True,
                    "return_data": _bytes_to_0x_hex(raw_result),
                }
            except Exception as override_exc:
                logger.debug(
                    "eth_call with state_override failed (%s); falling back to plain eth_call",
                    override_exc,
                )

        try:
            raw_result = self._client.eth_call(tx_params)
            result: dict[str, Any] = {
                "ok": True,
                "caller": caller,
                "return_data": _bytes_to_0x_hex(raw_result),
            }
            if use_balance_override:
                result["state_override_used"] = False
            return result
        except Exception as exc:
            result = {
                "ok": False,
                "caller": caller,
                "error": str(exc),
            }
            if use_balance_override:
                result["state_override_used"] = False
            return result

    def prepare_bond_topup_tx(
        self,
        node_operator_id: int,
        amount_eth: str | Decimal | int | float | None = None,
    ) -> dict[str, Any]:
        """Prepare an unsigned CSAccounting.depositETH(nodeOperatorId) bond top-up transaction."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")
        chain_id = self._client.chain_id
        health = self._client.get_node_operator_health(op_id)
        bond = health["bond"]

        if "excess_or_deficit_wei" in bond and bond["excess_or_deficit_wei"] is not None:
            deficit_wei = int(bond["excess_or_deficit_wei"])
        else:
            deficit_wei = _parse_legacy_excess_or_deficit_wei(bond.get("excess_or_deficit_eth", 0))

        if amount_eth is None:
            if deficit_wei >= 0:
                raise ValueError(
                    "Operator has no bond deficit; pass explicit amount_eth > 0 to top up."
                )
            value_wei = abs(deficit_wei) + _TOPUP_ROUNDING_BUFFER_WEI
        else:
            value_wei = eth_to_wei(amount_eth)

        accounting_addr = _validate_checksum_address(
            self._client.accounting_address, "accounting_address"
        )
        accounting_write = self._client.w3.eth.contract(
            address=accounting_addr, abi=ACCOUNTING_WRITE_ABI
        )
        data_hex = encode_contract_call_hex(accounting_write, "depositETH", [op_id])

        addrs = health.get("addresses", {})
        caller_raw = addrs.get("manager") or addrs.get("reward") or ZERO_ADDRESS
        caller = _validate_checksum_address(caller_raw, "caller")

        simulation = self._simulate_call(
            to=accounting_addr,
            data_hex=data_hex,
            caller=caller,
            value_wei=value_wei,
            use_balance_override=True,
        )

        topup_eth_str = wei_to_eth_str(value_wei)
        description = f"Lido CSM bond top-up for Node Operator #{op_id} ({topup_eth_str} ETH)"
        contract_method = _abi_to_safe_contract_method(ACCOUNTING_WRITE_ABI, "depositETH")
        contract_inputs_values = {"nodeOperatorId": str(op_id)}

        safe_batch = build_safe_tx_batch(
            to=accounting_addr,
            value_wei=value_wei,
            data_hex=data_hex,
            description=description,
            chain_id=chain_id,
            contract_method=contract_method,
            contract_inputs_values=contract_inputs_values,
        )
        cast_cmd = build_cast_ledger_command(
            to=accounting_addr,
            value_wei=value_wei,
            data_hex=data_hex,
            chain_id=chain_id,
        )

        return {
            "action": "bond_topup",
            "module": self._client.module,
            "chain_id": chain_id,
            "node_operator_id": op_id,
            "executable": True,
            "summary": {
                "current_bond_eth": bond.get("current_eth"),
                "current_bond_wei": bond.get("current_wei"),
                "required_bond_eth": bond.get("required_eth"),
                "required_bond_wei": bond.get("required_wei"),
                "excess_or_deficit_eth": bond.get(
                    "excess_or_deficit_eth", wei_to_eth_str(deficit_wei)
                ),
                "excess_or_deficit_wei": str(deficit_wei),
                "topup_eth": topup_eth_str,
                "topup_wei": str(value_wei),
            },
            "unsigned_tx": {
                "chain_id": chain_id,
                "to": accounting_addr,
                "value_wei": str(value_wei),
                "data": data_hex,
                "function": "depositETH(uint256)",
                "args": {"nodeOperatorId": op_id},
            },
            "simulation": simulation,
            "safe_tx_builder_json": safe_batch,
            "cast_ledger_command": cast_cmd,
        }

    def prepare_claim_rewards_tx(
        self,
        node_operator_id: int,
        amount: str | Decimal | int | float | None = None,
        asset: str = "steth",
    ) -> dict[str, Any]:
        """Prepare an unsigned CSAccounting.claimRewards{StETH,WstETH,UnstETH} transaction."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")
        if not isinstance(asset, str):
            raise ValueError(f"Unsupported claim asset: {asset!r}")
        asset_norm = asset.strip().lower()
        if asset_norm not in ("steth", "wsteth", "unsteth"):
            raise ValueError(
                f"Unsupported claim asset: {asset!r}. Must be one of 'steth', 'wsteth', 'unsteth'."
            )

        chain_id = self._client.chain_id
        rewards_info = self._client.get_unclaimed_rewards_proof(op_id)
        health = self._client.get_node_operator_health(op_id)

        total_claimable_shares = int(rewards_info["total_claimable_shares"])
        total_claimable_eth_wei = int(rewards_info["total_claimable_eth_wei"])
        unclaimed_rewards_shares = int(rewards_info.get("unclaimed_rewards_shares", 0))

        if total_claimable_shares <= 0:
            if unclaimed_rewards_shares > 0:
                raise ValueError(
                    f"Node Operator #{op_id} has 0 net claimable rewards/bond "
                    "(unclaimed rewards are absorbed by bond deficit or fee splits)."
                )
            raise ValueError(f"Node Operator #{op_id} has 0 claimable bond/rewards.")

        warnings: list[str] = list(rewards_info.get("warnings", []))

        if amount is None:
            amount_param_wei = UINT256_MAX
            claim_mode = "full_max_uint256"
            requested_display = (
                f"all available (~{wei_to_eth_str(total_claimable_shares)} wstETH)"
                if asset_norm == "wsteth"
                else f"all available (~{wei_to_eth_str(total_claimable_eth_wei)} stETH)"
            )
            effective_steth_wei = total_claimable_eth_wei
        else:
            amount_param_wei = eth_to_wei(amount)
            claim_mode = "partial"
            unit = "wstETH" if asset_norm == "wsteth" else "stETH"
            requested_display = f"{wei_to_eth_str(amount_param_wei)} {unit}"
            effective_steth_wei = amount_param_wei

        if asset_norm == "unsteth":
            if effective_steth_wei < WQ_MIN_STETH_WITHDRAWAL_WEI:
                warnings.append(
                    f"Requested unstETH withdrawal ({effective_steth_wei} wei) is below the "
                    f"Lido Withdrawal Queue minimum ({WQ_MIN_STETH_WITHDRAWAL_WEI} wei) and "
                    "will revert on-chain."
                )
            if effective_steth_wei > WQ_MAX_STETH_WITHDRAWAL_WEI:
                warnings.append(
                    f"Requested unstETH withdrawal ({wei_to_eth_str(effective_steth_wei)} stETH) "
                    "exceeds the Lido Withdrawal Queue single-request maximum (1000 stETH) and "
                    "will revert on-chain; split into smaller partial claims."
                )

        if unclaimed_rewards_shares == 0:
            cum_shares = 0
            proof_hex: list[str] = []
            proof_bytes: list[bytes] = []
            proof_omitted = True
        else:
            cum_shares = int(rewards_info["cumulative_fee_shares"])
            proof_hex = list(rewards_info["proof"])
            proof_bytes = [
                bytes.fromhex(p[2:] if p.startswith(("0x", "0X")) else p) for p in proof_hex
            ]
            proof_omitted = False

        if asset_norm == "steth":
            fn_name = "claimRewardsStETH"
            amount_input_name = "stETHAmount"
            amount_unit = "steth"
        elif asset_norm == "wsteth":
            fn_name = "claimRewardsWstETH"
            amount_input_name = "wstETHAmount"
            amount_unit = "wsteth"
        else:
            fn_name = "claimRewardsUnstETH"
            amount_input_name = "stETHAmount"
            amount_unit = "steth"

        accounting_addr = _validate_checksum_address(
            self._client.accounting_address, "accounting_address"
        )
        accounting_write = self._client.w3.eth.contract(
            address=accounting_addr, abi=ACCOUNTING_WRITE_ABI
        )
        data_hex = encode_contract_call_hex(
            accounting_write,
            fn_name,
            [op_id, amount_param_wei, cum_shares, proof_bytes],
        )

        addrs = health["addresses"]
        reward_addr = _validate_checksum_address(addrs["reward"], "reward_address")
        manager_addr = _validate_checksum_address(addrs["manager"], "manager_address")
        eligible_callers = (
            [reward_addr]
            if reward_addr.lower() == manager_addr.lower()
            else [reward_addr, manager_addr]
        )

        simulation = self._simulate_call(
            to=accounting_addr,
            data_hex=data_hex,
            caller=reward_addr,
            value_wei=0,
            use_balance_override=False,
        )

        description = (
            f"Lido CSM claim rewards ({requested_display}) as {asset_norm} "
            f"for Node Operator #{op_id}"
        )
        contract_method = _abi_to_safe_contract_method(ACCOUNTING_WRITE_ABI, fn_name)
        contract_inputs_values = {
            "nodeOperatorId": str(op_id),
            amount_input_name: str(amount_param_wei),
            "cumulativeFeeShares": str(cum_shares),
            "rewardsProof": json.dumps(proof_hex),
        }

        safe_batch = build_safe_tx_batch(
            to=accounting_addr,
            value_wei=0,
            data_hex=data_hex,
            description=description,
            chain_id=chain_id,
            contract_method=contract_method,
            contract_inputs_values=contract_inputs_values,
        )
        cast_cmd = build_cast_ledger_command(
            to=accounting_addr,
            value_wei=0,
            data_hex=data_hex,
            chain_id=chain_id,
        )

        return {
            "action": "claim_rewards",
            "module": self._client.module,
            "chain_id": chain_id,
            "asset": asset_norm,
            "claim_mode": claim_mode,
            "amount_unit": amount_unit,
            "amount_param_wei": str(amount_param_wei),
            "requested_display": requested_display,
            "node_operator_id": op_id,
            "executable": True,
            "warnings": warnings,
            "merkle_proof_meta": {
                "tree_root": rewards_info.get("tree_root"),
                "tree_cid": rewards_info.get("tree_cid"),
                "cumulative_fee_shares": str(cum_shares),
                "proof_length": len(proof_hex),
                "locally_verified": bool(rewards_info.get("locally_verified", False)),
                "proof_omitted_for_gas": proof_omitted,
            },
            "unsigned_tx": {
                "chain_id": chain_id,
                "to": accounting_addr,
                "value_wei": "0",
                "data": data_hex,
                "function": f"{fn_name}(uint256,uint256,uint256,bytes32[])",
                "eligible_callers": eligible_callers,
            },
            "simulation": simulation,
            "safe_tx_builder_json": safe_batch,
            "cast_ledger_command": cast_cmd,
        }

    def prepare_address_handover_tx(
        self,
        node_operator_id: int,
        role: str = "manager",
        action: str = "confirm",
        proposed_address: str | None = None,
    ) -> dict[str, Any]:
        """Prepare an unsigned CSModule manager/reward address handover transaction."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")
        if not isinstance(role, str):
            raise ValueError(f"Unsupported role: {role!r}")
        role_norm = role.strip().lower()
        if role_norm not in ("manager", "reward"):
            raise ValueError(f"Unsupported role: {role!r}. Must be 'manager' or 'reward'.")

        if not isinstance(action, str):
            raise ValueError(f"Unsupported handover action: {action!r}")
        action_norm = action.strip().lower()
        if action_norm not in ("propose", "confirm", "reset", "change"):
            raise ValueError(
                f"Unsupported handover action: {action!r}. "
                "Must be one of 'propose', 'confirm', 'reset', 'change'."
            )

        chain_id = self._client.chain_id
        health = self._client.get_node_operator_health(op_id)
        addrs = health["addresses"]
        csm_addr = _validate_checksum_address(self._client.csm_address, "csm_address")
        csm_write = self._client.w3.eth.contract(address=csm_addr, abi=CSM_WRITE_ABI)

        if action_norm == "reset":
            if role_norm != "manager":
                raise ValueError("reset action is only supported for role='manager'.")
            if addrs.get("extended_manager_permissions") is True:
                raise ValueError(
                    "resetNodeOperatorManagerAddress is not allowed when "
                    "extendedManagerPermissions is enabled."
                )
            fn_name = "resetNodeOperatorManagerAddress"
            args: list[Any] = [op_id]
            contract_inputs_values = {"nodeOperatorId": str(op_id)}
            required_caller = _validate_checksum_address(addrs["reward"], "reward_address")
            description = f"Lido CSM reset manager address for Node Operator #{op_id}"

        elif action_norm == "change":
            if role_norm != "reward":
                raise ValueError("change action is only supported for role='reward'.")
            if not addrs.get("extended_manager_permissions"):
                raise ValueError(
                    "changeNodeOperatorRewardAddress requires "
                    "extendedManagerPermissions to be enabled."
                )
            if not isinstance(proposed_address, str) or not Web3.is_address(proposed_address):
                raise ValueError("change action requires a valid non-zero proposed_address.")
            prop_cs = Web3.to_checksum_address(proposed_address)
            if prop_cs.lower() == ZERO_ADDRESS.lower():
                raise ValueError("changeNodeOperatorRewardAddress does not allow the zero address.")
            fn_name = "changeNodeOperatorRewardAddress"
            args = [op_id, prop_cs]
            contract_inputs_values = {
                "nodeOperatorId": str(op_id),
                "newAddress": prop_cs,
            }
            required_caller = _validate_checksum_address(addrs["manager"], "manager_address")
            description = f"Lido CSM change reward address to {prop_cs} for Node Operator #{op_id}"

        elif action_norm == "propose":
            if not isinstance(proposed_address, str) or not Web3.is_address(proposed_address):
                raise ValueError(
                    "propose action requires a valid proposed_address "
                    "(or zero address to cancel a pending proposal)."
                )
            prop_cs = Web3.to_checksum_address(proposed_address)
            if role_norm == "manager":
                fn_name = "proposeNodeOperatorManagerAddressChange"
                required_caller = _validate_checksum_address(addrs["manager"], "manager_address")
            else:
                fn_name = "proposeNodeOperatorRewardAddressChange"
                required_caller = _validate_checksum_address(addrs["reward"], "reward_address")
            args = [op_id, prop_cs]
            contract_inputs_values = {
                "nodeOperatorId": str(op_id),
                "proposedAddress": prop_cs,
            }
            description = (
                f"Lido CSM propose {role_norm} address change to {prop_cs} "
                f"for Node Operator #{op_id}"
            )

        else:  # confirm
            pending_addr = _validate_checksum_address(
                addrs[f"proposed_{role_norm}"], f"proposed_{role_norm}"
            )
            if pending_addr.lower() == ZERO_ADDRESS.lower():
                return {
                    "action": f"address_handover_{role_norm}_{action_norm}",
                    "module": self._client.module,
                    "chain_id": chain_id,
                    "node_operator_id": op_id,
                    "role": role_norm,
                    "handover_action": action_norm,
                    "executable": False,
                    "required_caller": ZERO_ADDRESS,
                    "addresses": addrs,
                    "unsigned_tx": None,
                    "simulation": {
                        "ok": False,
                        "caller": ZERO_ADDRESS,
                        "error": f"No pending proposed_{role_norm} address set on-chain.",
                    },
                    "safe_tx_builder_json": None,
                    "cast_ledger_command": None,
                }
            fn_name = (
                "confirmNodeOperatorManagerAddressChange"
                if role_norm == "manager"
                else "confirmNodeOperatorRewardAddressChange"
            )
            args = [op_id]
            contract_inputs_values = {"nodeOperatorId": str(op_id)}
            required_caller = pending_addr
            description = f"Lido CSM confirm {role_norm} address change for Node Operator #{op_id}"

        data_hex = encode_contract_call_hex(csm_write, fn_name, args)
        simulation = self._simulate_call(
            to=csm_addr,
            data_hex=data_hex,
            caller=required_caller,
            value_wei=0,
            use_balance_override=False,
        )
        contract_method = _abi_to_safe_contract_method(CSM_WRITE_ABI, fn_name)
        safe_batch = build_safe_tx_batch(
            to=csm_addr,
            value_wei=0,
            data_hex=data_hex,
            description=description,
            chain_id=chain_id,
            contract_method=contract_method,
            contract_inputs_values=contract_inputs_values,
        )
        cast_cmd = build_cast_ledger_command(
            to=csm_addr,
            value_wei=0,
            data_hex=data_hex,
            chain_id=chain_id,
        )

        return {
            "action": f"address_handover_{role_norm}_{action_norm}",
            "module": self._client.module,
            "chain_id": chain_id,
            "node_operator_id": op_id,
            "role": role_norm,
            "handover_action": action_norm,
            "executable": True,
            "required_caller": required_caller,
            "addresses": addrs,
            "unsigned_tx": {
                "chain_id": chain_id,
                "to": csm_addr,
                "value_wei": "0",
                "data": data_hex,
                "function": fn_name,
                "required_caller": required_caller,
            },
            "simulation": simulation,
            "safe_tx_builder_json": safe_batch,
            "cast_ledger_command": cast_cmd,
        }
