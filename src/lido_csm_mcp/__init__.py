"""Lido Community Staking Module (CSM v3) Non-Custodial MCP Server & CLI."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from ._version import __version__

if TYPE_CHECKING:
    from .abi import eth_to_wei, resolve_csm_address, wei_to_eth
    from .client import CSMClient
    from .merkle import extract_oz_merkle_proof, fetch_merkle_tree_json
    from .operator_diagnostics import classify_operator_health
    from .ops_builder import CSMOpsBuilder, build_cast_ledger_command, build_safe_tx_batch
    from .portfolio import (
        PortfolioOperatorRef,
        get_operator_portfolio,
        render_portfolio_brief,
    )
    from .queue_diagnosis import classify_deposit_queue_diagnosis
    from .security import (
        PINNED_LIDO_LOCATORS,
        format_address_groups,
        parse_allowed_operator_ids,
        parse_configured_chain_id,
        redact_url,
        resolve_pinned_lido_locator,
        sanitize_external_text,
    )
    from .server import create_mcp_server, resolve_mode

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
    "PortfolioOperatorRef",
    "get_operator_portfolio",
    "render_portfolio_brief",
    "PINNED_LIDO_LOCATORS",
    "resolve_pinned_lido_locator",
    "format_address_groups",
    "redact_url",
    "sanitize_external_text",
    "parse_allowed_operator_ids",
    "parse_configured_chain_id",
]

# Keep CLI help, version and read-only rejection independent of the two SDKs.
_EXPORTS = {
    "abi": ("eth_to_wei", "resolve_csm_address", "wei_to_eth"),
    "client": ("CSMClient",),
    "operator_diagnostics": ("classify_operator_health",),
    "queue_diagnosis": ("classify_deposit_queue_diagnosis",),
    "merkle": ("extract_oz_merkle_proof", "fetch_merkle_tree_json"),
    "ops_builder": ("CSMOpsBuilder", "build_cast_ledger_command", "build_safe_tx_batch"),
    "portfolio": ("PortfolioOperatorRef", "get_operator_portfolio", "render_portfolio_brief"),
    "security": (
        "PINNED_LIDO_LOCATORS",
        "format_address_groups",
        "parse_allowed_operator_ids",
        "parse_configured_chain_id",
        "redact_url",
        "resolve_pinned_lido_locator",
        "sanitize_external_text",
    ),
    "server": ("create_mcp_server", "resolve_mode"),
}


def __getattr__(name: str) -> Any:
    for module, names in _EXPORTS.items():
        if name in names:
            value = getattr(import_module(f".{module}", __name__), name)
            globals()[name] = value
            return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
