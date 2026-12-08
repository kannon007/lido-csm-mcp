"""Authentic OpenZeppelin standard-v1 Merkle tree builders for unit tests."""

from __future__ import annotations

from typing import Any

from web3 import Web3

from lido_csm_mcp.merkle import hash_oz_leaf


def _hash_pair(left: bytes, right: bytes) -> bytes:
    """Compute OpenZeppelin sorted-pair keccak256 hash."""
    if left <= right:
        return bytes(Web3.keccak(left + right))
    return bytes(Web3.keccak(right + left))


def build_oz_standard_v1_tree(entries: list[tuple[int, int]]) -> dict[str, Any]:
    """Build a cryptographically authentic OpenZeppelin standard-v1 Merkle tree.

    Uses double-keccak256 leaf hashing via ``hash_oz_leaf``, lexicographic leaf
    sorting, sorted-pair parent hashing, and a 0-indexed binary heap of length
    ``2 * N - 1`` with accurate ``treeIndex`` mappings.
    """
    if not entries:
        raise ValueError("entries must be non-empty")

    hashed_entries: list[tuple[bytes, int, int]] = [
        (hash_oz_leaf(op_id, shares), op_id, shares) for op_id, shares in entries
    ]
    # Lexicographic sort by raw 32-byte leaf hash (deterministic order)
    hashed_entries.sort(key=lambda item: item[0])

    n = len(hashed_entries)
    tree_bytes: list[bytes] = [b"\x00" * 32] * (2 * n - 1)
    values: list[dict[str, Any]] = []

    leaf_offset = n - 1
    for offset, (leaf_hash, op_id, shares) in enumerate(hashed_entries):
        tree_idx = leaf_offset + offset
        tree_bytes[tree_idx] = leaf_hash
        values.append(
            {
                "value": [str(op_id), str(shares)],
                "treeIndex": tree_idx,
            }
        )

    for idx in range(n - 2, -1, -1):
        tree_bytes[idx] = _hash_pair(tree_bytes[2 * idx + 1], tree_bytes[2 * idx + 2])

    return {
        "format": "standard-v1",
        "leafEncoding": ["uint256", "uint256"],
        "tree": ["0x" + node.hex() for node in tree_bytes],
        "values": values,
    }


def make_single_leaf_tree() -> dict[str, Any]:
    """Return a 1-leaf OpenZeppelin standard-v1 Merkle tree."""
    return build_oz_standard_v1_tree(
        [
            (7, 1_500_000_000_000_000_000),
        ]
    )


def make_three_leaf_tree() -> dict[str, Any]:
    """Return a 3-leaf (odd) OpenZeppelin standard-v1 Merkle tree."""
    return build_oz_standard_v1_tree(
        [
            (1, 100_000_000_000_000_000),
            (2, 250_000_000_000_000_000),
            (42, 3_750_000_000_000_000_000),
        ]
    )


def make_four_leaf_tree() -> dict[str, Any]:
    """Return a 4-leaf (even / power-of-2) OpenZeppelin standard-v1 Merkle tree."""
    return build_oz_standard_v1_tree(
        [
            (0, 50_000_000_000_000_000),
            (10, 1_000_000_000_000_000_000),
            (25, 2_250_000_000_000_000_000),
            (99, 5_000_000_000_000_000_000),
        ]
    )


def make_five_leaf_tree() -> dict[str, Any]:
    """Return a 5-leaf (odd) OpenZeppelin standard-v1 Merkle tree."""
    return build_oz_standard_v1_tree(
        [
            (3, 123_456_789_000_000_000),
            (11, 987_654_321_000_000_000),
            (18, 2_000_000_000_000_000_000),
            (44, 4_500_000_000_000_000_000),
            (105, 9_999_999_999_999_999_999),
        ]
    )
