"""Zero-mock tests for CSMOpsBuilder against live Mainnet and Hoodi Testnet eth_call."""

from __future__ import annotations

from typing import Any

import pytest
from eth_abi import decode as abi_decode
from web3 import Web3

from lido_csm_mcp.abi import (
    ACCOUNTING_WRITE_ABI,
    UINT256_MAX,
    wei_to_eth,
)
from lido_csm_mcp.client import CSMClient
from lido_csm_mcp.ops_builder import (
    CSMOpsBuilder,
    _build_ledger_verification,
    build_cast_ledger_command,
    build_safe_tx_batch,
    compute_safe_batch_checksum,
)

SAMPLE_ADDR = Web3.to_checksum_address("0x1111111111111111111111111111111111111111")
ADDR_ACCOUNTING_SAMPLE = Web3.to_checksum_address("0x4d72BFF1BeaC69925F8Bd12526a39BAAb069e5Da")


def _assert_review_fields(res: dict[str, Any], chain_id: int) -> None:
    target = res["target_verification"]
    ledger = res["ledger_verification"]
    tx = res["unsigned_tx"]
    assert res["chain_id"] == target["chain_id"] == tx["chain_id"] == ledger["chain_id"] == chain_id
    assert res["safe_tx_builder_json"]["chainId"] == str(chain_id)
    assert f"--chain {chain_id} " in res["cast_ledger_command"]
    assert ledger["network"] == {1: "Ethereum Mainnet", 560048: "Hoodi"}[chain_id]
    assert ledger["block_number"] == target["block_number"]
    assert ledger["node_operator_id"] == res["node_operator_id"]
    assert ledger["selector"] == tx["data"][:10].lower()
    assert ledger["to"] == tx["to"]
    assert ledger["value_wei"] == tx["value_wei"]


@pytest.mark.parametrize(
    "chain, name", [(1, "Ethereum Mainnet"), (560048, "Hoodi"), (31337, "Custom")]
)
def test_ledger_review_context(chain: int, name: str) -> None:
    card = _build_ledger_verification(
        chain_id=chain,
        block_number=123,
        node_operator_id=0,
        to=ADDR_ACCOUNTING_SAMPLE,
        data_hex="0x5358fbda" + "00" * 32,
        value_wei=1,
        function_signature="depositETH(uint256)",
    )
    assert (card["chain_id"], card["network"], card["selector"]) == (chain, name, "0x5358fbda")
    assert (card["block_number"], card["node_operator_id"]) == (123, 0)


class TestSafeBatchAndCastCommandPure:
    """Pure deterministic tests for Safe Transaction Builder JSON and cast --ledger commands."""

    def test_build_safe_tx_batch_structure_checksum_and_validation(self) -> None:
        method = {
            "inputs": [ACCOUNTING_WRITE_ABI[0]["inputs"][0]],
            "name": "depositETH",
            "payable": True,
        }
        inputs_values = {"nodeOperatorId": "7"}
        # Exact ABI encoding for depositETH(7)
        valid_calldata = (
            "0x5358fbda0000000000000000000000000000000000000000000000000000000000000007"
        )
        batch = build_safe_tx_batch(
            to=ADDR_ACCOUNTING_SAMPLE,
            value_wei=10**18,
            data_hex=valid_calldata,
            description="Test top-up",
            chain_id=560048,
            contract_method=method,
            contract_inputs_values=inputs_values,
        )
        assert batch["version"] == "1.0"
        assert batch["chainId"] == "560048"
        assert batch["meta"]["checksum"] == compute_safe_batch_checksum(batch)
        assert batch["meta"]["checksum"].startswith("0x")
        assert len(batch["meta"]["checksum"]) == 66
        tx0 = batch["transactions"][0]
        # Safe UI renders decoded method/inputs ONLY when data is None.
        assert tx0["data"] is None
        assert tx0["contractMethod"] == method
        assert tx0["contractInputsValues"] == inputs_values

        # Mismatched calldata vs contractInputsValues MUST fail closed
        with pytest.raises(ValueError, match="does not match calldata"):
            build_safe_tx_batch(
                to=ADDR_ACCOUNTING_SAMPLE,
                value_wei=10**18,
                data_hex="0x5358fbda",
                description="Mismatched",
                chain_id=1,
                contract_method=method,
                contract_inputs_values=inputs_values,
            )

        with pytest.raises(ValueError, match="value_wei"):
            build_safe_tx_batch(
                to=ADDR_ACCOUNTING_SAMPLE,
                value_wei=-1,
                data_hex="0x1234",
                description="Negative",
            )
        with pytest.raises(ValueError, match="Invalid hex calldata"):
            build_safe_tx_batch(
                to=ADDR_ACCOUNTING_SAMPLE,
                value_wei=0,
                data_hex="0x123",
                description="Odd hex",
            )
        with pytest.raises(ValueError, match="Invalid hex calldata"):
            build_safe_tx_batch(
                to=ADDR_ACCOUNTING_SAMPLE,
                value_wei=0,
                data_hex="0xzzzz",
                description="Non-hex",
            )

    def test_build_cast_ledger_command_security_and_injection_rejection(self) -> None:
        cmd = build_cast_ledger_command(
            to=ADDR_ACCOUNTING_SAMPLE,
            value_wei=1000,
            data_hex="0xdeadbeef",
            chain_id=560048,
        )
        assert "--ledger" in cmd
        assert "--chain 560048" in cmd
        assert "--value 1000wei" in cmd
        # Omit --rpc-url "$ETH_RPC_URL" (breaks PowerShell; cast reads ETH_RPC_URL natively)
        assert "--rpc-url" not in cmd
        assert "--private-key" not in cmd

        cmd_sig = build_cast_ledger_command(
            to=ADDR_ACCOUNTING_SAMPLE,
            value_wei=1000,
            data_hex="0xdeadbeef",
            chain_id=1,
            caller=SAMPLE_ADDR,
            signature="depositETH(uint256)",
            scalar_args=["34"],
        )
        assert f"--from {SAMPLE_ADDR}" in cmd_sig
        assert '"depositETH(uint256)" 34' in cmd_sig

        cmd_zero = build_cast_ledger_command(
            to=ADDR_ACCOUNTING_SAMPLE,
            value_wei=0,
            data_hex="0xdeadbeef",
            chain_id=1,
        )
        assert "--value" not in cmd_zero

        for malicious in (
            "0xdeadbeef; rm -rf /",
            "0xdead$(id)",
            "0xdead`whoami`",
            "0xdead\necho",
        ):
            with pytest.raises(ValueError, match="Invalid hex calldata"):
                build_cast_ledger_command(
                    to=ADDR_ACCOUNTING_SAMPLE,
                    value_wei=0,
                    data_hex=malicious,
                    chain_id=1,
                )


@pytest.mark.live
class TestLiveBondTopupOpsBuilder:
    """Live eth_call simulations for CSAccounting.depositETH on Mainnet and Hoodi Testnet."""

    @pytest.mark.mainnet
    def test_live_mainnet_auto_deficit_topup_summary_and_simulation(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        deficit_id = mainnet_0x01_samples["op_deficit_id"]
        deficit_health = mainnet_0x01_samples["op_deficit_health"]
        deficit_wei = int(deficit_health["bond"]["excess_or_deficit_wei"])
        assert deficit_wei < 0

        builder = CSMOpsBuilder(mainnet_0x01_client)
        res = builder.prepare_bond_topup_tx(node_operator_id=deficit_id)

        assert res["executable"] is True
        _assert_review_fields(res, 1)
        # Regression check: summary MUST populate non-null current/required bond from real CSMClient
        assert res["summary"]["current_bond_eth"] is not None
        assert res["summary"]["required_bond_eth"] is not None
        assert res["summary"]["current_bond_wei"] is not None
        assert res["summary"]["required_bond_wei"] is not None
        assert res["summary"]["current_bond_eth"] == wei_to_eth(
            int(res["summary"]["current_bond_wei"])
        )

        # Auto-topup must equal exact abs(deficit_wei) + 10**14 wei buffer
        actual_deficit_wei = int(res["summary"]["excess_or_deficit_wei"])
        expected_topup_wei = abs(actual_deficit_wei) + 10**14
        assert int(res["summary"]["topup_wei"]) == expected_topup_wei
        assert res["unsigned_tx"]["value_wei"] == str(expected_topup_wei)
        assert res["unsigned_tx"]["data"].startswith("0x5358fbda")

        assert res["simulation"]["ok"] is True
        assert res["simulation"]["state_override_used"] is True

        safe_json = res["safe_tx_builder_json"]
        assert safe_json["version"] == "1.0"
        assert safe_json["chainId"] == "1"
        assert safe_json["meta"]["checksum"] == compute_safe_batch_checksum(safe_json)
        assert safe_json["transactions"][0]["contractMethod"]["name"] == "depositETH"
        assert "--chain 1" in res["cast_ledger_command"]

    @pytest.mark.mainnet
    def test_live_mainnet_explicit_high_precision_topup_and_no_deficit_error(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        healthy_id = mainnet_0x01_samples["op_healthy_id"]
        builder = CSMOpsBuilder(mainnet_0x01_client)

        with pytest.raises(ValueError, match="no bond deficit"):
            builder.prepare_bond_topup_tx(node_operator_id=healthy_id, amount_eth=None)

        res = builder.prepare_bond_topup_tx(
            node_operator_id=healthy_id,
            amount_eth="0.123456789012345678",
        )
        assert res["unsigned_tx"]["value_wei"] == "123456789012345678"
        assert res["simulation"]["ok"] is True

    @pytest.mark.testnet
    def test_live_hoodi_testnet_bond_topup_propagates_chain_id_560048(
        self,
        hoodi_0x01_client: CSMClient,
    ) -> None:
        builder = CSMOpsBuilder(hoodi_0x01_client)
        res = builder.prepare_bond_topup_tx(node_operator_id=0, amount_eth="0.01")

        _assert_review_fields(res, 560048)
        assert res["simulation"]["ok"] is True


@pytest.mark.live
@pytest.mark.mainnet
class TestLiveClaimRewardsOpsBuilder:
    """Live eth_call simulations for claimRewardsStETH / WstETH / UnstETH on Mainnet."""

    @pytest.mark.parametrize(
        ("asset", "expected_fn", "expected_unit"),
        [
            ("steth", "claimRewardsStETH", "steth"),
            ("wsteth", "claimRewardsWstETH", "wsteth"),
            ("unsteth", "claimRewardsUnstETH", "steth"),
        ],
    )
    def test_live_mainnet_full_claim_uint256_max_all_three_assets(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
        asset: str,
        expected_fn: str,
        expected_unit: str,
    ) -> None:
        op_id = mainnet_0x01_samples["op_healthy_id"]
        builder = CSMOpsBuilder(mainnet_0x01_client)
        res = builder.prepare_claim_rewards_tx(
            node_operator_id=op_id, amount=None, asset=asset, claim_all=True
        )

        _assert_review_fields(res, 1)
        assert res["claim_mode"] == "full_max_uint256"
        assert res["amount_unit"] == expected_unit
        assert res["amount_param_wei"] == str(UINT256_MAX)
        assert res["unsigned_tx"]["function"].startswith(f"{expected_fn}(")
        assert res["simulation"]["ok"] is True

        lv = res["ledger_verification"]
        assert lv["claim_mode"] == "full_max_uint256"
        assert lv["claim_all"] is True and type(lv["claim_all"]) is bool
        assert lv["amount_unit"] == expected_unit
        assert lv["amount_param_wei"] == str(UINT256_MAX)
        assert lv["requested_display"] == res["requested_display"]
        expected_est_wei = (
            res["claim_preview"]["net_claimable_shares"]
            if expected_unit == "wsteth"
            else res["claim_preview"]["net_claimable_steth_wei"]
        )
        assert lv["estimated_claim_wei"] == expected_est_wei
        assert int(lv["estimated_claim_wei"]) > 0
        assert lv["estimated_claim_display"].endswith(
            " wstETH" if expected_unit == "wsteth" else " stETH"
        )
        assert "UINT256_MAX" in lv["amount_basis_note"]

        # Verify on-chain simulation return value is a positive uint256 (shares / wstETH / reqId)
        ret_hex = res["simulation"]["return_data"]
        assert ret_hex.startswith("0x") and len(ret_hex) == 66
        assert int(ret_hex, 16) > 0

        # Verify encoded calldata decodes back to exact UINT256_MAX
        calldata_bytes = bytes.fromhex(res["unsigned_tx"]["data"][2:])
        dec_op_id, dec_amt, dec_cum, dec_proof = abi_decode(
            ["uint256", "uint256", "uint256", "bytes32[]"],
            calldata_bytes[4:],
        )
        assert dec_op_id == op_id
        assert dec_amt == UINT256_MAX
        meta = res["merkle_proof_meta"]
        assert meta["block_number"] == res["target_verification"]["block_number"]
        assert meta["proof_length"] == len(dec_proof)
        assert int(meta["cumulative_fee_shares"]) == dec_cum
        if dec_proof:
            assert meta["root_verified_onchain"] is True
            assert meta["locally_verified"] is True
        else:
            assert dec_cum == 0

    @pytest.mark.parametrize("asset", ["steth", "wsteth", "unsteth"])
    def test_live_mainnet_partial_claim_steth_and_wsteth(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
        asset: str,
    ) -> None:
        op_id = mainnet_0x01_samples["op_healthy_id"]
        builder = CSMOpsBuilder(mainnet_0x01_client)
        res = builder.prepare_claim_rewards_tx(node_operator_id=op_id, amount="0.01", asset=asset)

        expected_unit = "wsteth" if asset == "wsteth" else "steth"
        assert res["claim_mode"] == "partial"
        assert res["amount_unit"] == expected_unit
        assert res["amount_param_wei"] == "10000000000000000"
        assert res["simulation"]["ok"] is True

        lv = res["ledger_verification"]
        assert lv["claim_mode"] == "partial"
        assert lv["claim_all"] is False and type(lv["claim_all"]) is bool
        assert lv["amount_unit"] == expected_unit
        assert lv["amount_param_wei"] == "10000000000000000"
        assert lv["requested_display"] == res["requested_display"]
        if asset == "unsteth":
            assert 0 < int(lv["estimated_claim_wei"]) <= 10000000000000000
        else:
            assert lv["estimated_claim_wei"] == "10000000000000000"
        assert lv["estimated_claim_display"].endswith(
            " wstETH" if expected_unit == "wsteth" else " stETH"
        )
        assert f"block {lv['block_number']}" in lv["amount_basis_note"]

    def test_live_mainnet_unsteth_below_wq_min_warns_and_reverts_onchain(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        op_id = mainnet_0x01_samples["op_healthy_id"]
        builder = CSMOpsBuilder(mainnet_0x01_client)
        res = builder.prepare_claim_rewards_tx(
            node_operator_id=op_id,
            amount="0.000000000000000050",  # 50 wei (< 100 wei WQ minimum)
            asset="unsteth",
        )
        assert any("below the Lido Withdrawal Queue minimum" in w for w in res["warnings"])
        # Real Lido WithdrawalQueue reverts on-chain for < 100 wei and marks executable=False
        assert res["simulation"]["ok"] is False
        assert res["executable"] is False
        assert res["status"] == "SIMULATION_FAILED"
        for key in (
            "unsigned_tx",
            "safe_tx_builder_json",
            "cast_ledger_command",
            "ledger_verification",
        ):
            assert res[key] is None

    def test_live_mainnet_deficit_operator_cannot_claim_zero_net_rewards(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        deficit_id = mainnet_0x01_samples["op_deficit_id"]
        rewards = mainnet_0x01_client.get_unclaimed_rewards_proof(deficit_id)
        if int(rewards["total_claimable_shares"]) == 0:
            builder = CSMOpsBuilder(mainnet_0x01_client)
            with pytest.raises(ValueError, match="0 (net )?claimable"):
                builder.prepare_claim_rewards_tx(node_operator_id=deficit_id, asset="steth")


@pytest.mark.live
@pytest.mark.mainnet
class TestLiveAddressHandoverOpsBuilder:
    """Live eth_call simulations for propose / confirm / reset / change on Mainnet."""

    def test_live_mainnet_propose_manager_and_reward_and_confirm_empty(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        op_id = mainnet_0x01_samples["op_no_pending_manager_id"]
        builder = CSMOpsBuilder(mainnet_0x01_client)

        res_mgr = builder.prepare_address_handover_tx(
            node_operator_id=op_id,
            role="manager",
            action="propose",
            proposed_address=SAMPLE_ADDR,
        )
        assert res_mgr["executable"] is True
        _assert_review_fields(res_mgr, 1)
        assert res_mgr["simulation"]["ok"] is True
        assert res_mgr["unsigned_tx"]["function"] == "proposeNodeOperatorManagerAddressChange"

        res_rew = builder.prepare_address_handover_tx(
            node_operator_id=op_id,
            role="reward",
            action="propose",
            proposed_address=SAMPLE_ADDR,
        )
        assert res_rew["executable"] is True
        _assert_review_fields(res_rew, 1)
        assert res_rew["simulation"]["ok"] is True
        assert res_rew["unsigned_tx"]["function"] == "proposeNodeOperatorRewardAddressChange"

        # Confirm with no pending proposed_manager on-chain MUST NOT emit executable payload
        res_confirm = builder.prepare_address_handover_tx(
            node_operator_id=op_id,
            role="manager",
            action="confirm",
        )
        assert res_confirm["executable"] is False
        assert res_confirm["unsigned_tx"] is None
        assert res_confirm["ledger_verification"] is None
        assert res_confirm["safe_tx_builder_json"] is None
        assert res_confirm["cast_ledger_command"] is None

    def test_live_mainnet_reset_and_change_extended_permissions(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        builder = CSMOpsBuilder(mainnet_0x01_client)

        # Real operator with manager != reward and extendedManagerPermissions == False
        sep_id = mainnet_0x01_samples["op_separate_mgr_rew_no_ext_id"]
        res_reset = builder.prepare_address_handover_tx(
            node_operator_id=sep_id,
            role="manager",
            action="reset",
        )
        assert res_reset["executable"] is True
        _assert_review_fields(res_reset, 1)
        assert res_reset["simulation"]["ok"] is True
        assert res_reset["unsigned_tx"]["function"] == "resetNodeOperatorManagerAddress"

        with pytest.raises(ValueError, match="extendedManagerPermissions"):
            builder.prepare_address_handover_tx(
                node_operator_id=sep_id,
                role="reward",
                action="change",
                proposed_address=SAMPLE_ADDR,
            )

        # Real operator with extendedManagerPermissions == True
        ext_id = mainnet_0x01_samples["op_extended_perms_id"]
        res_change = builder.prepare_address_handover_tx(
            node_operator_id=ext_id,
            role="reward",
            action="change",
            proposed_address=SAMPLE_ADDR,
        )
        assert res_change["executable"] is True
        _assert_review_fields(res_change, 1)
        assert res_change["simulation"]["ok"] is True
        assert res_change["unsigned_tx"]["function"] == "changeNodeOperatorRewardAddress"

        with pytest.raises(ValueError, match="extendedManagerPermissions"):
            builder.prepare_address_handover_tx(
                node_operator_id=ext_id,
                role="manager",
                action="reset",
            )
