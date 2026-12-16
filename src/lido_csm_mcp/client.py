"""Read-only Ethereum RPC client and health analyzer for Lido CSM v3."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar, cast

from eth_abi import decode as abi_decode
from web3 import Web3
from web3.exceptions import ContractLogicError, Web3RPCError, Web3ValueError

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
    PARAMETERS_REGISTRY_ABI,
    STAKING_MODULE_STATUS,
    STAKING_MODULE_V2_ABI,
    STAKING_ROUTER_ABI,
    STAKING_ROUTER_LEGACY_ABI,
    STETH_ABI,
    UINT256_MAX,
    WITHDRAWAL_QUEUE_ABI,
    ZERO_ADDRESS,
    encode_contract_call,
    parse_node_operator_tuple,
    resolve_csm_address,
    wei_to_eth,
    wei_to_eth_str,
)
from lido_csm_mcp.merkle import extract_oz_merkle_proof, fetch_merkle_tree_json, validate_cid
from lido_csm_mcp.security import (
    PINNED_LIDO_LOCATORS,
    redact_url,
    resolve_pinned_lido_locator,
    sanitize_external_text,
)

logger = logging.getLogger("lido_csm_mcp")

_T = TypeVar("_T")
_MIN_MULTICALL_CHUNK = 10
_MULTICALL_DEADLINE_SECONDS = 30.0
_MAX_QUEUE_LOWEST_PRIORITY = 32
_MAX_STAKING_MODULES = 64
_ETH_PER_VALIDATOR_WEI = 32 * 10**18
_ETH_PER_VALIDATOR_GWEI = 32 * 10**9

_NON_REVERT_RPC_PHRASES: tuple[str, ...] = (
    "rate limit",
    "too many requests",
    "429",
    "header not found",
    "block not found",
    "unknown block",
    "missing trie node",
    "pruned",
    "historical state",
    "timeout",
    "timed out",
    "out of gas",
    "gas required exceeds allowance",
    "insufficient funds",
    "connection",
    "gateway",
    "temporarily unavailable",
    "upstream",
    "capacity",
    "service unavailable",
)

_BLOCK_UNAVAILABLE_PHRASES: tuple[str, ...] = (
    "header not found",
    "block not found",
    "unknown block",
    "missing trie node",
    "pruned",
    "historical state",
)


class _NonRetryableValidationError(ValueError):
    """Domain/input validation error that must never trigger RPC failover."""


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


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _NonRetryableValidationError(f"{name} must be an integer, got {type(value).__name__}")
    if value < 0 or value > UINT256_MAX:
        raise _NonRetryableValidationError(f"{name} must be between 0 and UINT256_MAX, got {value}")
    return value


def _validate_bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _NonRetryableValidationError(f"{name} must be an integer, got {type(value).__name__}")
    if value < minimum or value > maximum:
        raise _NonRetryableValidationError(
            f"{name} must be between {minimum} and {maximum}, got {value}"
        )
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
            f"{active_to_eject} unbonded key(s) queued for ejection — top up bond immediately."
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


def _is_block_state_unavailable(exc: Exception) -> bool:
    """Return True if *exc* indicates a lagging/pruned RPC does not have the requested block."""
    msg = str(exc).lower()
    return any(phrase in msg for phrase in _BLOCK_UNAVAILABLE_PHRASES)


def _is_contract_revert(exc: Exception) -> bool:
    """Return True if *exc* represents a real on-chain EVM revert rather than an RPC fault.

    Specifically excludes ``BadFunctionCallOutput`` (unsynced node returning ``0x``),
    rate limits, pruned/missing block errors, and gas/balance RPC errors so failover
    recovers cleanly instead of swallowing RPC failures.
    """
    if isinstance(exc, ContractLogicError):
        data = getattr(exc, "data", None)
        if isinstance(data, str) and data.startswith(("0x", "0X")) and len(data) >= 10:
            return True
        if exc.__class__.__name__ in ("ContractCustomError", "ContractPanicError"):
            return True
        msg = str(exc).lower()
        if any(phrase in msg for phrase in _NON_REVERT_RPC_PHRASES):
            return False
        if "execution reverted" in msg or "revert" in msg or "invalid opcode" in msg:
            return True
        return False

    if isinstance(exc, Web3RPCError) or (
        isinstance(exc, ValueError) and exc.args and isinstance(exc.args[0], dict)
    ):
        rpc_err = exc.args[0] if exc.args and isinstance(exc.args[0], dict) else {}
        code = rpc_err.get("code")
        data = rpc_err.get("data")
        msg = str(rpc_err.get("message", exc)).lower()
        if any(phrase in msg for phrase in _NON_REVERT_RPC_PHRASES):
            return False
        if code == 3:
            return True
        if code == -32015:
            if (
                "vm execution error" in msg
                or "revert" in msg
                or (isinstance(data, str) and data.startswith(("0x", "0X")) and len(data) >= 10)
            ):
                return True
        if "execution reverted" in msg or "vm execution error" in msg:
            return True
        return False

    return False


def _multicall_chunked(
    w3: Web3,
    calls: list[tuple[str, bytes]],
    chunk_size: int = 100,
    block_identifier: int | str = "latest",
    deadline_seconds: float = _MULTICALL_DEADLINE_SECONDS,
) -> list[tuple[bool, bytes]]:
    """Execute Multicall3 aggregate3 in chunks with adaptive halving and a wall-clock deadline."""
    if not calls:
        return []
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size < 1:
        raise _NonRetryableValidationError(
            f"chunk_size must be a positive integer, got {chunk_size!r}"
        )

    mc = w3.eth.contract(
        address=Web3.to_checksum_address(MULTICALL3_ADDRESS),
        abi=MULTICALL3_ABI,
    )

    results: list[tuple[bool, bytes]] = []
    offset = 0
    current_chunk = chunk_size
    deadline = time.monotonic() + deadline_seconds

    while offset < len(calls):
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"Multicall3 exceeded {deadline_seconds:.1f}s deadline "
                f"after {offset}/{len(calls)} calls."
            )
        batch = calls[offset : offset + current_chunk]
        payload = [
            (Web3.to_checksum_address(target), True, bytes(calldata)) for target, calldata in batch
        ]
        try:
            raw_results = mc.functions.aggregate3(payload).call(
                block_identifier=cast(Any, block_identifier)
            )
            if len(raw_results) != len(batch):
                raise RuntimeError(
                    f"Multicall3 returned {len(raw_results)} entries for {len(batch)} calls"
                )
            results.extend((bool(ok), bytes(ret)) for ok, ret in raw_results)
            offset += len(batch)
        except Exception as exc:
            if _is_contract_revert(exc):
                raise
            if (
                current_chunk > _MIN_MULTICALL_CHUNK
                and len(batch) > _MIN_MULTICALL_CHUNK
                and time.monotonic() < deadline
            ):
                next_chunk = max(_MIN_MULTICALL_CHUNK, current_chunk // 2)
                logger.warning(
                    "Multicall3 chunk of %d failed (%s); retrying with chunk_size=%d",
                    len(batch),
                    sanitize_external_text(exc),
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
            env_rpc = os.environ.get("ETH_RPC_URL", "").strip()
            if env_rpc:
                # Never silently append Mainnet DEFAULT_RPCS when an explicit ETH_RPC_URL
                # (e.g., Hoodi testnet or local fork) is configured.
                resolved_rpcs = _dedupe_urls([env_rpc])
            else:
                resolved_rpcs = _dedupe_urls(list(DEFAULT_RPCS))

        if not resolved_rpcs:
            raise _NonRetryableValidationError("At least one Ethereum RPC URL must be configured.")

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
        self._expected_chain_id: int | None = None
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

    def _bind_contracts(self, w3: Web3, addresses: dict[str, str] | None = None) -> dict[str, Any]:
        addr_map = addresses if addresses is not None else self._addresses
        contracts: dict[str, Any] = {
            "csm": w3.eth.contract(address=Web3.to_checksum_address(addr_map["csm"]), abi=CSM_ABI),
            "accounting": w3.eth.contract(
                address=Web3.to_checksum_address(addr_map["accounting"]),
                abi=ACCOUNTING_ABI,
            ),
            "fee_distributor": w3.eth.contract(
                address=Web3.to_checksum_address(addr_map["fee_distributor"]),
                abi=FEE_DISTRIBUTOR_ABI,
            ),
            "steth": w3.eth.contract(
                address=Web3.to_checksum_address(addr_map["steth"]), abi=STETH_ABI
            ),
        }
        params_addr = addr_map.get("parameters_registry")
        if params_addr and not _is_zero_address(params_addr):
            contracts["parameters_registry"] = w3.eth.contract(
                address=Web3.to_checksum_address(params_addr),
                abi=PARAMETERS_REGISTRY_ABI,
            )
        return contracts

    def _connect_snapshot(self, exclude: set[str] | None = None) -> tuple[Web3, str, int]:
        with self._lock:
            if (
                self._w3 is not None
                and self._active_rpc is not None
                and self._chain_id is not None
                and (not exclude or self._active_rpc not in exclude)
            ):
                return self._w3, self._active_rpc, self._chain_id

            last_err: Exception | None = None
            for url in self._rpc_urls:
                if exclude and url in exclude:
                    continue
                try:
                    w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": self._timeout}))
                    _ = w3.eth.block_number
                    detected_chain_id = int(w3.eth.chain_id)
                    if (
                        self._expected_chain_id is not None
                        and detected_chain_id != self._expected_chain_id
                    ):
                        raise ConnectionError(
                            f"RPC {redact_url(url)} returned chain_id={detected_chain_id}, "
                            f"expected {self._expected_chain_id}; refusing cross-chain failover."
                        )
                    if self._expected_chain_id is None:
                        self._expected_chain_id = detected_chain_id
                    if self._active_rpc != url:
                        # Clear cached contract addresses whenever switching RPC endpoints.
                        self._addresses = {}
                        self._contracts = {}
                    self._chain_id = detected_chain_id
                    self._w3 = w3
                    self._active_rpc = url
                    return w3, url, detected_chain_id
                except Exception as exc:
                    last_err = exc
                    logger.warning(
                        "RPC endpoint %s failed to connect: %s",
                        redact_url(url),
                        sanitize_external_text(exc),
                    )

            raise ConnectionError(
                "Failed to connect to any Ethereum RPC endpoint. "
                f"Last error: {sanitize_external_text(last_err)}"
            )

    def _connect(self, exclude: set[str] | None = None) -> Web3:
        w3, _url, _cid = self._connect_snapshot(exclude=exclude)
        return w3

    def _ensure_contracts_snapshot(
        self,
        exclude: set[str] | None = None,
    ) -> tuple[Web3, dict[str, Any], str, int, dict[str, str]]:
        with self._lock:
            w3, active_rpc, chain_id = self._connect_snapshot(exclude=exclude)
            if self._contracts and self._addresses:
                return w3, dict(self._contracts), active_rpc, chain_id, dict(self._addresses)
            if self._addresses:
                self._contracts = self._bind_contracts(w3, self._addresses)
                return w3, dict(self._contracts), active_rpc, chain_id, dict(self._addresses)

            block_num = int(w3.eth.block_number)
            csm_addr = Web3.to_checksum_address(self.csm_address)
            csm = w3.eth.contract(address=csm_addr, abi=CSM_ABI)
            init_calls: list[tuple[str, bytes]] = [
                (csm_addr, encode_contract_call(csm, "ACCOUNTING", [])),
                (csm_addr, encode_contract_call(csm, "FEE_DISTRIBUTOR", [])),
                (csm_addr, encode_contract_call(csm, "PARAMETERS_REGISTRY", [])),
                (csm_addr, encode_contract_call(csm, "EXIT_PENALTIES", [])),
                (csm_addr, encode_contract_call(csm, "STETH", [])),
            ]
            init_res = _multicall_chunked(
                w3, init_calls, chunk_size=len(init_calls), block_identifier=block_num
            )
            for idx_req, label_req in (
                (0, "ACCOUNTING"),
                (1, "FEE_DISTRIBUTOR"),
                (2, "PARAMETERS_REGISTRY"),
                (4, "STETH"),
            ):
                if not init_res[idx_req][0] or not init_res[idx_req][1]:
                    raise RuntimeError(f"CSModule.{label_req}() failed during contract discovery")

            accounting_addr = Web3.to_checksum_address(abi_decode(["address"], init_res[0][1])[0])
            fee_dist_addr = Web3.to_checksum_address(abi_decode(["address"], init_res[1][1])[0])
            params_addr = Web3.to_checksum_address(abi_decode(["address"], init_res[2][1])[0])
            exit_penalties_addr = (
                Web3.to_checksum_address(abi_decode(["address"], init_res[3][1])[0])
                if init_res[3][0] and init_res[3][1]
                else Web3.to_checksum_address(ZERO_ADDRESS)
            )
            steth_addr = Web3.to_checksum_address(abi_decode(["address"], init_res[4][1])[0])

            addresses = {
                "csm": self.csm_address,
                "accounting": accounting_addr,
                "fee_distributor": fee_dist_addr,
                "parameters_registry": params_addr,
                "exit_penalties": exit_penalties_addr,
                "steth": steth_addr,
            }
            contracts = self._bind_contracts(w3, addresses)
            self._addresses = addresses
            self._contracts = contracts
            return w3, dict(contracts), active_rpc, chain_id, dict(addresses)

    def _ensure_contracts(self) -> tuple[Web3, dict[str, Any]]:
        w3, contracts, _rpc, _cid, _addrs = self._ensure_contracts_snapshot()
        return w3, contracts

    def _failover_from(self, failed_rpc: str | None, excluded: set[str], exc: Exception) -> None:
        with self._lock:
            target_rpc = failed_rpc or self._active_rpc
            if not target_rpc:
                raise exc
            excluded.add(target_rpc)
            remaining = [u for u in self._rpc_urls if u not in excluded]
            if not remaining:
                raise exc
            logger.warning(
                "RPC call failed on %s (%s); failing over to next RPC endpoint.",
                redact_url(target_rpc),
                sanitize_external_text(exc),
            )
            # Only reset shared connection if another thread has not already switched away.
            if self._active_rpc == target_rpc:
                self._w3 = None
                self._active_rpc = None
                self._contracts = {}
                self._addresses = {}
                self._connect_snapshot(exclude=excluded)

    def _call_w3_with_failover(self, fn: Callable[[Web3, str, int], _T]) -> _T:
        excluded: set[str] = set()
        while True:
            used_rpc: str | None = None
            try:
                w3, used_rpc, chain_id = self._connect_snapshot(exclude=excluded)
                return fn(w3, used_rpc, chain_id)
            except Exception as exc:
                if _is_contract_revert(exc) or isinstance(exc, _NonRetryableValidationError):
                    raise
                if (
                    isinstance(exc, ValueError)
                    and not isinstance(exc, (json.JSONDecodeError, Web3ValueError))
                    and not (exc.args and isinstance(exc.args[0], dict))
                ):
                    raise
                self._failover_from(used_rpc, excluded, exc)

    def _call_with_failover(self, fn: Callable[[Web3, dict[str, Any]], _T]) -> _T:
        excluded: set[str] = set()
        while True:
            used_rpc: str | None = None
            try:
                with self._lock:
                    _w3_pre, used_rpc, _cid_pre = self._connect_snapshot(exclude=excluded)
                w3, contracts, used_rpc, _chain_id, _addrs = self._ensure_contracts_snapshot(
                    exclude=excluded
                )
                return fn(w3, contracts)
            except Exception as exc:
                if _is_contract_revert(exc) or isinstance(exc, _NonRetryableValidationError):
                    raise
                if (
                    isinstance(exc, ValueError)
                    and not isinstance(exc, (json.JSONDecodeError, Web3ValueError))
                    and not (exc.args and isinstance(exc.args[0], dict))
                ):
                    raise
                self._failover_from(used_rpc, excluded, exc)

    def _fetch_staking_modules(
        self,
        w3: Web3,
        staking_router_addr: str,
        block_identifier: int | str,
    ) -> list[tuple[Any, ...]]:
        """Query StakingRouter.getStakingModules() using v4 15-field ABI with v2/v3 fallback."""
        sr_v4 = w3.eth.contract(
            address=Web3.to_checksum_address(staking_router_addr),
            abi=STAKING_ROUTER_ABI,
        )
        try:
            raw_modules = list(
                sr_v4.functions.getStakingModules().call(
                    block_identifier=cast(Any, block_identifier)
                )
            )
        except Exception as exc:
            if _is_contract_revert(exc) or _is_block_state_unavailable(exc):
                raise
            # Older StakingRouter v2/v3 returns 13-field tuples instead of 15-field v4 tuples.
            sr_legacy = w3.eth.contract(
                address=Web3.to_checksum_address(staking_router_addr),
                abi=STAKING_ROUTER_LEGACY_ABI,
            )
            raw_modules = list(
                sr_legacy.functions.getStakingModules().call(
                    block_identifier=cast(Any, block_identifier)
                )
            )

        if len(raw_modules) > _MAX_STAKING_MODULES:
            raise _NonRetryableValidationError(
                f"StakingRouter returned {len(raw_modules)} modules, "
                f"exceeding safety cap {_MAX_STAKING_MODULES}."
            )
        return raw_modules

    def verify_pinned_targets(self, *, require_accounting: bool = False) -> dict[str, Any]:
        """Verify CSModule (and CSAccounting) against the hard-pinned LidoLocator at one block.

        Checks the official ``LidoLocator -> StakingRouter -> getStakingModules()`` chain
        BEFORE issuing any call to the target module address, failing closed if the target
        is not a registered StakingRouter module or the chain has no pinned locator.
        """

        def _verify(w3: Web3, _active_rpc: str, chain_id: int) -> dict[str, Any]:
            locator_addr = resolve_pinned_lido_locator(chain_id)
            block_number = int(w3.eth.block_number)

            locator = w3.eth.contract(
                address=Web3.to_checksum_address(locator_addr),
                abi=LIDO_LOCATOR_ABI,
            )
            sr_addr = Web3.to_checksum_address(
                locator.functions.stakingRouter().call(block_identifier=block_number)
            )
            raw_modules = self._fetch_staking_modules(w3, sr_addr, block_number)

            target_lower = self.csm_address.lower()
            matched_id: int | None = None
            matched_name: str | None = None
            for raw in raw_modules:
                mod_addr = Web3.to_checksum_address(raw[1])
                if mod_addr.lower() == target_lower:
                    matched_id = int(raw[0])
                    matched_name = sanitize_external_text(raw[6], max_len=80, strict_label=True)
                    break

            if matched_id is None:
                raise _NonRetryableValidationError(
                    f"Target contract {self.csm_address} is NOT a registered StakingRouter module "
                    f"under pinned LidoLocator {locator_addr} (chain_id={chain_id}, "
                    f"staking_router={sr_addr}, block={block_number}). "
                    "Refusing to prepare transaction."
                )

            csm = w3.eth.contract(address=Web3.to_checksum_address(self.csm_address), abi=CSM_ABI)
            accounting_addr = Web3.to_checksum_address(
                csm.functions.ACCOUNTING().call(block_identifier=block_number)
            )
            if require_accounting and _is_zero_address(accounting_addr):
                raise _NonRetryableValidationError(
                    f"Pinned CSModule {self.csm_address} returned zero ACCOUNTING() address "
                    f"at block {block_number}."
                )
            steth_addr = Web3.to_checksum_address(
                csm.functions.STETH().call(block_identifier=block_number)
            )

            return {
                "chain_id": chain_id,
                "block_number": block_number,
                "lido_locator": locator_addr,
                "staking_router": sr_addr,
                "staking_module_id": matched_id,
                "staking_module_name": matched_name,
                "csm_address": self.csm_address,
                "accounting_address": accounting_addr,
                "steth_address": steth_addr,
            }

        return self._call_w3_with_failover(_verify)

    def get_custom_rewards_claimer(
        self,
        node_operator_id: int,
        *,
        block_identifier: int | None = None,
    ) -> str | None:
        """Return the custom rewards claimer address for *node_operator_id*, or None if unset."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")

        def _fetch(_w3: Web3, contracts: dict[str, Any]) -> str | None:
            acc = contracts["accounting"]
            blk: int | str = block_identifier if block_identifier is not None else "latest"
            try:
                claimer = Web3.to_checksum_address(
                    acc.functions.getCustomRewardsClaimer(op_id).call(block_identifier=blk)
                )
            except Exception as exc:
                if _is_contract_revert(exc):
                    return None
                if block_identifier is not None and _is_block_state_unavailable(exc):
                    try:
                        claimer = Web3.to_checksum_address(
                            acc.functions.getCustomRewardsClaimer(op_id).call(
                                block_identifier="latest"
                            )
                        )
                    except Exception as latest_exc:
                        if _is_contract_revert(latest_exc):
                            return None
                        raise
                else:
                    raise
            return None if _is_zero_address(claimer) else claimer

        return self._call_with_failover(_fetch)

    def round_trip_steth_shares_wei(
        self,
        steth_wei: int,
        *,
        block_identifier: int | None = None,
    ) -> int:
        """Compute ``stETH.getPooledEthByShares(stETH.getSharesByPooledEth(steth_wei))``."""
        wei_val = _validate_non_negative_int(steth_wei, "steth_wei")
        if wei_val == 0:
            return 0

        def _fetch(_w3: Web3, contracts: dict[str, Any]) -> int:
            steth = contracts["steth"]
            blk: int | str = block_identifier if block_identifier is not None else "latest"
            try:
                shares = int(
                    steth.functions.getSharesByPooledEth(wei_val).call(block_identifier=blk)
                )
                return self._shares_to_wei(steth, shares, block_identifier=blk)
            except Exception as exc:
                if block_identifier is not None and _is_block_state_unavailable(exc):
                    shares = int(
                        steth.functions.getSharesByPooledEth(wei_val).call(
                            block_identifier="latest"
                        )
                    )
                    return self._shares_to_wei(steth, shares, block_identifier="latest")
                raise

        return self._call_with_failover(_fetch)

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
            params_reg = contracts.get("parameters_registry")

            block_number = int(w3.eth.block_number)
            csm_addr = self._addresses["csm"]
            acc_addr = self._addresses["accounting"]
            fd_addr = self._addresses["fee_distributor"]
            steth_addr = self._addresses["steth"]
            params_addr = self._addresses.get("parameters_registry")

            # Batch 1: atomic module, accounting, fee distributor, priority & top-up queue reads.
            batch1: list[tuple[str, bytes]] = [
                (csm_addr, encode_contract_call(csm, "getType", [])),
                (csm_addr, encode_contract_call(csm, "getInitializedVersion", [])),
                (csm_addr, encode_contract_call(csm, "getNodeOperatorsCount", [])),
                (csm_addr, encode_contract_call(csm, "getActiveNodeOperatorsCount", [])),
                (csm_addr, encode_contract_call(csm, "getStakingModuleSummary", [])),
                (acc_addr, encode_contract_call(acc, "totalBondShares", [])),
                (fd_addr, encode_contract_call(fd, "treeRoot", [])),
                (fd_addr, encode_contract_call(fd, "treeCid", [])),
                (fd_addr, encode_contract_call(fd, "totalClaimableShares", [])),
                (fd_addr, encode_contract_call(fd, "pendingSharesToDistribute", [])),
                (csm_addr, encode_contract_call(csm, "QUEUE_LOWEST_PRIORITY", [])),
                (csm_addr, encode_contract_call(csm, "getTopUpQueue", [])),
            ]
            if params_reg is not None and params_addr and not _is_zero_address(params_addr):
                batch1.append(
                    (params_addr, encode_contract_call(params_reg, "QUEUE_LOWEST_PRIORITY", []))
                )

            res1 = _multicall_chunked(
                w3, batch1, chunk_size=len(batch1), block_identifier=block_number
            )
            for idx_req, label_req in (
                (0, "getType"),
                (1, "getInitializedVersion"),
                (2, "getNodeOperatorsCount"),
                (3, "getActiveNodeOperatorsCount"),
                (4, "getStakingModuleSummary"),
                (5, "totalBondShares"),
                (6, "treeRoot"),
                (7, "treeCid"),
                (8, "totalClaimableShares"),
                (9, "pendingSharesToDistribute"),
            ):
                if not res1[idx_req][0] or not res1[idx_req][1]:
                    raise RuntimeError(f"{label_req}() failed in Multicall3 summary")

            raw_type = abi_decode(["bytes32"], res1[0][1])[0]
            module_type = bytes(raw_type).rstrip(b"\x00").decode("utf-8", errors="replace")
            module_type = sanitize_external_text(module_type, max_len=64, strict_label=True)

            initialized_version = int(abi_decode(["uint64"], res1[1][1])[0])
            node_operators_count = int(abi_decode(["uint256"], res1[2][1])[0])
            active_node_operators_count = int(abi_decode(["uint256"], res1[3][1])[0])
            total_exited, total_deposited, depositable = (
                int(v) for v in abi_decode(["uint256", "uint256", "uint256"], res1[4][1])
            )
            total_bond_shares = int(abi_decode(["uint256"], res1[5][1])[0])
            tree_root = _format_bytes32_hex(abi_decode(["bytes32"], res1[6][1])[0])
            raw_tree_cid = str(abi_decode(["string"], res1[7][1])[0]).strip()
            if raw_tree_cid:
                try:
                    tree_cid = validate_cid(raw_tree_cid)
                except ValueError:
                    tree_cid = sanitize_external_text(raw_tree_cid, max_len=128, strict_label=True)
            else:
                tree_cid = ""
            total_claimable_shares = int(abi_decode(["uint256"], res1[8][1])[0])
            pending_shares = int(abi_decode(["uint256"], res1[9][1])[0])

            # Prefer ParametersRegistry.QUEUE_LOWEST_PRIORITY() (CSM v3 -> 5), else CSModule, else 4
            if len(res1) > 12 and res1[12][0] and res1[12][1]:
                lowest_priority = int(abi_decode(["uint256"], res1[12][1])[0])
            elif res1[10][0] and res1[10][1]:
                lowest_priority = int(abi_decode(["uint256"], res1[10][1])[0])
            else:
                lowest_priority = 4

            if lowest_priority < 0 or lowest_priority > _MAX_QUEUE_LOWEST_PRIORITY:
                raise _NonRetryableValidationError(
                    f"QUEUE_LOWEST_PRIORITY returned out-of-bounds value {lowest_priority} "
                    f"(allowed 0..{_MAX_QUEUE_LOWEST_PRIORITY})."
                )

            top_up_queue: dict[str, Any] | None = None
            if res1[11][0] and res1[11][1]:
                tuq_enabled, tuq_limit, tuq_length, tuq_head = abi_decode(
                    ["bool", "uint256", "uint256", "uint256"], res1[11][1]
                )
                tuq_limit_i, tuq_length_i = int(tuq_limit), int(tuq_length)
                top_up_queue = {
                    "enabled": bool(tuq_enabled),
                    "limit": tuq_limit_i,
                    "length": tuq_length_i,
                    "head": int(tuq_head),
                    "capacity": max(0, tuq_limit_i - tuq_length_i) if tuq_enabled else 0,
                }

            # Batch 2: stETH share->wei conversions + all depositQueuePointers(0..lowest_priority).
            batch2: list[tuple[str, bytes]] = [
                (
                    steth_addr,
                    encode_contract_call(steth, "getPooledEthByShares", [total_bond_shares]),
                ),
                (
                    steth_addr,
                    encode_contract_call(steth, "getPooledEthByShares", [total_claimable_shares]),
                ),
                (steth_addr, encode_contract_call(steth, "getPooledEthByShares", [pending_shares])),
            ]
            for priority in range(lowest_priority + 1):
                batch2.append(
                    (csm_addr, encode_contract_call(csm, "depositQueuePointers", [priority]))
                )
            res2 = _multicall_chunked(
                w3, batch2, chunk_size=len(batch2), block_identifier=block_number
            )

            total_bond_wei = (
                int(abi_decode(["uint256"], res2[0][1])[0])
                if total_bond_shares > 0 and res2[0][0] and res2[0][1]
                else 0
            )
            total_claimable_wei = (
                int(abi_decode(["uint256"], res2[1][1])[0])
                if total_claimable_shares > 0 and res2[1][0] and res2[1][1]
                else 0
            )
            pending_wei = (
                int(abi_decode(["uint256"], res2[2][1])[0])
                if pending_shares > 0 and res2[2][0] and res2[2][1]
                else 0
            )

            deposit_queues: list[dict[str, int]] = []
            for priority in range(lowest_priority + 1):
                ok_q, ret_q = res2[3 + priority]
                if not ok_q or not ret_q:
                    break
                head_i, tail_i = (int(v) for v in abi_decode(["uint128", "uint128"], ret_q))
                span = max(0, tail_i - head_i)
                deposit_queues.append(
                    {
                        "priority": priority,
                        "head": head_i,
                        "tail": tail_i,
                        "queued_batches": span,
                        "pointer_span": span,
                    }
                )

            summary: dict[str, Any] = {
                "module": self._module_id(),
                "chain_id": self._get_chain_id(w3),
                "block_number": block_number,
                "rpc_endpoint": redact_url(self._active_rpc),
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
            if top_up_queue is not None:
                summary["top_up_queue"] = top_up_queue
            return summary

        return self._call_with_failover(_fetch)

    def get_node_operator_health(
        self,
        node_operator_id: int,
        *,
        block_identifier: int | None = None,
    ) -> dict[str, Any]:
        """Fetch atomic on-chain health, bond, keys, and lock state for a node operator."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")

        def _fetch(w3: Web3, contracts: dict[str, Any]) -> dict[str, Any]:
            csm = contracts["csm"]
            acc = contracts["accounting"]
            fd = contracts["fee_distributor"]
            steth = contracts["steth"]

            block_number = (
                block_identifier if block_identifier is not None else int(w3.eth.block_number)
            )
            total_ops = int(
                csm.functions.getNodeOperatorsCount().call(block_identifier=block_number)
            )
            if op_id >= total_ops:
                raise _NonRetryableValidationError(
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

                # Core Accounting / CSModule / FeeDistributor subcalls [0..6, 9] MUST succeed;
                # never coerce failed core reads to 0 (which could falsely report HEALTHY).
                core_names = {
                    0: "getNodeOperator",
                    1: "getBondSummary",
                    2: "getClaimableBondShares",
                    3: "getUnbondedKeysCount",
                    4: "getUnbondedKeysCountToEject",
                    5: "getBondCurveId",
                    6: "getLockedBondInfo",
                    9: "distributedShares",
                }
                for idx_core, fn_label in core_names.items():
                    ok_c, ret_c = mc_results[idx_core]
                    if not ok_c or not ret_c:
                        raise RuntimeError(f"{fn_label}({op_id}) failed in Multicall3")

                no_data = parse_node_operator_tuple(
                    abi_decode(NODE_OPERATOR_ABI_TYPES, mc_results[0][1])
                )
                current_bond_wei, required_bond_wei = (
                    int(v) for v in abi_decode(["uint256", "uint256"], mc_results[1][1])
                )
                claimable_bond_shares = int(abi_decode(["uint256"], mc_results[2][1])[0])
                unbonded_keys = int(abi_decode(["uint256"], mc_results[3][1])[0])
                unbonded_to_eject = int(abi_decode(["uint256"], mc_results[4][1])[0])
                curve_id = int(abi_decode(["uint256"], mc_results[5][1])[0])
                locked_bond_wei, locked_until = (
                    int(v) for v in abi_decode(["uint128", "uint128"], mc_results[6][1])
                )

                # Only optional CSM v3 subcalls [7, 8] fall back gracefully for legacy v2 modules.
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

                distributed_shares = int(abi_decode(["uint256"], mc_results[9][1])[0])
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
        limit_val = _validate_bounded_int(limit, "limit", 1, 200)
        start = _validate_non_negative_int(start_id, "start_id")
        scan_limit = _validate_bounded_int(max_scan, "max_scan", 1, 500)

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
                        (acc_addr, encode_contract_call(acc, "getNodeOperatorBondInfo", [op_id])),
                    ]
                )

            mc_results = _multicall_chunked(
                w3, calls, chunk_size=140, block_identifier=block_number
            )

            counts = {"ACTION_REQUIRED": 0, "WARNING": 0, "HEALTHY": 0}
            failed_operator_ids: list[int] = []
            at_risk: list[dict[str, Any]] = []

            for idx, op_id in enumerate(op_ids):
                slice_res = mc_results[idx * 7 : (idx + 1) * 7]
                ok0, ret0 = slice_res[0]
                ok1, ret1 = slice_res[1]
                ok2, ret2 = slice_res[2]
                ok3, ret3 = slice_res[3]
                ok4, ret4 = slice_res[4]
                ok5, ret5 = slice_res[5]
                ok6, ret6 = slice_res[6]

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
                    if ok6 and ret6:
                        bond_debt_wei = int(abi_decode(["uint256"] * 5, ret6)[3])
                    else:
                        bond_debt_wei = 0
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
                        "bond_debt_wei": bond_debt_wei,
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
                            "bond_debt_eth": wei_to_eth(bond_debt_wei),
                            "bond_debt_wei": str(bond_debt_wei),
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
                "at_risk_operators": at_risk[:limit_val],
            }

        return self._call_with_failover(_fetch)

    def get_unclaimed_rewards_proof(
        self,
        node_operator_id: int,
        *,
        block_identifier: int | None = None,
    ) -> dict[str, Any]:
        """Fetch IPFS Merkle proof, verify on-chain root, and compute net claimable rewards."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")

        def _fetch_onchain_base(w3: Web3, contracts: dict[str, Any]) -> dict[str, Any]:
            csm = contracts["csm"]
            acc = contracts["accounting"]
            fd = contracts["fee_distributor"]
            steth = contracts["steth"]

            block_number = (
                block_identifier if block_identifier is not None else int(w3.eth.block_number)
            )
            total_ops = int(
                csm.functions.getNodeOperatorsCount().call(block_identifier=block_number)
            )
            if op_id >= total_ops:
                raise _NonRetryableValidationError(
                    f"Node operator {op_id} out of range (total operators: {total_ops})"
                )

            tree_cid = str(fd.functions.treeCid().call(block_identifier=block_number)).strip()
            onchain_root = _format_bytes32_hex(
                fd.functions.treeRoot().call(block_identifier=block_number)
            )
            claimable_bond_shares = int(
                acc.functions.getClaimableBondShares(op_id).call(block_identifier=block_number)
            )
            distributed_shares = int(
                fd.functions.distributedShares(op_id).call(block_identifier=block_number)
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

            try:
                has_splits = bool(
                    acc.functions.hasSplits(op_id).call(block_identifier=block_number)
                )
            except Exception as exc:
                if _is_contract_revert(exc):
                    has_splits = False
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
                "distributed_shares": distributed_shares,
                "pending_shares_to_split": pending_shares_to_split,
                "has_splits": has_splits,
            }

        base = self._call_with_failover(_fetch_onchain_base)
        pinned_block: int = base["block_number"]
        tree_cid: str = base["tree_cid"]
        onchain_root: str = base["onchain_root"]
        claimable_bond_shares: int = base["claimable_bond_shares"]
        claimable_bond_wei: int = base["claimable_bond_wei"]
        distributed_shares: int = base["distributed_shares"]
        pending_shares_to_split: int = base["pending_shares_to_split"]
        has_splits: bool = base["has_splits"]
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

        if not tree_cid:
            warnings.append(
                "Fee distributor treeCid is empty; no rewards Merkle tree is published."
            )
        else:
            tree_cid = validate_cid(tree_cid)
            tree_data = fetch_merkle_tree_json(tree_cid, expected_root=onchain_root)
            proof_info = extract_oz_merkle_proof(tree_data, op_id, expected_root=onchain_root)
            root_verified_onchain = True
            found_in_tree = bool(proof_info["found"])
            locally_verified = bool(proof_info["locally_verified"])
            cum_shares = int(proof_info["cumulative_fee_shares"])
            proof = list(proof_info["proof"])

            if found_in_tree and len(proof) == 0:
                single_leaf_unsupported_onchain = True
                unclaimed_shares = max(0, cum_shares - distributed_shares)

                if unclaimed_shares > 0:

                    def _convert_single_leaf(_w3: Web3, contracts: dict[str, Any]) -> int:
                        try:
                            return self._shares_to_wei(
                                contracts["steth"], unclaimed_shares, block_identifier=pinned_block
                            )
                        except Exception as exc:
                            if _is_block_state_unavailable(exc):
                                return self._shares_to_wei(
                                    contracts["steth"], unclaimed_shares, block_identifier="latest"
                                )
                            raise

                    unclaimed_wei = self._call_with_failover(_convert_single_leaf)

                warnings.append(
                    "Single-leaf Merkle tree has an empty proof; CSFeeDistributor "
                    "requires a non-empty proof on-chain, so unclaimed rewards cannot "
                    "be pulled until the tree has >= 2 leaves."
                )
            elif found_in_tree and len(proof) > 0:
                proof_bytes = [
                    bytes.fromhex(p[2:] if p.startswith(("0x", "0X")) else p) for p in proof
                ]

                def _fetch_claimable(_w3: Web3, contracts: dict[str, Any]) -> tuple[int, int, int]:
                    acc = contracts["accounting"]
                    fd = contracts["fee_distributor"]
                    steth = contracts["steth"]
                    blk: int | str = pinned_block
                    try:
                        fees_to_distribute = int(
                            fd.functions.getFeesToDistribute(op_id, cum_shares, proof_bytes).call(
                                block_identifier=blk
                            )
                        )
                        claimable_combined = int(
                            acc.functions.getClaimableRewardsAndBondShares(
                                op_id, cum_shares, proof_bytes
                            ).call(block_identifier=blk)
                        )
                        fees_wei = self._shares_to_wei(
                            steth, fees_to_distribute, block_identifier=blk
                        )
                        return fees_to_distribute, claimable_combined, fees_wei
                    except Exception as exc:
                        if not _is_block_state_unavailable(exc):
                            raise
                        # Fallback to latest only if on-chain root has not rotated.
                        latest_root = _format_bytes32_hex(
                            fd.functions.treeRoot().call(block_identifier="latest")
                        )
                        if latest_root.lower() != onchain_root.lower():
                            raise RuntimeError(
                                "FeeDistributor treeRoot changed during read; retry request."
                            ) from exc
                        fees_to_distribute = int(
                            fd.functions.getFeesToDistribute(op_id, cum_shares, proof_bytes).call(
                                block_identifier="latest"
                            )
                        )
                        claimable_combined = int(
                            acc.functions.getClaimableRewardsAndBondShares(
                                op_id, cum_shares, proof_bytes
                            ).call(block_identifier="latest")
                        )
                        fees_wei = self._shares_to_wei(
                            steth, fees_to_distribute, block_identifier="latest"
                        )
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

        # Exact Accounting._pullAndSplitFeeRewards math (Accounting.sol:478-504):
        # pendingSharesToSplit is the gross split base, NOT the deduction.
        distributable_now = 0 if single_leaf_unsupported_onchain else unclaimed_shares
        effective_pending_to_split = pending_shares_to_split + (
            distributable_now if has_splits else 0
        )
        splittable_shares = (
            min(net_claimable_shares, effective_pending_to_split) if has_splits else 0
        )
        fee_split_out_shares = 0
        if splittable_shares > 0:

            def _fetch_split_out(_w3: Web3, contracts: dict[str, Any]) -> int:
                acc = contracts["accounting"]
                try:
                    transfers = acc.functions.getFeeSplitTransfers(op_id, splittable_shares).call(
                        block_identifier=pinned_block
                    )
                except Exception as exc:
                    if _is_contract_revert(exc):
                        return 0
                    if _is_block_state_unavailable(exc):
                        transfers = acc.functions.getFeeSplitTransfers(
                            op_id, splittable_shares
                        ).call(block_identifier="latest")
                    else:
                        raise
                return sum(int(t[1]) for t in transfers)

            fee_split_out_shares = self._call_with_failover(_fetch_split_out)

        total_claimable_shares = max(0, net_claimable_shares - fee_split_out_shares)
        if fee_split_out_shares > 0:
            warnings.append(
                f"{fee_split_out_shares} share(s) will be transferred to configured "
                "FeeSplits recipients and are excluded from operator total_claimable_shares."
            )

        def _convert_total(_w3: Web3, contracts: dict[str, Any]) -> int:
            try:
                return self._shares_to_wei(
                    contracts["steth"], total_claimable_shares, block_identifier=pinned_block
                )
            except Exception as exc:
                if _is_block_state_unavailable(exc):
                    return self._shares_to_wei(
                        contracts["steth"], total_claimable_shares, block_identifier="latest"
                    )
                raise

        total_claimable_eth_wei = (
            self._call_with_failover(_convert_total) if total_claimable_shares > 0 else 0
        )

        result: dict[str, Any] = {
            "module": self._module_id(),
            "chain_id": chain_id,
            "block_number": pinned_block,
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
            "has_fee_splits": has_splits,
            "pending_shares_to_split": str(pending_shares_to_split),
            "fee_split_out_shares": str(fee_split_out_shares),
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

        Uses the pinned ``LidoLocator`` on Mainnet/Hoodi (or ``STETH.getLidoLocator()`` on
        custom devnets), reads Lido's buffered ETH vs. unfinalized Withdrawal Queue,
        inspects all ``StakingRouter`` v4 modules in exact 32-ETH stake equivalents,
        checks the ``0x02`` top-up queue, and optionally overlays operator-level state.
        """
        op_id: int | None = None
        if node_operator_id is not None:
            op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")

        def _fetch(w3: Web3, contracts: dict[str, Any]) -> dict[str, Any]:
            block_num = int(w3.eth.block_number)
            chain_id = self._get_chain_id(w3)
            steth = contracts["steth"]
            csm = contracts["csm"]
            csm_addr_lower = self.csm_address.lower()

            if (
                chain_id in PINNED_LIDO_LOCATORS
                or os.environ.get("LIDO_LOCATOR_ADDRESS", "").strip()
            ):
                locator_addr = resolve_pinned_lido_locator(chain_id)
            else:
                locator_addr = Web3.to_checksum_address(
                    steth.functions.getLidoLocator().call(block_identifier=block_num)
                )

            buffered_wei = int(steth.functions.getBufferedEther().call(block_identifier=block_num))
            depositable_wei = int(
                steth.functions.getDepositableEther().call(block_identifier=block_num)
            )

            locator = w3.eth.contract(
                address=Web3.to_checksum_address(locator_addr),
                abi=LIDO_LOCATOR_ABI,
            )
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
            raw_modules = self._fetch_staking_modules(w3, sr_addr, block_num)

            modules_list: list[dict[str, Any]] = []
            total_stake_32eth_equiv = 0
            for raw in raw_modules:
                mod_id = int(raw[0])
                mod_addr = Web3.to_checksum_address(raw[1])
                share_limit_bp = int(raw[4])
                status_code = int(raw[5])
                mod_name = sanitize_external_text(raw[6], max_len=80, strict_label=True)
                sr_exited = int(raw[9])
                wc_type = int(raw[13]) if len(raw) >= 14 else 1
                validators_balance_gwei = int(raw[14]) if len(raw) >= 15 else 0

                exited, deposited, mod_depositable = sr.functions.getStakingModuleSummary(
                    mod_id
                ).call(block_identifier=block_num)
                active_val = max(0, int(deposited) - max(int(exited), sr_exited))

                # Match SRLib.sol:807-820 32-ETH validator equivalents:
                # wcType == 2 (0x02 compounding): ceilDiv(getTotalModuleStake(), 32 ETH)
                # wcType == 1 (0x01 standard): deposited - max(moduleExited, srExited)
                if wc_type == 2:
                    mod_v2 = w3.eth.contract(address=mod_addr, abi=STAKING_MODULE_V2_ABI)
                    try:
                        total_stake_wei = int(
                            mod_v2.functions.getTotalModuleStake().call(block_identifier=block_num)
                        )
                        stake_32eth_equiv = (
                            (total_stake_wei + _ETH_PER_VALIDATOR_WEI - 1) // _ETH_PER_VALIDATOR_WEI
                            if total_stake_wei > 0
                            else 0
                        )
                    except Exception as exc:
                        if not _is_contract_revert(exc):
                            raise
                        if validators_balance_gwei > 0:
                            total_stake_wei = validators_balance_gwei * 10**9
                            stake_32eth_equiv = (
                                validators_balance_gwei + _ETH_PER_VALIDATOR_GWEI - 1
                            ) // _ETH_PER_VALIDATOR_GWEI
                        else:
                            stake_32eth_equiv = active_val
                            total_stake_wei = active_val * _ETH_PER_VALIDATOR_WEI
                else:
                    stake_32eth_equiv = active_val
                    total_stake_wei = active_val * _ETH_PER_VALIDATOR_WEI

                total_stake_32eth_equiv += stake_32eth_equiv
                modules_list.append(
                    {
                        "id": mod_id,
                        "name": mod_name,
                        "address": mod_addr,
                        "status": STAKING_MODULE_STATUS.get(status_code, f"UNKNOWN({status_code})"),
                        "withdrawal_credentials_type": wc_type,
                        "stake_share_limit_pct": round(share_limit_bp / 100.0, 2),
                        "active_validators": active_val,
                        "stake_32eth_equiv": stake_32eth_equiv,
                        "total_stake_eth": wei_to_eth(total_stake_wei),
                        "depositable_validators": int(mod_depositable),
                        "is_target_module": mod_addr.lower() == csm_addr_lower,
                    }
                )

            top_up_queue: dict[str, Any] | None = None
            try:
                tuq_enabled, tuq_limit, tuq_length, tuq_head = csm.functions.getTopUpQueue().call(
                    block_identifier=block_num
                )
                tuq_limit_i, tuq_length_i = int(tuq_limit), int(tuq_length)
                top_up_queue = {
                    "enabled": bool(tuq_enabled),
                    "limit": tuq_limit_i,
                    "length": tuq_length_i,
                    "head": int(tuq_head),
                    "capacity": max(0, tuq_limit_i - tuq_length_i) if tuq_enabled else 0,
                }
            except Exception as exc:
                if not _is_contract_revert(exc):
                    raise

            target_mod: dict[str, Any] | None = None
            for m in modules_list:
                share_pct = (
                    round((m["stake_32eth_equiv"] / total_stake_32eth_equiv) * 100.0, 4)
                    if total_stake_32eth_equiv > 0
                    else 0.0
                )
                m["active_share_pct"] = share_pct
                if m["is_target_module"]:
                    if top_up_queue is not None:
                        m["top_up_queue"] = top_up_queue
                    target_mod = m

            return {
                "chain_id": chain_id,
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
            try:
                health = self.get_node_operator_health(op_id, block_identifier=data["block_number"])
            except Exception as exc:
                if _is_block_state_unavailable(exc):
                    health = self.get_node_operator_health(op_id)
                else:
                    raise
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
            "chain_id": data["chain_id"],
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
            tuq = target_module.get("top_up_queue")
            if (
                isinstance(tuq, dict)
                and bool(tuq.get("enabled"))
                and int(tuq.get("length", 0)) >= int(tuq.get("limit", 0))
            ):
                codes.append("TOP_UP_QUEUE_FULL")
                reasons.append(
                    f"Target module '{target_module.get('name')}' top-up queue is full "
                    f"({tuq.get('length')}/{tuq.get('limit')}), "
                    "capping depositableValidatorsCount to 0 until queued top-ups drain."
                )
            else:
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
