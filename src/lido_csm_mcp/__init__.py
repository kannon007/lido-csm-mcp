"""Lido Community Staking Module (CSM v3) Non-Custodial MCP Server & CLI."""

from .abi import eth_to_wei, resolve_csm_address, wei_to_eth
from .client import CSMClient, classify_deposit_queue_diagnosis, classify_operator_health
from .merkle import extract_oz_merkle_proof, fetch_merkle_tree_json
from .ops_builder import CSMOpsBuilder, build_cast_ledger_command, build_safe_tx_batch
from .server import create_mcp_server, resolve_mode

__version__ = "0.3.1"

__all__ = [
    "__version__",
    "CSMClient",
    "CSMOpsBuilder",
    "create_mcp_server",
    "resolve_mode",
    "resolve_csm_address",
    "eth_to_wei",
    "wei_to_eth",
    "classify_operator_health",
    "classify_deposit_queue_diagnosis",
    "extract_oz_merkle_proof",
    "fetch_merkle_tree_json",
    "build_safe_tx_batch",
    "build_cast_ledger_command",
]
