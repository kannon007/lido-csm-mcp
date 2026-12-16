"""Hardened IPFS Merkle tree fetcher and OpenZeppelin standard-v1 full-tree verifier."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import threading
import time
import urllib.parse
from collections import OrderedDict
from typing import Any

import requests
from eth_abi import encode as abi_encode
from web3 import Web3

from .abi import UINT256_MAX
from .security import redact_url, sanitize_external_text

logger = logging.getLogger("lido_csm_mcp")

DEFAULT_IPFS_GATEWAYS: tuple[str, ...] = (
    "https://gateway.pinata.cloud/ipfs/{cid}",
    "https://w3s.link/ipfs/{cid}",
    "https://ipfs.io/ipfs/{cid}",
)

MAX_IPFS_RESPONSE_BYTES = 20 * 1024 * 1024
IPFS_CACHE_MAX_ENTRIES = 8
MAX_REDIRECT_HOPS = 3

_CHUNK_SIZE = 65536
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CIDV0_RE = re.compile(r"\AQm[1-9A-HJ-NP-Za-km-z]{44}\Z")
_CIDV1_BASE32_RE = re.compile(r"\Ab[a-z2-7]{50,128}\Z")
_BYTES32_HEX_RE = re.compile(r"\A0x[0-9a-fA-F]{64}\Z")

# Cache keyed by (cid, expected_root_lower_or_none) so verified roots never cross-contaminate.
_IPFS_CACHE: OrderedDict[tuple[str, str | None], dict[str, Any]] = OrderedDict()
_IPFS_CACHE_LOCK = threading.Lock()


def clear_ipfs_cache() -> None:
    """Clear the bounded in-memory IPFS Merkle tree cache."""
    with _IPFS_CACHE_LOCK:
        _IPFS_CACHE.clear()


def validate_cid(cid: str) -> str:
    """Validate an IPFS CIDv0 (Qm...) or base32 CIDv1 (b...) string."""
    if not isinstance(cid, str):
        raise ValueError(f"Invalid IPFS CID type: {type(cid).__name__}")
    cleaned = cid.strip()
    if _CIDV0_RE.fullmatch(cleaned) or _CIDV1_BASE32_RE.fullmatch(cleaned):
        return cleaned
    raise ValueError(f"Invalid IPFS CID: {sanitize_external_text(cid, max_len=80)!r}")


def _is_non_global_ip_literal(host: str) -> bool:
    """Return True if ``host`` parses as an IP literal that is not globally routable."""
    if host.isascii() and (host.isdigit() or host.startswith(("0x", "0X"))):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return not ip.is_global


def validate_gateway_url(url_template: str, *, allow_loopback: bool = True) -> str:
    """Validate an IPFS gateway URL or template.

    Allows ``https://`` on public hosts (blocking non-global IP literals such as
    ``169.254.169.254``, RFC1918, IPv4-mapped IPv6, and integer IP literals), or
    ``http(s)://`` strictly for loopback hosts when ``allow_loopback=True``.
    """
    if not isinstance(url_template, str) or not url_template.strip():
        raise ValueError("Invalid IPFS gateway URL: empty")
    cleaned = url_template.strip()
    parsed = urllib.parse.urlparse(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()

    if scheme not in ("http", "https"):
        raise ValueError(f"Disallowed IPFS gateway URL scheme {scheme!r} (not allowed)")

    if not host:
        raise ValueError("IPFS gateway URL missing hostname")

    if host in _LOOPBACK_HOSTS:
        if not allow_loopback:
            raise ValueError("Disallowed redirect to loopback host from remote IPFS gateway")
        return cleaned

    if _is_non_global_ip_literal(host):
        raise ValueError("Disallowed non-global IP address in IPFS gateway URL")

    if scheme == "https":
        return cleaned

    raise ValueError(
        "Disallowed IPFS gateway URL scheme or host. "
        "Only https:// on public hosts or http(s):// on loopback (127.0.0.1, localhost, ::1) "
        "is permitted."
    )


def _validate_redirect_target(
    current_url: str,
    location: str,
    *,
    initial_is_loopback: bool,
) -> str:
    """Resolve and validate a single HTTP 3xx redirect target against SSRF and downgrade."""
    resolved = urllib.parse.urljoin(current_url, location)
    cur_scheme = urllib.parse.urlparse(current_url).scheme.lower()
    new_scheme = urllib.parse.urlparse(resolved).scheme.lower()
    if cur_scheme == "https" and new_scheme != "https":
        raise ValueError("Disallowed HTTPS-to-HTTP redirect downgrade on IPFS gateway")
    return validate_gateway_url(resolved, allow_loopback=initial_is_loopback)


def _fetch_url_bytes(url: str, *, timeout: int, max_bytes: int) -> bytes:
    """Fetch bounded response bytes over HTTP(S) using ``requests`` with strict redirect checks.

    Uses ``requests.Session`` (which natively honors system proxies and mounts only http/https
    adapters) with ``allow_redirects=False`` and ``stream=True`` so 3xx responses are validated
    hop-by-hop and closed without ever reading their bodies.
    """
    initial_host = (urllib.parse.urlparse(url).hostname or "").lower()
    initial_is_loopback = initial_host in _LOOPBACK_HOSTS
    deadline_budget = max(float(timeout) * 2.0, 15.0)
    deadline = time.monotonic() + deadline_budget
    current_url = url

    with requests.Session() as session:
        for hop in range(MAX_REDIRECT_HOPS + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"IPFS response exceeded total deadline ({deadline_budget:.0f}s)"
                )
            req_timeout = min(float(timeout), remaining)

            with session.get(
                current_url,
                headers={"User-Agent": "lido-csm-mcp/0.4"},
                timeout=(req_timeout, req_timeout),
                allow_redirects=False,
                stream=True,
            ) as resp:
                if 300 <= resp.status_code < 400:
                    location = resp.headers.get("Location") or resp.headers.get("URI")
                    if not location:
                        raise ValueError(
                            f"IPFS redirect ({resp.status_code}) missing Location header"
                        )
                    if hop >= MAX_REDIRECT_HOPS:
                        raise ValueError(f"IPFS redirect limit exceeded ({MAX_REDIRECT_HOPS} hops)")
                    current_url = _validate_redirect_target(
                        current_url, location, initial_is_loopback=initial_is_loopback
                    )
                    continue

                resp.raise_for_status()
                buf = bytearray()
                for chunk in resp.iter_content(chunk_size=_CHUNK_SIZE):
                    if time.monotonic() > deadline:
                        raise TimeoutError(
                            f"IPFS response exceeded total deadline ({deadline_budget:.0f}s)"
                        )
                    if not chunk:
                        continue
                    if len(buf) + len(chunk) > max_bytes:
                        raise ValueError(
                            f"IPFS response exceeded max_bytes limit ({max_bytes} bytes)"
                        )
                    buf.extend(chunk)
                return bytes(buf)

    raise ValueError(f"IPFS redirect limit exceeded ({MAX_REDIRECT_HOPS} hops)")


def _normalize_bytes32_hex(value: Any, label: str = "hash") -> str:
    if not isinstance(value, str):
        raise ValueError(f"Invalid 32-byte hex {label}: expected str")
    normalized = "0x" + value[2:] if value.startswith(("0x", "0X")) else value
    if not _BYTES32_HEX_RE.fullmatch(normalized):
        raise ValueError(f"Invalid 32-byte hex {label}")
    return normalized


def _parse_bytes32(hex_str: str) -> bytes:
    """Strictly parse a 32-byte hex string (rejects embedded whitespace and bad lengths)."""
    if not isinstance(hex_str, str):
        raise ValueError(f"Invalid 32-byte hex string: expected str, got {type(hex_str).__name__}")
    raw = hex_str.strip()
    if raw.startswith(("0x", "0X")):
        normalized = "0x" + raw[2:]
    else:
        normalized = "0x" + raw
    if not _BYTES32_HEX_RE.fullmatch(normalized):
        raise ValueError("Invalid 32-byte hex string: must match ^0x[0-9a-fA-F]{64}$")
    parsed = bytes.fromhex(normalized[2:])
    if len(parsed) != 32:
        raise ValueError(f"Expected 32 bytes, got {len(parsed)}")
    return parsed


def _hash_sorted_pair(a: bytes, b: bytes) -> bytes:
    left, right = (a, b) if a <= b else (b, a)
    return bytes(Web3.keccak(left + right))


def hash_oz_leaf(node_operator_id: int, cumulative_fee_shares: int) -> bytes:
    """Compute the OpenZeppelin standard-v1 double-keccak leaf hash."""
    if isinstance(node_operator_id, bool) or not isinstance(node_operator_id, int):
        raise ValueError(f"node_operator_id must be an int, got {type(node_operator_id).__name__}")
    if node_operator_id < 0 or node_operator_id > UINT256_MAX:
        raise ValueError("node_operator_id out of uint256 range")
    if isinstance(cumulative_fee_shares, bool) or not isinstance(cumulative_fee_shares, int):
        raise ValueError(
            f"cumulative_fee_shares must be an int, got {type(cumulative_fee_shares).__name__}"
        )
    if cumulative_fee_shares < 0 or cumulative_fee_shares > UINT256_MAX:
        raise ValueError("cumulative_fee_shares out of uint256 range")

    encoded = abi_encode(["uint256", "uint256"], [node_operator_id, cumulative_fee_shares])
    return bytes(Web3.keccak(Web3.keccak(encoded)))


def verify_oz_merkle_proof(
    leaf_hash: bytes,
    proof: list[str],
    expected_root: str,
) -> bool:
    """Verify an OpenZeppelin sorted-pair keccak256 Merkle proof."""
    if not isinstance(leaf_hash, (bytes, bytearray)) or len(leaf_hash) != 32:
        return False
    if not isinstance(proof, list):
        return False
    try:
        root_bytes = _parse_bytes32(expected_root)
        computed = bytes(leaf_hash)
        for sibling_hex in proof:
            sibling = _parse_bytes32(sibling_hex)
            computed = _hash_sorted_pair(computed, sibling)
        return computed == root_bytes
    except ValueError:
        return False


def _parse_non_negative_int(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"Invalid {label}: bool not allowed")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not (stripped and stripped.isascii() and stripped.isdigit()):
            raise ValueError(f"Invalid {label}: expected non-negative ASCII integer")
        parsed = int(stripped)
    else:
        raise ValueError(f"Invalid {label}: unexpected type {type(value).__name__}")
    if parsed < 0 or parsed > UINT256_MAX:
        raise ValueError(f"{label} out of uint256 range")
    return parsed


def validate_merkle_tree_structure(
    tree_data: Any,
    expected_root: str | None = None,
    *,
    verify_integrity: bool = True,
) -> tuple[list[str], list[dict[str, Any]], str]:
    """Validate OpenZeppelin standard-v1 Merkle tree structure and full cryptographic integrity.

    When ``verify_integrity=True`` (default), verifies every ``tree[i]`` as canonical 32-byte
    hex, every internal node bottom-up, unique ``node_operator_id`` and leaf ``treeIndex``
    bijection, and ``hash_oz_leaf == tree[treeIndex]`` for every leaf — preventing forged
    non-membership payloads and IPFS cache poisoning.
    """
    if not isinstance(tree_data, dict):
        raise ValueError("Merkle tree JSON must be a JSON object")
    if tree_data.get("format") != "standard-v1":
        raise ValueError("Unsupported Merkle tree format (expected 'standard-v1')")
    if tree_data.get("leafEncoding") != ["uint256", "uint256"]:
        raise ValueError("Unsupported Merkle tree leafEncoding (expected ['uint256', 'uint256'])")

    tree = tree_data.get("tree")
    if not isinstance(tree, list) or not tree:
        raise ValueError("Merkle tree array is missing or empty")
    if len(tree) % 2 != 1:
        raise ValueError(f"Merkle tree array must have odd length, got {len(tree)}")

    tree_root = _normalize_bytes32_hex(tree[0], label="tree root")

    if expected_root is not None:
        raw_exp = expected_root.strip() if isinstance(expected_root, str) else expected_root
        if isinstance(raw_exp, str) and not raw_exp.startswith(("0x", "0X")):
            raw_exp = f"0x{raw_exp}"
        norm_expected = _normalize_bytes32_hex(raw_exp, label="expected root")
        if tree_root.lower() != norm_expected.lower():
            raise ValueError(f"Merkle root mismatch: IPFS={tree_root} vs on-chain={norm_expected}")

    values = tree_data.get("values")
    if not isinstance(values, list):
        raise ValueError("Merkle tree 'values' must be a list")

    expected_leaf_count = (len(tree) + 1) // 2
    if len(values) != expected_leaf_count:
        raise ValueError(
            f"Merkle tree values count mismatch: got {len(values)}, expected {expected_leaf_count}"
        )

    if verify_integrity:
        node_bytes = [_parse_bytes32(node) for node in tree]
        first_leaf_idx = (len(tree) - 1) // 2
        for idx in range(first_leaf_idx - 1, -1, -1):
            expected_parent = _hash_sorted_pair(node_bytes[2 * idx + 1], node_bytes[2 * idx + 2])
            if node_bytes[idx] != expected_parent:
                raise ValueError(
                    f"Merkle tree internal node hash mismatch at index {idx}; "
                    "rejecting tampered tree payload."
                )

        seen_ids: set[int] = set()
        seen_leaf_indices: set[int] = set()
        for entry in values:
            if not isinstance(entry, dict):
                raise ValueError("Malformed Merkle tree value entry: expected dict")
            val = entry.get("value")
            if not isinstance(val, list) or len(val) != 2:
                raise ValueError("Malformed Merkle tree entry 'value': expected 2-element list")
            entry_op_id = _parse_non_negative_int(val[0], "node_operator_id")
            entry_shares = _parse_non_negative_int(val[1], "cumulative_fee_shares")
            entry_tree_idx = _parse_non_negative_int(entry.get("treeIndex"), "treeIndex")

            if entry_op_id in seen_ids:
                raise ValueError(f"Duplicate node_operator_id {entry_op_id} in Merkle tree values")
            seen_ids.add(entry_op_id)

            if entry_tree_idx < first_leaf_idx or entry_tree_idx >= len(tree):
                raise ValueError(
                    f"Invalid leaf treeIndex {entry_tree_idx} for tree of length {len(tree)}"
                )
            if entry_tree_idx in seen_leaf_indices:
                raise ValueError(f"Duplicate leaf treeIndex {entry_tree_idx} in Merkle tree values")
            seen_leaf_indices.add(entry_tree_idx)

            computed_leaf = hash_oz_leaf(entry_op_id, entry_shares)
            if computed_leaf != node_bytes[entry_tree_idx]:
                raise ValueError(
                    f"Leaf hash mismatch for node_operator_id={entry_op_id} "
                    f"at treeIndex={entry_tree_idx}."
                )

    return tree, values, tree_root


def fetch_merkle_tree_json(
    cid: str,
    gateways: tuple[str, ...] | None = None,
    timeout: int = 10,
    expected_root: str | None = None,
    max_bytes: int = MAX_IPFS_RESPONSE_BYTES,
) -> dict[str, Any]:
    """Fetch, fully verify, and cache an OpenZeppelin standard-v1 Merkle tree JSON from IPFS."""
    clean_cid = validate_cid(cid)
    norm_expected_root: str | None = None
    if expected_root is not None:
        raw_exp = expected_root.strip() if isinstance(expected_root, str) else expected_root
        if isinstance(raw_exp, str) and not raw_exp.startswith(("0x", "0X")):
            raw_exp = f"0x{raw_exp}"
        norm_expected_root = _normalize_bytes32_hex(raw_exp, label="expected root").lower()

    cache_key = (clean_cid, norm_expected_root)
    with _IPFS_CACHE_LOCK:
        cached = _IPFS_CACHE.get(cache_key)
        if cached is not None:
            _IPFS_CACHE.move_to_end(cache_key)
    if cached is not None:
        return cached

    if gateways is not None:
        raw_templates = list(gateways)
    else:
        env_gw = os.environ.get("IPFS_GATEWAY_URL", "").strip()
        raw_templates = []
        if env_gw:
            raw_templates.append(env_gw if "{cid}" in env_gw else f"{env_gw.rstrip('/')}/{{cid}}")
        raw_templates.extend(DEFAULT_IPFS_GATEWAYS)

    if not raw_templates:
        raise ValueError("No IPFS gateways configured")

    urls: list[str] = []
    for template in raw_templates:
        validated_template = validate_gateway_url(template)
        formatted = validated_template.replace("{cid}", clean_cid)
        urls.append(validate_gateway_url(formatted))

    last_err = "no gateway attempted"
    for url in urls:
        safe_url = redact_url(url)
        try:
            raw_bytes = _fetch_url_bytes(url, timeout=timeout, max_bytes=max_bytes)
            data = json.loads(raw_bytes.decode("utf-8"))
            validate_merkle_tree_structure(
                data, expected_root=norm_expected_root, verify_integrity=True
            )
            with _IPFS_CACHE_LOCK:
                _IPFS_CACHE[cache_key] = data
                _IPFS_CACHE.move_to_end(cache_key)
                while len(_IPFS_CACHE) > IPFS_CACHE_MAX_ENTRIES:
                    _IPFS_CACHE.popitem(last=False)
            return data
        except Exception as exc:
            last_err = sanitize_external_text(f"{type(exc).__name__}: {exc}", max_len=200)
            logger.warning("IPFS gateway %s failed: %s", safe_url, last_err)

    raise RuntimeError(
        f"Failed to fetch IPFS CID {clean_cid} from all gateways. Last error: {last_err}"
    )


def extract_oz_merkle_proof(
    tree_data: dict[str, Any],
    node_operator_id: int,
    expected_root: str | None = None,
) -> dict[str, Any]:
    """Extract and locally verify a Merkle proof from an OpenZeppelin standard-v1 tree."""
    if isinstance(node_operator_id, bool) or not isinstance(node_operator_id, int):
        raise ValueError(f"node_operator_id must be an int, got {type(node_operator_id).__name__}")
    if node_operator_id < 0 or node_operator_id > UINT256_MAX:
        raise ValueError(f"node_operator_id out of uint256 range: {node_operator_id}")

    tree, values, tree_root = validate_merkle_tree_structure(
        tree_data, expected_root=expected_root, verify_integrity=True
    )

    match_idx: int | None = None
    match_shares: int | None = None
    for entry in values:
        if _parse_non_negative_int(entry["value"][0], "node_operator_id") == node_operator_id:
            match_idx = _parse_non_negative_int(entry["treeIndex"], "treeIndex")
            match_shares = _parse_non_negative_int(entry["value"][1], "cumulative_fee_shares")
            break

    if match_idx is None or match_shares is None:
        return {
            "found": False,
            "node_operator_id": node_operator_id,
            "tree_root": tree_root,
            "cumulative_fee_shares": 0,
            "proof": [],
            "locally_verified": False,
        }

    proof: list[str] = []
    idx = match_idx
    while idx > 0:
        sibling_idx = idx + 1 if idx % 2 == 1 else idx - 1
        proof.append(_normalize_bytes32_hex(tree[sibling_idx], label="proof sibling"))
        idx = (idx - 1) // 2

    leaf_hash = hash_oz_leaf(node_operator_id, match_shares)
    if not verify_oz_merkle_proof(leaf_hash, proof, tree_root):
        raise ValueError(
            f"Local Merkle proof verification failed for node_operator_id={node_operator_id}"
        )

    return {
        "found": True,
        "node_operator_id": node_operator_id,
        "tree_index": match_idx,
        "tree_root": tree_root,
        "cumulative_fee_shares": match_shares,
        "proof": proof,
        "locally_verified": True,
    }
