"""Centralized security primitives: pinned locators, redaction, sanitization, and allowlists."""

from __future__ import annotations

import os
import re
import urllib.parse
from typing import Any

from web3 import Web3

# Canonical LidoLocator proxy addresses hard-pinned per supported chain.
# Never overridable via MCP tool arguments.
PINNED_LIDO_LOCATORS: dict[int, str] = {
    1: "0xC1d0b3DE6792Bf6b4b37EccdcC24e45978Cfd2Eb",  # Ethereum Mainnet
    560048: "0xe2EF9536DAAAEBFf5b1c130957AB3E80056b06D8",  # Ethereum Hoodi Testnet
}

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_WHITESPACE_RE = re.compile(r"\s+")
_SAFE_LABEL_RE = re.compile(r"[^A-Za-z0-9 _.:/()#-]")
_POSITIVE_ASCII_INT_RE = re.compile(r"\A[1-9][0-9]*\Z", re.ASCII)
_UINT256_MAX = (1 << 256) - 1
_UINT256_MAX_DEC_LEN = len(str(_UINT256_MAX))
_UNSET: Any = object()


def resolve_pinned_lido_locator(chain_id: int) -> str:
    """Return the pinned ``LidoLocator`` checksum address for ``chain_id``.

    - For Ethereum Mainnet (``1``) and Hoodi (``560048``), always returns the
      hard-pinned official LidoLocator address (cannot be overridden by env or MCP).
    - For unknown/custom chains (e.g., local devnets), fails closed unless an
      explicit ``LIDO_LOCATOR_ADDRESS`` environment variable is configured.
    """
    if isinstance(chain_id, bool) or not isinstance(chain_id, int) or chain_id <= 0:
        raise ValueError(f"Invalid chain_id: {chain_id!r}")

    pinned = PINNED_LIDO_LOCATORS.get(chain_id)
    if pinned is not None:
        return Web3.to_checksum_address(pinned)

    env_locator = os.environ.get("LIDO_LOCATOR_ADDRESS", "").strip()
    if env_locator:
        if not Web3.is_address(env_locator):
            raise ValueError(f"Invalid LIDO_LOCATOR_ADDRESS: {env_locator!r}")
        return Web3.to_checksum_address(env_locator)

    raise ValueError(
        f"Unsupported chain_id {chain_id}: no pinned LidoLocator anchor configured. "
        "Refusing to prepare unsigned transactions on an unverified chain "
        "(set LIDO_LOCATOR_ADDRESS explicitly for custom devnets)."
    )


def format_address_groups(address: str, group_size: int = 4) -> str:
    """Format an EIP-55 checksum Ethereum address into space-separated hex groups.

    Example: ``0x c143 c442 d848 33D7 8D3B 99B5 99c2 3483 3165 390D``
    for reliable visual comparison on Ledger hardware screens.
    """
    if not isinstance(address, str) or not Web3.is_address(address):
        raise ValueError(f"Invalid Ethereum address for grouping: {address!r}")
    cs = Web3.to_checksum_address(address)
    body = cs[2:]
    groups = [body[i : i + group_size] for i in range(0, len(body), group_size)]
    return "0x " + " ".join(groups)


def redact_url(url: str | None) -> str:
    """Redact credentials, API key paths, and query parameters from an HTTP(S) URL.

    Returns only ``scheme://host[:port]`` so secrets embedded in ``ETH_RPC_URL`` or
    ``IPFS_GATEWAY_URL`` never leak into MCP tool outputs, logs, or exceptions.
    """
    if not url or not isinstance(url, str):
        return "<redacted>"
    cleaned = url.strip()
    if not cleaned:
        return "<redacted>"
    try:
        parsed = urllib.parse.urlparse(cleaned)
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname
        if not scheme or not host:
            return "<redacted>"
        host_fmt = f"[{host}]" if ":" in host else host
        port_part = f":{parsed.port}" if parsed.port is not None else ""
        return f"{scheme}://{host_fmt}{port_part}"
    except Exception:
        return "<redacted>"


def sanitize_external_text(value: Any, *, max_len: int = 200, strict_label: bool = False) -> str:
    """Sanitize untrusted on-chain, RPC, or IPFS text before returning to an LLM.

    Strips ASCII/Unicode control characters, collapses whitespace, optionally
    restricts to a safe label character set, and truncates to ``max_len``.
    """
    raw = str(value) if value is not None else ""
    # Redact any embedded http(s) URLs that may carry RPC/IPFS API keys.
    raw = re.sub(
        r"https?://[^\s'\"<>]+",
        lambda m: redact_url(m.group(0)),
        raw,
    )
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if strict_label:
        cleaned = _SAFE_LABEL_RE.sub("", cleaned).strip()
    if len(cleaned) > max_len:
        return cleaned[: max(1, max_len - 3)].rstrip() + "..."
    return cleaned


def parse_allowed_operator_ids(raw: str | None = None) -> frozenset[int] | None:
    """Parse an optional comma-separated allowlist of permitted Node Operator IDs.

    Reads ``raw`` if provided, otherwise checks ``LIDO_CSM_OPERATOR_IDS``.
    Returns ``None`` when no allowlist is configured, or a non-empty
    ``frozenset[int]`` when configured.
    """
    source = raw if raw is not None else os.environ.get("LIDO_CSM_OPERATOR_IDS")
    if source is None:
        return None
    stripped = source.strip()
    if not stripped:
        return None

    ids: set[int] = set()
    for part in stripped.split(","):
        token = part.strip()
        if not token:
            continue
        if not (token.isascii() and token.isdigit()):
            raise ValueError(
                f"Invalid operator ID in LIDO_CSM_OPERATOR_IDS / --allowed-operators: {token!r}"
            )
        ids.add(int(token))

    if not ids:
        raise ValueError("Allowed operator IDs list must contain at least one integer ID.")
    return frozenset(ids)


class TransactionRequestError(ValueError):
    """A controlled rejection safe to expose without RPC diagnostics."""

    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


def parse_configured_chain_id(raw: object = _UNSET) -> int | None:
    """Parse the optional ``LIDO_CSM_CHAIN_ID`` fail-closed network lock.

    Returns ``None`` when unset. Rejects empty strings, whitespace, signs,
    leading zeros, non-decimal/non-ASCII digits, booleans, non-strings, and
    values above ``UINT256_MAX`` with ``TransactionRequestError("INVALID_CHAIN_ID", ...)``.
    """
    source = os.environ.get("LIDO_CSM_CHAIN_ID") if raw is _UNSET else raw
    if source is None:
        return None
    if (
        not isinstance(source, str)
        or len(source) > _UINT256_MAX_DEC_LEN
        or not _POSITIVE_ASCII_INT_RE.fullmatch(source)
    ):
        raise TransactionRequestError(
            "INVALID_CHAIN_ID",
            "LIDO_CSM_CHAIN_ID must be a positive ASCII decimal integer (e.g. 1 or 560048).",
        )
    chain_id = int(source)
    if chain_id > _UINT256_MAX:
        raise TransactionRequestError(
            "INVALID_CHAIN_ID",
            "LIDO_CSM_CHAIN_ID must be a positive ASCII decimal integer (e.g. 1 or 560048).",
        )
    return chain_id


def enforce_allowed_operator_id(
    node_operator_id: int,
    allowed_ids: frozenset[int] | None = None,
) -> None:
    """Raise ``ValueError`` if an operator allowlist is active and excludes ``node_operator_id``."""
    effective = allowed_ids if allowed_ids is not None else parse_allowed_operator_ids()
    if effective is not None and node_operator_id not in effective:
        raise TransactionRequestError(
            "OPERATOR_SCOPE_DENIED",
            f"Node Operator #{node_operator_id} is blocked by LIDO_CSM_OPERATOR_IDS allowlist "
            "Do not retry with a different operator.",
        )


OperatorScope = tuple[int, str, int]


def operator_scopes() -> frozenset[OperatorScope] | None:
    """Optional additional transaction restriction. Never widen a numeric allowlist."""
    from .abi import resolve_csm_address

    raw = os.environ.get("LIDO_CSM_OPERATOR_SCOPES")
    if raw is None:
        return None
    scopes = set()
    for item in raw.split(","):
        match = re.fullmatch(r"([0-9]+):([^:,]+):([0-9]+)", item.strip())
        if not match or not int(match[1]):
            raise ValueError("LIDO_CSM_OPERATOR_SCOPES requires chain:module:operator entries.")
        chain = int(match[1])
        scopes.add((chain, resolve_csm_address(match[2], chain_id=chain), int(match[3])))
    return frozenset(scopes)
