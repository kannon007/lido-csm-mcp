"""Non-custodial transaction builder for Lido CSM v3 (Safe TX Builder & Foundry cast)."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import time
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from web3 import Web3

if TYPE_CHECKING:
    from eth_typing import ChecksumAddress
    from web3.types import TxParams

from .abi import (
    ACCOUNTING_WRITE_ABI,
    CSM_WRITE_ABI,
    UINT256_MAX,
    WQ_MAX_STETH_WITHDRAWAL_WEI,
    WQ_MIN_STETH_WITHDRAWAL_WEI,
    ZERO_ADDRESS,
    ModuleNetworkError,
    encode_contract_call_hex,
    eth_to_wei,
    wei_to_eth_str,
)
from .security import (
    TransactionRequestError,
    enforce_allowed_operator_id,
    format_address_groups,
    operator_scopes,
    parse_configured_chain_id,
    sanitize_external_text,
)

if TYPE_CHECKING:
    from .client import CSMClient, _ClaimSnapshot

logger = logging.getLogger("lido_csm_mcp")

_HEX_CALLDATA_RE = re.compile(r"\A0x([0-9a-fA-F]{2})*\Z")
_BYTES32_HEX_RE = re.compile(r"\A0x[0-9a-fA-F]{64}\Z")
_SAFE_CAST_SIG_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\([A-Za-z0-9_,\[\]]*\)\Z")
_SAFE_CAST_SCALAR_RE = re.compile(r"\A(0x[0-9a-fA-F]{40}|[0-9]+)\Z")
_TOPUP_ROUNDING_BUFFER_WEI = 10**14  # 0.0001 ETH stETH-share rounding buffer
_LARGE_TOPUP_WARNING_FLOOR_WEI = 10 * 10**18  # 10 ETH sanity threshold


def _validate_non_negative_int(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer, got {type(value).__name__}")
    if value < 0 or value > UINT256_MAX:
        raise ValueError(f"{label} must be between 0 and UINT256_MAX, got {value}")
    return value


def _validate_positive_int(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer, got {type(value).__name__}")
    if value <= 0 or value > UINT256_MAX:
        raise ValueError(f"{label} must be between 1 and UINT256_MAX, got {value}")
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


def _parse_bytes32_strict(raw: str, label: str = "proof element") -> bytes:
    if not isinstance(raw, str):
        raise ValueError(f"Invalid {label}: expected hex string, got {type(raw).__name__}")
    normalized = "0x" + raw[2:] if raw.startswith(("0x", "0X")) else f"0x{raw}"
    if not _BYTES32_HEX_RE.fullmatch(normalized):
        raise ValueError(f"Invalid {label}: must be a 32-byte 0x-prefixed hex string.")
    return bytes.fromhex(normalized[2:])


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


def _verify_safe_abi_matches_calldata(
    contract_method: dict[str, Any],
    contract_inputs_values: dict[str, str],
    expected_data_hex: str,
) -> None:
    """Decode ``expected_data_hex`` via ``web3`` and assert parity with Safe ABI fields."""
    fn_name = contract_method.get("name")
    inputs = contract_method.get("inputs")
    if not isinstance(fn_name, str) or not isinstance(inputs, list):
        raise ValueError("Invalid Safe contractMethod structure.")

    abi_entry: dict[str, Any] = {
        "type": "function",
        "name": fn_name,
        "inputs": inputs,
        "outputs": [],
        "stateMutability": "payable" if contract_method.get("payable") else "nonpayable",
    }
    try:
        fn_obj, decoded = (
            Web3().eth.contract(abi=[abi_entry]).decode_function_input(expected_data_hex)
        )
    except Exception as exc:
        raise ValueError(
            "Safe contractMethod/contractInputsValues encoding does not match calldata."
        ) from exc

    if fn_obj.fn_name != fn_name:
        raise ValueError("Safe contractMethod name does not match calldata.")

    for inp in inputs:
        name = inp.get("name", "")
        if name not in contract_inputs_values:
            raise ValueError(f"Missing Safe contractInputsValues key: {name!r}")
        raw_val = contract_inputs_values[name]
        if not isinstance(raw_val, str):
            raise ValueError(f"Safe contractInputsValues[{name!r}] must be a string.")
        dec_val = decoded[name]
        abi_type = inp["type"]
        if abi_type == "address":
            matches = (
                Web3.to_checksum_address(dec_val).lower()
                == _validate_checksum_address(raw_val, "Safe input address").lower()
            )
        elif abi_type == "bytes32[]":
            parsed = json.loads(raw_val)
            matches = isinstance(parsed, list) and [
                ("0x" + bytes(x).hex()).lower() for x in dec_val
            ] == [_validate_hex_calldata(x).lower() for x in parsed]
        elif isinstance(dec_val, (bytes, bytearray)):
            matches = ("0x" + bytes(dec_val).hex()).lower() == _validate_hex_calldata(
                raw_val
            ).lower()
        elif isinstance(dec_val, bool):
            matches = str(dec_val).lower() == raw_val.strip().lower()
        else:
            matches = str(dec_val) == raw_val.strip()
        if not matches:
            raise ValueError(
                f"Safe contractMethod/contractInputsValues encoding does not match calldata "
                f"(argument {name!r})."
            )


def serialize_safe_json_object(obj: Any) -> str:
    """Serialize JSON identically to Safe TX Builder ``checksum.ts`` ``serializeJSONObject``.

    In ``safe-global/safe-react-apps/apps/tx-builder/src/lib/checksum.ts``:
    - Arrays serialize as ``[el0,el1]``
    - Objects serialize as ``{["k1","k2"]v1,v2,}`` (sorted keys JSON array followed by
      comma-terminated serialized values, with no colons)
    - Primitives serialize via standard JSON encoding
    """
    if isinstance(obj, list):
        return "[" + ",".join(serialize_safe_json_object(el) for el in obj) + "]"
    if isinstance(obj, dict):
        keys = sorted(obj.keys())
        keys_json = json.dumps(keys, separators=(",", ":"), ensure_ascii=False)
        values_str = "".join(f"{serialize_safe_json_object(obj[k])}," for k in keys)
        return f"{{{keys_json}{values_str}}}"
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def compute_safe_batch_checksum(batch: dict[str, Any]) -> str:
    """Compute Safe Transaction Builder v1.0 deterministic Keccak-256 batch checksum.

    Matches ``calculateChecksum`` in ``safe-global/safe-react-apps`` ``checksum.ts`` so
    Safe UI imports the batch without triggering a tampered-file warning.
    """
    copied = copy.deepcopy(batch)
    meta = copied.get("meta")
    if isinstance(meta, dict):
        meta["name"] = None
        meta.pop("checksum", None)
    serialized = serialize_safe_json_object(copied)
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
    """Build a Safe Transaction Builder v1.0 JSON batch with verified ABI/calldata parity.

    When ``contract_method`` and ``contract_inputs_values`` are supplied, this function
    re-encodes them to verify exact byte parity with ``data_hex`` and sets ``"data": None``
    so Safe UI displays decoded function parameters instead of opaque raw hex.
    """
    clean_value = _validate_non_negative_int(value_wei, "value_wei")
    clean_chain_id = _validate_positive_int(chain_id, "chain_id")
    checksum_to = _validate_checksum_address(to, "to")
    clean_hex = _validate_hex_calldata(data_hex)

    if (contract_method is None) != (contract_inputs_values is None):
        raise ValueError(
            "contract_method and contract_inputs_values must either both be set or both be None."
        )

    tx_data_field: str | None = clean_hex
    if contract_method is not None and contract_inputs_values is not None:
        _verify_safe_abi_matches_calldata(contract_method, contract_inputs_values, clean_hex)
        tx_data_field = None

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
                "data": tx_data_field,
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
    *,
    caller: str | None = None,
    signature: str | None = None,
    scalar_args: list[str] | None = None,
) -> str:
    """Build a shell-safe, cross-platform Foundry ``cast send --ledger`` command.

    Omits ``--rpc-url "$ETH_RPC_URL"`` because ``cast`` natively reads ``ETH_RPC_URL`` across
    Linux, macOS, and Windows PowerShell (where ``"$ETH_RPC_URL"`` fails with exit code 2).
    """
    clean_value = _validate_non_negative_int(value_wei, "value_wei")
    clean_chain_id = _validate_positive_int(chain_id, "chain_id")
    checksum_to = _validate_checksum_address(to, "to")
    clean_hex = _validate_hex_calldata(data_hex)

    parts: list[str] = ["cast", "send", "--ledger", "--chain", str(clean_chain_id)]
    if caller is not None:
        caller_cs = _validate_checksum_address(caller, "caller")
        parts.extend(["--from", caller_cs])
    if clean_value > 0:
        parts.extend(["--value", f"{clean_value}wei"])

    parts.append(checksum_to)
    if signature is not None:
        if not isinstance(signature, str) or not _SAFE_CAST_SIG_RE.fullmatch(signature):
            raise ValueError(f"Invalid cast function signature: {signature!r}")
        parts.append(f'"{signature}"')
        for arg in scalar_args or []:
            if not isinstance(arg, str) or not _SAFE_CAST_SCALAR_RE.fullmatch(arg):
                raise ValueError(f"Unsafe cast scalar argument: {arg!r}")
            parts.append(arg)
    else:
        parts.append(clean_hex)

    return " ".join(parts)


def _build_ledger_verification(
    *,
    chain_id: int,
    block_number: int,
    node_operator_id: int,
    to: str,
    data_hex: str,
    value_wei: int,
    function_signature: str,
    expected_caller: str | None = None,
    eligible_callers: list[str] | None = None,
    extra_addresses: dict[str, str] | None = None,
    extra_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the operator's review fields. The block refers to target verification."""
    block: dict[str, Any] = {
        "to": to,
        "to_grouped": format_address_groups(to),
        "network": {1: "Ethereum Mainnet", 560048: "Hoodi"}.get(chain_id, "Custom"),
        "chain_id": chain_id,
        "selector": data_hex[:10].lower(),
        "block_number": block_number,
        "node_operator_id": node_operator_id,
        "function": function_signature,
        "value_wei": str(value_wei),
        "value_eth": wei_to_eth_str(value_wei),
    }
    if expected_caller is not None:
        block["expected_caller"] = expected_caller
        block["expected_caller_grouped"] = format_address_groups(expected_caller)
    if eligible_callers is not None:
        block["eligible_callers_grouped"] = [
            format_address_groups(addr) for addr in eligible_callers
        ]
    if extra_addresses:
        for key, addr in extra_addresses.items():
            block[key] = addr
            block[f"{key}_grouped"] = format_address_groups(addr)
    if extra_fields:
        for key, val in extra_fields.items():
            if key in block:
                raise ValueError(
                    f"extra_fields cannot overwrite existing ledger_verification key {key!r}"
                )
            block[key] = val
    return block


def withheld(status: str, next_step: str, **details: Any) -> dict[str, Any]:
    """Non-executable response shared by previews and failed simulations."""
    return {
        **details,
        "status": status,
        "next_step": next_step,
        "executable": False,
        "unsigned_tx": None,
        "ledger_verification": None,
        "safe_tx_builder_json": None,
        "cast_ledger_command": None,
    }


class CSMOpsBuilder:
    """Builds unsigned, LidoLocator-pinned, eth_call-simulated operational transactions."""

    def __init__(
        self,
        client: CSMClient,
        *,
        allowed_operator_ids: frozenset[int] | None = None,
        expected_chain_id: int | None = None,
        export_cast: bool = True,
    ) -> None:
        self._client = client
        self._allowed_operator_ids = allowed_operator_ids
        self._configured_chain_id = parse_configured_chain_id()
        self._scopes = operator_scopes()
        self._expected_chain_id = expected_chain_id
        self._export_cast = export_cast
        if (
            self._configured_chain_id is not None
            and self._expected_chain_id is not None
            and self._expected_chain_id != self._configured_chain_id
        ):
            raise TransactionRequestError(
                "CHAIN_MISMATCH",
                f"Expected transaction network chain_id={self._expected_chain_id} does not match "
                f"configured LIDO_CSM_CHAIN_ID={self._configured_chain_id}.",
            )
        sender = os.environ.get("LIDO_CSM_SENDER")
        self._sender: str | None = None
        if sender is not None:
            if (
                not Web3.is_address(sender)
                or (sender != sender.lower() and not Web3.is_checksum_address(sender))
                or Web3.to_checksum_address(sender) == ZERO_ADDRESS
            ):
                raise TransactionRequestError(
                    "INVALID_SENDER", "Set LIDO_CSM_SENDER to a valid nonzero public address."
                )
            self._sender = Web3.to_checksum_address(sender)

    def _caller(self, role: str, warnings: list[str], allowed: list[str] | None = None) -> str:
        if self._sender is None:
            warnings.append(
                "Role simulation only. No wallet configured. Set LIDO_CSM_SENDER to the "
                "sending account or Safe address and simulate again before signing."
            )
            return role
        if allowed is not None and self._sender not in allowed:
            raise TransactionRequestError(
                "SENDER_MISMATCH", "Configured sender is not a verified caller for this action."
            )
        return self._sender

    def _precheck_chain_and_scope(self) -> None:
        configured_chain_id = parse_configured_chain_id()
        if (
            configured_chain_id is not None
            and self._expected_chain_id is not None
            and self._expected_chain_id != configured_chain_id
        ):
            raise TransactionRequestError(
                "CHAIN_MISMATCH",
                f"Expected transaction network chain_id={self._expected_chain_id} does not match "
                f"configured LIDO_CSM_CHAIN_ID={configured_chain_id}.",
            )
        if self._scopes is not None and configured_chain_id is not None:
            effective_scopes = {s for s in self._scopes if s[0] == configured_chain_id}
            if not effective_scopes:
                raise TransactionRequestError(
                    "OPERATOR_SCOPE_DENIED",
                    "Transaction blocked by LIDO_CSM_OPERATOR_SCOPES (no scopes match "
                    f"LIDO_CSM_CHAIN_ID={configured_chain_id}). Stop here. "
                    "Do not retry or substitute another module, network or operator.",
                )

    def _check_target(self, target: dict[str, Any], op_id: int) -> None:
        chain = target["chain_id"]
        configured_chain_id = parse_configured_chain_id()
        if configured_chain_id is not None and chain != configured_chain_id:
            raise TransactionRequestError(
                "CHAIN_MISMATCH",
                f"Unexpected transaction network chain_id={chain}; "
                f"configured LIDO_CSM_CHAIN_ID={configured_chain_id}. Check the configured RPC.",
            )
        if self._expected_chain_id is not None and chain != self._expected_chain_id:
            raise TransactionRequestError(
                "CHAIN_MISMATCH", "Unexpected transaction network. Check the configured RPC."
            )
        if self._scopes is not None:
            effective_scopes = (
                frozenset(s for s in self._scopes if s[0] == configured_chain_id)
                if configured_chain_id is not None
                else self._scopes
            )
            if (chain, target["csm_address"], op_id) not in effective_scopes:
                raise TransactionRequestError(
                    "OPERATOR_SCOPE_DENIED",
                    "Transaction blocked by LIDO_CSM_OPERATOR_SCOPES. Stop here. "
                    "Do not retry or substitute another module, network or operator.",
                )

    def _simulation_failure(
        self,
        action: str,
        op_id: int,
        target: dict[str, Any],
        simulation: dict[str, Any],
        warnings: list[str],
    ) -> dict[str, Any]:
        return withheld(
            "SIMULATION_FAILED",
            "Review the failed simulation before preparing a new transaction.",
            action=action,
            module=self._client.module,
            node_operator_id=op_id,
            chain_id=target["chain_id"],
            target_verification=target,
            simulation=simulation,
            warnings=[*warnings, "Simulation failed. No transaction was exported."],
        )

    def _simulate_call(
        self,
        to: str,
        data_hex: str,
        caller: str,
        value_wei: int = 0,
        use_balance_override: bool = False,
        block_identifier: int | str = "latest",
        *,
        snapshot: _ClaimSnapshot | None = None,
        expected_chain_id: int | None = None,
    ) -> dict[str, Any]:
        from .client import _is_contract_revert

        tx_params: dict[str, Any] = {
            "from": caller,
            "to": to,
            "data": data_hex,
        }
        if value_wei > 0:
            tx_params["value"] = value_wei

        context = {
            "caller": caller,
            "caller_source": "CONFIGURED" if self._sender else "ROLE_ONLY",
            "block_identifier": block_identifier,
            "state_override_used": False,
        }

        sim_w3: Web3 | None = None
        sim_result: dict[str, Any] | None = None

        if use_balance_override:
            state_override = {caller: {"balance": hex(value_wei + 10**18)}}
            try:
                raw_result, sim_w3 = self._client._eth_call_on_bound_w3(
                    tx_params,
                    block_identifier,
                    state_override,
                    verify_chain_id=True,
                )
                sim_result = {
                    **context,
                    "ok": True,
                    "state_override_used": True,
                    "return_data": _bytes_to_0x_hex(raw_result),
                }
            except (TransactionRequestError, ModuleNetworkError):
                raise
            except Exception as override_exc:
                if _is_contract_revert(override_exc):
                    return {
                        **context,
                        "ok": False,
                        "state_override_used": True,
                        "error": sanitize_external_text(override_exc, max_len=240),
                    }
                logger.debug(
                    "eth_call with state_override failed (%s); falling back to plain eth_call",
                    sanitize_external_text(override_exc),
                )

        if sim_result is None:
            try:
                if snapshot is not None:
                    raw_result = bytes(
                        snapshot.w3.eth.call(cast("TxParams", tx_params), snapshot.block_number)
                    )
                    sim_w3 = snapshot.w3
                else:
                    raw_result, sim_w3 = self._client._eth_call_on_bound_w3(
                        tx_params,
                        block_identifier,
                        verify_chain_id=True,
                    )
                sim_result = {**context, "ok": True, "return_data": _bytes_to_0x_hex(raw_result)}
            except (TransactionRequestError, ModuleNetworkError):
                raise
            except Exception as exc:
                if snapshot is not None and not _is_contract_revert(exc):
                    raise
                return {**context, "ok": False, "error": sanitize_external_text(exc, max_len=240)}

        if snapshot is None and expected_chain_id is not None:
            assert sim_w3 is not None
            try:
                self._client._verify_live_chain_id_on_w3(
                    sim_w3,
                    expected_chain_id=expected_chain_id,
                )
            except (TransactionRequestError, ModuleNetworkError):
                raise
            except Exception as exc:
                return {
                    **sim_result,
                    "ok": False,
                    "error": sanitize_external_text(exc, max_len=240),
                }

        return sim_result

    def prepare_bond_topup_tx(
        self,
        node_operator_id: int,
        amount_eth: str | Decimal | int | float | None = None,
    ) -> dict[str, Any]:
        """Prepare an unsigned CSAccounting.depositETH(nodeOperatorId) bond top-up transaction."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")
        enforce_allowed_operator_id(op_id, self._allowed_operator_ids)
        self._precheck_chain_and_scope()

        target_verification = self._client.verify_pinned_targets(require_accounting=True)
        self._check_target(target_verification, op_id)
        chain_id: int = target_verification["chain_id"]
        pinned_block: int = target_verification["block_number"]
        accounting_addr = _validate_checksum_address(
            target_verification["accounting_address"], "accounting_address"
        )

        health = self._client.get_node_operator_health(
            op_id, block_identifier=pinned_block, _verify_chain_id=True
        )
        if int(health["chain_id"]) != chain_id:
            with self._client._lock:
                self._client._reset_connection_state()
            raise TransactionRequestError(
                "CHAIN_MISMATCH",
                f"Connected RPC network chain_id={health['chain_id']} changed during "
                f"bond top-up preparation (expected {chain_id}).",
            )
        bond = health["bond"]
        deficit_wei = int(bond["excess_or_deficit_wei"])

        warnings: list[str] = []
        if bond.get("locked_expired") and int(bond.get("locked_wei", 0)) > 0:
            warnings.append(
                f"Operator #{op_id} has an expired bond lock ({bond.get('locked_eth')} ETH). "
                "Call CSAccounting.unlockExpiredLock(nodeOperatorId) first so you do not "
                "over-deposit ETH to cover a lock that can be removed for gas only."
            )

        if amount_eth is None:
            if deficit_wei >= 0:
                raise ValueError(
                    "Operator has no bond deficit; pass explicit amount_eth > 0 to top up."
                )
            value_wei = abs(deficit_wei) + _TOPUP_ROUNDING_BUFFER_WEI
        else:
            value_wei = eth_to_wei(amount_eth)
            if deficit_wei >= 0:
                warnings.append(
                    f"Operator #{op_id} currently has no bond deficit "
                    f"(excess: {wei_to_eth_str(deficit_wei)} ETH); this top-up adds extra bond."
                )
            large_threshold = max(abs(deficit_wei) * 2, _LARGE_TOPUP_WARNING_FLOOR_WEI)
            if value_wei > large_threshold:
                warnings.append(
                    f"Requested top-up ({wei_to_eth_str(value_wei)} ETH) significantly exceeds "
                    f"current deficit ({wei_to_eth_str(abs(min(0, deficit_wei)))} ETH); "
                    "double-check amount and beneficiary addresses before signing."
                )

        accounting_write = Web3().eth.contract(address=accounting_addr, abi=ACCOUNTING_WRITE_ABI)
        data_hex = encode_contract_call_hex(accounting_write, "depositETH", [op_id])

        addrs = health.get("addresses", {})
        manager_addr = _validate_checksum_address(
            addrs.get("manager") or ZERO_ADDRESS, "manager_address"
        )
        reward_addr = _validate_checksum_address(
            addrs.get("reward") or ZERO_ADDRESS, "reward_address"
        )
        caller = self._caller(
            manager_addr if manager_addr != ZERO_ADDRESS else reward_addr, warnings
        )
        if self._sender is None:
            warnings.append("Balance override requested. This simulation cannot verify funding.")
        elif caller not in (manager_addr, reward_addr):
            warnings.append(
                "Sender differs from both operator addresses. This payment funds "
                "the operator and grants no withdrawal rights."
            )

        simulation = self._simulate_call(
            to=accounting_addr,
            data_hex=data_hex,
            caller=caller,
            value_wei=value_wei,
            use_balance_override=self._sender is None,
            block_identifier=pinned_block,
            expected_chain_id=chain_id,
        )
        if simulation.get("ok") is not True:
            return self._simulation_failure(
                "bond_topup", op_id, target_verification, simulation, warnings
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
        cast_cmd = (
            build_cast_ledger_command(
                to=accounting_addr,
                value_wei=value_wei,
                data_hex=data_hex,
                chain_id=chain_id,
                caller=caller,
                signature="depositETH(uint256)",
                scalar_args=[str(op_id)],
            )
            if self._export_cast
            else None
        )
        ledger_verification = _build_ledger_verification(
            chain_id=chain_id,
            block_number=pinned_block,
            node_operator_id=op_id,
            to=accounting_addr,
            data_hex=data_hex,
            value_wei=value_wei,
            expected_caller=caller,
            function_signature="depositETH(uint256)",
            extra_addresses={
                "beneficiary_manager": manager_addr,
                "beneficiary_reward": reward_addr,
            },
        )

        return {
            "action": "bond_topup",
            "module": self._client.module,
            "chain_id": chain_id,
            "node_operator_id": op_id,
            "executable": True,
            "warnings": warnings,
            "addresses": {
                "manager": manager_addr,
                "reward": reward_addr,
            },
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
                "rounding_buffer_wei": str(_TOPUP_ROUNDING_BUFFER_WEI if amount_eth is None else 0),
                "amount_source": "AUTO_DEFICIT" if amount_eth is None else "EXPLICIT",
                "topup_wei": str(value_wei),
            },
            "target_verification": target_verification,
            "ledger_verification": ledger_verification,
            "unsigned_tx": {
                "from": simulation["caller"],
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
        *,
        claim_all: bool = False,
    ) -> dict[str, Any]:
        """Prepare an unsigned CSAccounting.claimRewards{StETH,WstETH,UnstETH} transaction."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")
        enforce_allowed_operator_id(op_id, self._allowed_operator_ids)
        self._precheck_chain_and_scope()

        if not isinstance(claim_all, bool) or (claim_all and amount is not None):
            raise TransactionRequestError(
                "CLAIM_INTENT_CONFLICT", "Choose either an explicit amount or claim_all=True."
            )
        if not isinstance(asset, str):
            raise ValueError(f"Unsupported claim asset: {asset!r}")
        asset_norm = asset.strip().lower()
        if asset_norm not in ("steth", "wsteth", "unsteth"):
            raise ValueError(
                f"Unsupported claim asset: {asset!r}. Must be one of 'steth', 'wsteth', 'unsteth'."
            )

        return self._client._with_claim_snapshot(
            lambda snapshot: self._prepare_claim_at(snapshot, op_id, amount, asset_norm, claim_all)
        )

    def _prepare_claim_at(
        self,
        snapshot: _ClaimSnapshot,
        op_id: int,
        amount: str | Decimal | int | float | None,
        asset_norm: str,
        claim_all: bool,
    ) -> dict[str, Any]:
        target_verification = snapshot.target
        self._check_target(target_verification, op_id)
        chain_id: int = target_verification["chain_id"]
        pinned_block: int = target_verification["block_number"]
        accounting_addr = _validate_checksum_address(
            target_verification["accounting_address"], "accounting_address"
        )

        rewards_info = self._client.get_unclaimed_rewards_proof(op_id, _snapshot=snapshot)
        health = self._client.get_node_operator_health(op_id, _snapshot=snapshot)

        total_claimable_shares = int(rewards_info["total_claimable_shares"])
        total_claimable_eth_wei = int(rewards_info["total_claimable_eth_wei"])
        unclaimed_rewards_shares = int(rewards_info.get("unclaimed_rewards_shares", 0))
        single_leaf = bool(rewards_info.get("single_leaf_unsupported_onchain", False))

        if total_claimable_shares <= 0:
            if single_leaf:
                raise ValueError(
                    f"Node Operator #{op_id} has 0 claimable bond and its unclaimed rewards "
                    "are in a single-leaf Merkle tree "
                    "(CSFeeDistributor rejects empty proofs on-chain)."
                )
            if unclaimed_rewards_shares > 0:
                raise ValueError(
                    f"Node Operator #{op_id} has 0 net claimable rewards/bond "
                    "(unclaimed rewards are absorbed by bond deficit or fee splits)."
                )
            raise ValueError(f"Node Operator #{op_id} has 0 claimable bond/rewards.")

        warnings: list[str] = list(rewards_info.get("warnings", []))

        impact = {
            "claimable_bond_shares": rewards_info["claimable_bond_shares"],
            "unclaimed_rewards_shares": str(unclaimed_rewards_shares),
            "fee_split_out_shares": rewards_info["fee_split_out_shares"],
            "net_claimable_shares": str(total_claimable_shares),
            "net_claimable_steth_wei": str(total_claimable_eth_wei),
            "claimable_bond_eth": rewards_info["claimable_bond_eth"],
            "unclaimed_rewards_eth": rewards_info["unclaimed_rewards_eth"],
            "full_balance_requested": claim_all,
        }
        if amount is None and not claim_all:
            return withheld(
                "CLAIM_INTENT_REQUIRED",
                "Ask for an exact amount or explicit approval to include all excess bond. "
                "Claims draw from one balance. A rewards-only payout is not guaranteed.",
                action="claim_rewards",
                module=self._client.module,
                chain_id=chain_id,
                node_operator_id=op_id,
                asset=asset_norm,
                block_number=pinned_block,
                recipient=health["addresses"]["reward"],
                claim_preview=impact,
                warnings=warnings,
            )
        if amount is None:
            warnings.append(
                "Full claim includes available excess bond. Amount may change before execution."
            )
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
            available = (
                total_claimable_shares if asset_norm == "wsteth" else total_claimable_eth_wei
            )
            if amount_param_wei == UINT256_MAX or amount_param_wei > available:
                raise TransactionRequestError(
                    "AMOUNT_EXCEEDS_AVAILABLE",
                    "Requested amount exceeds the current net claimable balance.",
                )
            claim_mode = "partial"
            unit = "wstETH" if asset_norm == "wsteth" else "stETH"
            requested_display = f"{wei_to_eth_str(amount_param_wei)} {unit}"
            effective_steth_wei = amount_param_wei

        if asset_norm == "unsteth":
            if amount is not None and amount_param_wei < total_claimable_eth_wei:
                rounded_steth_wei = self._client.round_trip_steth_shares_wei(
                    effective_steth_wei, _snapshot=snapshot
                )
            else:
                rounded_steth_wei = effective_steth_wei

            if rounded_steth_wei < WQ_MIN_STETH_WITHDRAWAL_WEI:
                warnings.append(
                    f"Effective unstETH withdrawal ({rounded_steth_wei} wei after stETH share "
                    f"rounding) is below the Lido Withdrawal Queue minimum "
                    f"({WQ_MIN_STETH_WITHDRAWAL_WEI} wei) and will revert on-chain."
                )
            if rounded_steth_wei > WQ_MAX_STETH_WITHDRAWAL_WEI:
                warnings.append(
                    f"Effective unstETH withdrawal ({wei_to_eth_str(rounded_steth_wei)} stETH) "
                    "exceeds the Lido Withdrawal Queue single-request maximum (1000 stETH) and "
                    "will revert on-chain; split into smaller partial claims."
                )

        if unclaimed_rewards_shares == 0 or single_leaf:
            cum_shares = 0
            proof_hex: list[str] = []
            proof_bytes: list[bytes] = []
            proof_omitted = not single_leaf
        else:
            if not (
                rewards_info.get("root_verified_onchain") and rewards_info.get("locally_verified")
            ):
                raise ValueError(
                    "Refusing to encode rewards claim: Merkle proof is not verified against "
                    "the on-chain FeeDistributor root."
                )
            cum_shares = int(rewards_info["cumulative_fee_shares"])
            proof_hex = list(rewards_info["proof"])
            proof_bytes = [_parse_bytes32_strict(p) for p in proof_hex]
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

        accounting_write = snapshot.w3.eth.contract(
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
        permissions = health["claim_permissions"]
        custom_claimer = permissions["custom_rewards_claimer"]
        eligible_callers = permissions["eligible_callers"]
        caller = self._caller(reward_addr, warnings, eligible_callers)

        simulation = self._simulate_call(
            to=accounting_addr,
            data_hex=data_hex,
            caller=caller,
            value_wei=0,
            use_balance_override=False,
            block_identifier=pinned_block,
            snapshot=snapshot,
        )
        if simulation.get("ok") is not True:
            return self._simulation_failure(
                "claim_rewards", op_id, target_verification, simulation, warnings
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
        cast_cmd = (
            build_cast_ledger_command(
                to=accounting_addr,
                value_wei=0,
                data_hex=data_hex,
                chain_id=chain_id,
                caller=caller,
            )
            if self._export_cast
            else None
        )
        fn_sig = f"{fn_name}(uint256,uint256,uint256,bytes32[])"
        if claim_all:
            estimated_claim_wei_int = (
                total_claimable_shares if amount_unit == "wsteth" else total_claimable_eth_wei
            )
        elif asset_norm == "unsteth":
            estimated_claim_wei_int = rounded_steth_wei
        else:
            estimated_claim_wei_int = amount_param_wei
        display_unit = "wstETH" if amount_unit == "wsteth" else "stETH"
        estimated_claim_display = f"{wei_to_eth_str(estimated_claim_wei_int)} {display_unit}"
        if claim_all:
            amount_basis_note = (
                "amount_param_wei is the on-chain calldata cap (UINT256_MAX withdraws all "
                "available rewards and excess bond); estimated_claim_wei is the snapshot "
                f"estimate at block {pinned_block} and may differ at execution."
            )
        else:
            amount_basis_note = (
                f"amount_param_wei is the on-chain calldata upper bound in {display_unit}; "
                f"estimated_claim_wei is the snapshot estimate at block {pinned_block} and "
                "actual payout may differ at execution."
            )
        ledger_verification = _build_ledger_verification(
            chain_id=chain_id,
            block_number=pinned_block,
            node_operator_id=op_id,
            to=accounting_addr,
            data_hex=data_hex,
            value_wei=0,
            function_signature=fn_sig,
            expected_caller=caller,
            eligible_callers=eligible_callers,
            extra_addresses={"recipient_reward": reward_addr},
            extra_fields={
                "claim_mode": claim_mode,
                "claim_all": claim_all,
                "amount_unit": amount_unit,
                "amount_param_wei": str(amount_param_wei),
                "requested_display": requested_display,
                "estimated_claim_wei": str(estimated_claim_wei_int),
                "estimated_claim_display": estimated_claim_display,
                "amount_basis_note": amount_basis_note,
            },
        )

        return {
            "action": "claim_rewards",
            "module": self._client.module,
            "chain_id": chain_id,
            "asset": asset_norm,
            "claim_mode": claim_mode,
            "claim_preview": impact,
            "amount_unit": amount_unit,
            "amount_param_wei": str(amount_param_wei),
            "requested_display": requested_display,
            "node_operator_id": op_id,
            "executable": True,
            "recipient": reward_addr,
            "addresses": {
                "manager": manager_addr,
                "reward": reward_addr,
                "custom_rewards_claimer": custom_claimer,
                "custom_claimer_checked": permissions["custom_claimer_checked"],
            },
            "warnings": warnings,
            "merkle_proof_meta": {
                "block_number": rewards_info["block_number"],
                "block_hash": target_verification["block_hash"],
                "fee_distributor_address": target_verification["fee_distributor_address"],
                "root_verified_onchain": rewards_info["root_verified_onchain"],
                "tree_root": rewards_info.get("tree_root"),
                "tree_cid": rewards_info.get("tree_cid"),
                "cumulative_fee_shares": str(cum_shares),
                "proof_length": len(proof_hex),
                "locally_verified": bool(rewards_info.get("locally_verified", False)),
                "proof_omitted_for_gas": proof_omitted,
                "single_leaf_unsupported_onchain": single_leaf,
            },
            "target_verification": target_verification,
            "ledger_verification": ledger_verification,
            "unsigned_tx": {
                "from": simulation["caller"],
                "chain_id": chain_id,
                "to": accounting_addr,
                "value_wei": "0",
                "data": data_hex,
                "function": fn_sig,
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
        *,
        allow_new_address: bool = True,
    ) -> dict[str, Any]:
        """Prepare an unsigned CSModule manager/reward address handover transaction.

        When ``allow_new_address=False`` (enforced by MCP tool handlers), actions that
        introduce a new address (``propose``, ``change``) and any ``proposed_address``
        argument are refused to prevent indirect prompt-injection hijacking.
        """
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")
        enforce_allowed_operator_id(op_id, self._allowed_operator_ids)
        self._precheck_chain_and_scope()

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

        if not allow_new_address:
            if proposed_address is not None or action_norm in ("propose", "change"):
                raise ValueError(
                    "Proposing or changing to a new manager/reward address is disabled in MCP "
                    "mode to mitigate indirect prompt injection. Use the local CLI directly: "
                    "`lido-csm-mcp --mode full --cli prep-handover <op_id> --role <role> "
                    "--action <propose|change> --proposed-address <0x...>`."
                )

        target_verification = self._client.verify_pinned_targets(require_accounting=False)
        self._check_target(target_verification, op_id)
        chain_id: int = target_verification["chain_id"]
        pinned_block: int = target_verification["block_number"]
        csm_addr = _validate_checksum_address(target_verification["csm_address"], "csm_address")
        steth_addr_lower = target_verification["steth_address"].lower()

        health = self._client.get_node_operator_health(
            op_id, block_identifier=pinned_block, _verify_chain_id=True
        )
        if int(health["chain_id"]) != chain_id:
            with self._client._lock:
                self._client._reset_connection_state()
            raise TransactionRequestError(
                "CHAIN_MISMATCH",
                f"Connected RPC network chain_id={health['chain_id']} changed during "
                f"address handover preparation (expected {chain_id}).",
            )
        addrs = health["addresses"]
        manager_cs = _validate_checksum_address(addrs["manager"], "manager_address")
        reward_cs = _validate_checksum_address(addrs["reward"], "reward_address")
        prop_mgr_cs = _validate_checksum_address(addrs["proposed_manager"], "proposed_manager")
        prop_rew_cs = _validate_checksum_address(addrs["proposed_reward"], "proposed_reward")

        csm_write = Web3().eth.contract(address=csm_addr, abi=CSM_WRITE_ABI)
        warnings: list[str] = []
        extra_ledger_addrs: dict[str, str] = {}

        if action_norm == "reset":
            if proposed_address is not None:
                raise ValueError(
                    "reset action does not accept proposed_address "
                    "(it always resets manager to the current reward address)."
                )
            if role_norm != "manager":
                raise ValueError("reset action is only supported for role='manager'.")
            if addrs.get("extended_manager_permissions") is True:
                raise ValueError(
                    "resetNodeOperatorManagerAddress is not allowed when "
                    "extendedManagerPermissions is enabled."
                )
            if manager_cs.lower() == reward_cs.lower():
                raise ValueError(
                    "resetNodeOperatorManagerAddress would revert (SameAddress): "
                    "manager address already equals reward address."
                )
            fn_name = "resetNodeOperatorManagerAddress"
            fn_sig = "resetNodeOperatorManagerAddress(uint256)"
            args: list[Any] = [op_id]
            contract_inputs_values = {"nodeOperatorId": str(op_id)}
            required_caller = reward_cs
            description = f"Lido CSM reset manager address for Node Operator #{op_id}"
            extra_ledger_addrs["new_manager_address"] = reward_cs
            warnings.append(
                "IRREVERSIBLE 1-STEP ACTION: resetNodeOperatorManagerAddress immediately sets "
                "the manager address to the current reward address without a confirmation step."
            )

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
            if prop_cs.lower() == reward_cs.lower():
                raise ValueError(
                    "changeNodeOperatorRewardAddress would revert (SameAddress): "
                    "newAddress equals the current reward address."
                )
            if prop_cs.lower() == steth_addr_lower:
                raise ValueError(
                    "changeNodeOperatorRewardAddress would revert (InvalidRewardAddress): "
                    "newAddress cannot be the stETH contract."
                )
            fn_name = "changeNodeOperatorRewardAddress"
            fn_sig = "changeNodeOperatorRewardAddress(uint256,address)"
            args = [op_id, prop_cs]
            contract_inputs_values = {
                "nodeOperatorId": str(op_id),
                "newAddress": prop_cs,
            }
            required_caller = manager_cs
            description = f"Lido CSM change reward address to {prop_cs} for Node Operator #{op_id}"
            extra_ledger_addrs["new_reward_address"] = prop_cs
            warnings.append(
                "IRREVERSIBLE 1-STEP ACTION: changeNodeOperatorRewardAddress immediately "
                "redirects all future bond and reward claims with no confirmation step. "
                "Verify every character of the grouped address on your hardware wallet screen."
            )

        elif action_norm == "propose":
            if not isinstance(proposed_address, str) or not Web3.is_address(proposed_address):
                raise ValueError(
                    "propose action requires a valid proposed_address "
                    "(or zero address to cancel a pending proposal)."
                )
            prop_cs = Web3.to_checksum_address(proposed_address)
            current_role_addr = manager_cs if role_norm == "manager" else reward_cs
            current_pending_addr = prop_mgr_cs if role_norm == "manager" else prop_rew_cs
            if prop_cs.lower() == current_role_addr.lower():
                raise ValueError(
                    f"propose would revert (SameAddress): proposedAddress equals current "
                    f"{role_norm} address."
                )
            if prop_cs.lower() == current_pending_addr.lower():
                if prop_cs.lower() == ZERO_ADDRESS.lower():
                    raise ValueError(
                        f"No pending proposed_{role_norm} address to cancel "
                        "(would revert AlreadyProposed)."
                    )
                raise ValueError(
                    f"proposedAddress {prop_cs} is already proposed for {role_norm} "
                    "(would revert AlreadyProposed)."
                )
            if role_norm == "reward" and prop_cs.lower() == steth_addr_lower:
                raise ValueError(
                    "proposeNodeOperatorRewardAddressChange would revert (InvalidRewardAddress): "
                    "proposedAddress cannot be the stETH contract."
                )

            if role_norm == "manager":
                fn_name = "proposeNodeOperatorManagerAddressChange"
                fn_sig = "proposeNodeOperatorManagerAddressChange(uint256,address)"
                required_caller = manager_cs
            else:
                fn_name = "proposeNodeOperatorRewardAddressChange"
                fn_sig = "proposeNodeOperatorRewardAddressChange(uint256,address)"
                required_caller = reward_cs
            args = [op_id, prop_cs]
            contract_inputs_values = {
                "nodeOperatorId": str(op_id),
                "proposedAddress": prop_cs,
            }
            if prop_cs.lower() == ZERO_ADDRESS.lower():
                description = (
                    f"Lido CSM cancel pending {role_norm} address change proposal "
                    f"for Node Operator #{op_id}"
                )
            else:
                description = (
                    f"Lido CSM propose {role_norm} address change to {prop_cs} "
                    f"for Node Operator #{op_id}"
                )
            extra_ledger_addrs["proposed_address"] = prop_cs

        else:  # confirm
            pending_addr = prop_mgr_cs if role_norm == "manager" else prop_rew_cs
            if pending_addr.lower() == ZERO_ADDRESS.lower():
                return {
                    "action": f"address_handover_{role_norm}_{action_norm}",
                    "module": self._client.module,
                    "chain_id": chain_id,
                    "node_operator_id": op_id,
                    "role": role_norm,
                    "handover_action": action_norm,
                    "executable": False,
                    "warnings": [f"No pending proposed_{role_norm} address set on-chain."],
                    "required_caller": ZERO_ADDRESS,
                    "addresses": addrs,
                    "target_verification": target_verification,
                    "ledger_verification": None,
                    "unsigned_tx": None,
                    "simulation": {
                        "ok": False,
                        "caller": ZERO_ADDRESS,
                        "block_identifier": pinned_block,
                        "error": f"No pending proposed_{role_norm} address set on-chain.",
                    },
                    "safe_tx_builder_json": None,
                    "cast_ledger_command": None,
                }
            if proposed_address is not None:
                expected_cs = _validate_checksum_address(proposed_address, "proposed_address")
                if expected_cs.lower() != pending_addr.lower():
                    raise ValueError(
                        f"proposed_address {expected_cs} does not match on-chain pending "
                        f"proposed_{role_norm} {pending_addr}."
                    )
            fn_name = (
                "confirmNodeOperatorManagerAddressChange"
                if role_norm == "manager"
                else "confirmNodeOperatorRewardAddressChange"
            )
            fn_sig = f"{fn_name}(uint256)"
            args = [op_id]
            contract_inputs_values = {"nodeOperatorId": str(op_id)}
            required_caller = pending_addr
            description = f"Lido CSM confirm {role_norm} address change for Node Operator #{op_id}"
            extra_ledger_addrs[f"confirmed_{role_norm}_address"] = pending_addr

        self._caller(required_caller, warnings, [required_caller])
        data_hex = encode_contract_call_hex(csm_write, fn_name, args)
        simulation = self._simulate_call(
            to=csm_addr,
            data_hex=data_hex,
            caller=required_caller,
            value_wei=0,
            use_balance_override=False,
            block_identifier=pinned_block,
            expected_chain_id=chain_id,
        )
        if simulation.get("ok") is not True:
            return self._simulation_failure(
                f"address_handover_{role_norm}_{action_norm}",
                op_id,
                target_verification,
                simulation,
                warnings,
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
        cast_cmd = (
            build_cast_ledger_command(
                to=csm_addr,
                value_wei=0,
                data_hex=data_hex,
                chain_id=chain_id,
                caller=required_caller,
                signature=fn_sig,
                scalar_args=[str(a) for a in args],
            )
            if self._export_cast
            else None
        )
        ledger_verification = _build_ledger_verification(
            chain_id=chain_id,
            block_number=pinned_block,
            node_operator_id=op_id,
            to=csm_addr,
            data_hex=data_hex,
            value_wei=0,
            function_signature=fn_sig,
            expected_caller=required_caller,
            extra_addresses=extra_ledger_addrs,
        )

        return {
            "action": f"address_handover_{role_norm}_{action_norm}",
            "module": self._client.module,
            "chain_id": chain_id,
            "node_operator_id": op_id,
            "role": role_norm,
            "handover_action": action_norm,
            "executable": True,
            "warnings": warnings,
            "required_caller": required_caller,
            "addresses": addrs,
            "target_verification": target_verification,
            "ledger_verification": ledger_verification,
            "unsigned_tx": {
                "from": simulation["caller"],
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
