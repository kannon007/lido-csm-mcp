"""Hardened IPFS Merkle tree fetcher and full-tree OpenZeppelin standard-v1 verifier."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from typing import Any, cast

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
    raise ValueError(f"Invalid IPFS CID: {sanitize_external_text(cleaned, max_len=80)!r}")


def _is_non_global_ip_literal(host: str) -> bool:
    """Return True if ``host`` parses as an IP literal that is not globally routable."""
    # Reject decimal/octal/hex integer IPv4 literals (e.g., 2130706433, 0x7f000001).
    if host.isascii() and (host.isdigit() or host.startswith(("0x", "0X"))):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return not ip.is_global


def validate_gateway_url(url_template: str, *, allow_loopback: bool = True) -> str:
    """Validate an IPFS gateway URL or template.

    Allows ``https://`` URLs on public hosts (blocking non-global IP literals such as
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

    is_loopback = host in _LOOPBACK_HOSTS
    if is_loopback:
        if not allow_loopback:
            raise ValueError("Disallowed redirect to loopback host from remote IPFS gateway")
        if scheme in ("http", "https"):
            return cleaned
        raise ValueError(f"Disallowed IPFS gateway URL scheme: {scheme!r}")

    if _is_non_global_ip_literal(host):
        raise ValueError("Disallowed non-global IP address in IPFS gateway URL")

    if scheme == "https":
        return cleaned

    raise ValueError(
        "Disallowed IPFS gateway URL scheme or host. "
        "Only https:// on public hosts or http(s):// on loopback (127.0.0.1, localhost, ::1) "
        "is permitted."
    )


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Hardened redirect handler preventing SSRF, scheme downgrade, and unbounded 3xx reads."""

    max_redirections = MAX_REDIRECT_HOPS

    def __init__(self, initial_url: str) -> None:
        super().__init__()
        parsed = urllib.parse.urlparse(initial_url)
        self._initial_scheme = parsed.scheme.lower()
        self._initial_is_loopback = (parsed.hostname or "").lower() in _LOOPBACK_HOSTS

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
        parsed = urllib.parse.urlparse(resolved)
        next_scheme = parsed.scheme.lower()

        if self._initial_scheme == "https" and next_scheme != "https":
            raise ValueError(f"Disallowed HTTPS-to-{next_scheme.upper()} redirect downgrade")

        validate_gateway_url(resolved, allow_loopback=self._initial_is_loopback)
        return super().redirect_request(req, fp, code, msg, headers, resolved)

    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> Any:
        # Never call unbounded fp.read() on 3xx responses (prevents max_bytes OOM bypass).
        if "location" in headers:
            newurl = headers["location"]
        elif "uri" in headers:
            newurl = headers["uri"]
        else:
            return None

        try:
            fp.close()
        except Exception:
            pass

        new_req = self.redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None

        visited: dict[str, int] = dict(getattr(req, "redirect_dict", {}))
        if sum(visited.values()) >= self.max_redirections:
            raise ValueError(f"IPFS redirect limit exceeded ({self.max_redirections} hops)")
        visited[new_req.full_url] = visited.get(new_req.full_url, 0) + 1
        cast(Any, new_req).redirect_dict = visited
        return self.parent.open(new_req, timeout=req.timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _build_safe_opener(initial_url: str) -> urllib.request.OpenerDirector:
    """Build an explicit OpenerDirector supporting proxies while excluding File/FTP/Data."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        _SafeRedirectHandler(initial_url),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.HTTPDefaultErrorHandler(),
    ):
        opener.add_handler(handler)
    return opener


def _normalize_bytes32_hex(value: Any, label: str = "hash") -> str:
    if not isinstance(value, str):
        raise ValueError(f"Invalid 32-byte hex {label}: expected str")
    normalized = "0x" + value[2:] if value.startswith(("0x", "0X")) else value
    if not _BYTES32_HEX_RE.fullmatch(normalized):
        raise ValueError(f"Invalid 32-byte hex {label}")
    return normalized


def _parse_bytes32(value: str) -> bytes:
    if not isinstance(value, str):
        raise ValueError(f"Expected 32-byte hex string, got {type(value).__name__}")
    normalized = (
        "0x" + value[2:]
        if value.startswith(("0x", "0X"))
        else ("0x" + value if len(value) == 64 else value)
    )
    if not _BYTES32_HEX_RE.fullmatch(normalized):
        raise ValueError("Invalid 32-byte hex value")
    decoded = bytes.fromhex(normalized[2:])
    if len(decoded) != 32:
        raise ValueError("Invalid 32-byte hex decoded length")
    return decoded


def _hash_sorted_pair(a: bytes, b: bytes) -> bytes:
    if a <= b:
        return bytes(Web3.keccak(a + b))
    return bytes(Web3.keccak(b + a))


def hash_oz_leaf(node_operator_id: int, cumulative_fee_shares: int) -> bytes:
    """Compute OpenZeppelin StandardMerkleTree double-keccak leaf hash for (uint256, uint256)."""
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

    When ``verify_integrity=True`` (default), verifies:
    - Every ``tree[i]`` is canonical 32-byte hex;
    - Every internal node ``i`` satisfies ``tree[i] == sorted_keccak(tree[2*i+1], tree[2*i+2])``;
    - Every entry in ``values`` has unique ``node_operator_id``, unique leaf ``treeIndex``
      in ``[(len(tree)-1)//2, len(tree)-1]``, and ``hash_oz_leaf == tree[treeIndex]``.
    This prevents compromised gateways from forging non-membership ("0 rewards") or
    poisoning the IPFS cache by copying only ``tree[0] == onchain_root``.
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

    last_err: str = "no gateway attempted"
    total_deadline_budget = max(float(timeout) * 2.0, 15.0)
    for url in urls:
        safe_url = redact_url(url)
        try:
            opener = _build_safe_opener(url)
            req = urllib.request.Request(url, headers={"User-Agent": "lido-csm-mcp/0.4"})
            deadline = time.monotonic() + total_deadline_budget
            with opener.open(req, timeout=timeout) as resp:
                buf = bytearray()
                while True:
                    if time.monotonic() > deadline:
                        raise TimeoutError(
                            f"IPFS response exceeded total deadline ({total_deadline_budget:.0f}s)"
                        )
                    chunk = resp.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    if len(buf) + len(chunk) > max_bytes:
                        raise ValueError(
                            f"IPFS response exceeded max_bytes limit ({max_bytes} bytes)"
                        )
                    buf.extend(chunk)
            data = json.loads(buf.decode("utf-8"))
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
        entry_op_id = _parse_non_negative_int(entry["value"][0], "node_operator_id")
        if entry_op_id == node_operator_id:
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

    if match_idx >= len(tree) or (2 * match_idx + 1) < len(tree):
        raise ValueError(f"treeIndex {match_idx} is not a leaf node in Merkle tree")

    leaf_hash = hash_oz_leaf(node_operator_id, match_shares)
    if _parse_bytes32(tree[match_idx]) != leaf_hash:
        raise ValueError(
            f"Leaf hash mismatch for node_operator_id={node_operator_id} at treeIndex={match_idx}"
        )

    proof: list[str] = []
    idx = match_idx
    while idx > 0:
        sibling_idx = idx + 1 if idx % 2 == 1 else idx - 1
        if sibling_idx >= len(tree):
            raise ValueError(f"Malformed Merkle tree: sibling index {sibling_idx} out of bounds")
        proof.append(_normalize_bytes32_hex(tree[sibling_idx], label="proof sibling"))
        idx = (idx - 1) // 2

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
