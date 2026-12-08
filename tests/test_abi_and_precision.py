"""Unit tests for Lido CSM ABI selectors, tuple decoding, and exact Decimal/wei math."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from web3 import Web3

from lido_csm_mcp.abi import (
    ACCOUNTING_ABI,
    ACCOUNTING_WRITE_ABI,
    CSM_ABI,
    CSM_MODULES,
    CSM_WRITE_ABI,
    NODE_OPERATOR_ABI_TYPES,
    NODE_OPERATOR_FIELDS,
    ZERO_ADDRESS,
    encode_contract_call,
    encode_contract_call_hex,
    eth_to_wei,
    parse_node_operator_tuple,
    resolve_csm_address,
    wei_to_eth,
    wei_to_eth_decimal,
    wei_to_eth_str,
)

SAMPLE_ADDR_1 = "0x1111111111111111111111111111111111111111"
SAMPLE_ADDR_2 = "0x2222222222222222222222222222222222222222"
SAMPLE_ADDR_LOWER = "0xda7de2ecddfccc6c3af10108db212acbbf9ea83f"
SAMPLE_PROOF = [b"\xab" * 32]


def _selector_hex(signature: str) -> str:
    return "0x" + Web3.keccak(text=signature)[:4].hex()


class TestAbiSelectors:
    """Regression tests for exact 4-byte Solidity function selectors."""

    def test_deposit_eth_single_overload_and_exact_selector(self) -> None:
        deposit_entries = [e for e in ACCOUNTING_WRITE_ABI if e.get("name") == "depositETH"]
        assert len(deposit_entries) == 1
        assert [i["type"] for i in deposit_entries[0]["inputs"]] == ["uint256"]

        w3 = Web3()
        contract = w3.eth.contract(address=SAMPLE_ADDR_1, abi=ACCOUNTING_WRITE_ABI)
        calldata_hex = encode_contract_call_hex(contract, "depositETH", [42])
        calldata_bytes = encode_contract_call(contract, "depositETH", [42])

        assert calldata_hex[:10] == "0x5358fbda"
        assert _selector_hex("depositETH(uint256)") == "0x5358fbda"
        assert calldata_bytes[:4] == bytes.fromhex("5358fbda")

    @pytest.mark.parametrize(
        ("abi", "fn_name", "signature", "args"),
        [
            (
                ACCOUNTING_WRITE_ABI,
                "claimRewardsStETH",
                "claimRewardsStETH(uint256,uint256,uint256,bytes32[])",
                [1, 10**18, 2 * 10**18, SAMPLE_PROOF],
            ),
            (
                ACCOUNTING_WRITE_ABI,
                "claimRewardsWstETH",
                "claimRewardsWstETH(uint256,uint256,uint256,bytes32[])",
                [1, 10**18, 2 * 10**18, SAMPLE_PROOF],
            ),
            (
                ACCOUNTING_WRITE_ABI,
                "claimRewardsUnstETH",
                "claimRewardsUnstETH(uint256,uint256,uint256,bytes32[])",
                [1, 10**18, 2 * 10**18, SAMPLE_PROOF],
            ),
            (
                CSM_ABI,
                "getNodeOperator",
                "getNodeOperator(uint256)",
                [7],
            ),
            (
                ACCOUNTING_ABI,
                "getLockedBondInfo",
                "getLockedBondInfo(uint256)",
                [7],
            ),
            (
                ACCOUNTING_ABI,
                "getClaimableRewardsAndBondShares",
                "getClaimableRewardsAndBondShares(uint256,uint256,bytes32[])",
                [7, 500, SAMPLE_PROOF],
            ),
            (
                CSM_WRITE_ABI,
                "changeNodeOperatorRewardAddress",
                "changeNodeOperatorRewardAddress(uint256,address)",
                [7, SAMPLE_ADDR_2],
            ),
        ],
    )
    def test_exact_4byte_selectors(
        self,
        abi: list[dict[str, Any]],
        fn_name: str,
        signature: str,
        args: list[Any],
    ) -> None:
        w3 = Web3()
        contract = w3.eth.contract(address=SAMPLE_ADDR_1, abi=abi)
        encoded_hex = encode_contract_call_hex(contract, fn_name, args)
        encoded_bytes = encode_contract_call(contract, fn_name, args)

        expected = _selector_hex(signature)
        assert encoded_hex.startswith("0x")
        assert encoded_hex[:10].lower() == expected.lower()
        assert encoded_bytes[:4] == bytes.fromhex(expected[2:])


class TestNodeOperatorAndAccountingAbi:
    """Tests for 16-field getNodeOperator decoding and ACCOUNTING_ABI schema."""

    def test_get_node_operator_abi_has_16_fields(self) -> None:
        entry = next(e for e in CSM_ABI if e.get("name") == "getNodeOperator")
        components = entry["outputs"][0]["components"]
        assert len(components) == 16
        assert len(NODE_OPERATOR_FIELDS) == 16
        assert [c["type"] for c in components] == NODE_OPERATOR_ABI_TYPES
        assert components[-1]["name"] == "usedPriorityQueue"
        assert components[-1]["type"] == "bool"

    @pytest.mark.parametrize("used_priority_queue", [True, False])
    def test_parse_node_operator_16_fields(self, used_priority_queue: bool) -> None:
        raw = (
            12,  # total_added_keys
            2,  # total_withdrawn_keys
            10,  # total_deposited_keys
            12,  # total_vetted_keys
            0,  # stuck_validators_count
            2,  # depositable_validators_count
            20,  # target_limit
            1,  # target_limit_mode
            2,  # total_exited_keys
            1,  # enqueued_count
            SAMPLE_ADDR_LOWER,  # manager_address (lowercase -> checksummed)
            ZERO_ADDRESS,  # proposed_manager_address
            SAMPLE_ADDR_2.lower(),  # reward_address
            ZERO_ADDRESS,  # proposed_reward_address
            True,  # extended_manager_permissions
            used_priority_queue,  # used_priority_queue
        )
        parsed = parse_node_operator_tuple(raw)
        assert len(parsed) == 16
        assert parsed["total_added_keys"] == 12
        assert parsed["total_withdrawn_keys"] == 2
        assert parsed["total_deposited_keys"] == 10
        assert parsed["total_vetted_keys"] == 12
        assert parsed["stuck_validators_count"] == 0
        assert parsed["depositable_validators_count"] == 2
        assert parsed["target_limit"] == 20
        assert parsed["target_limit_mode"] == 1
        assert parsed["total_exited_keys"] == 2
        assert parsed["enqueued_count"] == 1
        assert parsed["manager_address"] == Web3.to_checksum_address(SAMPLE_ADDR_LOWER)
        assert parsed["proposed_manager_address"] == ZERO_ADDRESS
        assert parsed["reward_address"] == Web3.to_checksum_address(SAMPLE_ADDR_2)
        assert parsed["proposed_reward_address"] == ZERO_ADDRESS
        assert parsed["extended_manager_permissions"] is True
        assert parsed["used_priority_queue"] is used_priority_queue

    def test_parse_node_operator_rejects_truncated_15_field_tuple(self) -> None:
        truncated_15 = (
            12,
            2,
            10,
            12,
            0,
            2,
            20,
            1,
            2,
            1,
            SAMPLE_ADDR_1,
            ZERO_ADDRESS,
            SAMPLE_ADDR_2,
            ZERO_ADDRESS,
            True,
        )
        with pytest.raises(ValueError, match="16-field"):
            parse_node_operator_tuple(truncated_15)

    def test_accounting_abi_locked_bond_info_uses_amount_not_shares(self) -> None:
        entry = next(e for e in ACCOUNTING_ABI if e.get("name") == "getLockedBondInfo")
        components = entry["outputs"][0]["components"]
        names = [c["name"] for c in components]
        assert names == ["amount", "until"]
        assert "shares" not in names


class TestDecimalWeiPrecision:
    """Tests for exact Decimal/wei conversions and address resolution."""

    @pytest.mark.parametrize(
        ("amount", "expected_wei"),
        [
            ("1.123456789012345678", 1_123_456_789_012_345_678),
            ("0.29", 290_000_000_000_000_000),
            ("100.000000000000000001", 100_000_000_000_000_000_001),
            (Decimal("1.123456789012345678"), 1_123_456_789_012_345_678),
            (Decimal("0.29"), 290_000_000_000_000_000),
            (1, 10**18),
            (" 2.5 ", 2_500_000_000_000_000_000),
        ],
    )
    def test_eth_to_wei_exact_precision(
        self, amount: str | Decimal | int, expected_wei: int
    ) -> None:
        assert eth_to_wei(amount) == expected_wei

    @pytest.mark.parametrize(
        "bad_amount",
        [
            0,
            "0",
            "0.0",
            -1,
            "-0.5",
            Decimal("-1"),
            True,
            False,
            None,
            float("nan"),
            float("inf"),
            float("-inf"),
            "NaN",
            "Infinity",
            "-Infinity",
            "0.0000000000000000001",  # 19 fractional digits (> 18)
            "",
            "   ",
            "not-a-number",
            [],
        ],
    )
    def test_eth_to_wei_rejects_invalid_inputs(self, bad_amount: Any) -> None:
        with pytest.raises(ValueError):
            eth_to_wei(bad_amount)

    def test_wei_to_eth_and_wei_to_eth_str_precision(self) -> None:
        assert wei_to_eth_decimal(1_123_456_789_012_345_678) == Decimal("1.123456789012345678")
        assert wei_to_eth_str(1_123_456_789_012_345_678, decimals=18) == "1.123456789012345678"
        assert wei_to_eth_str(1_123_456_789_012_345_678, decimals=6) == "1.123457"
        assert wei_to_eth_str(290_000_000_000_000_000, decimals=2) == "0.29"
        assert wei_to_eth_str(1_500_000_000_000_000_000, decimals=0) == "2"
        assert wei_to_eth(290_000_000_000_000_000) == 0.29
        assert wei_to_eth(1_123_456_789_012_345_678) == 1.123457
        assert wei_to_eth(0) == 0.0

    def test_wei_helpers_reject_invalid_types(self) -> None:
        with pytest.raises(ValueError):
            wei_to_eth_decimal(True)
        with pytest.raises(ValueError):
            wei_to_eth_str(10**18, decimals=-1)
        with pytest.raises(ValueError):
            wei_to_eth_str(10**18, decimals=True)

    def test_resolve_csm_address(self) -> None:
        assert resolve_csm_address("0x01") == Web3.to_checksum_address(CSM_MODULES["0x01"])
        assert resolve_csm_address("0x02") == Web3.to_checksum_address(CSM_MODULES["0x02"])
        assert resolve_csm_address(" 0X01 ") == Web3.to_checksum_address(CSM_MODULES["0x01"])
        assert resolve_csm_address(SAMPLE_ADDR_LOWER) == Web3.to_checksum_address(SAMPLE_ADDR_LOWER)

        for invalid in ("", "   ", "0x03", "0x1234", "not-an-address"):
            with pytest.raises(ValueError):
                resolve_csm_address(invalid)
