"""Zero-mock tests for OpenZeppelin standard-v1 Merkle proofs and real HTTP/IPFS fetching."""

from __future__ import annotations

import copy
import http.server
import json
import threading
from typing import Any

import pytest

from lido_csm_mcp import merkle
from lido_csm_mcp.client import CSMClient
from lido_csm_mcp.merkle import (
    clear_ipfs_cache,
    extract_oz_merkle_proof,
    fetch_merkle_tree_json,
    hash_oz_leaf,
    validate_cid,
    validate_gateway_url,
    verify_oz_merkle_proof,
)
from tests.conftest import start_local_http_server
from tests.fixtures.sample_merkle_trees import (
    make_five_leaf_tree,
    make_four_leaf_tree,
    make_single_leaf_tree,
    make_three_leaf_tree,
)

VALID_CIDV0 = "QmYwAPJzv5CZsnA625s3Xf2nemtYgPpHdWEz79ojWnPbdG"
VALID_CIDV1 = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"


@pytest.fixture(autouse=True)
def _reset_ipfs_cache() -> Any:
    clear_ipfs_cache()
    yield
    clear_ipfs_cache()


def _make_static_handler(
    *,
    body: bytes = b"",
    status: int = 200,
    headers: dict[str, str] | None = None,
    counter: dict[str, int] | None = None,
) -> type[http.server.BaseHTTPRequestHandler]:
    lock = threading.Lock()
    extra_headers = dict(headers or {})

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if counter is not None:
                with lock:
                    counter["hits"] = counter.get("hits", 0) + 1
            self.send_response(status)
            for k, v in extra_headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

    return _Handler


class TestExtractAndVerifyMerkleProof:
    """Authentic double-keccak OpenZeppelin standard-v1 Merkle tree tests (1, 3, 4, 5 leaves)."""

    def test_single_leaf_tree(self) -> None:
        tree_data = make_single_leaf_tree()
        root = tree_data["tree"][0]

        result = extract_oz_merkle_proof(tree_data, node_operator_id=7, expected_root=root)
        assert result["found"] is True
        assert result["node_operator_id"] == 7
        assert result["tree_index"] == 0
        assert result["tree_root"] == root
        assert result["cumulative_fee_shares"] == 1_500_000_000_000_000_000
        assert result["proof"] == []
        assert result["locally_verified"] is True

    def test_three_leaf_tree_all_leaves_left_and_right_siblings(self) -> None:
        tree_data = make_three_leaf_tree()
        root = tree_data["tree"][0]
        leaf_indices: set[int] = set()

        for entry in tree_data["values"]:
            op_id = int(entry["value"][0])
            shares = int(entry["value"][1])
            result = extract_oz_merkle_proof(tree_data, node_operator_id=op_id, expected_root=root)
            assert result["found"] is True
            assert result["cumulative_fee_shares"] == shares
            assert result["locally_verified"] is True
            assert len(result["proof"]) in (1, 2)
            assert verify_oz_merkle_proof(hash_oz_leaf(op_id, shares), result["proof"], root)
            leaf_indices.add(result["tree_index"])

        assert leaf_indices == {2, 3, 4}

    def test_four_leaf_tree_all_leaves(self) -> None:
        tree_data = make_four_leaf_tree()
        root = tree_data["tree"][0]

        for entry in tree_data["values"]:
            op_id = int(entry["value"][0])
            shares = int(entry["value"][1])
            result = extract_oz_merkle_proof(tree_data, node_operator_id=op_id, expected_root=root)
            assert result["found"] is True
            assert result["cumulative_fee_shares"] == shares
            assert result["locally_verified"] is True
            assert len(result["proof"]) == 2
            assert verify_oz_merkle_proof(hash_oz_leaf(op_id, shares), result["proof"], root)

    def test_five_leaf_tree_all_leaves(self) -> None:
        tree_data = make_five_leaf_tree()
        root = tree_data["tree"][0]
        assert len(tree_data["tree"]) == 9

        for entry in tree_data["values"]:
            op_id = int(entry["value"][0])
            shares = int(entry["value"][1])
            result = extract_oz_merkle_proof(tree_data, node_operator_id=op_id, expected_root=root)
            assert result["found"] is True
            assert result["cumulative_fee_shares"] == shares
            assert result["locally_verified"] is True
            assert len(result["proof"]) in (2, 3)
            assert verify_oz_merkle_proof(hash_oz_leaf(op_id, shares), result["proof"], root)

    def test_operator_not_found_returns_unverified_empty_proof(self) -> None:
        tree_data = make_three_leaf_tree()
        result = extract_oz_merkle_proof(tree_data, node_operator_id=9999)
        assert result == {
            "found": False,
            "node_operator_id": 9999,
            "tree_root": tree_data["tree"][0],
            "cumulative_fee_shares": 0,
            "proof": [],
            "locally_verified": False,
        }


class TestMerkleTamperingAndValidationRejections:
    """Negative security tests ensuring corrupt or spoofed Merkle trees are rejected."""

    @pytest.mark.parametrize("bad_index", [0, 1])
    def test_rejects_non_leaf_tree_index(self, bad_index: int) -> None:
        tree_data = copy.deepcopy(make_four_leaf_tree())
        target_op_id = int(tree_data["values"][0]["value"][0])
        tree_data["values"][0]["treeIndex"] = bad_index

        with pytest.raises(ValueError, match="Invalid leaf treeIndex"):
            extract_oz_merkle_proof(tree_data, node_operator_id=target_op_id)

    def test_rejects_even_length_truncated_tree(self) -> None:
        tree_data = copy.deepcopy(make_four_leaf_tree())
        tree_data["tree"].pop()

        with pytest.raises(ValueError, match="odd length"):
            extract_oz_merkle_proof(tree_data, node_operator_id=0)

    def test_rejects_root_mismatch(self) -> None:
        tree_data = make_three_leaf_tree()
        wrong_root = "0x" + "ff" * 32

        with pytest.raises(ValueError, match="Merkle root mismatch"):
            extract_oz_merkle_proof(tree_data, node_operator_id=1, expected_root=wrong_root)

    def test_rejects_tampered_leaf_value_even_when_root_matches(self) -> None:
        tree_data = copy.deepcopy(make_four_leaf_tree())
        root = tree_data["tree"][0]
        target_op_id = int(tree_data["values"][0]["value"][0])
        tree_data["values"][0]["value"][1] = str(int(tree_data["values"][0]["value"][1]) + 1)

        with pytest.raises(ValueError, match="Leaf hash mismatch"):
            extract_oz_merkle_proof(tree_data, node_operator_id=target_op_id, expected_root=root)

    def test_rejects_tampered_sibling_hash(self) -> None:
        tree_data = copy.deepcopy(make_four_leaf_tree())
        root = tree_data["tree"][0]
        target_entry = tree_data["values"][0]
        op_id = int(target_entry["value"][0])
        shares = int(target_entry["value"][1])

        valid_result = extract_oz_merkle_proof(tree_data, node_operator_id=op_id)
        tampered_proof = list(valid_result["proof"])
        tampered_proof[0] = "0x" + "00" * 32
        assert verify_oz_merkle_proof(hash_oz_leaf(op_id, shares), tampered_proof, root) is False

        leaf_idx = target_entry["treeIndex"]
        sib_idx = leaf_idx + 1 if leaf_idx % 2 == 1 else leaf_idx - 1
        tree_data["tree"][sib_idx] = "0x" + "11" * 32

        with pytest.raises(
            ValueError,
            match="internal node hash mismatch|Leaf hash mismatch|failed local verification",
        ):
            extract_oz_merkle_proof(tree_data, node_operator_id=op_id, expected_root=root)

    def test_rejects_spoofed_tree_with_empty_values(self) -> None:
        spoofed = {
            "format": "standard-v1",
            "leafEncoding": ["uint256", "uint256"],
            "tree": ["0x" + "ab" * 32],
            "values": [],
        }
        with pytest.raises(ValueError, match="values count mismatch"):
            extract_oz_merkle_proof(spoofed, node_operator_id=1)

    def test_rejects_duplicate_node_operator_id(self) -> None:
        tree_data = copy.deepcopy(make_three_leaf_tree())
        dup_id = tree_data["values"][0]["value"][0]
        tree_data["values"][1]["value"][0] = dup_id

        with pytest.raises(ValueError, match="Duplicate node_operator_id"):
            extract_oz_merkle_proof(tree_data, node_operator_id=int(dup_id))

    def test_rejects_invalid_format_and_leaf_encoding(self) -> None:
        bad_format = copy.deepcopy(make_single_leaf_tree())
        bad_format["format"] = "standard-v2"
        with pytest.raises(ValueError, match="Unsupported Merkle tree format"):
            extract_oz_merkle_proof(bad_format, node_operator_id=7)

        bad_encoding = copy.deepcopy(make_single_leaf_tree())
        bad_encoding["leafEncoding"] = ["address", "uint256"]
        with pytest.raises(ValueError, match="Unsupported Merkle tree leafEncoding"):
            extract_oz_merkle_proof(bad_encoding, node_operator_id=7)


class TestIpfsValidationAndRealHttpFetching:
    """Real TCP HTTP server tests for IPFS hardening (zero mocks)."""

    def test_validate_cid_accepts_cidv0_and_cidv1(self) -> None:
        assert validate_cid(VALID_CIDV0) == VALID_CIDV0
        assert validate_cid(f"  {VALID_CIDV1}  ") == VALID_CIDV1

    @pytest.mark.parametrize(
        "bad_cid",
        [
            "",
            "   ",
            "../etc/passwd",
            "QmInvalid!@#$%^&*()_+",
            "Qmshort",
            "bafy_invalid_chars_1234567890123456789012345678901234567890",
            None,
        ],
    )
    def test_validate_cid_rejects_invalid_values(self, bad_cid: Any) -> None:
        with pytest.raises(ValueError):
            validate_cid(bad_cid)

    @pytest.mark.parametrize(
        "allowed_url",
        [
            "https://gateway.pinata.cloud/ipfs/{cid}",
            "https://ipfs.io/ipfs/{cid}",
            "http://127.0.0.1:8080/ipfs/{cid}",
            "http://localhost:8080/ipfs/{cid}",
            "http://[::1]:8080/ipfs/{cid}",
        ],
    )
    def test_validate_gateway_url_allows_https_and_loopback(self, allowed_url: str) -> None:
        assert validate_gateway_url(allowed_url) == allowed_url

    @pytest.mark.parametrize(
        "disallowed_url",
        [
            "file:///etc/passwd",
            "ftp://example.com/ipfs/{cid}",
            "http://evil.com/ipfs/{cid}",
            "http://169.254.169.254/latest/meta-data/",
            "",
            "   ",
            "https://",
        ],
    )
    def test_validate_gateway_url_rejects_disallowed_schemes_and_hosts(
        self, disallowed_url: str
    ) -> None:
        with pytest.raises(ValueError):
            validate_gateway_url(disallowed_url)

    def test_oversized_response_rejected_over_real_tcp_and_fails_over(self) -> None:
        valid_tree = make_single_leaf_tree()
        valid_bytes = json.dumps(valid_tree).encode("utf-8")
        oversized_bytes = b"x" * (len(valid_bytes) + 1024)
        hits_1: dict[str, int] = {}
        hits_2: dict[str, int] = {}

        with (
            start_local_http_server(_make_static_handler(body=oversized_bytes, counter=hits_1)) as (
                url1,
                _,
            ),
            start_local_http_server(_make_static_handler(body=valid_bytes, counter=hits_2)) as (
                url2,
                _,
            ),
        ):
            result = fetch_merkle_tree_json(
                VALID_CIDV0,
                gateways=(f"{url1}/ipfs/{{cid}}", f"{url2}/ipfs/{{cid}}"),
                max_bytes=len(valid_bytes) + 100,
                expected_root=valid_tree["tree"][0],
            )
            assert result == valid_tree
            assert hits_1["hits"] == 1
            assert hits_2["hits"] == 1

    def test_http_200_rate_limit_json_does_not_poison_cache_and_fails_over(self) -> None:
        valid_tree = make_three_leaf_tree()
        valid_bytes = json.dumps(valid_tree).encode("utf-8")
        hits_1: dict[str, int] = {}
        hits_2: dict[str, int] = {}

        with (
            start_local_http_server(
                _make_static_handler(body=b'{"error": "rate limit exceeded"}', counter=hits_1)
            ) as (url1, _),
            start_local_http_server(_make_static_handler(body=valid_bytes, counter=hits_2)) as (
                url2,
                _,
            ),
        ):
            result = fetch_merkle_tree_json(
                VALID_CIDV1,
                gateways=(f"{url1}/ipfs/{{cid}}", f"{url2}/ipfs/{{cid}}"),
                expected_root=valid_tree["tree"][0],
            )
            assert result == valid_tree
            assert hits_1["hits"] == 1
            assert hits_2["hits"] == 1

    def test_all_gateways_invalid_leaves_cache_empty(self) -> None:
        with start_local_http_server(
            _make_static_handler(body=b"<html>429 Too Many Requests</html>")
        ) as (url1, _):
            with pytest.raises(RuntimeError, match="Failed to fetch IPFS CID"):
                fetch_merkle_tree_json(
                    VALID_CIDV0,
                    gateways=(f"{url1}/ipfs/{{cid}}",),
                )
            assert not merkle._IPFS_CACHE

    def test_redirect_to_disallowed_scheme_or_http_host_blocked_over_real_tcp(self) -> None:
        hits_file: dict[str, int] = {}
        with start_local_http_server(
            _make_static_handler(
                status=302,
                headers={"Location": "file:///etc/passwd"},
                counter=hits_file,
            )
        ) as (url1, _):
            with pytest.raises(RuntimeError, match="not allowed"):
                fetch_merkle_tree_json(
                    VALID_CIDV0,
                    gateways=(f"{url1}/ipfs/{{cid}}",),
                )
            assert hits_file["hits"] == 1
            assert not merkle._IPFS_CACHE

        hits_http: dict[str, int] = {}
        with start_local_http_server(
            _make_static_handler(
                status=302,
                headers={"Location": "http://evil.example/ipfs/" + VALID_CIDV0},
                counter=hits_http,
            )
        ) as (url2, _):
            with pytest.raises(RuntimeError, match="Disallowed IPFS gateway URL scheme"):
                fetch_merkle_tree_json(
                    VALID_CIDV0,
                    gateways=(f"{url2}/ipfs/{{cid}}",),
                )
            assert hits_http["hits"] == 1
            assert not merkle._IPFS_CACHE

    def test_valid_tree_cached_and_second_call_makes_zero_http_requests(self) -> None:
        valid_tree = make_four_leaf_tree()
        valid_bytes = json.dumps(valid_tree).encode("utf-8")
        hits: dict[str, int] = {}

        with start_local_http_server(_make_static_handler(body=valid_bytes, counter=hits)) as (
            url1,
            _,
        ):
            gw = (f"{url1}/ipfs/{{cid}}",)
            first = fetch_merkle_tree_json(
                VALID_CIDV0, gateways=gw, expected_root=valid_tree["tree"][0]
            )
            second = fetch_merkle_tree_json(
                VALID_CIDV0, gateways=gw, expected_root=valid_tree["tree"][0]
            )
            assert first == valid_tree
            assert second == valid_tree
            assert hits["hits"] == 1


@pytest.mark.live
@pytest.mark.mainnet
def test_live_mainnet_ipfs_merkle_fetch_and_local_verification(
    mainnet_0x01_client: CSMClient,
) -> None:
    """Fetch the live Mainnet 0x01 rewards Merkle tree from IPFS and verify Op #0 locally."""
    summary = mainnet_0x01_client.get_csm_module_summary()
    tree_cid = summary["fee_distributor"]["tree_cid"]
    tree_root = summary["fee_distributor"]["tree_root"]
    assert tree_cid
    assert tree_root.startswith("0x") and len(tree_root) == 66

    tree_data = fetch_merkle_tree_json(tree_cid, expected_root=tree_root)
    proof_info = extract_oz_merkle_proof(tree_data, node_operator_id=0, expected_root=tree_root)
    assert proof_info["found"] is True
    assert proof_info["locally_verified"] is True
    assert len(proof_info["proof"]) > 0
