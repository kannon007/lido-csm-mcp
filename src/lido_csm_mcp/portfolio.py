"""Multi-module read-only portfolio aggregation and health brief for Lido CSM v3."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from web3 import Web3

from .abi import (
    CSM_DEPLOYMENTS,
    UINT256_MAX,
    ZERO_ADDRESS,
    ModuleNetworkError,
    normalize_module,
    wei_to_eth,
    wei_to_eth_str,
)
from .client import (
    CSMClient,
    SnapshotReorgError,
    _BlockSnapshotGuard,
    _NonRetryableValidationError,
    _validate_bounded_int,
)
from .security import (
    TransactionRequestError,
    parse_configured_chain_id,
    sanitize_external_text,
)

MAX_PORTFOLIO_OPERATORS = 20
MAX_PORTFOLIO_MODULES = 4

BriefFormat = Literal["markdown", "text", "none"]

_DISCOVERY_ROLE_BOUNDARY_NOTE = (
    "Address discovery matches CSModule manager, reward, proposed_manager, and "
    "proposed_reward roles only; it does not discover operators where the address "
    "is solely a custom_rewards_claimer."
)

_NET_MARGIN_NOTE = (
    "Book net margin only (total_current_wei - total_required_wei); "
    "excess bond on one operator cannot offset a shortfall on another."
)


class PortfolioOperatorRef(BaseModel):
    """Explicit (module, node_operator_id) target for portfolio aggregation."""

    model_config = ConfigDict(extra="forbid")

    module: str = Field(
        description="CSM module alias ('0x01', '0x02') or contract address on the connected RPC."
    )
    node_operator_id: StrictInt = Field(
        ge=0,
        le=UINT256_MAX,
        description="Non-negative numeric Node Operator ID local to the specified module.",
    )

    @field_validator("module")
    @classmethod
    def _validate_module(cls, value: str) -> str:
        return normalize_module(value)


def _canonical_module_label(csm_address: str, chain_id: int) -> str:
    cs = Web3.to_checksum_address(csm_address)
    for alias, addr in CSM_DEPLOYMENTS.get(chain_id, {}).items():
        if Web3.to_checksum_address(addr) == cs:
            return alias
    return cs


def _detect_connected_chain_id(
    client_factory: Callable[[str], CSMClient] | None,
) -> int:
    if client_factory is not None:
        return client_factory(ZERO_ADDRESS).chain_id
    return CSMClient(csm_address=ZERO_ADDRESS).chain_id


def _resolve_portfolio_snapshot(client: CSMClient) -> tuple[int, str, Web3, str]:
    """Atomically resolve latest block number, hash, and anchor endpoint."""

    def _read(w3: Web3, rpc_url: str, _chain_id: int) -> tuple[int, str, Web3, str]:
        block = w3.eth.get_block("latest")
        if not block or block.get("number") is None or block.get("hash") is None:
            raise RuntimeError("RPC returned incomplete latest block header.")
        blk_num = int(block["number"])
        blk_hash = Web3.to_hex(block["hash"])
        if not blk_hash or blk_hash == "0x":
            raise RuntimeError("RPC returned empty latest block hash.")
        return blk_num, blk_hash, w3, rpc_url

    return client._call_w3_with_failover(_read, verify_chain_id=True)


def _read_module_total_ops(
    client: CSMClient,
    block_number: int,
    *,
    block_guard: _BlockSnapshotGuard | None = None,
) -> int:
    """Read total operator count for *client* at the pinned *block_number*."""

    def _read(_w3: Web3, contracts: dict[str, Any]) -> int:
        return int(
            contracts["csm"].functions.getNodeOperatorsCount().call(block_identifier=block_number)
        )

    return client._call_with_failover(
        _read,
        block_identifier=block_number,
        block_guard=block_guard,
        verify_chain_id=True,
    )


def _compact_rewards_summary(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "block_number": raw["block_number"],
        "tree_cid": raw["tree_cid"],
        "tree_root": raw["tree_root"],
        "root_verified_onchain": raw["root_verified_onchain"],
        "locally_verified": raw["locally_verified"],
        "found_in_tree": raw["found_in_tree"],
        "claimable_bond_shares": raw["claimable_bond_shares"],
        "claimable_bond_wei": raw["claimable_bond_wei"],
        "claimable_bond_eth": raw["claimable_bond_eth"],
        "unclaimed_rewards_shares": raw["unclaimed_rewards_shares"],
        "unclaimed_rewards_wei": raw["unclaimed_rewards_wei"],
        "unclaimed_rewards_eth": raw["unclaimed_rewards_eth"],
        "has_fee_splits": raw["has_fee_splits"],
        "fee_split_out_shares": raw["fee_split_out_shares"],
        "total_claimable_shares": raw["total_claimable_shares"],
        "total_claimable_eth_wei": raw["total_claimable_eth_wei"],
        "total_claimable_eth": raw["total_claimable_eth"],
        "total_claimable_wsteth": raw["total_claimable_wsteth"],
        "bond_deficit_absorbed": raw["bond_deficit_absorbed"],
        "warnings": list(raw.get("warnings", [])),
        "proof_len": raw["proof_len"],
    }


def render_portfolio_brief(
    portfolio: dict[str, Any],
    fmt: BriefFormat = "markdown",
) -> str | None:
    """Render a deterministic, zero-dependency 5-section health brief from a portfolio dict."""
    if fmt == "none":
        return None
    if fmt not in ("markdown", "text"):
        raise _NonRetryableValidationError(
            f"Unsupported brief_format {fmt!r}. Expected 'markdown', 'text', or 'none'."
        )

    is_md = fmt == "markdown"
    block_number = portfolio.get("block_number")
    block_hash = portfolio.get("block_hash")
    chain_id = portfolio.get("chain_id")
    mode = portfolio.get("mode")
    address = portfolio.get("address")
    status = portfolio.get("portfolio_status")
    partial_failure = bool(portfolio.get("partial_failure"))
    totals_complete = bool(portfolio.get("totals_complete"))
    truncated = bool(portfolio.get("truncated"))
    discovery = portfolio.get("discovery")
    has_discovery_gaps = bool(
        isinstance(discovery, dict)
        and (discovery.get("has_more") or int(discovery.get("failed_count") or 0) > 0)
    )
    incomplete = (not totals_complete) or partial_failure or truncated or has_discovery_gaps

    modules_snap: dict[str, Any] = portfolio.get("modules_snapshot") or {}
    snap_parts = [
        f"{sanitize_external_text(m, max_len=48)}@block {info.get('block_number')}"
        for m, info in modules_snap.items()
    ]
    snap_str = ", ".join(snap_parts) if snap_parts else "none"

    lines: list[str] = []

    # Section 1: Header & Metadata (+ prominent INCOMPLETE SNAPSHOT warning when applicable)
    if is_md:
        lines.append(f"# Lido CSM Operator Portfolio Brief ({status})")
    else:
        lines.append(f"LIDO CSM OPERATOR PORTFOLIO BRIEF ({status})")
        lines.append("=" * 56)

    if incomplete:
        reasons: list[str] = []
        if partial_failure:
            reasons.append("one or more operator/module reads failed")
        if truncated:
            reasons.append(f"truncated at {MAX_PORTFOLIO_OPERATORS} operators")
        if has_discovery_gaps:
            reasons.append("address scan has remaining pages or failed IDs")
        if not reasons:
            reasons.append("some optional lock/debt fields were unavailable")
        banner = f"INCOMPLETE SNAPSHOT: Totals may be incomplete ({'; '.join(reasons)})."
        lines.append(f"> **WARNING: {banner}**" if is_md else f"WARNING: {banner}")

    block_display = str(block_number) if block_number is not None else "unavailable"
    meta_items = [f"Snapshot Block: {block_display}"]
    if block_hash:
        meta_items.append(f"Snapshot Block Hash: {sanitize_external_text(block_hash, max_len=80)}")
    meta_items.extend(
        [
            f"Chain ID: {chain_id}",
            f"Mode: {mode}",
        ]
    )
    if address:
        meta_items.append(f"Address: {address}")
    meta_items.extend(
        [
            f"Status: {status}",
            f"Modules Snapshot: {snap_str}",
            f"Totals Complete: {totals_complete}",
        ]
    )
    if is_md:
        lines.extend(f"- {item}" for item in meta_items)
    else:
        lines.extend(meta_items)
    lines.append("")

    # Section 2: Portfolio Summary Table
    totals: dict[str, Any] = portfolio.get("totals") or {}
    keys_t: dict[str, Any] = totals.get("keys") or {}
    bond_t: dict[str, Any] = totals.get("bond") or {}
    locked_t: dict[str, Any] = totals.get("locked_bond") or {}
    debt_t: dict[str, Any] = totals.get("debt_and_penalties") or {}
    rew_t: dict[str, Any] = totals.get("claimable_rewards") or {}
    rew_shares: dict[str, Any] = rew_t.get("shares") or {}
    rew_eth: dict[str, Any] = rew_t.get("eth_wei") or {}

    summary_rows = [
        (
            "Validators (deposited / added)",
            f"{keys_t.get('total_deposited', 0)} / {keys_t.get('total_added', 0)} "
            f"(unbonded: {keys_t.get('unbonded', 0)}, stuck: {keys_t.get('stuck', 0)})",
        ),
        (
            "Bond Current / Required (ETH)",
            f"{wei_to_eth_str(int(bond_t.get('total_current_wei', '0')))} / "
            f"{wei_to_eth_str(int(bond_t.get('total_required_wei', '0')))} ETH",
        ),
        (
            "Bond Shortfall / Excess (ETH)",
            f"Shortfall {wei_to_eth_str(int(bond_t.get('total_shortfall_wei', '0')))} ETH | "
            f"Excess {wei_to_eth_str(int(bond_t.get('total_excess_wei', '0')))} ETH "
            "(non-offsetting across operators)",
        ),
        (
            "Book Net Margin (ETH)",
            f"{wei_to_eth_str(int(bond_t.get('net_margin_wei', '0')))} ETH (cannot offset deficit)",
        ),
        (
            "Locked Bond (ETH wei, not shares)",
            f"Total {wei_to_eth_str(int(locked_t.get('total_locked_wei', '0')))} ETH "
            f"(active: {wei_to_eth_str(int(locked_t.get('total_active_locked_wei', '0')))}, "
            f"expired: {wei_to_eth_str(int(locked_t.get('total_expired_locked_wei', '0')))}, "
            f"unknown expiry: "
            f"{wei_to_eth_str(int(locked_t.get('total_unknown_expiry_locked_wei', '0')))})",
        ),
        (
            "Bond Debt (ETH wei)",
            f"{wei_to_eth_str(int(debt_t.get('total_bond_debt_wei', '0')))} ETH "
            f"(unknown count: {debt_t.get('bond_debt_unknown_count', 0)})",
        ),
        (
            f"Claimable Rewards [{rew_t.get('rewards_status', 'SKIPPED')}]",
            f"Net {wei_to_eth_str(int(rew_eth.get('total_net_claimable_eth_wei', '0')))} ETH | "
            f"{wei_to_eth_str(int(rew_shares.get('total_net_claimable_shares', '0')))} wstETH "
            f"(fee splits out: "
            f"{wei_to_eth_str(int(rew_shares.get('total_fee_split_out_shares', '0')))} wstETH)",
        ),
    ]

    if is_md:
        lines.append("## Portfolio Summary")
        lines.append("| Metric | Value |")
        lines.append("| :--- | :--- |")
        for metric, val in summary_rows:
            lines.append(f"| {metric} | {val} |")
    else:
        lines.append("PORTFOLIO SUMMARY")
        lines.append("-" * 56)
        for metric, val in summary_rows:
            lines.append(f"  {metric}: {val}")
    lines.append("")

    # Section 3: Per-Operator Breakdown Table
    ops: list[dict[str, Any]] = portfolio.get("operators") or []
    if is_md:
        lines.append("## Operators")
        if not ops:
            lines.append("_No operators matched or loaded._")
        else:
            lines.append(
                "| Module | ID | Status | Curve | Keys (Dep/Add) | Bond Margin (ETH) | "
                "Locked (ETH) | Net Claimable | Roles |"
            )
            lines.append("| :--- | ---: | :--- | ---: | :--- | ---: | ---: | :--- | :--- |")
            for op in ops:
                mod = sanitize_external_text(op.get("module"), max_len=48)
                oid = op.get("node_operator_id")
                st = (op.get("health") or {}).get("status", "UNKNOWN")
                curve = op.get("bond_curve_id")
                k = op.get("keys") or {}
                b = op.get("bond") or {}
                r = op.get("rewards")
                margin_s = wei_to_eth_str(int(b.get("excess_or_deficit_wei", "0")))
                locked_s = wei_to_eth_str(int(b.get("locked_wei", "0")))
                if r is not None:
                    claim_s = (
                        f"{wei_to_eth_str(int(r.get('total_claimable_eth_wei', '0')))} ETH / "
                        f"{wei_to_eth_str(int(r.get('total_claimable_shares', '0')))} wstETH"
                    )
                elif op.get("rewards_error"):
                    claim_s = "ERROR"
                else:
                    claim_s = "SKIPPED"
                roles_s = ",".join(op.get("roles_matched") or []) or "-"
                lines.append(
                    f"| {mod} | {oid} | {st} | {curve} | "
                    f"{k.get('total_deposited', 0)}/{k.get('total_added', 0)} | "
                    f"{margin_s} | {locked_s} | {claim_s} | {roles_s} |"
                )
    else:
        lines.append("OPERATORS")
        lines.append("-" * 56)
        if not ops:
            lines.append("  No operators matched or loaded.")
        else:
            for op in ops:
                mod = sanitize_external_text(op.get("module"), max_len=48)
                oid = op.get("node_operator_id")
                st = (op.get("health") or {}).get("status", "UNKNOWN")
                curve = op.get("bond_curve_id")
                k = op.get("keys") or {}
                b = op.get("bond") or {}
                r = op.get("rewards")
                margin_s = wei_to_eth_str(int(b.get("excess_or_deficit_wei", "0")))
                locked_s = wei_to_eth_str(int(b.get("locked_wei", "0")))
                if r is not None:
                    claim_s = (
                        f"{wei_to_eth_str(int(r.get('total_claimable_eth_wei', '0')))} ETH / "
                        f"{wei_to_eth_str(int(r.get('total_claimable_shares', '0')))} wstETH"
                    )
                elif op.get("rewards_error"):
                    claim_s = "ERROR"
                else:
                    claim_s = "SKIPPED"
                roles_s = ",".join(op.get("roles_matched") or []) or "-"
                lines.append(
                    f"  [{mod} #{oid}] {st} | curve={curve} | "
                    f"keys={k.get('total_deposited', 0)}/{k.get('total_added', 0)} | "
                    f"margin={margin_s} ETH | locked={locked_s} ETH | "
                    f"claimable={claim_s} | roles={roles_s}"
                )
    lines.append("")

    # Section 4: Failed Reads & Warnings
    failed_reads: list[dict[str, Any]] = portfolio.get("failed_reads") or []
    warnings_list: list[str] = portfolio.get("warnings") or []
    lines.append("## Failed Reads & Warnings" if is_md else "FAILED READS & WARNINGS")
    if not is_md:
        lines.append("-" * 56)
    if not failed_reads and not warnings_list:
        lines.append("None." if not is_md else "_None._")
    else:
        for fr in failed_reads:
            mod = sanitize_external_text(fr.get("module"), max_len=48)
            oid = fr.get("node_operator_id")
            stage = sanitize_external_text(fr.get("stage"), max_len=32)
            etype = sanitize_external_text(fr.get("error_type"), max_len=64)
            emsg = sanitize_external_text(fr.get("error"), max_len=200)
            target_s = f"{mod} #{oid}" if oid is not None else f"{mod}"
            bullet = "- " if is_md else "  * "
            lines.append(f"{bullet}[FAILED {stage}] {target_s} ({etype}): {emsg}")
        for w in warnings_list:
            bullet = "- " if is_md else "  * "
            lines.append(f"{bullet}[WARNING] {sanitize_external_text(w, max_len=240)}")
    lines.append("")

    # Section 5: Snapshot Boundary Footer
    footer_note = (
        "This brief is an on-demand, read-only point-in-time snapshot and does not provide "
        "continuous alerting or exit-request notifications. For 24/7 alerting, use "
        "lidofinance/sm-sentinel or RoundBeat."
    )
    if is_md:
        lines.append("## Scope & Monitoring Note")
        lines.append(footer_note)
    else:
        lines.append("SCOPE & MONITORING NOTE")
        lines.append("-" * 56)
        lines.append(f"  {footer_note}")

    return "\n".join(lines)


def get_operator_portfolio(
    *,
    address: str | None = None,
    operators: list[PortfolioOperatorRef] | list[dict[str, Any]] | None = None,
    modules: list[str] | None = None,
    max_scan: int = 1000,
    include_rewards: bool = True,
    brief_format: BriefFormat = "markdown",
    client_factory: Callable[[str], CSMClient] | None = None,
) -> dict[str, Any]:
    """Aggregate read-only health, bond, locks, debt, and rewards across CSM operators.

    Supports two strictly mutually exclusive modes:
    - ``address``: discovers operators across ``modules`` (defaults to ``["0x01", "0x02"]``
      on Mainnet/Hoodi) matching manager, reward, or proposed addresses.
    - ``operators``: inspects an explicit list of ``PortfolioOperatorRef`` entries (capped at 20).
    """
    if not isinstance(include_rewards, bool):
        raise _NonRetryableValidationError(
            f"include_rewards must be a boolean, got {type(include_rewards).__name__}"
        )
    if brief_format not in ("markdown", "text", "none"):
        raise _NonRetryableValidationError(
            f"Invalid brief_format {brief_format!r}. Expected 'markdown', 'text', or 'none'."
        )
    parse_configured_chain_id()
    scan_limit = _validate_bounded_int(max_scan, "max_scan", 1, 2000)

    if address is not None and operators is not None:
        raise _NonRetryableValidationError(
            "Provide either 'address' or 'operators', not both (mutually exclusive)."
        )
    if address is None and operators is None:
        raise _NonRetryableValidationError("Either 'address' or 'operators' must be provided.")

    explicit_refs: list[PortfolioOperatorRef] = []
    target_address: str | None = None
    explicit_module_refs: list[str] | None = None

    if operators is not None:
        if modules is not None:
            raise _NonRetryableValidationError(
                "'modules' cannot be combined with explicit 'operators'."
            )
        if not isinstance(operators, list) or len(operators) == 0:
            raise _NonRetryableValidationError(
                "'operators' must be a non-empty list of {module, node_operator_id} items."
            )
        if len(operators) > MAX_PORTFOLIO_OPERATORS:
            raise _NonRetryableValidationError(
                f"Explicit 'operators' list exceeds hard cap of {MAX_PORTFOLIO_OPERATORS} "
                f"operators (got {len(operators)})."
            )
        for item in operators:
            if isinstance(item, PortfolioOperatorRef):
                explicit_refs.append(item)
            elif isinstance(item, dict):
                try:
                    explicit_refs.append(PortfolioOperatorRef.model_validate(item))
                except Exception as exc:
                    raise _NonRetryableValidationError(
                        f"Invalid operator reference {item!r}: {exc}"
                    ) from exc
            else:
                raise _NonRetryableValidationError(
                    f"Unsupported operator reference type: {type(item).__name__}"
                )
    else:
        assert address is not None
        if not isinstance(address, str) or not Web3.is_address(address.strip()):
            raise _NonRetryableValidationError(f"Invalid Ethereum address: {address!r}")
        target_address = Web3.to_checksum_address(address.strip())
        if modules is not None:
            if not isinstance(modules, list) or len(modules) == 0:
                raise _NonRetryableValidationError(
                    "'modules' must be a non-empty list of module aliases or addresses."
                )
            if len(modules) > MAX_PORTFOLIO_MODULES:
                raise _NonRetryableValidationError(
                    f"'modules' exceeds maximum of {MAX_PORTFOLIO_MODULES} modules "
                    f"(got {len(modules)})."
                )
            explicit_module_refs = [normalize_module(m) for m in modules]

    if client_factory is None:
        from .server import get_client

        factory: Callable[[str], CSMClient] = get_client
    else:
        factory = client_factory

    warnings: list[str] = []
    failed_reads: list[dict[str, Any]] = []
    modules_snapshot: dict[str, dict[str, Any]] = {}
    resolved_clients: dict[str, tuple[str, CSMClient]] = {}  # checksum_csm -> (label, client)
    chain_id: int | None = None
    snapshot_block: int | None = None
    snapshot_block_hash: str | None = None
    snapshot_guard: _BlockSnapshotGuard | None = None
    failed_snapshot_pools: set[tuple[str, ...]] = set()

    def _ensure_portfolio_snapshot(client: CSMClient, mod_label: str) -> int | None:
        nonlocal snapshot_block, snapshot_block_hash, snapshot_guard
        if snapshot_block is not None:
            return snapshot_block
        pool_key = tuple(client._rpc_urls)
        if pool_key in failed_snapshot_pools:
            return None
        try:
            blk_num, blk_hash, anchor_w3, anchor_rpc = _resolve_portfolio_snapshot(client)
        except (ModuleNetworkError, TransactionRequestError):
            raise
        except Exception as exc:
            failed_snapshot_pools.add(pool_key)
            failed_reads.append(
                {
                    "module": mod_label,
                    "node_operator_id": None,
                    "stage": "snapshot",
                    "error_type": type(exc).__name__,
                    "error": sanitize_external_text(exc, max_len=200),
                }
            )
            return None
        snapshot_block = blk_num
        snapshot_block_hash = blk_hash
        snapshot_guard = _BlockSnapshotGuard(block_number=blk_num, block_hash=blk_hash)
        snapshot_guard.register_verified_endpoint(anchor_rpc, anchor_w3)
        return snapshot_block

    def _bind_module(mod_ref: str) -> tuple[str, str, CSMClient]:
        nonlocal chain_id
        client = factory(mod_ref)
        cid = client.chain_id
        csm_addr = Web3.to_checksum_address(client._resolved_csm_address())
        if chain_id is None:
            chain_id = cid
        elif cid != chain_id:
            raise ModuleNetworkError(
                f"Cross-module chain_id mismatch: expected {chain_id}, got {cid} "
                f"for module {mod_ref!r}."
            )
        label = _canonical_module_label(csm_addr, cid)
        if csm_addr not in resolved_clients:
            resolved_clients[csm_addr] = (label, client)
        else:
            label, client = resolved_clients[csm_addr]
        return csm_addr, label, client

    # Resolve target operator queue: list of (csm_addr, mod_label, op_id, roles_matched)
    target_entries: list[tuple[str, str, int, list[str]]] = []
    deduplicated_count = 0
    truncated = False
    omitted_operators: list[dict[str, Any]] = []
    discovery_info: dict[str, Any] | None = None

    if target_address is not None:
        mode = "address"
        if explicit_module_refs is not None:
            module_refs = explicit_module_refs
            modules_source = "EXPLICIT"
        else:
            detected_cid = _detect_connected_chain_id(client_factory)
            if detected_cid in CSM_DEPLOYMENTS:
                module_refs = ["0x01", "0x02"]
                modules_source = "DEFAULT_ALL_MODULES"
            else:
                configured = os.environ.get("LIDO_CSM_ADDRESS", "").strip()
                if configured:
                    module_refs = [normalize_module(configured)]
                    modules_source = "CONFIGURED"
                else:
                    return {
                        "status": "MODULE_REQUIRED",
                        "executable": False,
                        "chain_id": detected_cid,
                        "next_step": (
                            f"Connected chain_id={detected_cid} has no default CSM aliases. "
                            "Supply explicit 'modules' contract address(es) or set "
                            "LIDO_CSM_ADDRESS."
                        ),
                    }

        seen_modules: set[str] = set()
        seen_ops: dict[tuple[str, int], int] = {}
        per_module_discovery: dict[str, dict[str, Any]] = {}
        total_scanned = 0
        any_has_more = False
        next_start_ids: dict[str, int] = {}
        all_failed_discovery_ids: list[dict[str, Any]] = []

        for mod_ref in module_refs:
            try:
                csm_addr, mod_label, client = _bind_module(mod_ref)
            except (ModuleNetworkError, TransactionRequestError):
                raise
            except Exception as exc:
                failed_reads.append(
                    {
                        "module": sanitize_external_text(mod_ref, max_len=48),
                        "node_operator_id": None,
                        "stage": "discovery",
                        "error_type": type(exc).__name__,
                        "error": sanitize_external_text(exc, max_len=200),
                    }
                )
                continue

            if csm_addr in seen_modules:
                continue
            seen_modules.add(csm_addr)

            if snapshot_block is None:
                if _ensure_portfolio_snapshot(client, mod_label) is None:
                    continue
            assert snapshot_block is not None and snapshot_guard is not None

            try:
                total_ops = _read_module_total_ops(
                    client, snapshot_block, block_guard=snapshot_guard
                )
                modules_snapshot[mod_label] = {
                    "csm_address": csm_addr,
                    "block_number": snapshot_block,
                    "total_operators": total_ops,
                }
                found = client.find_node_operators_by_address(
                    target_address,
                    max_scan=scan_limit,
                    start_id=0,
                    block_identifier=snapshot_block,
                    _block_guard=snapshot_guard,
                    _verify_chain_id=True,
                )
                if chain_id is not None and int(found["chain_id"]) != chain_id:
                    with client._lock:
                        client._reset_connection_state()
                    raise TransactionRequestError(
                        "CHAIN_MISMATCH",
                        f"Connected RPC network chain_id={found['chain_id']} changed during "
                        f"portfolio discovery (expected {chain_id}).",
                    )
            except (ModuleNetworkError, TransactionRequestError):
                raise
            except SnapshotReorgError as exc:
                failed_reads.append(
                    {
                        "module": mod_label,
                        "node_operator_id": None,
                        "stage": "snapshot",
                        "error_type": type(exc).__name__,
                        "error": sanitize_external_text(exc, max_len=200),
                    }
                )
                continue
            except Exception as exc:
                failed_reads.append(
                    {
                        "module": mod_label,
                        "node_operator_id": None,
                        "stage": "discovery",
                        "error_type": type(exc).__name__,
                        "error": sanitize_external_text(exc, max_len=200),
                    }
                )
                continue

            per_module_discovery[mod_label] = {
                "csm_address": csm_addr,
                "block_number": snapshot_block,
                "scanned_operators": found["scanned_operators"],
                "total_operators": found["total_operators"],
                "has_more": found["has_more"],
                "next_start_id": found["next_start_id"],
                "failed_count": found["failed_count"],
                "failed_operator_ids": list(found["failed_operator_ids"]),
                "matches_count": found["matches_count"],
            }
            total_scanned += int(found["scanned_operators"])
            if found["has_more"]:
                any_has_more = True
                if found["next_start_id"] is not None:
                    next_start_ids[mod_label] = int(found["next_start_id"])
            for fid in found["failed_operator_ids"]:
                all_failed_discovery_ids.append({"module": mod_label, "node_operator_id": int(fid)})

            for match in found["matches"]:
                oid = int(match["node_operator_id"])
                roles = list(match["roles"])
                key = (csm_addr, oid)
                if key in seen_ops:
                    deduplicated_count += 1
                    existing_idx = seen_ops[key]
                    merged_roles = list(dict.fromkeys([*target_entries[existing_idx][3], *roles]))
                    c_a, m_l, o_i, _ = target_entries[existing_idx]
                    target_entries[existing_idx] = (c_a, m_l, o_i, merged_roles)
                else:
                    seen_ops[key] = len(target_entries)
                    target_entries.append((csm_addr, mod_label, oid, roles))

        if any_has_more:
            warnings.append(
                f"Address scan reached max_scan={scan_limit} on one or more modules "
                f"(next_start_id={next_start_ids}); additional operators may exist beyond the "
                "scanned range."
            )
        if all_failed_discovery_ids:
            warnings.append(
                f"Address discovery encountered {len(all_failed_discovery_ids)} failed "
                "operator read(s); matching operator list may be incomplete."
            )

        discovery_info = {
            "address": target_address,
            "max_scan": scan_limit,
            "scanned_operators": total_scanned,
            "has_more": any_has_more,
            "next_start_id": next_start_ids if any_has_more else None,
            "failed_count": len(all_failed_discovery_ids),
            "failed_operator_ids": all_failed_discovery_ids,
            "per_module": per_module_discovery,
            "note": _DISCOVERY_ROLE_BOUNDARY_NOTE,
        }

        target_entries.sort(key=lambda item: (item[1], item[2]))
        if len(target_entries) > MAX_PORTFOLIO_OPERATORS:
            truncated = True
            omitted = target_entries[MAX_PORTFOLIO_OPERATORS:]
            omitted_operators = [
                {"module": m_l, "node_operator_id": oid} for _, m_l, oid, _ in omitted
            ]
            target_entries = target_entries[:MAX_PORTFOLIO_OPERATORS]
            warnings.append(
                f"Matched {len(target_entries) + len(omitted_operators)} operators; "
                f"truncated to hard cap of {MAX_PORTFOLIO_OPERATORS}. "
                f"Omitted {len(omitted_operators)} operator(s)."
            )
    else:
        mode = "explicit"
        modules_source = "EXPLICIT_OPERATORS"
        seen_ops_explicit: set[tuple[str, int]] = set()
        for ref in explicit_refs:
            try:
                csm_addr, mod_label, client = _bind_module(ref.module)
            except (ModuleNetworkError, TransactionRequestError):
                raise
            except Exception as exc:
                failed_reads.append(
                    {
                        "module": sanitize_external_text(ref.module, max_len=48),
                        "node_operator_id": ref.node_operator_id,
                        "stage": "health",
                        "error_type": type(exc).__name__,
                        "error": sanitize_external_text(exc, max_len=200),
                    }
                )
                continue

            if snapshot_block is None:
                if _ensure_portfolio_snapshot(client, mod_label) is None:
                    continue
            assert snapshot_block is not None and snapshot_guard is not None

            if mod_label not in modules_snapshot:
                try:
                    total_ops = _read_module_total_ops(
                        client, snapshot_block, block_guard=snapshot_guard
                    )
                    modules_snapshot[mod_label] = {
                        "csm_address": csm_addr,
                        "block_number": snapshot_block,
                        "total_operators": total_ops,
                    }
                except (ModuleNetworkError, TransactionRequestError):
                    raise
                except SnapshotReorgError as exc:
                    failed_reads.append(
                        {
                            "module": mod_label,
                            "node_operator_id": ref.node_operator_id,
                            "stage": "snapshot",
                            "error_type": type(exc).__name__,
                            "error": sanitize_external_text(exc, max_len=200),
                        }
                    )
                    continue
                except Exception as exc:
                    failed_reads.append(
                        {
                            "module": mod_label,
                            "node_operator_id": ref.node_operator_id,
                            "stage": "health",
                            "error_type": type(exc).__name__,
                            "error": sanitize_external_text(exc, max_len=200),
                        }
                    )
                    continue

            key = (csm_addr, ref.node_operator_id)
            if key in seen_ops_explicit:
                deduplicated_count += 1
                continue
            seen_ops_explicit.add(key)
            target_entries.append((csm_addr, mod_label, ref.node_operator_id, []))

    # Execute health (+ optional rewards) at each module's locked block_number.
    operator_records: list[dict[str, Any]] = []
    succeeded_health = 0
    succeeded_rewards = 0
    by_status = {"ACTION_REQUIRED": 0, "WARNING": 0, "HEALTHY": 0}

    # Exact integer accumulators
    keys_totals: dict[str, int] = {
        "total_added": 0,
        "total_vetted": 0,
        "total_deposited": 0,
        "total_exited": 0,
        "total_withdrawn": 0,
        "depositable": 0,
        "enqueued": 0,
        "stuck": 0,
        "unbonded": 0,
        "unbonded_to_eject": 0,
    }
    total_current_wei = 0
    total_required_wei = 0
    total_shortfall_wei = 0
    total_excess_wei = 0

    total_active_locked_wei = 0
    total_expired_locked_wei = 0
    total_unknown_expiry_locked_wei = 0
    unknown_expiry_locked_count = 0

    total_bond_debt_wei = 0
    bond_debt_unknown_count = 0

    total_claimable_bond_shares = 0
    total_unclaimed_rewards_shares = 0
    total_fee_split_out_shares = 0
    total_net_claimable_shares = 0

    total_claimable_bond_eth_wei = 0
    total_unclaimed_rewards_eth_wei = 0
    total_net_claimable_eth_wei = 0

    for csm_addr, mod_label, op_id, roles_matched in target_entries:
        _, client = resolved_clients[csm_addr]
        assert snapshot_block is not None and snapshot_guard is not None
        try:
            health_res = client.get_node_operator_health(
                op_id,
                block_identifier=snapshot_block,
                _block_guard=snapshot_guard,
                _verify_chain_id=True,
            )
            if chain_id is not None and int(health_res["chain_id"]) != chain_id:
                with client._lock:
                    client._reset_connection_state()
                raise TransactionRequestError(
                    "CHAIN_MISMATCH",
                    f"Connected RPC network chain_id={health_res['chain_id']} changed during "
                    f"portfolio health read (expected {chain_id}).",
                )
        except (ModuleNetworkError, TransactionRequestError):
            raise
        except SnapshotReorgError as exc:
            failed_reads.append(
                {
                    "module": mod_label,
                    "node_operator_id": op_id,
                    "stage": "snapshot",
                    "error_type": type(exc).__name__,
                    "error": sanitize_external_text(exc, max_len=200),
                }
            )
            continue
        except Exception as exc:
            failed_reads.append(
                {
                    "module": mod_label,
                    "node_operator_id": op_id,
                    "stage": "health",
                    "error_type": type(exc).__name__,
                    "error": sanitize_external_text(exc, max_len=200),
                }
            )
            continue

        succeeded_health += 1
        op_status = health_res["health"]["status"]
        if op_status in by_status:
            by_status[op_status] += 1

        k = health_res["keys"]
        for k_field in keys_totals:
            keys_totals[k_field] += int(k[k_field])

        b = health_res["bond"]
        cur_wei = int(b["current_wei"])
        req_wei = int(b["required_wei"])
        total_current_wei += cur_wei
        total_required_wei += req_wei
        if req_wei > cur_wei:
            total_shortfall_wei += req_wei - cur_wei
        elif cur_wei > req_wei:
            total_excess_wei += cur_wei - req_wei

        locked_wei = int(b["locked_wei"])
        if locked_wei > 0:
            if not b.get("lock_expiry_available", False):
                total_unknown_expiry_locked_wei += locked_wei
                unknown_expiry_locked_count += 1
            elif b.get("locked_expired"):
                total_expired_locked_wei += locked_wei
            else:
                total_active_locked_wei += locked_wei

        if not b.get("bond_info_available", False):
            bond_debt_unknown_count += 1
        else:
            total_bond_debt_wei += int(b["bond_debt_wei"])

        rewards_summary: dict[str, Any] | None = None
        rewards_error: str | None = None
        if include_rewards:
            try:
                raw_rew = client.get_unclaimed_rewards_proof(
                    op_id,
                    block_identifier=snapshot_block,
                    allow_latest_fallback=False,
                    _block_guard=snapshot_guard,
                    _verify_chain_id=True,
                )
                if chain_id is not None and int(raw_rew["chain_id"]) != chain_id:
                    with client._lock:
                        client._reset_connection_state()
                    raise TransactionRequestError(
                        "CHAIN_MISMATCH",
                        f"Connected RPC network chain_id={raw_rew['chain_id']} changed during "
                        f"portfolio rewards read (expected {chain_id}).",
                    )
                rewards_summary = _compact_rewards_summary(raw_rew)
                succeeded_rewards += 1
                total_claimable_bond_shares += int(raw_rew["claimable_bond_shares"])
                total_unclaimed_rewards_shares += int(raw_rew["unclaimed_rewards_shares"])
                total_fee_split_out_shares += int(raw_rew["fee_split_out_shares"])
                total_net_claimable_shares += int(raw_rew["total_claimable_shares"])
                total_claimable_bond_eth_wei += int(raw_rew["claimable_bond_wei"])
                total_unclaimed_rewards_eth_wei += int(raw_rew["unclaimed_rewards_wei"])
                total_net_claimable_eth_wei += int(raw_rew["total_claimable_eth_wei"])
            except (ModuleNetworkError, TransactionRequestError):
                raise
            except SnapshotReorgError as exc:
                rewards_error = sanitize_external_text(exc, max_len=200)
                failed_reads.append(
                    {
                        "module": mod_label,
                        "node_operator_id": op_id,
                        "stage": "snapshot",
                        "error_type": type(exc).__name__,
                        "error": rewards_error,
                    }
                )
            except Exception as exc:
                rewards_error = sanitize_external_text(exc, max_len=200)
                failed_reads.append(
                    {
                        "module": mod_label,
                        "node_operator_id": op_id,
                        "stage": "rewards",
                        "error_type": type(exc).__name__,
                        "error": rewards_error,
                    }
                )

        record: dict[str, Any] = {
            "module": mod_label,
            "csm_address": csm_addr,
            "node_operator_id": op_id,
            "block_number": health_res["block_number"],
            "bond_curve_id": health_res["bond_curve_id"],
            "roles_matched": roles_matched,
            "health": health_res["health"],
            "bond_assessment": health_res["bond_assessment"],
            "keys": health_res["keys"],
            "bond": health_res["bond"],
            "rewards": rewards_summary,
        }
        if rewards_error is not None:
            record["rewards_error"] = rewards_error
        operator_records.append(record)

    if (
        snapshot_guard is not None
        and snapshot_block is not None
        and snapshot_block_hash is not None
    ):
        final_failures = snapshot_guard.verify_all_endpoints_final()
        for _rpc_url, final_exc in final_failures:
            failed_reads.append(
                {
                    "module": "portfolio",
                    "node_operator_id": None,
                    "stage": "snapshot",
                    "error_type": type(final_exc).__name__,
                    "error": sanitize_external_text(final_exc, max_len=200),
                }
            )
            warnings.append(
                f"Portfolio snapshot block {snapshot_block} hash verification failed "
                f"({type(final_exc).__name__}); chain state may have reorged during "
                "reads—retry request."
            )

    partial_failure = len(failed_reads) > 0
    has_discovery_gaps = bool(
        discovery_info is not None
        and (discovery_info["has_more"] or discovery_info["failed_count"] > 0)
    )

    if not include_rewards:
        rewards_status = "SKIPPED"
    elif (
        partial_failure
        or truncated
        or has_discovery_gaps
        or succeeded_rewards < len(target_entries)
    ):
        rewards_status = "PARTIAL"
    else:
        rewards_status = "COMPLETE"

    totals_complete = (
        (not partial_failure)
        and (not truncated)
        and (not has_discovery_gaps)
        and bond_debt_unknown_count == 0
        and unknown_expiry_locked_count == 0
    )

    if bond_debt_unknown_count > 0:
        warnings.append(
            f"Bond debt was unavailable for {bond_debt_unknown_count} operator(s); "
            "total_bond_debt_wei may understate total debt."
        )
    if unknown_expiry_locked_count > 0:
        warnings.append(
            f"Lock expiry was unavailable for {unknown_expiry_locked_count} operator(s) "
            "with recorded locked bond."
        )
    if partial_failure:
        warnings.append(
            f"{len(failed_reads)} read(s) failed; review failed_reads before relying on totals."
        )

    if by_status["ACTION_REQUIRED"] > 0:
        portfolio_status = "ACTION_REQUIRED"
    elif by_status["WARNING"] > 0 or partial_failure or truncated or has_discovery_gaps:
        portfolio_status = "WARNING"
    elif len(operator_records) == 0:
        portfolio_status = "EMPTY"
    else:
        portfolio_status = "HEALTHY"

    total_locked_wei = (
        total_active_locked_wei + total_expired_locked_wei + total_unknown_expiry_locked_wei
    )
    net_margin_wei = total_current_wei - total_required_wei

    portfolio: dict[str, Any] = {
        "chain_id": chain_id,
        "block_number": snapshot_block,
        "block_hash": snapshot_block_hash,
        "mode": mode,
        "address": target_address,
        "modules_source": modules_source,
        "modules_snapshot": modules_snapshot,
        "discovery": discovery_info,
        "portfolio_status": portfolio_status,
        "partial_failure": partial_failure,
        "totals_complete": totals_complete,
        "truncated": truncated,
        "deduplicated_count": deduplicated_count,
        "omitted_operators": omitted_operators,
        "counts": {
            "succeeded_health": succeeded_health,
            "succeeded_rewards": succeeded_rewards,
            "failed_reads": len(failed_reads),
            "by_status": by_status,
        },
        "totals": {
            "keys": keys_totals,
            "bond": {
                "unit": "eth_wei",
                "total_current_wei": str(total_current_wei),
                "total_current_eth": wei_to_eth(total_current_wei),
                "total_required_wei": str(total_required_wei),
                "total_required_eth": wei_to_eth(total_required_wei),
                "total_shortfall_wei": str(total_shortfall_wei),
                "total_shortfall_eth": wei_to_eth(total_shortfall_wei),
                "total_excess_wei": str(total_excess_wei),
                "total_excess_eth": wei_to_eth(total_excess_wei),
                "net_margin_wei": str(net_margin_wei),
                "net_margin_eth": wei_to_eth(net_margin_wei),
                "net_margin_note": _NET_MARGIN_NOTE,
            },
            "locked_bond": {
                "unit": "eth_wei",
                "total_active_locked_wei": str(total_active_locked_wei),
                "total_active_locked_eth": wei_to_eth(total_active_locked_wei),
                "total_expired_locked_wei": str(total_expired_locked_wei),
                "total_expired_locked_eth": wei_to_eth(total_expired_locked_wei),
                "total_unknown_expiry_locked_wei": str(total_unknown_expiry_locked_wei),
                "total_unknown_expiry_locked_eth": wei_to_eth(total_unknown_expiry_locked_wei),
                "total_locked_wei": str(total_locked_wei),
                "total_locked_eth": wei_to_eth(total_locked_wei),
            },
            "debt_and_penalties": {
                "unit": "eth_wei",
                "total_bond_debt_wei": str(total_bond_debt_wei),
                "total_bond_debt_eth": wei_to_eth(total_bond_debt_wei),
                "bond_debt_unknown_count": bond_debt_unknown_count,
            },
            "claimable_rewards": {
                "rewards_status": rewards_status,
                "shares": {
                    "unit": "steth_shares",
                    "total_claimable_bond_shares": str(total_claimable_bond_shares),
                    "total_claimable_bond_wsteth": wei_to_eth(total_claimable_bond_shares),
                    "total_unclaimed_rewards_shares": str(total_unclaimed_rewards_shares),
                    "total_unclaimed_rewards_wsteth": wei_to_eth(total_unclaimed_rewards_shares),
                    "total_fee_split_out_shares": str(total_fee_split_out_shares),
                    "total_fee_split_out_wsteth": wei_to_eth(total_fee_split_out_shares),
                    "total_net_claimable_shares": str(total_net_claimable_shares),
                    "total_net_claimable_wsteth": wei_to_eth(total_net_claimable_shares),
                },
                "eth_wei": {
                    "unit": "eth_wei",
                    "total_claimable_bond_eth_wei": str(total_claimable_bond_eth_wei),
                    "total_claimable_bond_eth": wei_to_eth(total_claimable_bond_eth_wei),
                    "total_unclaimed_rewards_eth_wei": str(total_unclaimed_rewards_eth_wei),
                    "total_unclaimed_rewards_eth": wei_to_eth(total_unclaimed_rewards_eth_wei),
                    "total_net_claimable_eth_wei": str(total_net_claimable_eth_wei),
                    "total_net_claimable_eth": wei_to_eth(total_net_claimable_eth_wei),
                },
            },
        },
        "operators": operator_records,
        "failed_reads": failed_reads,
        "warnings": warnings,
    }
    portfolio["health_brief"] = render_portfolio_brief(portfolio, fmt=brief_format)
    return portfolio
