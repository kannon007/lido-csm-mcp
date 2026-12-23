"""Read-only Ethereum RPC client and health analyzer for Lido CSM v3."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar, cast

from eth_abi import decode as abi_decode
from web3 import Web3
from web3.exceptions import BlockNotFound, ContractLogicError, Web3RPCError, Web3ValueError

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
    ModuleNetworkError,
    encode_contract_call,
    is_zero_address,
    normalize_module,
    parse_node_operator_tuple,
    resolve_csm_address,
    wei_to_eth,
)
from lido_csm_mcp.merkle import extract_oz_merkle_proof, fetch_merkle_tree_json, validate_cid
from lido_csm_mcp.operator_diagnostics import (
    assess_bond,
    claim_permissions,
    classify_operator_health,
    describe_account_roles,
)
from lido_csm_mcp.queue_diagnosis import at_share_limit, classify_deposit_queue_diagnosis
from lido_csm_mcp.security import (
    PINNED_LIDO_LOCATORS,
    TransactionRequestError,
    parse_configured_chain_id,
    redact_url,
    resolve_pinned_lido_locator,
    sanitize_external_text,
)

__all__ = ["CSMClient", "classify_operator_health", "classify_deposit_queue_diagnosis"]

logger = logging.getLogger("lido_csm_mcp")

_T = TypeVar("_T")
_MIN_MULTICALL_CHUNK = 10
_MULTICALL_DEADLINE_SECONDS = 30.0
_MAX_QUEUE_LOWEST_PRIORITY = 32
_MAX_STAKING_MODULES = 64
_ETH_PER_VALIDATOR_WEI = 32 * 10**18
_ETH_PER_VALIDATOR_GWEI = 32 * 10**9
_CONTRACT_CACHE_MAX_SIZE = 32


class SnapshotReorgError(RuntimeError):
    """Raised when a pinned snapshot block hash mismatches or becomes unavailable."""


@dataclass
class _BlockSnapshotGuard:
    """Enforces one (block_number, block_hash) across every endpoint in a portfolio run."""

    block_number: int
    block_hash: str
    verified_endpoints: dict[str, Web3] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def register_verified_endpoint(self, rpc_url: str, w3: Web3) -> None:
        with self._lock:
            self.verified_endpoints[rpc_url] = w3

    def ensure_endpoint_matches(self, w3: Web3, rpc_url: str) -> None:
        """Verify *rpc_url* serves the exact pinned block hash before any read on it."""
        with self._lock:
            if rpc_url in self.verified_endpoints:
                return
        try:
            block = w3.eth.get_block(self.block_number)
        except (ModuleNetworkError, TransactionRequestError):
            raise
        except Exception as exc:
            if _is_block_state_unavailable(exc):
                raise SnapshotReorgError(
                    f"Endpoint {redact_url(rpc_url)} does not have snapshot block "
                    f"{self.block_number}; refusing forked or pruned state."
                ) from exc
            raise
        if not block or block.get("hash") is None:
            raise SnapshotReorgError(
                f"Endpoint {redact_url(rpc_url)} returned missing header/hash for snapshot block "
                f"{self.block_number}."
            )
        actual_hash = Web3.to_hex(block["hash"])
        if actual_hash.lower() != self.block_hash.lower():
            raise SnapshotReorgError(
                f"Endpoint {redact_url(rpc_url)} has forked hash for snapshot block "
                f"{self.block_number} (expected {self.block_hash}, got {actual_hash})."
            )
        with self._lock:
            self.verified_endpoints[rpc_url] = w3

    def verify_all_endpoints_final(self) -> list[tuple[str, Exception]]:
        """Recheck every participating endpoint at end-of-read to detect mid-run reorgs."""
        with self._lock:
            endpoints = list(self.verified_endpoints.items())
        failures: list[tuple[str, Exception]] = []
        for rpc_url, w3 in endpoints:
            try:
                block = w3.eth.get_block(self.block_number)
                if not block or block.get("hash") is None:
                    raise SnapshotReorgError(
                        f"Endpoint {redact_url(rpc_url)} lost snapshot block "
                        f"{self.block_number} header/hash during read; retry request."
                    )
                actual_hash = Web3.to_hex(block["hash"])
                if actual_hash.lower() != self.block_hash.lower():
                    raise SnapshotReorgError(
                        f"Endpoint {redact_url(rpc_url)} block {self.block_number} hash changed "
                        f"({self.block_hash} -> {actual_hash}); retry request."
                    )
            except (ModuleNetworkError, TransactionRequestError):
                raise
            except SnapshotReorgError as exc:
                failures.append((rpc_url, exc))
            except Exception as exc:
                if _is_block_state_unavailable(exc):
                    failures.append(
                        (
                            rpc_url,
                            SnapshotReorgError(
                                f"Endpoint {redact_url(rpc_url)} snapshot block "
                                f"{self.block_number} is no longer available; retry request."
                            ),
                        )
                    )
                else:
                    failures.append((rpc_url, exc))
        return failures


@dataclass(frozen=True)
class _ClaimSnapshot:
    w3: Web3
    target: dict[str, Any]
    contracts: dict[str, Any]

    @property
    def block_number(self) -> int:
        return int(self.target["block_number"])

    def read(self, fn: Callable[[Web3, dict[str, Any]], _T]) -> _T:
        return fn(self.w3, self.contracts)


@dataclass(frozen=True)
class _BlockCallContext:
    """Immutable per-attempt snapshot context for single-block read callbacks."""

    w3: Web3
    contracts: dict[str, Any]
    block_number: int
    chain_id: int
    active_rpc: str
    addresses: dict[str, str]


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


def _decode_optional_bond_info(
    expiry: tuple[bool, bytes], info: tuple[bool, bytes]
) -> tuple[bool | None, int | None, int]:
    """Preserve unknown expiry and debt when optional accounting reads are unavailable."""
    expired = bool(abi_decode(["bool"], expiry[1])[0]) if all(expiry) else None
    if not all(info):
        return expired, None, 0
    bond = abi_decode(["uint256"] * 5, info[1])
    return expired, int(bond[3]), int(bond[4])


def _is_block_state_unavailable(exc: Exception) -> bool:
    """Return True if *exc* indicates a lagging/pruned RPC does not have the requested block."""
    if isinstance(exc, BlockNotFound):
        return True
    msg = str(exc).lower()
    return any(phrase in msg for phrase in _BLOCK_UNAVAILABLE_PHRASES)


def _is_transient_snapshot_error(exc: Exception) -> bool:
    """Return True for transient single-RPC block drift or reorg errors during claim prep."""
    if _is_non_retryable(exc):
        return False
    if isinstance(exc, BlockNotFound) or _is_block_state_unavailable(exc):
        return True
    return "claim snapshot block changed" in str(exc).lower()


def _call_pinned_or_latest(
    call_at_block: Callable[[int | str], _T],
    block_identifier: int | None,
    *,
    before_latest: Callable[[], None] | None = None,
) -> _T:
    """Call at *block_identifier*, falling back to ``'latest'`` only on pruned/lagging RPCs."""
    if block_identifier is None:
        return call_at_block("latest")
    try:
        return call_at_block(block_identifier)
    except Exception as exc:
        if not _is_block_state_unavailable(exc):
            raise
        if before_latest is not None:
            before_latest()
        return call_at_block("latest")


def _is_non_retryable(exc: Exception) -> bool:
    """Return True if *exc* must propagate immediately without triggering RPC failover."""
    if _is_contract_revert(exc) or isinstance(
        exc, (_NonRetryableValidationError, TransactionRequestError, ModuleNetworkError)
    ):
        return True
    return (
        isinstance(exc, ValueError)
        and not isinstance(exc, (json.JSONDecodeError, Web3ValueError))
        and not (exc.args and isinstance(exc.args[0], dict))
    )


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
        return "revert" in msg or "invalid opcode" in msg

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
        return "execution reverted" in msg or "vm execution error" in msg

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
            if _is_non_retryable(exc):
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

        parse_configured_chain_id()

        self._module_ref = normalize_module(
            (csm_address or "").strip()
            or (module or "").strip()
            or os.environ.get("LIDO_CSM_ADDRESS", "").strip()
            or "0x01"
        )
        self._csm_address: str | None = None

        self._rpc_urls: list[str] = resolved_rpcs
        self._timeout: int = timeout
        self._lock = threading.RLock()
        self._w3: Web3 | None = None
        self._active_rpc: str | None = None
        self._chain_id: int | None = None
        self._expected_chain_id: int | None = None
        self._contracts: dict[str, Any] = {}
        self._addresses: dict[str, str] = {}
        self._contract_cache: OrderedDict[
            tuple[int, str, int, str | None], tuple[dict[str, Any], dict[str, str]]
        ] = OrderedDict()

    def _reset_connection_state(self) -> None:
        """Clear cached RPC connection, chain ID, and block-scoped contract bindings."""
        self._w3 = None
        self._active_rpc = None
        self._chain_id = None
        self._csm_address = None
        self._expected_chain_id = None
        self._contracts = {}
        self._addresses = {}
        self._contract_cache.clear()

    def _resolved_csm_address(self) -> str:
        """Internal helper for already-verified same-request paths."""
        if self._csm_address is None:
            if self._module_ref not in CSM_MODULES:
                return self._module_ref
            self._connect(verify_chain_id=False)
        assert self._csm_address is not None
        return self._csm_address

    @property
    def csm_address(self) -> str:
        """Aliases bind to the same network as the connection, including on failover."""
        parse_configured_chain_id()
        with self._lock:
            has_cached_conn = self._w3 is not None
        if has_cached_conn:
            self._call_w3_with_failover(lambda _w3, _rpc, _cid: None, verify_chain_id=True)
            return self._resolved_csm_address()
        if self._csm_address is None:
            if self._module_ref not in CSM_MODULES:
                return self._module_ref
            self._call_w3_with_failover(lambda _w3, _rpc, _cid: None, verify_chain_id=True)
        assert self._csm_address is not None
        return self._csm_address

    def _module_id(self) -> str:
        if self._module_ref in CSM_MODULES:
            return self._module_ref
        resolved = self._resolved_csm_address()
        for alias, addr in CSM_MODULES.items():
            if Web3.to_checksum_address(addr) == resolved:
                return alias
        return resolved

    @property
    def module(self) -> str:
        return self._module_id()

    @property
    def w3(self) -> Web3:
        return self._call_w3_with_failover(lambda w3, _rpc, _cid: w3, verify_chain_id=True)

    @property
    def accounting_address(self) -> str:
        return self._call_at_single_block(
            lambda _w3, contracts, _blk: Web3.to_checksum_address(contracts["accounting"].address),
            verify_chain_id=True,
        )

    def _get_chain_id(self, w3: Web3) -> int:
        configured_chain_id = parse_configured_chain_id()
        with self._lock:
            cached = self._chain_id
        if cached is not None:
            if configured_chain_id is not None and cached != configured_chain_id:
                with self._lock:
                    self._reset_connection_state()
                raise TransactionRequestError(
                    "CHAIN_MISMATCH",
                    f"Connected RPC network chain_id={cached} does not match "
                    f"configured LIDO_CSM_CHAIN_ID={configured_chain_id}.",
                )
            return cached
        live_chain_id = int(w3.eth.chain_id)
        if configured_chain_id is not None and live_chain_id != configured_chain_id:
            with self._lock:
                self._reset_connection_state()
            raise TransactionRequestError(
                "CHAIN_MISMATCH",
                f"Connected RPC network chain_id={live_chain_id} does not match "
                f"configured LIDO_CSM_CHAIN_ID={configured_chain_id}.",
            )
        return live_chain_id

    @property
    def chain_id(self) -> int:
        return self._call_w3_with_failover(
            lambda _w3, _rpc, cid: cid,
            verify_chain_id=True,
        )

    def _verify_live_chain_id_on_w3(
        self,
        w3: Web3,
        *,
        expected_chain_id: int,
    ) -> None:
        """Re-verify live eth_chainId directly on the EXACT *w3* that ran simulation.

        Never fails over to another endpoint: if the simulating endpoint returns a wrong
        chain ID or fails to answer, connection state is reset and the caller fails closed.
        """
        configured_chain_id = parse_configured_chain_id()
        try:
            live_cid = int(w3.eth.chain_id)
        except (TransactionRequestError, ModuleNetworkError):
            with self._lock:
                self._reset_connection_state()
            raise
        except Exception as exc:
            with self._lock:
                self._reset_connection_state()
            raise RuntimeError(
                "Failed to re-verify eth_chainId on the simulating RPC endpoint; "
                f"withholding transaction ({sanitize_external_text(exc, max_len=160)})."
            ) from exc

        if live_cid != expected_chain_id or (
            configured_chain_id is not None and live_cid != configured_chain_id
        ):
            with self._lock:
                self._reset_connection_state()
            raise TransactionRequestError(
                "CHAIN_MISMATCH",
                f"Simulating RPC network chain_id={live_cid} does not match expected "
                f"network chain_id={configured_chain_id or expected_chain_id}.",
            )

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
        if params_addr and not is_zero_address(params_addr):
            contracts["parameters_registry"] = w3.eth.contract(
                address=Web3.to_checksum_address(params_addr),
                abi=PARAMETERS_REGISTRY_ABI,
            )
        return contracts

    def _connect_snapshot(
        self,
        exclude: set[str] | None = None,
        *,
        verify_chain_id: bool = False,
    ) -> tuple[Web3, str, int]:
        with self._lock:
            configured_chain_id = parse_configured_chain_id()
            if (
                self._w3 is not None
                and self._active_rpc is not None
                and self._chain_id is not None
                and (not exclude or self._active_rpc not in exclude)
            ):
                if configured_chain_id is not None and self._chain_id != configured_chain_id:
                    cached_cid = self._chain_id
                    self._reset_connection_state()
                    raise TransactionRequestError(
                        "CHAIN_MISMATCH",
                        f"Connected RPC network chain_id={cached_cid} does not match "
                        f"configured LIDO_CSM_CHAIN_ID={configured_chain_id}.",
                    )
                if verify_chain_id:
                    live_chain_id = int(self._w3.eth.chain_id)
                    if configured_chain_id is not None and live_chain_id != configured_chain_id:
                        self._reset_connection_state()
                        raise TransactionRequestError(
                            "CHAIN_MISMATCH",
                            f"Connected RPC network chain_id={live_chain_id} does not match "
                            f"configured LIDO_CSM_CHAIN_ID={configured_chain_id}.",
                        )
                    if live_chain_id != self._chain_id:
                        cached_cid = self._chain_id
                        self._reset_connection_state()
                        raise TransactionRequestError(
                            "CHAIN_MISMATCH",
                            f"Connected RPC network chain_id changed from {cached_cid} "
                            f"to {live_chain_id}.",
                        )
                return self._w3, self._active_rpc, self._chain_id

            last_err: Exception | None = None
            for url in self._rpc_urls:
                if exclude and url in exclude:
                    continue
                try:
                    w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": self._timeout}))
                    _ = w3.eth.block_number
                    detected_chain_id = int(w3.eth.chain_id)
                    if configured_chain_id is not None and detected_chain_id != configured_chain_id:
                        self._reset_connection_state()
                        raise TransactionRequestError(
                            "CHAIN_MISMATCH",
                            f"Connected RPC network chain_id={detected_chain_id} does not match "
                            f"configured LIDO_CSM_CHAIN_ID={configured_chain_id}.",
                        )
                    if (
                        self._expected_chain_id is not None
                        and detected_chain_id != self._expected_chain_id
                    ):
                        raise ConnectionError(
                            f"RPC {redact_url(url)} returned chain_id={detected_chain_id}, "
                            f"expected {self._expected_chain_id}; refusing cross-chain failover."
                        )
                    self._csm_address = resolve_csm_address(
                        self._module_ref, chain_id=detected_chain_id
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
                except (ModuleNetworkError, TransactionRequestError):
                    raise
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

    def _connect(
        self,
        exclude: set[str] | None = None,
        *,
        verify_chain_id: bool = True,
    ) -> Web3:
        w3, _url, _cid = self._connect_snapshot(
            exclude=exclude,
            verify_chain_id=verify_chain_id,
        )
        return w3

    def _ensure_contracts_snapshot(
        self,
        exclude: set[str] | None = None,
        *,
        block_identifier: int | None = None,
        block_guard: _BlockSnapshotGuard | None = None,
        verify_chain_id: bool = False,
    ) -> tuple[Web3, dict[str, Any], str, int, dict[str, str]]:
        with self._lock:
            w3, active_rpc, chain_id = self._connect_snapshot(
                exclude=exclude,
                verify_chain_id=verify_chain_id,
            )
        if block_guard is not None:
            block_guard.ensure_endpoint_matches(w3, active_rpc)

        with self._lock:
            block_num = (
                block_identifier if block_identifier is not None else int(w3.eth.block_number)
            )
            guard_hash = block_guard.block_hash if block_guard is not None else None
            cache_key = (chain_id, active_rpc, block_num, guard_hash)
            cached = self._contract_cache.get(cache_key)
            if cached is not None:
                self._contract_cache.move_to_end(cache_key)
                contracts_c, addresses_c = cached
                if self._active_rpc == active_rpc and self._chain_id == chain_id:
                    self._addresses = dict(addresses_c)
                    self._contracts = dict(contracts_c)
                return w3, dict(contracts_c), active_rpc, chain_id, dict(addresses_c)

            csm_addr = Web3.to_checksum_address(self._resolved_csm_address())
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

            addresses: dict[str, str] = {
                "csm": csm_addr,
                "accounting": accounting_addr,
                "fee_distributor": fee_dist_addr,
                "parameters_registry": params_addr,
                "exit_penalties": exit_penalties_addr,
                "steth": steth_addr,
            }
            contracts = self._bind_contracts(w3, addresses)
            if self._active_rpc == active_rpc and self._chain_id == chain_id:
                self._contract_cache[cache_key] = (contracts, addresses)
                self._contract_cache.move_to_end(cache_key)
                while len(self._contract_cache) > _CONTRACT_CACHE_MAX_SIZE:
                    self._contract_cache.popitem(last=False)
                self._addresses = dict(addresses)
                self._contracts = dict(contracts)
            return w3, dict(contracts), active_rpc, chain_id, dict(addresses)

    def _ensure_contracts(self) -> tuple[Web3, dict[str, Any]]:
        w3, contracts, _rpc, _cid, _addrs = self._ensure_contracts_snapshot(verify_chain_id=True)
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
                self._chain_id = None
                self._contracts = {}
                self._addresses = {}
                self._connect_snapshot(exclude=excluded)

    def _call_w3_with_failover(
        self,
        fn: Callable[[Web3, str, int], _T],
        *,
        verify_chain_id: bool = True,
    ) -> _T:
        excluded: set[str] = set()
        check_chain = verify_chain_id
        while True:
            used_rpc: str | None = None
            try:
                w3, used_rpc, chain_id = self._connect_snapshot(
                    exclude=excluded,
                    verify_chain_id=check_chain,
                )
                check_chain = False
                return fn(w3, used_rpc, chain_id)
            except Exception as exc:
                if _is_non_retryable(exc):
                    raise
                self._failover_from(used_rpc, excluded, exc)

    def _call_with_failover(
        self,
        fn: Callable[[Web3, dict[str, Any]], _T],
        *,
        block_identifier: int | None = None,
        block_guard: _BlockSnapshotGuard | None = None,
        verify_chain_id: bool = True,
    ) -> _T:
        excluded: set[str] = set()
        check_chain = verify_chain_id
        while True:
            used_rpc: str | None = None
            try:
                with self._lock:
                    _w3_pre, used_rpc, _cid_pre = self._connect_snapshot(
                        exclude=excluded,
                        verify_chain_id=check_chain,
                    )
                    check_chain = False
                w3, contracts, used_rpc, _chain_id, _addrs = self._ensure_contracts_snapshot(
                    exclude=excluded,
                    block_identifier=block_identifier,
                    block_guard=block_guard,
                    verify_chain_id=False,
                )
                return fn(w3, contracts)
            except Exception as exc:
                if _is_non_retryable(exc):
                    raise
                self._failover_from(used_rpc, excluded, exc)

    def _call_at_single_block_ctx(
        self,
        fn: Callable[[_BlockCallContext], _T],
        *,
        block_identifier: int | None = None,
        block_guard: _BlockSnapshotGuard | None = None,
        verify_chain_id: bool = True,
        allow_pruned_rebuild: bool = False,
    ) -> _T:
        """Resolve one concrete block per round and bind contract discovery + reads to it.

        On a pruned/unavailable block error, failover retries remaining endpoints at the
        same concrete block ``N``. Only when ``block_identifier is None``,
        ``allow_pruned_rebuild=True``, and every endpoint has pruned ``N`` does it rebuild
        at most once from a fresh concrete block ``N'`` (never falling back to ``"latest"``).
        """
        max_rounds = 2 if (block_identifier is None and allow_pruned_rebuild) else 1

        for round_idx in range(max_rounds):
            excluded: set[str] = set()
            pinned_block: int | None = block_identifier
            check_chain = True if round_idx > 0 else verify_chain_id
            attempt_count = 0
            all_attempts_pruned = True

            while True:
                used_rpc: str | None = None
                try:
                    with self._lock:
                        w3_pre, used_rpc, _cid_pre = self._connect_snapshot(
                            exclude=excluded,
                            verify_chain_id=check_chain,
                        )
                        check_chain = False
                    if pinned_block is None:
                        pinned_block = int(w3_pre.eth.block_number)
                    w3, contracts, used_rpc, chain_id, addrs = self._ensure_contracts_snapshot(
                        exclude=excluded,
                        block_identifier=pinned_block,
                        block_guard=block_guard,
                        verify_chain_id=False,
                    )
                    ctx = _BlockCallContext(
                        w3=w3,
                        contracts=contracts,
                        block_number=pinned_block,
                        chain_id=chain_id,
                        active_rpc=used_rpc,
                        addresses=dict(addrs),
                    )
                    return fn(ctx)
                except Exception as exc:
                    if _is_non_retryable(exc):
                        raise
                    attempt_count += 1
                    if not _is_block_state_unavailable(exc):
                        all_attempts_pruned = False
                    try:
                        self._failover_from(used_rpc, excluded, exc)
                    except Exception as failover_exc:
                        if _is_non_retryable(failover_exc):
                            raise
                        if failover_exc is not exc and not _is_block_state_unavailable(
                            failover_exc
                        ):
                            all_attempts_pruned = False
                        if (
                            round_idx + 1 < max_rounds
                            and block_identifier is None
                            and attempt_count > 0
                            and all_attempts_pruned
                        ):
                            logger.warning(
                                "All RPC endpoints pruned block %s (%s); rebuilding once "
                                "from a fresh concrete block.",
                                pinned_block,
                                sanitize_external_text(exc),
                            )
                            break
                        raise

        raise RuntimeError("Single-block RPC execution exhausted unexpectedly.")

    def _call_at_single_block(
        self,
        fn: Callable[[Web3, dict[str, Any], int], _T],
        *,
        block_identifier: int | None = None,
        block_guard: _BlockSnapshotGuard | None = None,
        verify_chain_id: bool = True,
        allow_pruned_rebuild: bool = False,
    ) -> _T:
        """Resolve one concrete block per attempt and bind contract discovery + reads to it."""
        return self._call_at_single_block_ctx(
            lambda ctx: fn(ctx.w3, ctx.contracts, ctx.block_number),
            block_identifier=block_identifier,
            block_guard=block_guard,
            verify_chain_id=verify_chain_id,
            allow_pruned_rebuild=allow_pruned_rebuild,
        )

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
            if (
                _is_contract_revert(exc)
                or _is_block_state_unavailable(exc)
                or _is_non_retryable(exc)
            ):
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

        return self._call_w3_with_failover(
            lambda w3, _rpc, chain_id: self._verify_targets_at(
                w3, chain_id, int(w3.eth.block_number), require_accounting=require_accounting
            ),
            verify_chain_id=True,
        )

    def _verify_targets_at(
        self, w3: Web3, chain_id: int, block_number: int, *, require_accounting: bool
    ) -> dict[str, Any]:
        locator_addr = resolve_pinned_lido_locator(chain_id)

        locator = w3.eth.contract(
            address=Web3.to_checksum_address(locator_addr),
            abi=LIDO_LOCATOR_ABI,
        )
        sr_addr = Web3.to_checksum_address(
            locator.functions.stakingRouter().call(block_identifier=block_number)
        )
        raw_modules = self._fetch_staking_modules(w3, sr_addr, block_number)

        csm_addr = self._resolved_csm_address()
        target_lower = csm_addr.lower()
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
                f"Target contract {csm_addr} is NOT a registered StakingRouter module "
                f"under pinned LidoLocator {locator_addr} (chain_id={chain_id}, "
                f"staking_router={sr_addr}, block={block_number}). "
                "Refusing to prepare transaction."
            )

        csm = w3.eth.contract(address=Web3.to_checksum_address(csm_addr), abi=CSM_ABI)
        accounting_addr = Web3.to_checksum_address(
            csm.functions.ACCOUNTING().call(block_identifier=block_number)
        )
        if require_accounting and is_zero_address(accounting_addr):
            raise _NonRetryableValidationError(
                f"Pinned CSModule {csm_addr} returned zero ACCOUNTING() address "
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
            "csm_address": csm_addr,
            "accounting_address": accounting_addr,
            "steth_address": steth_addr,
        }

    def _with_claim_snapshot(self, prepare: Callable[[_ClaimSnapshot], _T]) -> _T:
        """Read one claim end to end on one RPC. Failover restarts from target verification."""

        def _run_once(w3: Web3, chain_id: int) -> _T:
            block_number = int(w3.eth.block_number)
            block_hash = Web3.to_hex(w3.eth.get_block(block_number)["hash"])
            target = self._verify_targets_at(w3, chain_id, block_number, require_accounting=True)
            csm_addr = target["csm_address"]
            csm = w3.eth.contract(address=Web3.to_checksum_address(csm_addr), abi=CSM_ABI)
            fee_distributor = Web3.to_checksum_address(
                csm.functions.FEE_DISTRIBUTOR().call(block_identifier=block_number)
            )
            if is_zero_address(fee_distributor):
                raise _NonRetryableValidationError(
                    f"Pinned CSModule {csm_addr} returned zero FEE_DISTRIBUTOR() "
                    f"at block {block_number}."
                )
            target.update(block_hash=block_hash, fee_distributor_address=fee_distributor)
            contracts = self._bind_contracts(
                w3,
                {
                    "csm": target["csm_address"],
                    "accounting": target["accounting_address"],
                    "steth": target["steth_address"],
                    "fee_distributor": fee_distributor,
                },
            )
            result = prepare(_ClaimSnapshot(w3, target, contracts))
            if Web3.to_hex(w3.eth.get_block(block_number)["hash"]) != block_hash:
                raise RuntimeError(
                    "Claim snapshot block changed during preparation; retry request."
                )
            live_chain_id = int(w3.eth.chain_id)
            configured_chain_id = parse_configured_chain_id()
            if live_chain_id != chain_id or (
                configured_chain_id is not None and live_chain_id != configured_chain_id
            ):
                with self._lock:
                    self._reset_connection_state()
                raise TransactionRequestError(
                    "CHAIN_MISMATCH",
                    f"Connected RPC network chain_id={live_chain_id} changed during claim "
                    f"preparation (expected {configured_chain_id or chain_id}).",
                )
            return result

        def _prepare(w3: Web3, rpc: str, chain_id: int) -> _T:
            max_attempts = 2 if len(self._rpc_urls) == 1 else 1
            for attempt in range(max_attempts):
                try:
                    return _run_once(w3, chain_id)
                except Exception as exc:
                    if attempt + 1 < max_attempts and _is_transient_snapshot_error(exc):
                        logger.warning(
                            "Transient claim snapshot drift on single RPC %s (%s); "
                            "rebuilding snapshot once from fresh block.",
                            redact_url(rpc),
                            sanitize_external_text(exc),
                        )
                        continue
                    raise
            raise RuntimeError("Claim snapshot preparation failed unexpectedly.")

        return self._call_w3_with_failover(_prepare, verify_chain_id=True)

    def get_custom_rewards_claimer(
        self,
        node_operator_id: int,
        *,
        block_identifier: int | None = None,
        _snapshot: _ClaimSnapshot | None = None,
    ) -> str | None:
        """Return the custom rewards claimer address for *node_operator_id*, or None if unset."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")

        def _fetch(_w3: Web3, contracts: dict[str, Any], resolved_block: int) -> str | None:
            acc = contracts["accounting"]
            try:
                claimer = Web3.to_checksum_address(
                    acc.functions.getCustomRewardsClaimer(op_id).call(
                        block_identifier=resolved_block
                    )
                )
                return None if is_zero_address(claimer) else claimer
            except Exception as exc:
                if _is_contract_revert(exc):
                    return None
                raise

        if _snapshot is not None:
            return _snapshot.read(lambda w3, c: _fetch(w3, c, _snapshot.block_number))
        return self._call_at_single_block(
            _fetch,
            block_identifier=block_identifier,
            verify_chain_id=True,
            allow_pruned_rebuild=True,
        )

    def round_trip_steth_shares_wei(
        self,
        steth_wei: int,
        *,
        block_identifier: int | None = None,
        _snapshot: _ClaimSnapshot | None = None,
    ) -> int:
        """Compute ``stETH.getPooledEthByShares(stETH.getSharesByPooledEth(steth_wei))``."""
        wei_val = _validate_non_negative_int(steth_wei, "steth_wei")
        if wei_val == 0:
            parse_configured_chain_id()
            return 0

        def _fetch(_w3: Web3, contracts: dict[str, Any], resolved_block: int) -> int:
            steth = contracts["steth"]
            shares = int(
                steth.functions.getSharesByPooledEth(wei_val).call(block_identifier=resolved_block)
            )
            return self._shares_to_wei(steth, shares, block_identifier=resolved_block)

        if _snapshot is not None:
            return _snapshot.read(lambda w3, c: _fetch(w3, c, _snapshot.block_number))
        return self._call_at_single_block(
            _fetch,
            block_identifier=block_identifier,
            verify_chain_id=True,
            allow_pruned_rebuild=True,
        )

    def _eth_call_on_bound_w3(
        self,
        tx_params: dict[str, Any],
        block_identifier: int | str = "latest",
        state_override: dict[str, Any] | None = None,
        *,
        verify_chain_id: bool = True,
    ) -> tuple[bytes, Web3]:
        """Execute a read-only ``eth_call`` and return ``(bytes, exact_w3_used)``."""

        def _exec(w3: Web3, _rpc: str, _cid: int) -> tuple[bytes, Web3]:
            if state_override is not None:
                raw = bytes(
                    w3.eth.call(
                        cast(Any, tx_params),
                        cast(Any, block_identifier),
                        cast(Any, state_override),
                    )
                )
            else:
                raw = bytes(w3.eth.call(cast(Any, tx_params), cast(Any, block_identifier)))
            return raw, w3

        return self._call_w3_with_failover(_exec, verify_chain_id=verify_chain_id)

    def eth_call(
        self,
        tx_params: dict[str, Any],
        block_identifier: int | str = "latest",
        state_override: dict[str, Any] | None = None,
    ) -> bytes:
        """Execute a read-only ``eth_call`` with automatic RPC failover (never retries reverts)."""
        raw, _w3 = self._eth_call_on_bound_w3(
            tx_params,
            block_identifier=block_identifier,
            state_override=state_override,
            verify_chain_id=True,
        )
        return raw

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

        def _fetch(ctx: _BlockCallContext) -> dict[str, Any]:
            w3 = ctx.w3
            contracts = ctx.contracts
            block_number = ctx.block_number
            csm = contracts["csm"]
            acc = contracts["accounting"]
            fd = contracts["fee_distributor"]
            steth = contracts["steth"]
            params_reg = contracts.get("parameters_registry")

            csm_addr = csm.address
            acc_addr = acc.address
            fd_addr = fd.address
            steth_addr = steth.address
            params_addr = params_reg.address if params_reg is not None else None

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
            if params_reg is not None and params_addr and not is_zero_address(params_addr):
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
                # Upper-bound pointer span (DepositQueueOps._clean may unlink interior items).
                deposit_queues.append(
                    {
                        "priority": priority,
                        "head": head_i,
                        "tail": tail_i,
                        "queued_batches": max(0, tail_i - head_i),
                    }
                )

            summary: dict[str, Any] = {
                "module": self._module_id(),
                "chain_id": ctx.chain_id,
                "block_number": block_number,
                "rpc_endpoint": redact_url(ctx.active_rpc),
                "module_type": module_type,
                "initialized_version": initialized_version,
                "contracts": dict(ctx.addresses),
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

        return self._call_at_single_block_ctx(_fetch, verify_chain_id=True)

    def get_node_operator_health(
        self,
        node_operator_id: int,
        *,
        block_identifier: int | None = None,
        _snapshot: _ClaimSnapshot | None = None,
        _block_guard: _BlockSnapshotGuard | None = None,
        _verify_chain_id: bool = True,
    ) -> dict[str, Any]:
        """Fetch atomic on-chain health, bond, keys, and lock state for a node operator."""
        if _snapshot is not None:
            block_identifier = _snapshot.block_number
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")

        def _fetch(
            w3: Web3, contracts: dict[str, Any], block_number: int, chain_id: int
        ) -> dict[str, Any]:
            csm = contracts["csm"]
            acc = contracts["accounting"]
            fd = contracts["fee_distributor"]
            steth = contracts["steth"]

            total_ops = int(
                csm.functions.getNodeOperatorsCount().call(block_identifier=block_number)
            )
            if op_id >= total_ops:
                raise _NonRetryableValidationError(
                    f"Node operator {op_id} out of range (total operators: {total_ops})"
                )

            csm_addr = csm.address
            acc_addr = acc.address
            fd_addr = fd.address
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
                (acc_addr, encode_contract_call(acc, "getCustomRewardsClaimer", [op_id])),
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

            locked_expired, bond_debt_wei, pending_shares_to_split = _decode_optional_bond_info(
                mc_results[7], mc_results[8]
            )
            distributed_shares = int(abi_decode(["uint256"], mc_results[9][1])[0])

            excess_or_deficit_wei = current_bond_wei - required_bond_wei
            claimable_bond_wei = self._shares_to_wei(
                steth, claimable_bond_shares, block_identifier=block_number
            )
            distributed_wei = self._shares_to_wei(
                steth, distributed_shares, block_identifier=block_number
            )

            addresses = {
                "manager": no_data["manager_address"],
                "proposed_manager": no_data["proposed_manager_address"],
                "reward": no_data["reward_address"],
                "proposed_reward": no_data["proposed_reward_address"],
                "extended_manager_permissions": no_data["extended_manager_permissions"],
            }
            health = classify_operator_health(
                {
                    **no_data,
                    "unbonded_keys_count": unbonded_keys,
                    "unbonded_keys_to_eject": unbonded_to_eject,
                    "bond_excess_or_deficit_wei": excess_or_deficit_wei,
                    "locked_bond_wei": locked_bond_wei,
                    "locked_bond_until": locked_until,
                    "locked_bond_expired": locked_expired,
                    "bond_debt_wei": bond_debt_wei,
                }
            )

            return {
                "module": self._module_id(),
                "chain_id": chain_id,
                "node_operator_id": op_id,
                "block_number": block_number,
                "bond_curve_id": curve_id,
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
                "addresses": addresses,
                "account_roles": describe_account_roles(addresses),
                "claim_permissions": claim_permissions(
                    addresses,
                    Web3.to_checksum_address(abi_decode(["address"], mc_results[10][1])[0])
                    if mc_results[10][0] and mc_results[10][1]
                    else None,
                ),
                "bond_assessment": assess_bond(
                    excess_or_deficit_wei=excess_or_deficit_wei,
                    locked_wei=locked_bond_wei,
                    locked_expired=locked_expired,
                    bond_debt_wei=bond_debt_wei,
                    claimable_shares=claimable_bond_shares,
                    bond_curve_id=curve_id,
                ),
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
                    "claimable_shares": str(claimable_bond_shares),
                    "locked_eth": wei_to_eth(locked_bond_wei),
                    "locked_wei": str(locked_bond_wei),
                    "locked_until": locked_until,
                    "locked_expired": bool(locked_expired),
                    "lock_expiry_available": locked_expired is not None,
                    "bond_info_available": bond_debt_wei is not None,
                    "bond_debt_eth": wei_to_eth(bond_debt_wei or 0),
                    "bond_debt_wei": str(bond_debt_wei or 0),
                    "pending_shares_to_split": str(pending_shares_to_split),
                },
                "rewards": {
                    "distributed_cumulative_eth": wei_to_eth(distributed_wei),
                    "distributed_cumulative_wei": str(distributed_wei),
                    "distributed_cumulative_shares": str(distributed_shares),
                },
            }

        if _snapshot is not None:
            snapshot_chain_id = int(_snapshot.target["chain_id"])
            return _snapshot.read(
                lambda w3, c: _fetch(w3, c, _snapshot.block_number, snapshot_chain_id)
            )
        return self._call_at_single_block_ctx(
            lambda ctx: _fetch(ctx.w3, ctx.contracts, ctx.block_number, ctx.chain_id),
            block_identifier=block_identifier,
            block_guard=_block_guard,
            verify_chain_id=_verify_chain_id,
        )

    def estimate_next_keys_bond(
        self,
        node_operator_id: int,
        additional_keys: int = 1,
    ) -> dict[str, Any]:
        """Estimate required additional bond for uploading N new validator keys."""
        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")
        add_keys = _validate_bounded_int(additional_keys, "additional_keys", 1, 100)

        def _fetch(ctx: _BlockCallContext) -> dict[str, Any]:
            contracts = ctx.contracts
            block_number = ctx.block_number
            csm = contracts["csm"]
            acc = contracts["accounting"]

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
                "chain_id": ctx.chain_id,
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

        return self._call_at_single_block_ctx(_fetch, verify_chain_id=True)

    def find_node_operators_by_address(
        self,
        address: str,
        max_scan: int = 700,
        start_id: int = 0,
        *,
        block_identifier: int | None = None,
        _block_guard: _BlockSnapshotGuard | None = None,
        _verify_chain_id: bool = True,
    ) -> dict[str, Any]:
        """Scan node operators via Multicall3 to find all IDs linked to *address*."""
        if not isinstance(address, str) or not Web3.is_address(address):
            raise ValueError(f"Invalid Ethereum address: {address!r}")
        target_addr = Web3.to_checksum_address(address)
        start = _validate_non_negative_int(start_id, "start_id")
        scan_limit = _validate_bounded_int(max_scan, "max_scan", 1, 2000)

        def _fetch(ctx: _BlockCallContext) -> dict[str, Any]:
            w3 = ctx.w3
            contracts = ctx.contracts
            block_number = ctx.block_number
            csm = contracts["csm"]
            total_ops = int(
                csm.functions.getNodeOperatorsCount().call(block_identifier=block_number)
            )
            end_id = min(total_ops, start + scan_limit)
            op_ids = list(range(start, end_id)) if start < end_id else []

            csm_addr = csm.address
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
                "chain_id": ctx.chain_id,
                "block_number": block_number,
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

        return self._call_at_single_block_ctx(
            _fetch,
            block_identifier=block_identifier,
            block_guard=_block_guard,
            verify_chain_id=_verify_chain_id,
        )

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

        def _fetch(ctx: _BlockCallContext) -> dict[str, Any]:
            w3 = ctx.w3
            contracts = ctx.contracts
            block_number = ctx.block_number
            csm = contracts["csm"]
            acc = contracts["accounting"]
            total_ops = int(
                csm.functions.getNodeOperatorsCount().call(block_identifier=block_number)
            )
            end_id = min(total_ops, start + scan_limit)
            op_ids = list(range(start, end_id)) if start < end_id else []

            csm_addr = csm.address
            acc_addr = acc.address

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
                if not all(ok and ret for ok, ret in slice_res[:5]):
                    failed_operator_ids.append(op_id)
                    continue

                ret0, ret1, ret2, ret3, ret4 = (ret for _, ret in slice_res[:5])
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
                    locked_expired, bond_debt_wei, _ = _decode_optional_bond_info(
                        slice_res[5], slice_res[6]
                    )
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
                            "locked_bond_expired": bool(locked_expired),
                            "lock_expiry_available": locked_expired is not None,
                            "bond_info_available": bond_debt_wei is not None,
                            "bond_debt_eth": wei_to_eth(bond_debt_wei or 0),
                            "bond_debt_wei": str(bond_debt_wei or 0),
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
                "chain_id": ctx.chain_id,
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

        return self._call_at_single_block_ctx(_fetch, verify_chain_id=True)

    def get_unclaimed_rewards_proof(
        self,
        node_operator_id: int,
        *,
        block_identifier: int | None = None,
        allow_latest_fallback: bool = True,
        _snapshot: _ClaimSnapshot | None = None,
        _block_guard: _BlockSnapshotGuard | None = None,
        _verify_chain_id: bool = True,
    ) -> dict[str, Any]:
        """Fetch IPFS Merkle proof, verify on-chain root, and compute net claimable rewards."""
        if _snapshot is not None:
            block_identifier = _snapshot.block_number

        op_id = _validate_non_negative_int(node_operator_id, "node_operator_id")

        def _fetch_onchain_base(
            w3: Web3, contracts: dict[str, Any], block_number: int, chain_id: int
        ) -> dict[str, Any]:
            csm = contracts["csm"]
            acc = contracts["accounting"]
            fd = contracts["fee_distributor"]
            steth = contracts["steth"]

            csm_addr = csm.address
            acc_addr = acc.address
            fd_addr = fd.address
            base_calls: list[tuple[str, bytes]] = [
                (csm_addr, encode_contract_call(csm, "getNodeOperatorsCount", [])),
                (fd_addr, encode_contract_call(fd, "treeCid", [])),
                (fd_addr, encode_contract_call(fd, "treeRoot", [])),
                (acc_addr, encode_contract_call(acc, "getClaimableBondShares", [op_id])),
                (fd_addr, encode_contract_call(fd, "distributedShares", [op_id])),
                (acc_addr, encode_contract_call(acc, "getNodeOperatorBondInfo", [op_id])),
                (acc_addr, encode_contract_call(acc, "hasSplits", [op_id])),
            ]
            mc = _multicall_chunked(
                w3, base_calls, chunk_size=len(base_calls), block_identifier=block_number
            )
            if not mc[0][0] or not mc[0][1]:
                raise RuntimeError("getNodeOperatorsCount() failed in Multicall3")
            total_ops = int(abi_decode(["uint256"], mc[0][1])[0])
            if op_id >= total_ops:
                raise _NonRetryableValidationError(
                    f"Node operator {op_id} out of range (total operators: {total_ops})"
                )
            for idx_req, label_req in (
                (1, "treeCid"),
                (2, "treeRoot"),
                (3, "getClaimableBondShares"),
                (4, "distributedShares"),
            ):
                if not mc[idx_req][0] or not mc[idx_req][1]:
                    raise RuntimeError(f"{label_req}() failed in Multicall3")

            tree_cid = str(abi_decode(["string"], mc[1][1])[0]).strip()
            onchain_root = _format_bytes32_hex(abi_decode(["bytes32"], mc[2][1])[0])
            claimable_bond_shares = int(abi_decode(["uint256"], mc[3][1])[0])
            distributed_shares = int(abi_decode(["uint256"], mc[4][1])[0])
            pending_shares_to_split = (
                int(abi_decode(["uint256"] * 5, mc[5][1])[4]) if mc[5][0] and mc[5][1] else 0
            )
            has_splits = bool(abi_decode(["bool"], mc[6][1])[0]) if mc[6][0] and mc[6][1] else False
            claimable_bond_wei = self._shares_to_wei(
                steth, claimable_bond_shares, block_identifier=block_number
            )
            return {
                "chain_id": chain_id,
                "block_number": block_number,
                "tree_cid": tree_cid,
                "onchain_root": onchain_root,
                "claimable_bond_shares": claimable_bond_shares,
                "claimable_bond_wei": claimable_bond_wei,
                "distributed_shares": distributed_shares,
                "pending_shares_to_split": pending_shares_to_split,
                "has_splits": has_splits,
            }

        if _snapshot is not None:
            snapshot_chain_id = int(_snapshot.target["chain_id"])
            base = _snapshot.read(
                lambda w3, c: _fetch_onchain_base(w3, c, _snapshot.block_number, snapshot_chain_id)
            )
        else:
            base = self._call_at_single_block_ctx(
                lambda ctx: _fetch_onchain_base(
                    ctx.w3, ctx.contracts, ctx.block_number, ctx.chain_id
                ),
                block_identifier=block_identifier,
                block_guard=_block_guard,
                verify_chain_id=_verify_chain_id,
            )
        pinned_block: int = base["block_number"]
        tree_cid: str = base["tree_cid"]

        def read(fn: Callable[[Web3, dict[str, Any]], _T]) -> _T:
            if _snapshot is not None:
                return _snapshot.read(fn)

            def _checked(ctx: _BlockCallContext) -> _T:
                expected_cid = int(base["chain_id"])
                if ctx.chain_id != expected_cid:
                    with self._lock:
                        self._reset_connection_state()
                    raise TransactionRequestError(
                        "CHAIN_MISMATCH",
                        f"Connected RPC network chain_id={ctx.chain_id} changed during "
                        f"rewards proof read (expected {expected_cid}).",
                    )
                return fn(ctx.w3, ctx.contracts)

            return self._call_at_single_block_ctx(
                _checked,
                block_identifier=pinned_block,
                block_guard=_block_guard,
                verify_chain_id=True,
            )

        def _at_proof_block(
            call: Callable[[int | str], _T], *, before_latest: Callable[[], None] | None = None
        ) -> _T:
            if _snapshot is not None or not allow_latest_fallback:
                return call(pinned_block)
            return _call_pinned_or_latest(call, pinned_block, before_latest=before_latest)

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
            if _snapshot is not None:
                self._verify_live_chain_id_on_w3(
                    _snapshot.w3,
                    expected_chain_id=int(_snapshot.target["chain_id"]),
                )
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
                    unclaimed_wei = read(
                        lambda _w3, c: _at_proof_block(
                            lambda blk: self._shares_to_wei(
                                c["steth"], unclaimed_shares, block_identifier=blk
                            ),
                        )
                    )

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
                    acc, fd, steth = (
                        contracts["accounting"],
                        contracts["fee_distributor"],
                        contracts["steth"],
                    )

                    def _verify_root_unchanged() -> None:
                        latest_root = _format_bytes32_hex(
                            fd.functions.treeRoot().call(block_identifier="latest")
                        )
                        if latest_root.lower() != onchain_root.lower():
                            raise RuntimeError(
                                "FeeDistributor treeRoot changed during read; retry request."
                            )

                    def _call(blk: int | str) -> tuple[int, int, int]:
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

                    return _at_proof_block(_call, before_latest=_verify_root_unchanged)

                unclaimed_shares, net_claimable_shares, unclaimed_wei = read(_fetch_claimable)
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

                def _call(blk: int | str) -> int:
                    try:
                        transfers = acc.functions.getFeeSplitTransfers(
                            op_id, splittable_shares
                        ).call(block_identifier=blk)
                        return sum(int(t[1]) for t in transfers)
                    except Exception as exc:
                        if _is_contract_revert(exc):
                            return 0
                        raise

                return _at_proof_block(_call)

            fee_split_out_shares = read(_fetch_split_out)

        total_claimable_shares = max(0, net_claimable_shares - fee_split_out_shares)
        if fee_split_out_shares > 0:
            warnings.append(
                f"{fee_split_out_shares} share(s) will be transferred to configured "
                "FeeSplits recipients and are excluded from operator total_claimable_shares."
            )

        total_claimable_eth_wei = (
            read(
                lambda _w3, c: _at_proof_block(
                    lambda blk: self._shares_to_wei(
                        c["steth"], total_claimable_shares, block_identifier=blk
                    ),
                )
            )
            if total_claimable_shares > 0
            else 0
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
            "unclaimed_rewards_wei": str(unclaimed_wei),
            "unclaimed_rewards_eth": wei_to_eth(unclaimed_wei),
            "claimable_bond_shares": str(claimable_bond_shares),
            "claimable_bond_wei": str(claimable_bond_wei),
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

        def _fetch(ctx: _BlockCallContext) -> dict[str, Any]:
            w3 = ctx.w3
            contracts = ctx.contracts
            block_num = ctx.block_number
            chain_id = ctx.chain_id
            steth = contracts["steth"]
            csm = contracts["csm"]
            csm_addr_lower = csm.address.lower()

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
                        "stake_share_limit_bp": share_limit_bp,
                        "stake_share_limit_pct": share_limit_bp / 100,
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
                m["at_share_limit"] = at_share_limit(
                    m["stake_32eth_equiv"], total_stake_32eth_equiv, m["stake_share_limit_bp"]
                )
                if m["is_target_module"]:
                    if top_up_queue is not None:
                        m["top_up_queue"] = top_up_queue
                    target_mod = m

            return {
                "chain_id": chain_id,
                "block_number": block_num,
                "contracts": {
                    "csm": csm.address,
                    "steth": steth.address,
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

        data = self._call_at_single_block_ctx(_fetch, verify_chain_id=True)
        operator_summary: dict[str, Any] | None = None
        if op_id is not None:
            # A newer operator snapshot cannot explain the state of an older queue.
            health = self.get_node_operator_health(
                op_id,
                block_identifier=data["block_number"],
                _verify_chain_id=True,
            )
            if int(health["chain_id"]) != int(data["chain_id"]):
                with self._lock:
                    self._reset_connection_state()
                raise TransactionRequestError(
                    "CHAIN_MISMATCH",
                    f"Connected RPC network chain_id={health['chain_id']} changed during "
                    f"deposit queue diagnosis (expected {data['chain_id']}).",
                )
            operator_summary = {
                "node_operator_id": op_id,
                "block_number": health["block_number"],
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
