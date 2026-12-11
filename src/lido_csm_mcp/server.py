"""MCP server factory, mode gating, stderr logging, and bounded client cache."""

from __future__ import annotations

import logging
import os
import sys
import threading
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from mcp.types import ToolAnnotations

if TYPE_CHECKING:
    from .client import CSMClient

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover - mcp 1.x fallback
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[attr-defined,no-redef]

READ_ONLY_ANNOTATIONS = ToolAnnotations.model_validate(
    {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
)

VALID_MODES: tuple[str, ...] = ("read-only", "full")
CLIENT_CACHE_MAX_SIZE = 16

_CLIENT_CACHE: OrderedDict[str, CSMClient] = OrderedDict()
_CLIENT_CACHE_LOCK = threading.Lock()


def configure_stderr_logging() -> logging.Logger:
    """Configure the ``lido_csm_mcp`` logger to emit exclusively to ``sys.stderr``.

    Idempotent: calling multiple times will not attach duplicate handlers and never
    writes to ``sys.stdout`` (preserving JSON-RPC stdio framing).
    """
    log = logging.getLogger("lido_csm_mcp")
    log.propagate = False
    if log.level == logging.NOTSET:
        log.setLevel(logging.INFO)

    has_stderr_handler = any(
        isinstance(handler, logging.StreamHandler)
        and getattr(handler, "stream", None) is sys.stderr
        for handler in log.handlers
    )
    if not has_stderr_handler:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        log.addHandler(handler)

    return log


def resolve_mode(mode: str | None = None) -> str:
    """Resolve and validate the server/CLI mode (``'read-only'`` or ``'full'``)."""
    if mode is not None:
        if not isinstance(mode, str):
            raise ValueError(f"Invalid mode {mode!r}. Expected one of: {', '.join(VALID_MODES)}.")
        effective = mode.strip().lower()
    else:
        effective = os.environ.get("LIDO_CSM_MODE", "full").strip().lower()

    if effective not in VALID_MODES:
        raise ValueError(f"Invalid mode {effective!r}. Expected one of: {', '.join(VALID_MODES)}.")
    return effective


def clear_client_cache() -> None:
    """Clear the bounded thread-safe ``CSMClient`` cache."""
    with _CLIENT_CACHE_LOCK:
        _CLIENT_CACHE.clear()


def get_client(module: str | None = None) -> CSMClient:
    """Return a cached, thread-safe ``CSMClient`` for the requested module or address."""
    from .abi import resolve_csm_address
    from .client import CSMClient

    if module is not None and module.strip():
        resolved_addr = resolve_csm_address(module)
    else:
        env_csm = os.environ.get("LIDO_CSM_ADDRESS", "").strip()
        resolved_addr = resolve_csm_address(env_csm if env_csm else "0x01")

    env_rpc = os.environ.get("ETH_RPC_URL", "").strip()
    cache_key = f"{resolved_addr}|{env_rpc}" if env_rpc else resolved_addr

    with _CLIENT_CACHE_LOCK:
        cached = _CLIENT_CACHE.get(cache_key)
        if cached is not None:
            _CLIENT_CACHE.move_to_end(cache_key)
            return cached

        client = CSMClient(csm_address=resolved_addr)
        _CLIENT_CACHE[cache_key] = client
        _CLIENT_CACHE.move_to_end(cache_key)
        while len(_CLIENT_CACHE) > CLIENT_CACHE_MAX_SIZE:
            _CLIENT_CACHE.popitem(last=False)
        return client


def create_mcp_server(mode: str | None = None) -> MCPServer:
    """Create a Lido CSM v3 MCP server with tools gated by ``mode``.

    - ``read-only``: registers only the 6 Part 1 read-only inspection tools.
    - ``full``: registers all 6 Part 1 tools plus the 3 Part 2 non-custodial
      unsigned transaction preparation tools.
    """
    effective_mode = resolve_mode(mode)
    instructions = (
        "Non-custodial MCP server for Lido Community Staking Module (CSM v3: 0x01 & 0x02). "
        f"Running in '{effective_mode}' mode. Never holds private keys or broadcasts transactions."
    )
    server = MCPServer(name="lido-csm-mcp", instructions=instructions)

    @server.tool(annotations=READ_ONLY_ANNOTATIONS)
    def get_csm_module_summary(module: str = "0x01") -> dict[str, Any]:
        """Get protocol-level summary for a Lido CSM v3 module ('0x01', '0x02', or address)."""
        return get_client(module).get_csm_module_summary()

    @server.tool(annotations=READ_ONLY_ANNOTATIONS)
    def get_node_operator_health(
        node_operator_id: int,
        module: str = "0x01",
    ) -> dict[str, Any]:
        """Get atomic health, bond, key counts, locks, and alerts for a CSM node operator."""
        return get_client(module).get_node_operator_health(node_operator_id)

    @server.tool(annotations=READ_ONLY_ANNOTATIONS)
    def estimate_next_keys_bond(
        node_operator_id: int,
        additional_keys: int = 1,
        module: str = "0x01",
    ) -> dict[str, Any]:
        """Estimate required additional bond for uploading N new validator keys."""
        return get_client(module).estimate_next_keys_bond(
            node_operator_id=node_operator_id,
            additional_keys=additional_keys,
        )

    @server.tool(annotations=READ_ONLY_ANNOTATIONS)
    def find_node_operators_by_address(
        address: str,
        max_scan: int = 700,
        start_id: int = 0,
        module: str = "0x01",
    ) -> dict[str, Any]:
        """Find CSM node operator IDs where address is manager, reward, or proposed role."""
        return get_client(module).find_node_operators_by_address(
            address=address,
            max_scan=max_scan,
            start_id=start_id,
        )

    @server.tool(annotations=READ_ONLY_ANNOTATIONS)
    def scan_at_risk_operators(
        limit: int = 20,
        max_scan: int = 200,
        start_id: int = 0,
        module: str = "0x01",
    ) -> dict[str, Any]:
        """Batch-scan node operators and return those flagged ACTION_REQUIRED or WARNING."""
        return get_client(module).scan_at_risk_operators(
            limit=limit,
            max_scan=max_scan,
            start_id=start_id,
        )

    @server.tool(annotations=READ_ONLY_ANNOTATIONS)
    def get_unclaimed_rewards_proof(
        node_operator_id: int,
        module: str = "0x01",
    ) -> dict[str, Any]:
        """Fetch and verify the IPFS Merkle proof and compute net claimable rewards/bond."""
        return get_client(module).get_unclaimed_rewards_proof(node_operator_id)

    @server.tool(annotations=READ_ONLY_ANNOTATIONS)
    def diagnose_deposit_queue(
        module: str = "0x02",
        node_operator_id: int | None = None,
    ) -> dict[str, Any]:
        """Diagnose why CSM validator keys are waiting for deposits.

        Reads Lido buffered ETH, WithdrawalQueue unfinalized stETH, StakingRouter
        module shares/caps across all modules, and optional operator queue state.
        """
        return get_client(module).diagnose_deposit_queue(
            node_operator_id=node_operator_id,
        )

    if effective_mode == "full":

        @server.tool(annotations=READ_ONLY_ANNOTATIONS)
        def prepare_bond_topup_tx(
            node_operator_id: int,
            amount_eth: str | float | None = None,
            module: str = "0x01",
        ) -> dict[str, Any]:
            """Prepare an unsigned CSAccounting.depositETH bond top-up transaction.

            Omit ``amount_eth`` (leave it null) when covering a bond deficit so
            the server auto-calculates exact deficit + 0.0001 ETH stETH-rounding
            safety buffer. Pass ``amount_eth`` as a decimal string only when the
            operator requests a specific custom deposit amount.
            """
            from .ops_builder import CSMOpsBuilder

            builder = CSMOpsBuilder(get_client(module))
            return builder.prepare_bond_topup_tx(
                node_operator_id=node_operator_id,
                amount_eth=amount_eth,
            )

        @server.tool(annotations=READ_ONLY_ANNOTATIONS)
        def prepare_claim_rewards_tx(
            node_operator_id: int,
            amount: str | float | None = None,
            asset: str = "steth",
            module: str = "0x01",
        ) -> dict[str, Any]:
            """Prepare an unsigned CSAccounting rewards/bond claim transaction.

            Omit ``amount`` (leave it null) for a rebase-safe full claim
            (encodes ``UINT256_MAX``). Pass ``amount`` as a decimal string only
            when requesting a partial claim.
            """
            from .ops_builder import CSMOpsBuilder

            builder = CSMOpsBuilder(get_client(module))
            return builder.prepare_claim_rewards_tx(
                node_operator_id=node_operator_id,
                amount=amount,
                asset=asset,
            )

        @server.tool(annotations=READ_ONLY_ANNOTATIONS)
        def prepare_address_handover_tx(
            node_operator_id: int,
            role: str = "manager",
            action: str = "confirm",
            proposed_address: str | None = None,
            module: str = "0x01",
        ) -> dict[str, Any]:
            """Prepare an unsigned CSModule manager/reward address handover transaction."""
            from .ops_builder import CSMOpsBuilder

            builder = CSMOpsBuilder(get_client(module))
            return builder.prepare_address_handover_tx(
                node_operator_id=node_operator_id,
                role=role,
                action=action,
                proposed_address=proposed_address,
            )

    return server
