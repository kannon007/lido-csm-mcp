"""Hardened IPFS Merkle tree fetcher and OpenZeppelin standard-v1 proof verifier."""

from __future__ import annotations

import json
import logging
import os
import re
import ssl
import threading
import urllib.parse
import urllib.request
from collections import OrderedDict
from typing import Any

from eth_abi import encode as abi_encode
from web3 import Web3

logger = logging.getLogger("lido_csm_mcp")

DEFAULT_IPFS_GATEWAYS: tuple[str, ...] = (
    "https://gateway.pinata.cloud/ipfs/{cid}",
    "https://w3s.link/ipfs/{cid}",
    "https://ipfs.io/ipfs/{cid}",
)

MAX_IPFS_RESPONSE_BYTES = 20 * 1024 * 1024
IPFS_CACHE_MAX_ENTRIES = 8

_CHUNK_SIZE = 65536
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CIDV0_RE = re.compile(r"^Qm[1-9A-HJ-NP-Za-km-z]{44}$")
_CIDV1_BASE32_RE = re.compile(r"^b[a-z2-7]{50,}$")
_BYTES32_HEX_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")

_IPFS_CACHE: OrderedDict[str, dict[str, Any]] = OrderedDict()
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
    if _CIDV0_RE.match(cleaned) or _CIDV1_BASE32_RE.match(cleaned):
        return cleaned
    raise ValueError(f"Invalid IPFS CID: {cid!r}")


def validate_gateway_url(url_template: str) -> str:
    """Validate an IPFS gateway URL or template.

    Allows `https://` URLs, or `http://` strictly for loopback hosts
    (`127.0.0.1`, `localhost`, `::1`). Rejects all other schemes.
    """
    if not isinstance(url_template, str) or not url_template.strip():
        raise ValueError(f"Invalid IPFS gateway URL: {url_template!r}")
    cleaned = url_template.strip()
    parsed = urllib.parse.urlparse(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()

    if not host:
        raise ValueError(f"IPFS gateway URL missing hostname: {url_template!r}")
    if scheme == "https":
        return cleaned
    if scheme == "http" and host in _LOOPBACK_HOSTS:
        return cleaned
    raise ValueError(
        f"Disallowed IPFS gateway URL scheme or host: {url_template!r}. "
        "Only https:// or http:// on loopback (127.0.0.1, localhost, ::1) is permitted."
    )


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """HTTP redirect handler that enforces gateway URL scheme policy on every hop."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        validate_gateway_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _normalize_bytes32_hex(value: Any, label: str = "hash") -> str:
    if not isinstance(value, str) or not _BYTES32_HEX_RE.match(value):
        raise ValueError(f"Invalid 32-byte hex {label}: {value!r}")
    return value


def _parse_bytes32(value: str) -> bytes:
    if not isinstance(value, str):
        raise ValueError(f"Expected 32-byte hex string, got {type(value).__name__}")
    raw = value[2:] if value.startswith(("0x", "0X")) else value
    if len(raw) != 64:
        raise ValueError(f"Invalid 32-byte hex length: {value!r}")
    return bytes.fromhex(raw)


def hash_oz_leaf(node_operator_id: int, cumulative_fee_shares: int) -> bytes:
    """Compute OpenZeppelin StandardMerkleTree double-keccak leaf hash for (uint256, uint256)."""
    if isinstance(node_operator_id, bool) or not isinstance(node_operator_id, int):
        raise ValueError(f"node_operator_id must be an int, got {type(node_operator_id).__name__}")
    if node_operator_id < 0:
        raise ValueError(f"node_operator_id must be >= 0, got {node_operator_id}")
    if isinstance(cumulative_fee_shares, bool) or not isinstance(cumulative_fee_shares, int):
        raise ValueError(
            f"cumulative_fee_shares must be an int, got {type(cumulative_fee_shares).__name__}"
        )
    if cumulative_fee_shares < 0:
        raise ValueError(f"cumulative_fee_shares must be >= 0, got {cumulative_fee_shares}")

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
            if computed <= sibling:
                computed = bytes(Web3.keccak(computed + sibling))
            else:
                computed = bytes(Web3.keccak(sibling + computed))
        return computed == root_bytes
    except ValueError:
        return False


def validate_merkle_tree_structure(
    tree_data: Any,
    expected_root: str | None = None,
) -> tuple[list[str], list[dict[str, Any]], str]:
    """Validate OpenZeppelin standard-v1 Merkle tree JSON structure and optional root."""
    if not isinstance(tree_data, dict):
        raise ValueError("Merkle tree JSON must be a JSON object")
    if tree_data.get("format") != "standard-v1":
        raise ValueError(f"Unsupported Merkle tree format: {tree_data.get('format')!r}")
    if tree_data.get("leafEncoding") != ["uint256", "uint256"]:
        raise ValueError(f"Unsupported Merkle tree leafEncoding: {tree_data.get('leafEncoding')!r}")

    tree = tree_data.get("tree")
    if not isinstance(tree, list) or not tree:
        raise ValueError("Merkle tree array is missing or empty")
    if len(tree) % 2 != 1:
        raise ValueError(f"Merkle tree array must have odd length, got {len(tree)}")

    tree_root = _normalize_bytes32_hex(tree[0], label="tree root")

    if expected_root is not None:
        norm_expected = expected_root if expected_root.startswith("0x") else f"0x{expected_root}"
        _normalize_bytes32_hex(norm_expected, label="expected root")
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

    return tree, values, tree_root


def fetch_merkle_tree_json(
    cid: str,
    gateways: tuple[str, ...] | None = None,
    timeout: int = 10,
    expected_root: str | None = None,
    max_bytes: int = MAX_IPFS_RESPONSE_BYTES,
) -> dict[str, Any]:
    """Fetch, validate, and cache an OpenZeppelin standard-v1 Merkle tree JSON from IPFS."""
    clean_cid = validate_cid(cid)

    with _IPFS_CACHE_LOCK:
        cached = _IPFS_CACHE.get(clean_cid)
        if cached is not None:
            _IPFS_CACHE.move_to_end(clean_cid)
    if cached is not None:
        validate_merkle_tree_structure(cached, expected_root=expected_root)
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
        formatted = validated_template.format(cid=clean_cid)
        urls.append(validate_gateway_url(formatted))

    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        _SafeRedirectHandler(),
    )

    last_err: Exception | None = None
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "lido-csm-mcp/0.3"})
            with opener.open(req, timeout=timeout) as resp:
                buf = bytearray()
                while True:
                    chunk = resp.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    if len(buf) + len(chunk) > max_bytes:
                        raise ValueError(
                            f"IPFS response exceeded max_bytes limit ({max_bytes} bytes)"
                        )
                    buf.extend(chunk)
            data = json.loads(buf.decode("utf-8"))
            validate_merkle_tree_structure(data, expected_root=expected_root)
            with _IPFS_CACHE_LOCK:
                _IPFS_CACHE[clean_cid] = data
                _IPFS_CACHE.move_to_end(clean_cid)
                while len(_IPFS_CACHE) > IPFS_CACHE_MAX_ENTRIES:
                    _IPFS_CACHE.popitem(last=False)
            return data
        except Exception as exc:
            last_err = exc
            logger.warning("IPFS gateway %s failed: %s", url, exc)

    raise RuntimeError(
        f"Failed to fetch IPFS CID {clean_cid} from all gateways. Last error: {last_err}"
    )


def _parse_non_negative_int(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"Invalid {label}: {value!r}")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
    else:
        raise ValueError(f"Invalid {label}: {value!r}")
    if parsed < 0:
        raise ValueError(f"Negative {label}: {parsed}")
    return parsed


def extract_oz_merkle_proof(
    tree_data: dict[str, Any],
    node_operator_id: int,
    expected_root: str | None = None,
) -> dict[str, Any]:
    """Extract and locally verify a Merkle proof from an OpenZeppelin standard-v1 tree."""
    if isinstance(node_operator_id, bool) or not isinstance(node_operator_id, int):
        raise ValueError(f"node_operator_id must be an int, got {type(node_operator_id).__name__}")
    if node_operator_id < 0:
        raise ValueError(f"node_operator_id must be >= 0, got {node_operator_id}")

    tree, values, tree_root = validate_merkle_tree_structure(tree_data, expected_root=expected_root)

    seen_ids: set[int] = set()
    match_idx: int | None = None
    match_shares: int | None = None

    for entry in values:
        if not isinstance(entry, dict):
            raise ValueError("Malformed Merkle tree value entry: expected dict")
        val = entry.get("value")
        if not isinstance(val, list) or len(val) != 2:
            raise ValueError(f"Malformed Merkle tree entry 'value': {val!r}")
        entry_op_id = _parse_non_negative_int(val[0], "node_operator_id")
        entry_shares = _parse_non_negative_int(val[1], "cumulative_fee_shares")
        entry_tree_idx = _parse_non_negative_int(entry.get("treeIndex"), "treeIndex")

        if entry_op_id in seen_ids:
            raise ValueError(f"Duplicate node_operator_id {entry_op_id} in Merkle tree values")
        seen_ids.add(entry_op_id)

        if entry_op_id == node_operator_id:
            match_idx = entry_tree_idx
            match_shares = entry_shares

    if match_idx is None or match_shares is None:
        return {
            "found": False,
            "node_operator_id": node_operator_id,
            "tree_root": tree_root,
            "cumulative_fee_shares": 0,
            "proof": [],
            "locally_verified": False,
        }

    if not (0 <= match_idx < len(tree)) or (2 * match_idx + 1 < len(tree)):
        raise ValueError(f"Invalid leaf treeIndex {match_idx} for tree of length {len(tree)}")

    proof: list[str] = []
    cur = match_idx
    while cur > 0:
        sib = cur + 1 if cur % 2 == 1 else cur - 1
        if sib >= len(tree):
            raise ValueError(f"Corrupt Merkle tree: sibling index {sib} out of range")
        proof.append(_normalize_bytes32_hex(tree[sib], label="proof sibling"))
        cur = (cur - 1) // 2

    leaf_hash = hash_oz_leaf(node_operator_id, match_shares)
    leaf_hex = "0x" + leaf_hash.hex()
    tree_leaf = _normalize_bytes32_hex(tree[match_idx], label="leaf hash")

    if leaf_hex.lower() != tree_leaf.lower():
        raise ValueError(
            f"Leaf hash mismatch at treeIndex {match_idx}: computed={leaf_hex} vs tree={tree_leaf}"
        )
    if not verify_oz_merkle_proof(leaf_hash, proof, tree_root):
        raise ValueError(f"Merkle proof failed local verification for operator {node_operator_id}")

    return {
        "found": True,
        "node_operator_id": node_operator_id,
        "tree_index": match_idx,
        "tree_root": tree_root,
        "cumulative_fee_shares": match_shares,
        "proof": proof,
        "locally_verified": True,
    }
