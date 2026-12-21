"""Zero-mock tests for CSMClient against live Mainnet, Hoodi Testnet, and real TCP proxy."""

from __future__ import annotations

import http.server
import threading
from typing import Any

import pytest
from web3 import Web3
from web3.exceptions import ContractLogicError

from lido_csm_mcp.abi import CSM_MODULES, ZERO_ADDRESS, wei_to_eth
from lido_csm_mcp.client import (
    CSMClient,
    _decode_optional_bond_info,
    classify_deposit_queue_diagnosis,
    classify_operator_health,
)
from tests.conftest import (
    MAINNET_RPC_PRIMARY,
    start_local_http_server,
    start_rpc_failover_proxy,
)

ADDR_PROPOSED = "0x3333333333333333333333333333333333333333"
ADDR_CUSTOM_CSM = "0x9999999999999999999999999999999999999999"


def _check_operator_report(report: dict[str, Any]) -> None:
    addresses = report["addresses"]
    extended = addresses["extended_manager_permissions"]
    roles = report["account_roles"]
    assert roles["owner_address"] == addresses["manager" if extended else "reward"]
    assert roles["owner_role"] == ("MANAGER_ADDRESS" if extended else "REWARDS_ADDRESS")
    assert roles["pending_manager_change"] == (addresses["proposed_manager"] != ZERO_ADDRESS)
    assert roles["pending_rewards_change"] == (addresses["proposed_reward"] != ZERO_ADDRESS)
    bond = report["bond"]
    assessment = report["bond_assessment"]
    assert report["bond_curve_id"] == bond["curve_id"] == assessment["bond_curve_id"]
    assert assessment["has_deficit"] == (int(bond["current_wei"]) < int(bond["required_wei"]))
    assert assessment["has_claimable_bond"] == (int(bond["claimable_shares"]) > 0)
    if assessment["has_bond_debt"] is not None:
        assert assessment["has_bond_debt"] == (int(bond["bond_debt_wei"]) > 0)
    if assessment["has_active_lock"] is not None:
        assert assessment["has_active_lock"] == (
            int(bond["locked_wei"]) > 0 and not bond["locked_expired"]
        )


class TestClassifyOperatorHealthPure:
    def test_unavailable_optional_calls_are_distinct_from_zero(self) -> None:
        missing = (False, b"")
        assert _decode_optional_bond_info(missing, missing) == (None, None, 0)
        assert _decode_optional_bond_info((True, bytes(32)), (True, bytes(160))) == (False, 0, 0)

    def test_missing_optional_reads_do_not_assert_an_active_lock(self) -> None:
        result = classify_operator_health(
            {"locked_bond_wei": 1, "locked_bond_expired": None, "bond_debt_wei": None}
        )
        assert result["status"] == "WARNING"
        assert len(result["alerts"]) == 2
        assert not any("penalty active" in alert for alert in result["alerts"])

    def test_healthy_operator(self) -> None:
        res = classify_operator_health(
            {
                "unbonded_keys_to_eject": 0,
                "unbonded_keys_count": 0,
                "stuck_validators_count": 0,
                "bond_excess_or_deficit_wei": 10**18,
                "bond_debt_wei": 0,
                "locked_bond_wei": 0,
                "proposed_manager_address": ZERO_ADDRESS,
                "proposed_reward_address": ZERO_ADDRESS,
                "total_added_keys": 5,
                "total_vetted_keys": 5,
                "target_limit_mode": 0,
            }
        )
        assert res == {"status": "HEALTHY", "alerts": []}

    def test_warnings_only(self) -> None:
        res = classify_operator_health(
            {
                "bond_excess_or_deficit_wei": 0,
                "proposed_manager_address": ADDR_PROPOSED,
                "proposed_reward_address": ADDR_PROPOSED,
                "total_added_keys": 10,
                "total_vetted_keys": 8,
                "target_limit_mode": 2,
                "target_limit": 5,
            }
        )
        assert res["status"] == "WARNING"
        assert len(res["alerts"]) == 4

    def test_action_required_keys_stuck_and_debt(self) -> None:
        res = classify_operator_health(
            {
                "unbonded_keys_to_eject": 1,
                "unbonded_keys_count": 2,
                "stuck_validators_count": 1,
                "bond_excess_or_deficit_wei": 0,
                "bond_debt_wei": 12345,
            }
        )
        assert res["status"] == "ACTION_REQUIRED"
        assert any("queued for ejection" in a for a in res["alerts"])
        assert any("unbonded key(s) detected" in a for a in res["alerts"])
        assert any("stuck validator(s)" in a for a in res["alerts"])
        assert any("Active bond debt" in a for a in res["alerts"])

    def test_tiny_sub_micro_eth_deficit_caught_via_wei(self) -> None:
        res = classify_operator_health(
            {
                "bond_excess_or_deficit_wei": -1,
                "bond_excess_or_deficit_eth": 0.0,
            }
        )
        assert res["status"] == "ACTION_REQUIRED"
        assert any("Bond deficit of 0.000000000000000001 ETH" in a for a in res["alerts"])

    def test_active_vs_expired_locked_bond(self) -> None:
        active = classify_operator_health(
            {
                "bond_excess_or_deficit_wei": 0,
                "locked_bond_wei": 5 * 10**17,
                "locked_bond_until": 1800000000,
                "locked_bond_expired": False,
            }
        )
        assert active["status"] == "ACTION_REQUIRED"
        assert any("Locked bond penalty active" in a for a in active["alerts"])

        expired = classify_operator_health(
            {
                "bond_excess_or_deficit_wei": 0,
                "locked_bond_wei": 5 * 10**17,
                "locked_bond_until": 1700000000,
                "locked_bond_expired": True,
            }
        )
        assert expired["status"] == "WARNING"
        assert any("Expired locked bond" in a for a in expired["alerts"])


class TestClassifyDepositQueueDiagnosisPure:
    """Pure deterministic unit tests for classify_deposit_queue_diagnosis()."""

    def test_withdrawal_queue_absorbing_buffer(self) -> None:
        diag = classify_deposit_queue_diagnosis(
            buffered_wei=1_300 * 10**18,
            depositable_wei=0,
            unfinalized_wq_wei=300_000 * 10**18,
            target_module={
                "name": "Community Staking 0x02",
                "status": "ACTIVE",
                "stake_share_limit_pct": 0.5,
                "active_share_pct": 0.02,
                "depositable_validators": 0,
            },
        )
        assert diag["status"] == "BLOCKED_OR_WAITING"
        assert "WITHDRAWAL_QUEUE_ABSORBING_BUFFER" in diag["codes"]
        assert "NO_DEPOSITABLE_KEYS_IN_MODULE" in diag["codes"]
        assert "offchain_note" in diag

    def test_module_paused_and_share_limit_and_operator_deficit(self) -> None:
        diag = classify_deposit_queue_diagnosis(
            buffered_wei=100 * 10**18,
            depositable_wei=100 * 10**18,
            unfinalized_wq_wei=0,
            target_module={
                "name": "Community Staking",
                "status": "DEPOSITS_PAUSED",
                "stake_share_limit_pct": 9.0,
                "active_share_pct": 9.5,
                "depositable_validators": 10,
            },
            operator_summary={
                "node_operator_id": 34,
                "bond_excess_or_deficit_wei": "-1000",
                "unbonded_keys": 1,
                "depositable_keys": 0,
            },
        )
        assert diag["status"] == "BLOCKED_OR_WAITING"
        assert "MODULE_NOT_ACTIVE" in diag["codes"]
        assert "MODULE_AT_SHARE_LIMIT" in diag["codes"]
        assert "OPERATOR_BOND_DEFICIT_OR_UNBONDED" in diag["codes"]

    def test_ready_for_deposits(self) -> None:
        diag = classify_deposit_queue_diagnosis(
            buffered_wei=18_000 * 10**18,
            depositable_wei=18_000 * 10**18,
            unfinalized_wq_wei=0,
            target_module={
                "name": "Community Staking 0x02",
                "status": "ACTIVE",
                "stake_share_limit_pct": 8.0,
                "active_share_pct": 1.0,
                "depositable_validators": 5,
            },
            operator_summary={
                "node_operator_id": 0,
                "bond_excess_or_deficit_wei": "0",
                "unbonded_keys": 0,
                "depositable_keys": 2,
            },
        )
        assert diag["status"] == "READY_FOR_DEPOSITS"
        assert diag["codes"] == []


class TestClientConfigAndValidation:
    """Client configuration precedence and input validation (zero mocks)."""

    def test_lido_csm_address_env_does_not_hijack_explicit_module(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LIDO_CSM_ADDRESS", ADDR_CUSTOM_CSM)

        c01 = CSMClient(rpc_urls=[MAINNET_RPC_PRIMARY], module="0x01")
        assert c01.module == "0x01"

        c02 = CSMClient(rpc_urls=[MAINNET_RPC_PRIMARY], module="0x02")
        assert c02.module == "0x02"

        c_default = CSMClient(rpc_urls=[MAINNET_RPC_PRIMARY], module=None)
        assert c_default.csm_address == Web3.to_checksum_address(ADDR_CUSTOM_CSM)

    def test_input_validation_errors(self, mainnet_0x01_client: CSMClient) -> None:
        with pytest.raises(ValueError, match="node_operator_id"):
            mainnet_0x01_client.get_node_operator_health(-1)
        with pytest.raises(ValueError, match="additional_keys"):
            mainnet_0x01_client.estimate_next_keys_bond(0, 0)
        with pytest.raises(ValueError, match="additional_keys"):
            mainnet_0x01_client.estimate_next_keys_bond(0, 101)
        with pytest.raises(ValueError, match="Invalid Ethereum address"):
            mainnet_0x01_client.find_node_operators_by_address("not-an-address")
        with pytest.raises(ValueError, match="start_id"):
            mainnet_0x01_client.find_node_operators_by_address(ADDR_PROPOSED, start_id=-1)
        with pytest.raises(ValueError, match="max_scan"):
            mainnet_0x01_client.find_node_operators_by_address(ADDR_PROPOSED, max_scan=0)
        with pytest.raises(ValueError, match="max_scan"):
            mainnet_0x01_client.find_node_operators_by_address(ADDR_PROPOSED, max_scan=2001)
        with pytest.raises(ValueError, match="limit"):
            mainnet_0x01_client.scan_at_risk_operators(limit=0)
        with pytest.raises(ValueError, match="limit"):
            mainnet_0x01_client.scan_at_risk_operators(limit=201)
        with pytest.raises(ValueError, match="start_id"):
            mainnet_0x01_client.scan_at_risk_operators(start_id=-1)
        with pytest.raises(ValueError, match="max_scan"):
            mainnet_0x01_client.scan_at_risk_operators(max_scan=501)


@pytest.mark.live
class TestLiveMainnetAndHoodiClient:
    """Comprehensive live read-only tests on Mainnet (0x01/0x02) and Hoodi Testnet (0x01/0x02)."""

    @pytest.mark.mainnet
    def test_live_mainnet_0x01_and_0x02_module_summaries(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x02_client: CSMClient,
    ) -> None:
        for expected_mod, client in (
            ("0x01", mainnet_0x01_client),
            ("0x02", mainnet_0x02_client),
        ):
            summary = client.get_csm_module_summary()
            assert summary["module"] == expected_mod
            assert client.csm_address == Web3.to_checksum_address(CSM_MODULES[expected_mod])
            assert summary["chain_id"] == 1
            assert summary["block_number"] > 20_000_000
            assert summary["initialized_version"] >= 3
            assert summary["node_operators_count"] > 0
            assert Web3.is_checksum_address(summary["contracts"]["accounting"])
            assert Web3.is_checksum_address(summary["contracts"]["fee_distributor"])
            assert Web3.is_checksum_address(summary["contracts"]["steth"])
            assert int(summary["total_bond_wei"]) > 0
            assert summary["total_bond_eth"] == wei_to_eth(int(summary["total_bond_wei"]))
            assert len(summary["deposit_queues"]) >= 1
            assert summary["fee_distributor"]["tree_cid"]

    @pytest.mark.testnet
    def test_live_hoodi_0x01_and_0x02_module_summaries(
        self,
        hoodi_0x01_client: CSMClient,
        hoodi_0x02_client: CSMClient,
    ) -> None:
        for alias, client in (("0x01", hoodi_0x01_client), ("0x02", hoodi_0x02_client)):
            assert (
                CSMClient(rpc_urls=client._rpc_urls, module=alias).csm_address == client.csm_address
            )
            summary = client.get_csm_module_summary()
            assert summary["chain_id"] == 560048
            assert summary["initialized_version"] >= 3
            assert summary["node_operators_count"] > 0
            assert Web3.is_checksum_address(summary["contracts"]["accounting"])
            assert Web3.is_checksum_address(summary["contracts"]["fee_distributor"])

    @pytest.mark.mainnet
    def test_live_mainnet_operator_health_16_fields_and_locked_bond_p01_regression(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x02_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        h_healthy = mainnet_0x01_samples["op_healthy_health"]
        _check_operator_report(h_healthy)
        assert h_healthy["module"] == "0x01"
        assert h_healthy["chain_id"] == 1
        assert isinstance(h_healthy["keys"]["used_priority_queue"], bool)
        assert isinstance(h_healthy["addresses"]["extended_manager_permissions"], bool)
        assert int(h_healthy["bond"]["current_wei"]) - int(
            h_healthy["bond"]["required_wei"]
        ) == int(h_healthy["bond"]["excess_or_deficit_wei"])

        # P0-1 regression on real locked-bond operator: amount is ETH wei, NOT stETH shares
        locked_id = mainnet_0x01_samples["op_locked_id"]
        h_locked = mainnet_0x01_client.get_node_operator_health(locked_id)
        _check_operator_report(h_locked)
        locked_wei = int(h_locked["bond"]["locked_wei"])
        assert locked_wei > 0
        assert h_locked["bond"]["locked_eth"] == wei_to_eth(locked_wei)

        # Mainnet 0x02 operator health
        h_02 = mainnet_0x02_client.get_node_operator_health(0)
        _check_operator_report(h_02)
        assert h_02["module"] == "0x02"
        assert h_02["chain_id"] == 1
        assert isinstance(h_02["keys"]["used_priority_queue"], bool)

        # Out-of-range operator ID rejected cleanly against live on-chain count
        with pytest.raises(ValueError, match="out of range"):
            mainnet_0x01_client.get_node_operator_health(9_999_999)

    @pytest.mark.testnet
    def test_live_hoodi_operator_health(self, hoodi_0x01_client: CSMClient) -> None:
        h = hoodi_0x01_client.get_node_operator_health(0)
        _check_operator_report(h)
        assert h["chain_id"] == 560048
        assert h["node_operator_id"] == 0
        assert isinstance(h["keys"]["used_priority_queue"], bool)
        assert int(h["bond"]["current_wei"]) >= 0

    @pytest.mark.mainnet
    @pytest.mark.testnet
    def test_live_estimate_next_keys_bond_mainnet_and_hoodi(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x02_client: CSMClient,
        hoodi_0x01_client: CSMClient,
    ) -> None:
        est1 = mainnet_0x01_client.estimate_next_keys_bond(0, additional_keys=1)
        est5 = mainnet_0x01_client.estimate_next_keys_bond(0, additional_keys=5)
        assert est1["chain_id"] == 1
        assert int(est5["required_additional_bond_wei"]) > int(est1["required_additional_bond_wei"])
        assert est1["required_additional_bond_eth"] == wei_to_eth(
            int(est1["required_additional_bond_wei"])
        )

        est02 = mainnet_0x02_client.estimate_next_keys_bond(0, additional_keys=1)
        assert est02["module"] == "0x02"
        assert est02["chain_id"] == 1
        assert int(est02["required_additional_bond_wei"]) >= 0

        est_hoodi = hoodi_0x01_client.estimate_next_keys_bond(0, additional_keys=1)
        assert est_hoodi["chain_id"] == 560048
        assert int(est_hoodi["required_additional_bond_wei"]) >= 0

    @pytest.mark.mainnet
    @pytest.mark.testnet
    def test_live_diagnose_deposit_queue_mainnet_and_hoodi(
        self,
        mainnet_0x02_client: CSMClient,
        hoodi_0x01_client: CSMClient,
    ) -> None:
        diag_main = mainnet_0x02_client.diagnose_deposit_queue(node_operator_id=0)
        assert diag_main["chain_id"] == 1
        assert diag_main["module"] == "0x02"
        assert diag_main["contracts"]["lido_locator"].startswith("0x")
        assert diag_main["contracts"]["staking_router"].startswith("0x")
        assert diag_main["contracts"]["withdrawal_queue"].startswith("0x")
        assert diag_main["target_module"] is not None
        assert diag_main["target_module"]["is_target_module"] is True
        assert len(diag_main["staking_router_modules"]) >= 4
        assert diag_main["diagnosis"]["status"] in ("READY_FOR_DEPOSITS", "BLOCKED_OR_WAITING")
        assert "offchain_note" in diag_main["diagnosis"]
        assert diag_main["operator"]["node_operator_id"] == 0
        assert diag_main["operator"]["block_number"] == diag_main["block_number"]
        assert diag_main["diagnosis"]["operator_assessment"] in (
            "REVIEW_REQUIRED",
            "NO_CONSTRAINT_DETECTED",
        )

        diag_hoodi = hoodi_0x01_client.diagnose_deposit_queue()
        assert diag_hoodi["chain_id"] == 560048
        assert diag_hoodi["target_module"] is not None
        assert "operator" not in diag_hoodi
        assert diag_hoodi["diagnosis"]["operator_assessment"] == "NOT_CHECKED"
        for result in (diag_main, diag_hoodi):
            diagnosis = result["diagnosis"]
            assert diagnosis["estimated_wait_time"] is None
            assert diagnosis["codes"] == [
                code
                for scope in ("protocol", "module", "operator")
                for code in diagnosis["constraints"][scope]
            ]
        assert int(diag_hoodi["protocol_buffer"]["buffered_wei"]) >= 0

    @pytest.mark.mainnet
    def test_live_find_node_operators_by_address_and_pagination(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x02_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        op_id = mainnet_0x01_samples["op_healthy_id"]
        mgr_addr = mainnet_0x01_samples["op_healthy_health"]["addresses"]["manager"]

        page1 = mainnet_0x01_client.find_node_operators_by_address(
            mgr_addr.lower(), max_scan=5, start_id=0
        )
        assert page1["chain_id"] == 1
        assert page1["start_id"] == 0
        assert page1["scanned_operators"] == 5
        assert page1["has_more"] is True
        assert page1["next_start_id"] == 5
        assert page1["failed_count"] == 0
        if op_id < 5:
            assert any(
                m["node_operator_id"] == op_id and "manager" in m["roles"] for m in page1["matches"]
            )

        page2 = mainnet_0x01_client.find_node_operators_by_address(mgr_addr, max_scan=5, start_id=5)
        assert page2["start_id"] == 5
        assert page2["scanned_operators"] == 5
        assert page2["failed_count"] == 0

        # Also test Mainnet 0x02 lookup on Op #0 manager
        op0_02_mgr = mainnet_0x02_client.get_node_operator_health(0)["addresses"]["manager"]
        res_02 = mainnet_0x02_client.find_node_operators_by_address(
            op0_02_mgr, max_scan=10, start_id=0
        )
        assert res_02["module"] == "0x02"
        assert res_02["failed_count"] == 0
        assert any(
            m["node_operator_id"] == 0 and "manager" in m["roles"] for m in res_02["matches"]
        )

    @pytest.mark.mainnet
    @pytest.mark.testnet
    def test_live_scan_at_risk_operators_mainnet_and_hoodi(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x02_client: CSMClient,
        hoodi_0x01_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        deficit_id = mainnet_0x01_samples["op_deficit_id"]
        start = max(0, deficit_id - 2)
        scan_01 = mainnet_0x01_client.scan_at_risk_operators(limit=20, max_scan=10, start_id=start)
        assert scan_01["chain_id"] == 1
        assert scan_01["failed_count"] == 0
        assert scan_01["counts"]["ACTION_REQUIRED"] >= 1
        matched = next(
            (op for op in scan_01["at_risk_operators"] if op["node_operator_id"] == deficit_id),
            None,
        )
        assert matched is not None
        assert matched["status"] == "ACTION_REQUIRED"
        assert matched["locked_bond_eth"] == wei_to_eth(int(matched["locked_bond_wei"]))

        scan_02 = mainnet_0x02_client.scan_at_risk_operators(limit=10, max_scan=30, start_id=0)
        assert scan_02["module"] == "0x02"
        assert scan_02["failed_count"] == 0

        scan_hoodi = hoodi_0x01_client.scan_at_risk_operators(limit=10, max_scan=15, start_id=0)
        assert scan_hoodi["chain_id"] == 560048
        assert scan_hoodi["failed_count"] == 0

    @pytest.mark.mainnet
    def test_live_unclaimed_rewards_proof_mainnet_0x01_and_0x02(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x02_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        rewards = mainnet_0x01_samples["op_healthy_rewards"]
        assert rewards["module"] == "0x01"
        assert rewards["chain_id"] == 1
        assert rewards["root_verified_onchain"] is True
        assert rewards["locally_verified"] is True
        assert rewards["found_in_tree"] is True
        assert rewards["proof_len"] > 0
        assert int(rewards["total_claimable_shares"]) > 0
        assert int(rewards["total_claimable_eth_wei"]) > 0
        assert rewards["total_claimable_wsteth"] == wei_to_eth(
            int(rewards["total_claimable_shares"])
        )

        # Deficit operator: net claimable should be 0 (or reflect bond deficit absorption)
        deficit_id = mainnet_0x01_samples["op_deficit_id"]
        deficit_rewards = mainnet_0x01_client.get_unclaimed_rewards_proof(deficit_id)
        assert deficit_rewards["root_verified_onchain"] is True
        assert int(deficit_rewards["total_claimable_shares"]) >= 0

        # Mainnet 0x02 rewards proof check (Op #0)
        rewards_02 = mainnet_0x02_client.get_unclaimed_rewards_proof(0)
        assert rewards_02["module"] == "0x02"
        assert rewards_02["chain_id"] == 1
        assert rewards_02["root_verified_onchain"] is True


@pytest.mark.live
@pytest.mark.mainnet
class TestRealTcpRpcFailoverAndRevertIsolation:
    """Zero-mock RPC resilience tests using real local TCP proxy + real Mainnet RPC."""

    def test_mid_session_http_429_rotates_to_backup_mainnet_rpc(self) -> None:
        fail_event = threading.Event()
        with start_rpc_failover_proxy(MAINNET_RPC_PRIMARY, fail_event, fail_status=429) as (
            proxy_url,
            stats,
        ):
            client = CSMClient(
                rpc_urls=[proxy_url, MAINNET_RPC_PRIMARY],
                module="0x02",
                timeout=15,
            )
            # Initial session succeeds through local proxy forwarding to real Mainnet
            summary = client.get_csm_module_summary()
            assert summary["rpc_endpoint"] == proxy_url
            assert summary["chain_id"] == 1
            assert stats["forwarded"] > 0

            # Flip local proxy to return real HTTP 429 mid-session
            fail_event.set()
            est = client.estimate_next_keys_bond(0, additional_keys=1)
            assert stats["rejected"] >= 1
            assert client._active_rpc == MAINNET_RPC_PRIMARY
            assert est["chain_id"] == 1
            assert int(est["required_additional_bond_wei"]) >= 0

    def test_real_contract_revert_does_not_failover_to_backup_rpc(self) -> None:
        backup_hits = {"count": 0}
        lock = threading.Lock()

        class _CounterHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                with lock:
                    backup_hits["count"] += 1
                body = b'{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"unexpected"}}'
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with start_local_http_server(_CounterHandler) as (backup_url, _server):
            client = CSMClient(
                rpc_urls=[MAINNET_RPC_PRIMARY, backup_url],
                module="0x01",
                timeout=15,
            )
            # Trigger a real on-chain InvalidProof() revert on CSFeeDistributor.getFeesToDistribute
            with pytest.raises(ContractLogicError):
                client._call_with_failover(
                    lambda _w3, contracts: (
                        contracts["fee_distributor"].functions.getFeesToDistribute(0, 1, []).call()
                    )
                )
            assert client._active_rpc == MAINNET_RPC_PRIMARY
            assert backup_hits["count"] == 0
