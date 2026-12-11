"""Read-only Ethereum RPC client and health analyzer for Lido CSM v3."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from typing import Any, TypeVar, cast

from eth_abi import decode as abi_decode
from web3 import Web3
from web3.exceptions import BadFunctionCallOutput, ContractLogicError, Web3RPCError

from lido_csm_mcp.abi import (
    ACCOUNTING_ABI,
    CSM_ABI,
    CSM_MODULES,
    DEFAULT_RPCS,
    FEE_DISTRIBUTOR_ABI,
    LIDO_LOCATOR_ABI,
    MULTICALL3_ABI,
    MULTICALL3_ADDRESS,
    NODE_OPERATOR_ABI_TYPES,
    STAKING_MODULE_STATUS,
    STAKING_ROUTER_ABI,
    STETH_ABI,
    WITHDRAWAL_QUEUE_ABI,
    ZERO_ADDRESS,
    encode_contract_call,
    parse_node_operator_tuple,
    resolve_csm_address,
    wei_to_eth,
    wei_to_eth_str,
)
from lido_csm_mcp.merkle import extract_oz_merkle_proof, fetch_merkle_tree_json

logger = logging.getLogger("lido_csm_mcp")

_T = TypeVar("_T")
_MIN_MULTICALL_CHUNK = 10


def _as_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and (stripped.isdigit() or (stripped[0] == "-" and stripped[1:].isdigit())):
            return int(stripped)
    return None


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def _validate_bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {type(value).__name__}")
    if value < minimum or value > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}, got {value}")
    return value


def _is_zero_address(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return True
    return value.strip().lower() == ZERO_ADDRESS.lower()


def classify_operator_health(operator_data: dict[str, Any]) -> dict[str, Any]:
    """Classify a CSM node operator's health into ACTION_REQUIRED, WARNING, or HEALTHY."""
    alerts: list[str] = []
    has_action_required = False
    has_warning = False

    unbonded_to_eject = _as_optional_int(operator_data.get("unbonded_keys_to_eject")) or 0
    if unbonded_to_eject > 0:
        has_action_required = True
        alerts.append(
            f"{unbonded_to_eject} unbonded key(s) queued for ejection — top up bond immediately."
        )

    unbonded_keys = _as_optional_int(operator_data.get("unbonded_keys_count")) or 0
    if unbonded_keys > 0:
        has_action_required = True
        alerts.append(f"{unbonded_keys} unbonded key(s) detected — deposit additional bond.")

    stuck_validators = _as_optional_int(operator_data.get("stuck_validators_count")) or 0
    if stuck_validators > 0:
        has_action_required = True
        alerts.append(
            f"{stuck_validators} stuck validator(s) detected — exit stuck validators promptly."
        )

    deficit_wei = _as_optional_int(operator_data.get("bond_excess_or_deficit_wei"))
    if deficit_wei is not None:
        if deficit_wei < 0:
            has_action_required = True
            alerts.append(f"Bond deficit of {wei_to_eth_str(abs(deficit_wei))} ETH — top up bond.")
    else:
        deficit_eth = operator_data.get("bond_excess_or_deficit_eth")
        if (
            isinstance(deficit_eth, (int, float))
            and not isinstance(deficit_eth, bool)
            and deficit_eth < 0
        ):
            has_action_required = True
            alerts.append(f"Bond deficit of {abs(deficit_eth):.6f} ETH — top up bond.")

    bond_debt_wei = _as_optional_int(operator_data.get("bond_debt_wei")) or 0
    if bond_debt_wei > 0:
        has_action_required = True
        alerts.append(f"Active bond debt of {wei_to_eth_str(bond_debt_wei)} ETH.")

    locked_bond_wei = _as_optional_int(operator_data.get("locked_bond_wei")) or 0
    if locked_bond_wei > 0:
        locked_until = operator_data.get("locked_bond_until", 0)
        locked_expired = bool(operator_data.get("locked_bond_expired", False))
        locked_eth_str = wei_to_eth_str(locked_bond_wei)
        if locked_expired:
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
    if not _is_zero_address(proposed_manager):
        has_warning = True
        alerts.append(f"Pending manager address change to {proposed_manager}.")

    proposed_reward = operator_data.get("proposed_reward_address", ZERO_ADDRESS)
    if not _is_zero_address(proposed_reward):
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


def _is_contract_revert(exc: Exception) -> bool:
    """Return True if *exc* represents an on-chain contract revert rather than an RPC fault."""
    if isinstance(exc, (ContractLogicError, BadFunctionCallOutput)):
        return True
    if isinstance(exc, (ValueError, Web3RPCError)):
        msg = str(exc).lower()
        if "execution reverted" in msg or "revert" in msg:
            return True
    return False


def _multicall_chunked(
    w3: Web3,
    calls: list[tuple[str, bytes]],
    chunk_size: int = 100,
    block_identifier: int | str = "latest",
) -> list[tuple[bool, bytes]]:
    """Execute Multicall3 aggregate3 in chunks with adaptive chunk halving on RPC failures."""
    if not calls:
        return []
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size < 1:
        raise ValueError(f"chunk_size must be a positive integer, got {chunk_size!r}")

    mc = w3.eth.contract(
        address=Web3.to_checksum_address(MULTICALL3_ADDRESS),
        abi=MULTICALL3_ABI,
    )

    results: list[tuple[bool, bytes]] = []
    offset = 0
    current_chunk = chunk_size

    while offset < len(calls):
        batch = calls[offset : offset + current_chunk]
        payload = [
            (Web3.to_checksum_address(target), True, bytes(calldata)) for target, calldata in batch
        ]
        try:
            raw_results = mc.functions.aggregate3(payload).call(
                block_identifier=cast(Any, block_identifier)
            )
            results.extend((bool(ok), bytes(ret)) for ok, ret in raw_results)
            offset += len(batch)
        except Exception as exc:
            if _is_contract_revert(exc):
                raise
            if current_chunk > _MIN_MULTICALL_CHUNK and len(batch) > _MIN_MULTICALL_CHUNK:
                next_chunk = max(_MIN_MULTICALL_CHUNK, current_chunk // 2)
                logger.warning(
                    "Multicall3 chunk of %d failed (%s); retrying with chunk_size=%d",
                    len(batch),
                    exc,
                    next_chunk,
                )
                current_chunk = next_chunk
                continue
            raise

    return results


def _dedupe_urls(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for raw in urls:
        cleaned = raw.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            deduped.append(cleaned)
    return deduped


def _format_bytes32_hex(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    text = str(value)
    return text if text.startswith("0x") else f"0x{text}"


class CSMClient:
    """Thread-safe read-only Ethereum RPC client for Lido CSM v3."""

    def __init__(
        self,
        rpc_urls: list[str] | None = None,
        csm_address: str | None = None,
        module: str | None = None,
        timeout: int = 15,
    ) -> None:
        if rpc_urls is not None:
            resolved_rpcs = _dedupe_urls(list(rpc_urls))
        else:
            candidates: list[str] = []
            env_rpc = os.environ.get("ETH_RPC_URL", "").strip()
            if env_rpc:
                candidates.append(env_rpc)
            candidates.extend(DEFAULT_RPCS)
            resolved_rpcs = _dedupe_urls(candidates)

        if not resolved_rpcs:
            raise ValueError("At least one Ethereum RPC URL must be configured.")

        if csm_address is not None and csm_address.strip():
            self.csm_address = resolve_csm_address(csm_address)
        elif module is not None and module.strip():
            self.csm_address = resolve_csm_address(module)
        else:
            env_csm = os.environ.get("LIDO_CSM_ADDRESS", "").strip()
            self.csm_address = resolve_csm_address(env_csm if env_csm else "0x01")

        self._rpc_urls: list[str] = resolved_rpcs
        self._timeout: int = timeout
        self._lock = threading.RLock()
        self._w3: Web3 | None = None
        self._active_rpc: str | None = None
        self._chain_id: int | None = None
        self._contracts: dict[str, Any] = {}
        self._addresses: dict[str, str] = {}

    def _module_id(self) -> str:
        for alias, addr in CSM_MODULES.items():
            if Web3.to_checksum_address(addr) == self.csm_address:
                return alias
        return self.csm_address

    @property
    def module(self) -> str:
        return self._module_id()

    @property
    def w3(self) -> Web3:
        return self._connect()

    @property
    def accounting_address(self) -> str:
        with self._lock:
            self._ensure_contracts()
            return self._addresses["accounting"]

    def _get_chain_id(self, w3: Web3) -> int:
        if self._chain_id is not None:
            return self._chain_id
        self._chain_id = int(w3.eth.chain_id)
        return self._chain_id

    @property
    def chain_id(self) -> int:
        with self._lock:
            if self._chain_id is not None:
                return self._chain_id
            w3 = self._connect()
            if self._chain_id is None:
                self._chain_id = int(w3.eth.chain_id)
            return self._chain_id

    def _bind_contracts(self, w3: Web3) -> dict[str, Any]:
        return {
            "csm": w3.eth.contract(
                address=Web3.to_checksum_address(self._addresses["csm"]), abi=CSM_ABI
            ),
            "accounting": w3.eth.contract(
                address=Web3.to_checksum_address(self._addresses["accounting"]),
                abi=ACCOUNTING_ABI,
            ),
            "fee_distributor": w3.eth.contract(
                address=Web3.to_checksum_address(self._addresses["fee_distributor"]),
                abi=FEE_DISTRIBUTOR_ABI,
            ),
            "steth": w3.eth.contract(
                address=Web3.to_checksum_address(self._addresses["steth"]), abi=STETH_ABI
            ),
        }

    def _connect(self, exclude: set[str] | None = None) -> Web3:
        with self._lock:
            if self._w3 is not None and (not exclude or self._active_rpc not in exclude):
                return self._w3

            last_err: Exception | None = None
            for url in self._rpc_urls:
                if exclude and url in exclude:
                    continue
                try:
                    w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": self._timeout}))
                    _ = w3.eth.block_number
                    self._chain_id = int(w3.eth.chain_id)
                    self._w3 = w3
                    self._active_rpc = url
                    if self._addresses:
                        self._contracts = self._bind_contracts(w3)
                    return w3
                except Exception as exc:
                    last_err = exc
                    logger.warning("RPC endpoint %s failed to connect: %s", url, exc)

            raise ConnectionError(
                f"Failed to connect to any Ethereum RPC endpoint. Last error: {last_err}"
            )

    def _ensure_contracts(self) -> tuple[Web3, dict[str, Any]]:
        with self._lock:
            w3 = self._connect()
            if self._contracts:
                return w3, self._contracts
            if self._addresses:
                self._contracts = self._bind_contracts(w3)
                return w3, self._contracts

            csm = w3.eth.contract(address=Web3.to_checksum_address(self.csm_address), abi=CSM_ABI)
            accounting_addr = Web3.to_checksum_address(csm.functions.ACCOUNTING().call())
            fee_dist_addr = Web3.to_checksum_address(csm.functions.FEE_DISTRIBUTOR().call())
            params_addr = Web3.to_checksum_address(csm.functions.PARAMETERS_REGISTRY().call())
            try:
                exit_penalties_addr = Web3.to_checksum_address(
                    csm.functions.EXIT_PENALTIES().call()
                )
            except Exception as exc:
                if _is_contract_revert(exc):
                    exit_penalties_addr = Web3.to_checksum_address(ZERO_ADDRESS)
                else:
                    raise
            steth_addr = Web3.to_checksum_address(csm.functions.STETH().call())

            self._addresses = {
                "csm": self.csm_address,
                "accounting": accounting_addr,
                "fee_distributor": fee_dist_addr,
                "parameters_registry": params_addr,
                "exit_penalties": exit_penalties_addr,
                "steth": steth_addr,
            }
            self._contracts = self._bind_contracts(w3)
            return w3, self._contracts

    def _call_with_failover(self, fn: Callable[[Web3, dict[str, Any]], _T]) -> _T:
        excluded: set[str] = set()
        while True:
            try:
                w3, contracts = self._ensure_contracts()
                return fn(w3, contracts)
            except Exception as exc:
                if _is_contract_revert(exc):
                    raise
                if isinstance(exc, ValueError) and not (exc.args and isinstance(exc.args[0], dict)):
                    raise
                with self._lock:
                    failed_rpc = self._active_rpc
                    if not failed_rpc:
                        raise
                    excluded.add(failed_rpc)
                    remaining = [u for u in self._rpc_urls if u not in excluded]
                    if not remaining:
                        raise
                    logger.warning(
                        "RPC call failed on %s (%s); failing over to next RPC endpoint.",
                        failed_rpc,
                        exc,
                    )
                    self._w3 = None
                    self._active_rpc = None
                    self._contracts = {}
                    self._connect(exclude=excluded)

    def eth_call(
        self,
        tx_params: dict[str, Any],
        block_identifier: int | str = "latest",
        state_override: dict[str, Any] | None = None,
    ) -> bytes:
        """Execute a read-only ``eth_call`` with automatic RPC failover (never retries reverts)."""

        def _exec(w3: Web3, _contracts: dict[str, Any]) -> bytes:
            if state_override is not None:
                return bytes(
                    w3.eth.call(
                        cast(Any, tx_params),
                        cast(Any, block_identifier),
                        cast(Any, state_override),
                    )
                )
            return bytes(w3.eth.call(cast(Any, tx_params), cast(Any, block_identifier)))

        return self._call_with_failover(_exec)

    def _shares_to_wei(
        self,
        steth: Any,
        shares: int,
        block_identifier: int | str = "latest",
    ) -> int:
        if shares <= 0:
            return 0
        return int(
            steth.functions.getPooledEthByShares(int(shares)).call(
                block_identifier=block_identifier
            )
        )

    def get_csm_module_summary(self) -> dict[str, Any]:
        """Fetch protocol-level summary for the configured CSM module."""

        def _fetch(w3: Web3, contracts: dict[str, Any]) -> dict[str, Any]:
            csm = contracts["csm"]
            acc = contracts["accounting"]
            fd = contracts["fee_distributor"]
            steth = contracts["steth"]

            block_number = int(w3.eth.block_number)
            raw_type = csm.functions.getType().call(block_identifier=block_number)
            if isinstance(raw_type, (bytes, bytearray)):
                module_type = bytes(raw_type).rstrip(b"\x00").decode("utf-8", errors="replace")
            else:
                module_type = str(raw_type)

            initialized_version = int(
                csm.functions.getInitializedVersion().call(block_identifier=block_number)
            )
            node_operators_count = int(
                csm.functions.getNodeOperatorsCount().call(block_identifier=block_number)
            )
            active_node_operators_count = int(
                csm.functions.getActiveNodeOperatorsCount().call(block_identifier=block_number)
            )
            total_exited, total_deposited, depositable = (
                csm.functions.getStakingModuleSummary().call(block_identifier=block_number)
            )

            total_bond_shares = int(
                acc.functions.totalBondShares().call(block_identifier=block_number)
            )
            total_bond_wei = self._shares_to_wei(
                steth, total_bond_shares, block_identifier=block_number
            )

            tree_root = _format_bytes32_hex(
                fd.functions.treeRoot().call(block_identifier=block_number)
            )
            tree_cid = str(fd.functions.treeCid().call(block_identifier=block_number))
            total_claimable_shares = int(
                fd.functions.totalClaimableShares().call(block_identifier=block_number)
            )
            total_claimable_wei = self._shares_to_wei(
                steth, total_claimable_shares, block_identifier=block_number
            )
            pending_shares = int(
                fd.functions.pendingSharesToDistribute().call(block_identifier=block_number)
            )
            pending_wei = self._shares_to_wei(steth, pending_shares, block_identifier=block_number)

            try:
                lowest_priority = int(
                    csm.functions.QUEUE_LOWEST_PRIORITY().call(block_identifier=block_number)
                )
            except Exception as exc:
                if _is_contract_revert(exc):
                    lowest_priority = 4
                else:
                    raise

            deposit_queues: list[dict[str, int]] = []
            for priority in range(lowest_priority + 1):
                try:
                    head, tail = csm.functions.depositQueuePointers(priority).call(
                        block_identifier=block_number
                    )
                    head_i, tail_i = int(head), int(tail)
                    deposit_queues.append(
                        {
                            "priority": priority,
                            "head": head_i,
                            "tail": tail_i,
                            "queued_batches": max(0, tail_i - head_i),
                        }
                    )
                except Exception as exc:
                    if _is_contract_revert(exc):
                        break
                    raise

            return {
                "module": self._module_id(),
                "chain_id": self._get_chain_id(w3),
                "block_number": block_number,
                "rpc_endpoint": self._active_rpc,
                "module_type": module_type,
                "initialized_version": initialized_version,
                "contracts": dict(self._addresses),
                "node_operators_count": node_operators_count,
                "active_node_operators_count": active_node_operators_count,
                "validators": {
                    "total_exited": int(total_exited),
                    "total_deposited": int(total_deposited),
                    "depositable": int(depositable),
                },
                "total_bond_eth": wei_to_eth(total_bond_wei),
                "total_bond_wei": str(total_bond_wei),
                "total_bond_shares": str(total_bond_shares),
                "fee_distributor": {
                    "tree_root": tree_root,
                    "tree_cid": tree_cid,
                    "total_claimable_eth": wei_to_eth(total_claimable_wei),
                    "total_claimable_wei": str(total_claimable_wei),
                    "total_claimable_shares": str(total_claimable_shares),
                    "pending_to_distribute_eth": wei_to_eth(pending_wei),
                    "pending_to_distribute_wei": str(pending_wei),
                    "pending_to_distribute_shares": str(pending_shares),
                },
                "deposit_queues": deposit_queues,
            }

        return self._call_with_failover(_fetch)

    def get_node_operator_health(self, node_operator_id: int) -> dict[str, Any]:
        """Fetch atomic on-chain health, bond, keys, and lock state for a node operator."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")

        def _fetch(w3: Web3, contracts: dict[str, Any]) -> dict[str, Any]:
            csm = contracts["csm"]
            acc = contracts["accounting"]
            fd = contracts["fee_distributor"]
            steth = contracts["steth"]

            block_number = int(w3.eth.block_number)
            total_ops = int(
                csm.functions.getNodeOperatorsCount().call(block_identifier=block_number)
            )
            if op_id >= total_ops:
                raise ValueError(
                    f"Node operator {op_id} out of range (total operators: {total_ops})"
                )

            if (
                "csm" in self._addresses
                and "accounting" in self._addresses
                and "fee_distributor" in self._addresses
            ):
                csm_addr = self._addresses["csm"]
                acc_addr = self._addresses["accounting"]
                fd_addr = self._addresses["fee_distributor"]
                calls = [
                    (csm_addr, encode_contract_call(csm, "getNodeOperator", [op_id])),
                    (acc_addr, encode_contract_call(acc, "getBondSummary", [op_id])),
                    (acc_addr, encode_contract_call(acc, "getClaimableBondShares", [op_id])),
                    (acc_addr, encode_contract_call(acc, "getUnbondedKeysCount", [op_id])),
                    (
                        acc_addr,
                        encode_contract_call(acc, "getUnbondedKeysCountToEject", [op_id]),
                    ),
                    (acc_addr, encode_contract_call(acc, "getBondCurveId", [op_id])),
                    (acc_addr, encode_contract_call(acc, "getLockedBondInfo", [op_id])),
                    (acc_addr, encode_contract_call(acc, "isLockExpired", [op_id])),
                    (
                        acc_addr,
                        encode_contract_call(acc, "getNodeOperatorBondInfo", [op_id]),
                    ),
                    (fd_addr, encode_contract_call(fd, "distributedShares", [op_id])),
                ]
                mc_results = _multicall_chunked(
                    w3, calls, chunk_size=len(calls), block_identifier=block_number
                )

                ok0, ret0 = mc_results[0]
                if not ok0 or not ret0:
                    raise RuntimeError(f"getNodeOperator({op_id}) failed in Multicall3")
                no_data = parse_node_operator_tuple(abi_decode(NODE_OPERATOR_ABI_TYPES, ret0))

                ok1, ret1 = mc_results[1]
                if not ok1 or not ret1:
                    raise RuntimeError(f"getBondSummary({op_id}) failed in Multicall3")
                current_bond_wei, required_bond_wei = (
                    int(v) for v in abi_decode(["uint256", "uint256"], ret1)
                )

                ok2, ret2 = mc_results[2]
                claimable_bond_shares = int(abi_decode(["uint256"], ret2)[0]) if ok2 and ret2 else 0

                ok3, ret3 = mc_results[3]
                unbonded_keys = int(abi_decode(["uint256"], ret3)[0]) if ok3 and ret3 else 0

                ok4, ret4 = mc_results[4]
                unbonded_to_eject = int(abi_decode(["uint256"], ret4)[0]) if ok4 and ret4 else 0

                ok5, ret5 = mc_results[5]
                curve_id = int(abi_decode(["uint256"], ret5)[0]) if ok5 and ret5 else 0

                ok6, ret6 = mc_results[6]
                if ok6 and ret6:
                    locked_bond_wei, locked_until = (
                        int(v) for v in abi_decode(["uint128", "uint128"], ret6)
                    )
                else:
                    locked_bond_wei, locked_until = 0, 0

                ok7, ret7 = mc_results[7]
                locked_expired = bool(abi_decode(["bool"], ret7)[0]) if ok7 and ret7 else False

                ok8, ret8 = mc_results[8]
                if ok8 and ret8:
                    bond_info = abi_decode(["uint256"] * 5, ret8)
                    bond_debt_wei = int(bond_info[3])
                    pending_shares_to_split = int(bond_info[4])
                else:
                    bond_debt_wei = 0
                    pending_shares_to_split = 0

                ok9, ret9 = mc_results[9]
                distributed_shares = int(abi_decode(["uint256"], ret9)[0]) if ok9 and ret9 else 0
            else:
                no_data = parse_node_operator_tuple(
                    csm.functions.getNodeOperator(op_id).call(block_identifier=block_number)
                )
                raw_bond = acc.functions.getBondSummary(op_id).call(block_identifier=block_number)
                current_bond_wei, required_bond_wei = int(raw_bond[0]), int(raw_bond[1])
                claimable_bond_shares = int(
                    acc.functions.getClaimableBondShares(op_id).call(block_identifier=block_number)
                )
                unbonded_keys = int(
                    acc.functions.getUnbondedKeysCount(op_id).call(block_identifier=block_number)
                )
                unbonded_to_eject = int(
                    acc.functions.getUnbondedKeysCountToEject(op_id).call(
                        block_identifier=block_number
                    )
                )
                curve_id = int(
                    acc.functions.getBondCurveId(op_id).call(block_identifier=block_number)
                )
                raw_lock = acc.functions.getLockedBondInfo(op_id).call(
                    block_identifier=block_number
                )
                locked_bond_wei, locked_until = int(raw_lock[0]), int(raw_lock[1])

                try:
                    locked_expired = bool(
                        acc.functions.isLockExpired(op_id).call(block_identifier=block_number)
                    )
                except Exception as exc:
                    if _is_contract_revert(exc):
                        locked_expired = False
                    else:
                        raise

                try:
                    bond_info = acc.functions.getNodeOperatorBondInfo(op_id).call(
                        block_identifier=block_number
                    )
                    bond_debt_wei = int(bond_info[3])
                    pending_shares_to_split = int(bond_info[4])
                except Exception as exc:
                    if _is_contract_revert(exc):
                        bond_debt_wei = 0
                        pending_shares_to_split = 0
                    else:
                        raise

                distributed_shares = int(
                    fd.functions.distributedShares(op_id).call(block_identifier=block_number)
                )

            excess_or_deficit_wei = current_bond_wei - required_bond_wei
            claimable_bond_wei = self._shares_to_wei(
                steth, claimable_bond_shares, block_identifier=block_number
            )
            distributed_wei = self._shares_to_wei(
                steth, distributed_shares, block_identifier=block_number
            )

            health = classify_operator_health(
                {
                    **no_data,
                    "unbonded_keys_count": unbonded_keys,
                    "unbonded_keys_to_eject": unbonded_to_eject,
                    "bond_excess_or_deficit_wei": excess_or_deficit_wei,
                    "bond_excess_or_deficit_eth": wei_to_eth(excess_or_deficit_wei),
                    "locked_bond_wei": locked_bond_wei,
                    "locked_bond_until": locked_until,
                    "locked_bond_expired": locked_expired,
                    "bond_debt_wei": bond_debt_wei,
                }
            )

            return {
                "module": self._module_id(),
                "chain_id": self._get_chain_id(w3),
                "node_operator_id": op_id,
                "block_number": block_number,
                "health": health,
                "keys": {
                    "total_added": no_data["total_added_keys"],
                    "total_vetted": no_data["total_vetted_keys"],
                    "total_deposited": no_data["total_deposited_keys"],
                    "total_exited": no_data["total_exited_keys"],
                    "total_withdrawn": no_data["total_withdrawn_keys"],
                    "depositable": no_data["depositable_validators_count"],
                    "enqueued": no_data["enqueued_count"],
                    "stuck": no_data["stuck_validators_count"],
                    "unbonded": unbonded_keys,
                    "unbonded_to_eject": unbonded_to_eject,
                    "target_limit": no_data["target_limit"],
                    "target_limit_mode": no_data["target_limit_mode"],
                    "used_priority_queue": no_data["used_priority_queue"],
                },
                "addresses": {
                    "manager": no_data["manager_address"],
                    "proposed_manager": no_data["proposed_manager_address"],
                    "reward": no_data["reward_address"],
                    "proposed_reward": no_data["proposed_reward_address"],
                    "extended_manager_permissions": no_data["extended_manager_permissions"],
                },
                "bond": {
                    "curve_id": curve_id,
                    "current_eth": wei_to_eth(current_bond_wei),
                    "current_wei": str(current_bond_wei),
                    "required_eth": wei_to_eth(required_bond_wei),
                    "required_wei": str(required_bond_wei),
                    "excess_or_deficit_eth": wei_to_eth(excess_or_deficit_wei),
                    "excess_or_deficit_wei": str(excess_or_deficit_wei),
                    "claimable_eth": wei_to_eth(claimable_bond_wei),
                    "claimable_wei": str(claimable_bond_wei),
                    "locked_eth": wei_to_eth(locked_bond_wei),
                    "locked_wei": str(locked_bond_wei),
                    "locked_until": locked_until,
                    "locked_expired": locked_expired,
                    "bond_debt_eth": wei_to_eth(bond_debt_wei),
                    "bond_debt_wei": str(bond_debt_wei),
                    "pending_shares_to_split": str(pending_shares_to_split),
                },
                "rewards": {
                    "distributed_cumulative_eth": wei_to_eth(distributed_wei),
                    "distributed_cumulative_wei": str(distributed_wei),
                    "distributed_cumulative_shares": str(distributed_shares),
                },
            }

        return self._call_with_failover(_fetch)

    def estimate_next_keys_bond(
        self,
        node_operator_id: int,
        additional_keys: int = 1,
    ) -> dict[str, Any]:
        """Estimate required additional bond for uploading N new validator keys."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")
        add_keys = _validate_bounded_int(additional_keys, "additional_keys", 1, 100)

        def _fetch(w3: Web3, contracts: dict[str, Any]) -> dict[str, Any]:
            csm = contracts["csm"]
            acc = contracts["accounting"]

            block_number = int(w3.eth.block_number)
            total_ops = int(
                csm.functions.getNodeOperatorsCount().call(block_identifier=block_number)
            )
            if op_id >= total_ops:
                raise ValueError(
                    f"Node operator {op_id} out of range (total operators: {total_ops})"
                )

            curve_id = int(acc.functions.getBondCurveId(op_id).call(block_identifier=block_number))
            required_additional_wei = int(
                acc.functions.getRequiredBondForNextKeys(op_id, add_keys).call(
                    block_identifier=block_number
                )
            )
            raw_bond = acc.functions.getBondSummary(op_id).call(block_identifier=block_number)
            current_bond_wei, current_required_wei = int(raw_bond[0]), int(raw_bond[1])
            excess_or_deficit_wei = current_bond_wei - current_required_wei

            return {
                "module": self._module_id(),
                "chain_id": self._get_chain_id(w3),
                "node_operator_id": op_id,
                "additional_keys": add_keys,
                "bond_curve_id": curve_id,
                "required_additional_bond_eth": wei_to_eth(required_additional_wei),
                "required_additional_bond_wei": str(required_additional_wei),
                "current_bond_eth": wei_to_eth(current_bond_wei),
                "current_bond_wei": str(current_bond_wei),
                "current_required_bond_eth": wei_to_eth(current_required_wei),
                "current_required_bond_wei": str(current_required_wei),
                "current_excess_or_deficit_eth": wei_to_eth(excess_or_deficit_wei),
                "current_excess_or_deficit_wei": str(excess_or_deficit_wei),
            }

        return self._call_with_failover(_fetch)

    def find_node_operators_by_address(
        self,
        address: str,
        max_scan: int = 700,
        start_id: int = 0,
    ) -> dict[str, Any]:
        """Scan node operators via Multicall3 to find all IDs linked to *address*."""
        if not isinstance(address, str) or not Web3.is_address(address):
            raise ValueError(f"Invalid Ethereum address: {address!r}")
        target_addr = Web3.to_checksum_address(address)
        start = _validate_non_negative_int(start_id, "start_id")
        scan_limit = _validate_bounded_int(max_scan, "max_scan", 1, 2000)

        def _fetch(w3: Web3, contracts: dict[str, Any]) -> dict[str, Any]:
            csm = contracts["csm"]
            block_number = int(w3.eth.block_number)
            total_ops = int(
                csm.functions.getNodeOperatorsCount().call(block_identifier=block_number)
            )
            end_id = min(total_ops, start + scan_limit)
            op_ids = list(range(start, end_id)) if start < end_id else []

            csm_addr = self._addresses.get("csm", self.csm_address)
            calls = [
                (csm_addr, encode_contract_call(csm, "getNodeOperator", [op_id]))
                for op_id in op_ids
            ]
            mc_results = _multicall_chunked(
                w3, calls, chunk_size=100, block_identifier=block_number
            )

            matches: list[dict[str, Any]] = []
            failed_operator_ids: list[int] = []

            for op_id, (ok, ret) in zip(op_ids, mc_results, strict=True):
                if not ok or not ret:
                    failed_operator_ids.append(op_id)
                    continue
                try:
                    no_data = parse_node_operator_tuple(abi_decode(NODE_OPERATOR_ABI_TYPES, ret))
                except Exception:
                    failed_operator_ids.append(op_id)
                    continue

                roles: list[str] = []
                if no_data["manager_address"] == target_addr:
                    roles.append("manager")
                if no_data["proposed_manager_address"] == target_addr:
                    roles.append("proposed_manager")
                if no_data["reward_address"] == target_addr:
                    roles.append("reward")
                if no_data["proposed_reward_address"] == target_addr:
                    roles.append("proposed_reward")

                if roles:
                    matches.append(
                        {
                            "node_operator_id": op_id,
                            "roles": roles,
                            "manager_address": no_data["manager_address"],
                            "reward_address": no_data["reward_address"],
                            "total_added_keys": no_data["total_added_keys"],
                            "total_deposited_keys": no_data["total_deposited_keys"],
                        }
                    )

            has_more = end_id < total_ops
            return {
                "module": self._module_id(),
                "chain_id": self._get_chain_id(w3),
                "address": target_addr,
                "start_id": start,
                "scanned_operators": len(op_ids),
                "total_operators": total_ops,
                "has_more": has_more,
                "next_start_id": end_id if has_more else None,
                "failed_count": len(failed_operator_ids),
                "failed_operator_ids": failed_operator_ids,
                "matches_count": len(matches),
                "matches": matches,
            }

        return self._call_with_failover(_fetch)

    def scan_at_risk_operators(
        self,
        limit: int = 20,
        max_scan: int = 200,
        start_id: int = 0,
    ) -> dict[str, Any]:
        """Batch-scan node operators via Multicall3 and flag ACTION_REQUIRED / WARNING ones."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit!r}")
        start = _validate_non_negative_int(start_id, "start_id")
        scan_limit = _validate_bounded_int(max_scan, "max_scan", 1, 2000)

        def _fetch(w3: Web3, contracts: dict[str, Any]) -> dict[str, Any]:
            csm = contracts["csm"]
            acc = contracts["accounting"]
            block_number = int(w3.eth.block_number)
            total_ops = int(
                csm.functions.getNodeOperatorsCount().call(block_identifier=block_number)
            )
            end_id = min(total_ops, start + scan_limit)
            op_ids = list(range(start, end_id)) if start < end_id else []

            csm_addr = self._addresses.get("csm", self.csm_address)
            acc_addr = self._addresses.get("accounting", acc.address)

            calls: list[tuple[str, bytes]] = []
            for op_id in op_ids:
                calls.extend(
                    [
                        (csm_addr, encode_contract_call(csm, "getNodeOperator", [op_id])),
                        (acc_addr, encode_contract_call(acc, "getBondSummary", [op_id])),
                        (
                            acc_addr,
                            encode_contract_call(acc, "getUnbondedKeysCount", [op_id]),
                        ),
                        (
                            acc_addr,
                            encode_contract_call(acc, "getUnbondedKeysCountToEject", [op_id]),
                        ),
                        (
                            acc_addr,
                            encode_contract_call(acc, "getLockedBondInfo", [op_id]),
                        ),
                        (acc_addr, encode_contract_call(acc, "isLockExpired", [op_id])),
                    ]
                )

            mc_results = _multicall_chunked(
                w3, calls, chunk_size=120, block_identifier=block_number
            )

            counts = {"ACTION_REQUIRED": 0, "WARNING": 0, "HEALTHY": 0}
            failed_operator_ids: list[int] = []
            at_risk: list[dict[str, Any]] = []

            for idx, op_id in enumerate(op_ids):
                slice_res = mc_results[idx * 6 : (idx + 1) * 6]
                ok0, ret0 = slice_res[0]
                ok1, ret1 = slice_res[1]
                ok2, ret2 = slice_res[2]
                ok3, ret3 = slice_res[3]
                ok4, ret4 = slice_res[4]
                ok5, ret5 = slice_res[5]

                if not all(ok and ret for ok, ret in slice_res[:5]):
                    failed_operator_ids.append(op_id)
                    continue

                try:
                    no_data = parse_node_operator_tuple(abi_decode(NODE_OPERATOR_ABI_TYPES, ret0))
                    current_bond_wei, required_bond_wei = (
                        int(v) for v in abi_decode(["uint256", "uint256"], ret1)
                    )
                    unbonded_keys = int(abi_decode(["uint256"], ret2)[0])
                    unbonded_to_eject = int(abi_decode(["uint256"], ret3)[0])
                    locked_bond_wei, locked_until = (
                        int(v) for v in abi_decode(["uint128", "uint128"], ret4)
                    )
                    locked_expired = bool(abi_decode(["bool"], ret5)[0]) if ok5 and ret5 else False
                except Exception:
                    failed_operator_ids.append(op_id)
                    continue

                excess_or_deficit_wei = current_bond_wei - required_bond_wei
                health = classify_operator_health(
                    {
                        **no_data,
                        "unbonded_keys_count": unbonded_keys,
                        "unbonded_keys_to_eject": unbonded_to_eject,
                        "bond_excess_or_deficit_wei": excess_or_deficit_wei,
                        "bond_excess_or_deficit_eth": wei_to_eth(excess_or_deficit_wei),
                        "locked_bond_wei": locked_bond_wei,
                        "locked_bond_until": locked_until,
                        "locked_bond_expired": locked_expired,
                    }
                )
                status = health["status"]
                counts[status] += 1

                if status != "HEALTHY":
                    at_risk.append(
                        {
                            "node_operator_id": op_id,
                            "status": status,
                            "alerts": health["alerts"],
                            "manager_address": no_data["manager_address"],
                            "reward_address": no_data["reward_address"],
                            "bond_excess_or_deficit_eth": wei_to_eth(excess_or_deficit_wei),
                            "bond_excess_or_deficit_wei": str(excess_or_deficit_wei),
                            "unbonded_keys_count": unbonded_keys,
                            "unbonded_keys_to_eject": unbonded_to_eject,
                            "stuck_validators_count": no_data["stuck_validators_count"],
                            "locked_bond_eth": wei_to_eth(locked_bond_wei),
                            "locked_bond_wei": str(locked_bond_wei),
                            "locked_bond_until": locked_until,
                            "locked_bond_expired": locked_expired,
                        }
                    )

            at_risk.sort(
                key=lambda item: (
                    0 if item["status"] == "ACTION_REQUIRED" else 1,
                    item["node_operator_id"],
                )
            )
            has_more = end_id < total_ops
            return {
                "module": self._module_id(),
                "chain_id": self._get_chain_id(w3),
                "block_number": block_number,
                "start_id": start,
                "scanned_operators": len(op_ids),
                "total_operators": total_ops,
                "has_more": has_more,
                "next_start_id": end_id if has_more else None,
                "failed_count": len(failed_operator_ids),
                "failed_operator_ids": failed_operator_ids,
                "counts": counts,
                "at_risk_operators": at_risk[:limit],
            }

        return self._call_with_failover(_fetch)

    def get_unclaimed_rewards_proof(self, node_operator_id: int) -> dict[str, Any]:
        """Fetch IPFS Merkle proof, verify on-chain root, and compute net claimable rewards."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")

        def _fetch_onchain_base(w3: Web3, contracts: dict[str, Any]) -> dict[str, Any]:
            csm = contracts["csm"]
            acc = contracts["accounting"]
            fd = contracts["fee_distributor"]
            steth = contracts["steth"]

            block_number = int(w3.eth.block_number)
            total_ops = int(
                csm.functions.getNodeOperatorsCount().call(block_identifier=block_number)
            )
            if op_id >= total_ops:
                raise ValueError(
                    f"Node operator {op_id} out of range (total operators: {total_ops})"
                )

            tree_cid = str(fd.functions.treeCid().call(block_identifier=block_number))
            onchain_root = _format_bytes32_hex(
                fd.functions.treeRoot().call(block_identifier=block_number)
            )
            claimable_bond_shares = int(
                acc.functions.getClaimableBondShares(op_id).call(block_identifier=block_number)
            )
            try:
                bond_info = acc.functions.getNodeOperatorBondInfo(op_id).call(
                    block_identifier=block_number
                )
                pending_shares_to_split = int(bond_info[4])
            except Exception as exc:
                if _is_contract_revert(exc):
                    pending_shares_to_split = 0
                else:
                    raise

            claimable_bond_wei = self._shares_to_wei(
                steth, claimable_bond_shares, block_identifier=block_number
            )
            return {
                "chain_id": self._get_chain_id(w3),
                "block_number": block_number,
                "tree_cid": tree_cid,
                "onchain_root": onchain_root,
                "claimable_bond_shares": claimable_bond_shares,
                "claimable_bond_wei": claimable_bond_wei,
                "pending_shares_to_split": pending_shares_to_split,
            }

        base = self._call_with_failover(_fetch_onchain_base)
        tree_cid: str = base["tree_cid"]
        onchain_root: str = base["onchain_root"]
        claimable_bond_shares: int = base["claimable_bond_shares"]
        claimable_bond_wei: int = base["claimable_bond_wei"]
        pending_shares_to_split: int = base["pending_shares_to_split"]
        chain_id: int = base["chain_id"]

        warnings: list[str] = []
        root_verified_onchain = False
        locally_verified = False
        found_in_tree = False
        cum_shares = 0
        proof: list[str] = []
        unclaimed_shares = 0
        unclaimed_wei = 0
        net_claimable_shares = claimable_bond_shares
        bond_deficit_absorbed = False
        single_leaf_unsupported_onchain = False

        if not tree_cid.strip():
            warnings.append(
                "Fee distributor treeCid is empty; no rewards Merkle tree is published."
            )
        else:
            tree_data = fetch_merkle_tree_json(tree_cid, expected_root=onchain_root)
            proof_info = extract_oz_merkle_proof(tree_data, op_id, expected_root=onchain_root)
            root_verified_onchain = True
            found_in_tree = bool(proof_info["found"])
            locally_verified = bool(proof_info["locally_verified"])
            cum_shares = int(proof_info["cumulative_fee_shares"])
            proof = list(proof_info["proof"])

            if found_in_tree and len(proof) == 0:
                single_leaf_unsupported_onchain = True
                warnings.append(
                    "Single-leaf Merkle tree has an empty proof; CSFeeDistributor "
                    "requires a non-empty proof on-chain."
                )
            elif found_in_tree and len(proof) > 0:
                proof_bytes = [
                    bytes.fromhex(p[2:] if p.startswith(("0x", "0X")) else p) for p in proof
                ]

                def _fetch_claimable(_w3: Web3, contracts: dict[str, Any]) -> tuple[int, int, int]:
                    acc = contracts["accounting"]
                    fd = contracts["fee_distributor"]
                    steth = contracts["steth"]

                    fees_to_distribute = int(
                        fd.functions.getFeesToDistribute(op_id, cum_shares, proof_bytes).call()
                    )
                    claimable_combined = int(
                        acc.functions.getClaimableRewardsAndBondShares(
                            op_id, cum_shares, proof_bytes
                        ).call()
                    )
                    fees_wei = self._shares_to_wei(steth, fees_to_distribute)
                    return fees_to_distribute, claimable_combined, fees_wei

                unclaimed_shares, net_claimable_shares, unclaimed_wei = self._call_with_failover(
                    _fetch_claimable
                )
                bond_deficit_absorbed = (
                    claimable_bond_shares + unclaimed_shares
                ) > net_claimable_shares
                if bond_deficit_absorbed:
                    warnings.append(
                        "Part or all of unclaimed rewards will be absorbed to cover "
                        "an existing bond deficit."
                    )

        total_claimable_shares = max(0, net_claimable_shares - pending_shares_to_split)
        if pending_shares_to_split > 0:
            warnings.append(
                f"{pending_shares_to_split} shares are pending split and excluded "
                "from total claimable shares."
            )

        def _convert_total(_w3: Web3, contracts: dict[str, Any]) -> int:
            return self._shares_to_wei(contracts["steth"], total_claimable_shares)

        total_claimable_eth_wei = (
            self._call_with_failover(_convert_total) if total_claimable_shares > 0 else 0
        )

        result: dict[str, Any] = {
            "module": self._module_id(),
            "chain_id": chain_id,
            "node_operator_id": op_id,
            "tree_cid": tree_cid,
            "tree_root": onchain_root,
            "root_verified_onchain": root_verified_onchain,
            "locally_verified": locally_verified,
            "found_in_tree": found_in_tree,
            "cumulative_fee_shares": str(cum_shares),
            "unclaimed_rewards_shares": str(unclaimed_shares),
            "unclaimed_rewards_eth": wei_to_eth(unclaimed_wei),
            "claimable_bond_shares": str(claimable_bond_shares),
            "claimable_bond_eth": wei_to_eth(claimable_bond_wei),
            "pending_shares_to_split": str(pending_shares_to_split),
            "total_claimable_shares": str(total_claimable_shares),
            "total_claimable_eth_wei": str(total_claimable_eth_wei),
            "total_claimable_eth": wei_to_eth(total_claimable_eth_wei),
            "total_claimable_wsteth": wei_to_eth(total_claimable_shares),
            "bond_deficit_absorbed": bond_deficit_absorbed,
            "warnings": warnings,
            "proof_len": len(proof),
            "proof": proof,
        }
        if single_leaf_unsupported_onchain:
            result["single_leaf_unsupported_onchain"] = True
        return result

    def diagnose_deposit_queue(self, node_operator_id: int | None = None) -> dict[str, Any]:
        """Diagnose why CSM validator keys are waiting for deposits.

        Auto-discovers ``LidoLocator``, ``StakingRouter``, and ``WithdrawalQueue``
        via ``STETH.getLidoLocator()`` (zero hardcoded network addresses), reads
        Lido's buffered ETH vs. unfinalized Withdrawal Queue, inspects all
        StakingRouter modules, and optionally overlays operator-level queue state.
        """
        op_id: int | None = None
        if node_operator_id is not None:
            op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")

        def _fetch(w3: Web3, contracts: dict[str, Any]) -> dict[str, Any]:
            block_num = int(w3.eth.block_number)
            steth = contracts["steth"]
            csm_addr_lower = self.csm_address.lower()

            locator_addr = Web3.to_checksum_address(
                steth.functions.getLidoLocator().call(block_identifier=block_num)
            )
            buffered_wei = int(steth.functions.getBufferedEther().call(block_identifier=block_num))
            depositable_wei = int(
                steth.functions.getDepositableEther().call(block_identifier=block_num)
            )

            locator = w3.eth.contract(address=locator_addr, abi=LIDO_LOCATOR_ABI)
            sr_addr = Web3.to_checksum_address(
                locator.functions.stakingRouter().call(block_identifier=block_num)
            )
            wq_addr = Web3.to_checksum_address(
                locator.functions.withdrawalQueue().call(block_identifier=block_num)
            )

            wq = w3.eth.contract(address=wq_addr, abi=WITHDRAWAL_QUEUE_ABI)
            unfinalized_wq_wei = int(
                wq.functions.unfinalizedStETH().call(block_identifier=block_num)
            )

            sr = w3.eth.contract(address=sr_addr, abi=STAKING_ROUTER_ABI)
            raw_modules = sr.functions.getStakingModules().call(block_identifier=block_num)

            modules_list: list[dict[str, Any]] = []
            total_active_validators = 0
            for raw in raw_modules:
                mod_id = int(raw[0])
                mod_addr = Web3.to_checksum_address(raw[1])
                share_limit_bp = int(raw[4])
                status_code = int(raw[5])
                mod_name = str(raw[6])
                exited, deposited, mod_depositable = sr.functions.getStakingModuleSummary(
                    mod_id
                ).call(block_identifier=block_num)
                active_val = max(0, int(deposited) - int(exited))
                total_active_validators += active_val
                modules_list.append(
                    {
                        "id": mod_id,
                        "name": mod_name,
                        "address": mod_addr,
                        "status": STAKING_MODULE_STATUS.get(status_code, f"UNKNOWN({status_code})"),
                        "stake_share_limit_pct": round(share_limit_bp / 100.0, 2),
                        "active_validators": active_val,
                        "depositable_validators": int(mod_depositable),
                        "is_target_module": mod_addr.lower() == csm_addr_lower,
                    }
                )

            target_mod: dict[str, Any] | None = None
            for m in modules_list:
                share_pct = (
                    round((m["active_validators"] / total_active_validators) * 100.0, 4)
                    if total_active_validators > 0
                    else 0.0
                )
                m["active_share_pct"] = share_pct
                if m["is_target_module"]:
                    target_mod = m

            return {
                "block_number": block_num,
                "contracts": {
                    "csm": self.csm_address,
                    "steth": self._addresses["steth"],
                    "lido_locator": locator_addr,
                    "staking_router": sr_addr,
                    "withdrawal_queue": wq_addr,
                },
                "protocol_buffer": {
                    "buffered_eth": wei_to_eth(buffered_wei),
                    "buffered_wei": str(buffered_wei),
                    "depositable_eth": wei_to_eth(depositable_wei),
                    "depositable_wei": str(depositable_wei),
                    "unfinalized_withdrawal_queue_eth": wei_to_eth(unfinalized_wq_wei),
                    "unfinalized_withdrawal_queue_wei": str(unfinalized_wq_wei),
                    "net_buffer_after_wq_eth": wei_to_eth(buffered_wei - unfinalized_wq_wei),
                },
                "staking_router_modules": modules_list,
                "target_module": target_mod,
                "_raw": {
                    "buffered_wei": buffered_wei,
                    "depositable_wei": depositable_wei,
                    "unfinalized_wq_wei": unfinalized_wq_wei,
                },
            }

        data = self._call_with_failover(_fetch)
        operator_summary: dict[str, Any] | None = None
        if op_id is not None:
            health = self.get_node_operator_health(op_id)
            operator_summary = {
                "node_operator_id": op_id,
                "health_status": health["health"]["status"],
                "enqueued_keys": health["keys"]["enqueued"],
                "depositable_keys": health["keys"]["depositable"],
                "unbonded_keys": health["keys"]["unbonded"],
                "used_priority_queue": health["keys"]["used_priority_queue"],
                "bond_excess_or_deficit_wei": health["bond"]["excess_or_deficit_wei"],
            }

        raw = data.pop("_raw")
        diagnosis = classify_deposit_queue_diagnosis(
            buffered_wei=raw["buffered_wei"],
            depositable_wei=raw["depositable_wei"],
            unfinalized_wq_wei=raw["unfinalized_wq_wei"],
            target_module=data["target_module"],
            operator_summary=operator_summary,
        )

        result: dict[str, Any] = {
            "module": self._module_id(),
            "chain_id": self.chain_id,
            "block_number": data["block_number"],
            "contracts": data["contracts"],
            "protocol_buffer": data["protocol_buffer"],
            "target_module": data["target_module"],
            "staking_router_modules": data["staking_router_modules"],
            "diagnosis": diagnosis,
        }
        if operator_summary is not None:
            result["operator"] = operator_summary
        return result


def classify_deposit_queue_diagnosis(
    *,
    buffered_wei: int,
    depositable_wei: int,
    unfinalized_wq_wei: int,
    target_module: dict[str, Any] | None,
    operator_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify why CSM validator keys are waiting for deposits from on-chain facts."""
    reasons: list[str] = []
    codes: list[str] = []

    if depositable_wei == 0 and unfinalized_wq_wei > buffered_wei:
        codes.append("WITHDRAWAL_QUEUE_ABSORBING_BUFFER")
        reasons.append(
            f"Lido Withdrawal Queue ({wei_to_eth(unfinalized_wq_wei):,.2f} ETH unfinalized) "
            f"exceeds protocol buffer ({wei_to_eth(buffered_wei):,.2f} ETH), leaving "
            "0.00 ETH depositable across all modules."
        )
    elif depositable_wei < 32 * 10**18:
        codes.append("INSUFFICIENT_DEPOSITABLE_ETHER")
        reasons.append(
            f"Protocol depositable ETH ({wei_to_eth(depositable_wei):,.2f} ETH) is below "
            "32 ETH required for a new validator deposit."
        )

    if target_module is not None:
        if target_module.get("status") != "ACTIVE":
            codes.append("MODULE_NOT_ACTIVE")
            reasons.append(
                f"Target StakingRouter module '{target_module.get('name')}' status is "
                f"{target_module.get('status')} (not ACTIVE)."
            )
        limit_pct = float(target_module.get("stake_share_limit_pct", 0.0))
        active_pct = float(target_module.get("active_share_pct", 0.0))
        if limit_pct <= 0.0 or active_pct >= limit_pct:
            codes.append("MODULE_AT_SHARE_LIMIT")
            reasons.append(
                f"Target module active share ({active_pct:.2f}%) is at/above its "
                f"StakingRouter share limit ({limit_pct:.2f}%)."
            )
        if int(target_module.get("depositable_validators", 0)) == 0:
            codes.append("NO_DEPOSITABLE_KEYS_IN_MODULE")
            reasons.append(
                f"Target module '{target_module.get('name')}' currently reports 0 "
                "depositable validator keys in StakingRouter."
            )

    if operator_summary is not None:
        deficit_wei = int(operator_summary.get("bond_excess_or_deficit_wei", "0"))
        if deficit_wei < 0 or int(operator_summary.get("unbonded_keys", 0)) > 0:
            codes.append("OPERATOR_BOND_DEFICIT_OR_UNBONDED")
            reasons.append(
                f"Operator #{operator_summary['node_operator_id']} has a bond deficit "
                f"or {operator_summary.get('unbonded_keys', 0)} unbonded key(s) blocking deposits."
            )
        elif int(operator_summary.get("depositable_keys", 0)) == 0:
            codes.append("OPERATOR_NO_DEPOSITABLE_KEYS")
            reasons.append(
                f"Operator #{operator_summary['node_operator_id']} currently has 0 "
                "depositable keys queued."
            )

    status = "BLOCKED_OR_WAITING" if codes else "READY_FOR_DEPOSITS"
    if not reasons:
        reasons.append(
            f"Protocol has {wei_to_eth(depositable_wei):,.2f} ETH depositable and target "
            "module is ACTIVE below its StakingRouter share limit."
        )

    return {
        "status": status,
        "codes": codes,
        "reasons": reasons,
        "offchain_note": (
            "On-chain state only: temporary module-by-module routing priority "
            "(e.g., Depositor Bot ordering across 0x01, CMv2, and 0x02) is managed "
            "off-chain by the Lido Depositor Bot and announced in #cs-announcements."
        ),
    }
