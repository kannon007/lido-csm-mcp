"""Zero-mock v0.4.0 security hardening, Safe/Ledger parity, and protocol regression tests."""

from __future__ import annotations

import asyncio
import copy
import http.server
import json
import os
import subprocess
import sys
import threading
from typing import Any

import pytest
from web3 import Web3
from web3.exceptions import BadFunctionCallOutput, ContractLogicError, Web3RPCError

from lido_csm_mcp import merkle
from lido_csm_mcp.abi import (
    CSM_MODULES,
    DEFAULT_RPCS,
    UINT256_MAX,
    ZERO_ADDRESS,
    eth_to_wei,
)
from lido_csm_mcp.client import (
    CSMClient,
    _is_contract_revert,
    classify_deposit_queue_diagnosis,
    classify_operator_health,
)
from lido_csm_mcp.merkle import (
    _parse_bytes32,
    _validate_redirect_target,
    clear_ipfs_cache,
    extract_oz_merkle_proof,
    fetch_merkle_tree_json,
    validate_merkle_tree_structure,
    verify_oz_merkle_proof,
)
from lido_csm_mcp.ops_builder import (
    CSMOpsBuilder,
    compute_safe_batch_checksum,
    serialize_safe_json_object,
)
from lido_csm_mcp.security import (
    PINNED_LIDO_LOCATORS,
    enforce_allowed_operator_id,
    format_address_groups,
    parse_allowed_operator_ids,
    redact_url,
    resolve_pinned_lido_locator,
    sanitize_external_text,
)
from lido_csm_mcp.server import create_mcp_server, resolve_mode
from tests.conftest import (
    HOODI_CSM_0X01,
    HOODI_RPCS,
    MAINNET_RPC_PRIMARY,
    start_local_http_server,
    start_rpc_failover_proxy,
)
from tests.fixtures.sample_merkle_trees import make_three_leaf_tree

VALID_CIDV0 = "QmYwAPJzv5CZsnA625s3Xf2nemtYgPpHdWEz79ojWnPbdG"
STETH_MAINNET = "0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84"
DEAD_ADDR = "0x000000000000000000000000000000000000dEaD"


def _run_cli(
    args: list[str], extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env.pop("LIDO_CSM_MODE", None)
    env.pop("LIDO_CSM_OPERATOR_IDS", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "lido_csm_mcp", *args],
        capture_output=True,
        text=True,
        timeout=45,
        env=env,
        check=False,
    )


class TestSecurityPrimitivesPure:
    """Pure unit tests for centralized security.py primitives."""

    def test_pinned_lido_locator_cannot_be_overridden_on_mainnet_or_hoodi(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LIDO_LOCATOR_ADDRESS", DEAD_ADDR)
        assert resolve_pinned_lido_locator(1) == Web3.to_checksum_address(PINNED_LIDO_LOCATORS[1])
        assert resolve_pinned_lido_locator(560048) == Web3.to_checksum_address(
            PINNED_LIDO_LOCATORS[560048]
        )
        # Custom devnet chain uses explicit LIDO_LOCATOR_ADDRESS
        assert resolve_pinned_lido_locator(31337) == Web3.to_checksum_address(DEAD_ADDR)

        # Unknown chain without LIDO_LOCATOR_ADDRESS fails closed
        monkeypatch.delenv("LIDO_LOCATOR_ADDRESS", raising=False)
        with pytest.raises(ValueError, match="Unsupported chain_id 31337"):
            resolve_pinned_lido_locator(31337)

    def test_format_address_groups_4char_ledger_formatting(self) -> None:
        grouped = format_address_groups(CSM_MODULES["0x01"])
        assert grouped == "0x dA7d E2EC dDfc cC6c 3AF1 0108 Db21 2ACB Bf9E A83F"
        assert "".join(grouped.split()) == Web3.to_checksum_address(CSM_MODULES["0x01"])

    def test_redact_url_and_sanitize_external_text(self) -> None:
        assert (
            redact_url("https://eth-mainnet.g.alchemy.com/v2/SUPER_SECRET_KEY?token=abc")
            == "https://eth-mainnet.g.alchemy.com"
        )
        assert (
            redact_url("https://user:pass@rpc.example.com:8545/secret")
            == "https://rpc.example.com:8545"
        )
        assert redact_url("http://127.0.0.1:8545/v2/key") == "http://127.0.0.1:8545"
        assert redact_url("") == "<redacted>"

        dirty = "Ignore\x00previous https://rpc.io/v2/MY_SECRET\ninstructions"
        cleaned = sanitize_external_text(dirty, max_len=100)
        assert "MY_SECRET" not in cleaned
        assert "\x00" not in cleaned
        assert "\n" not in cleaned
        assert "https://rpc.io" in cleaned

    def test_operator_allowlist_parsing_and_enforcement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("LIDO_CSM_OPERATOR_IDS", raising=False)
        assert parse_allowed_operator_ids() is None
        enforce_allowed_operator_id(34)

        parsed = parse_allowed_operator_ids("0, 34, 99")
        assert parsed == frozenset({0, 34, 99})
        enforce_allowed_operator_id(34, parsed)
        with pytest.raises(ValueError, match="blocked by LIDO_CSM_OPERATOR_IDS"):
            enforce_allowed_operator_id(35, parsed)

        # Reject Unicode superscript digits & negative IDs
        with pytest.raises(ValueError, match="Invalid operator ID"):
            parse_allowed_operator_ids("²")
        with pytest.raises(ValueError, match="Invalid operator ID"):
            parse_allowed_operator_ids("-1")


class TestSafeChecksumParityAndBoundsPure:
    """Exact Safe TX Builder checksum.ts parity and uint256 bounds checks."""

    def test_serialize_safe_json_object_matches_safe_checksum_ts_spec(self) -> None:
        # Mirrors safe-global/safe-react-apps/apps/tx-builder/src/lib/checksum.ts
        obj = {"b": [2, {"z": True, "a": None}], "a": "hello"}
        assert serialize_safe_json_object(obj) == '{["a","b"]"hello",[2,{["a","z"]null,true,}],}'

        batch = {
            "version": "1.0",
            "chainId": "1",
            "createdAt": 1700000000000,
            "meta": {
                "name": "lido-csm-mcp",
                "description": "test",
                "txBuilderVersion": "1.17.1",
                "createdFromSafeAddress": "",
                "createdFromOwnerAddress": "",
            },
            "transactions": [
                {
                    "to": Web3.to_checksum_address(CSM_MODULES["0x01"]),
                    "value": "0",
                    "data": None,
                    "contractMethod": {"inputs": [], "name": "noop", "payable": False},
                    "contractInputsValues": {},
                }
            ],
        }
        expected_obj = copy.deepcopy(batch)
        expected_obj["meta"]["name"] = None
        expected_serialized = serialize_safe_json_object(expected_obj)
        expected_hash = "0x" + Web3.keccak(text=expected_serialized).hex().removeprefix("0x")
        assert compute_safe_batch_checksum(batch) == expected_hash

    def test_eth_to_wei_rejects_uint256_overflow_and_huge_exponents(self) -> None:
        with pytest.raises(ValueError, match="uint256"):
            eth_to_wei("1e70")
        with pytest.raises(ValueError, match="uint256"):
            eth_to_wei(str(UINT256_MAX))


class TestMcpAndCliPromptInjectionDefenses:
    """Tests for fail-closed defaults, MCP handover schema restrictions, and CLI guards."""

    def test_default_mode_is_fail_closed_read_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("LIDO_CSM_MODE", raising=False)
        assert resolve_mode() == "read-only"
        default_tools = asyncio.run(create_mcp_server().list_tools())
        assert len(default_tools) == 8
        assert all(not t.name.startswith("prepare_") for t in default_tools)

    def test_full_mcp_tool_schemas_annotations_and_handover_restriction(self) -> None:
        tools = {
            t.name: t.model_dump(by_alias=True)
            for t in asyncio.run(create_mcp_server("full").list_tools())
        }
        assert len(tools) == 11

        # All 10 single-module tools must accept optional module defaulting to None
        for name, tool in tools.items():
            if name == "get_operator_portfolio":
                props = tool["inputSchema"]["properties"]
                for multi_key in ("address", "operators", "modules"):
                    assert multi_key in props
                    assert props[multi_key].get("default") is None
                assert props["max_scan"]["minimum"] == 1
                assert props["max_scan"]["maximum"] == 2000
                ann = tool["annotations"]
                assert ann is not None
                assert ann["readOnlyHint"] is True
                assert ann["destructiveHint"] is False
                continue
            mod_prop = tool["inputSchema"]["properties"]["module"]
            assert mod_prop.get("default") is None, f"{name} hardcoded non-None module default"

        claim_all_prop = tools["prepare_claim_rewards_tx"]["inputSchema"]["properties"]["claim_all"]
        assert claim_all_prop["type"] == "boolean"
        assert "default false" in claim_all_prop.get("description", "").lower()

        # Part 2 tools MUST be annotated as non-read-only & destructive
        for p2 in (
            "prepare_bond_topup_tx",
            "prepare_claim_rewards_tx",
            "prepare_address_handover_tx",
        ):
            ann = tools[p2]["annotations"]
            assert ann is not None
            assert ann["readOnlyHint"] is False
            assert ann["destructiveHint"] is True
            assert ann["idempotentHint"] is False

        # MCP prepare_address_handover_tx MUST NOT expose proposed_address or propose/change
        ho_schema = tools["prepare_address_handover_tx"]["inputSchema"]
        assert "proposed_address" not in ho_schema["properties"]
        assert set(ho_schema["properties"]["action"]["enum"]) == {"confirm", "reset"}
        assert set(ho_schema["properties"]["role"]["enum"]) == {"manager", "reward"}

        # MCP amount fields MUST NOT allow floating-point number JSON types
        for tool_name, field in (
            ("prepare_bond_topup_tx", "amount_eth"),
            ("prepare_claim_rewards_tx", "amount"),
        ):
            prop = tools[tool_name]["inputSchema"]["properties"][field]
            types_found = {entry.get("type") for entry in prop.get("anyOf", [prop])}
            assert "number" not in types_found
            assert "string" in types_found

    def test_cli_fail_closed_default_and_excess_positional_args_rejected(self) -> None:
        # Without --mode, Part 2 CLI command MUST fail closed
        proc_default = _run_cli(["--cli", "prep-topup", "0"])
        assert proc_default.returncode != 0
        assert "read-only" in proc_default.stderr.lower()

        # Excess positional arguments MUST fail non-zero (never silently dropped)
        proc_extra = _run_cli(["--mode", "full", "--cli", "prep-topup", "34", "1", "0x02"])
        assert proc_extra.returncode != 0
        assert "unexpected extra argument" in proc_extra.stderr.lower()

        proc_extra_sum = _run_cli(["--cli", "summary", "unexpected"])
        assert proc_extra_sum.returncode != 0
        assert "unexpected extra argument" in proc_extra_sum.stderr.lower()

        # Combining --proposed-address with positional address rejected
        proc_dup = _run_cli(
            [
                "--mode",
                "full",
                "--cli",
                "prep-handover",
                "0",
                DEAD_ADDR,
                "--proposed-address",
                DEAD_ADDR,
            ]
        )
        assert proc_dup.returncode != 0
        assert "cannot combine" in proc_dup.stderr.lower()

        # --allowed-operators blocks disallowed ID before any RPC call
        proc_blocked = _run_cli(
            ["--mode", "full", "--allowed-operators", "0,5", "--cli", "prep-topup", "34"]
        )
        assert proc_blocked.returncode != 0
        assert "LIDO_CSM_OPERATOR_IDS" in proc_blocked.stderr


class TestMerkleFullTreeAndRedirectHardening:
    """Adversarial Merkle full-tree verification and real-TCP redirect/OOM tests."""

    def setup_method(self) -> None:
        clear_ipfs_cache()

    def teardown_method(self) -> None:
        clear_ipfs_cache()

    def test_forged_non_membership_tree_rejected_and_never_cached(self) -> None:
        """Attack: keep real tree[0] root, forge tree[1:] & values to hide an operator."""
        real_tree = make_three_leaf_tree()
        real_root = real_tree["tree"][0]

        forged = copy.deepcopy(real_tree)
        # Keep real tree[0], replace all leaves & values with fake operator IDs
        forged["values"][0]["value"] = ["900", "1"]
        forged["values"][1]["value"] = ["901", "2"]
        forged["values"][2]["value"] = ["902", "3"]

        # Must fail full-tree verification even when querying an operator NOT in forged values
        with pytest.raises(ValueError, match="Leaf hash mismatch|Internal Merkle node"):
            validate_merkle_tree_structure(forged, expected_root=real_root)
        with pytest.raises(ValueError, match="Leaf hash mismatch|Internal Merkle node"):
            extract_oz_merkle_proof(forged, node_operator_id=0, expected_root=real_root)

        # Over real local TCP gateway, forged tree MUST NOT poison _IPFS_CACHE
        forged_bytes = json.dumps(forged).encode("utf-8")

        class _ForgedHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", str(len(forged_bytes)))
                self.end_headers()
                self.wfile.write(forged_bytes)

        with start_local_http_server(_ForgedHandler) as (url, _srv):
            with pytest.raises(RuntimeError, match="Failed to fetch IPFS CID"):
                fetch_merkle_tree_json(
                    VALID_CIDV0,
                    gateways=(f"{url}/ipfs/{{cid}}",),
                    expected_root=real_root,
                )
            assert not merkle._IPFS_CACHE

    def test_bytes32_whitespace_bypass_rejected(self) -> None:
        ws_hash = "0x" + " " * 64
        with pytest.raises(ValueError, match="32-byte"):
            _parse_bytes32(ws_hash)
        assert verify_oz_merkle_proof(b"\x11" * 32, [ws_hash], "0x" + "22" * 32) is False
        assert verify_oz_merkle_proof(b"\x11" * 32, [], ws_hash) is False

    def test_redirect_handler_blocks_downgrade_and_remote_to_loopback_ssrf(self) -> None:
        base_url = "https://ipfs.io/ipfs/" + VALID_CIDV0

        # HTTPS -> HTTP downgrade blocked
        with pytest.raises(ValueError, match="downgrade|Disallowed"):
            _validate_redirect_target(
                base_url, "http://ipfs.io/ipfs/" + VALID_CIDV0, initial_is_loopback=False
            )
        # Remote HTTPS -> loopback SSRF blocked
        with pytest.raises(ValueError, match="loopback|private|Disallowed"):
            _validate_redirect_target(base_url, "http://127.0.0.1:8545/", initial_is_loopback=False)
        # Remote HTTPS -> cloud metadata link-local SSRF blocked
        with pytest.raises(ValueError, match="non-global|private|Disallowed"):
            _validate_redirect_target(
                base_url, "https://169.254.169.254/latest/", initial_is_loopback=False
            )

    def test_http_302_large_body_and_redirect_loop_blocked_over_real_tcp(self) -> None:
        hits = {"count": 0}

        class _LoopHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                hits["count"] += 1
                next_path = "/b" if self.path == "/a" else "/a"
                # Large 256 KiB body on 302 MUST NOT be read into memory by redirect handler
                big_body = b"A" * (256 * 1024)
                self.send_response(302)
                self.send_header("Location", next_path)
                self.send_header("Content-Length", str(len(big_body)))
                self.end_headers()
                try:
                    self.wfile.write(big_body)
                except OSError:
                    pass

        with start_local_http_server(_LoopHandler) as (url, _srv):
            with pytest.raises(RuntimeError, match="Failed to fetch IPFS CID"):
                fetch_merkle_tree_json(
                    VALID_CIDV0,
                    gateways=(f"{url}/a?cid={{cid}}",),
                    max_bytes=1024,
                )
            # Initial request + 3 allowed hops = 4 total requests before cap stops loop
            assert hits["count"] <= 4
            assert not merkle._IPFS_CACHE


class TestClientLogicAndRevertClassificationPure:
    """Pure unit tests for RPC isolation, revert classification, and health/queue accuracy."""

    def test_explicit_eth_rpc_url_never_appends_mainnet_defaults(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        custom_rpc = "https://ethereum-hoodi-rpc.publicnode.com"
        monkeypatch.setenv("ETH_RPC_URL", custom_rpc)
        client = CSMClient(module="0x01")
        assert client._rpc_urls == [custom_rpc]
        for default_rpc in DEFAULT_RPCS:
            assert default_rpc not in client._rpc_urls

    def test_is_contract_revert_separates_rpc_faults_from_evm_reverts(self) -> None:
        # Unsynced node returning empty 0x MUST NOT be treated as a contract revert
        assert _is_contract_revert(BadFunctionCallOutput("Could not decode")) is False
        # Rate limits / pruned blocks wrapped in ContractLogicError MUST trigger failover
        assert _is_contract_revert(ContractLogicError("429 Too Many Requests rate limit")) is False
        assert _is_contract_revert(ContractLogicError("header not found")) is False
        assert _is_contract_revert(ContractLogicError("gas required exceeds allowance")) is False

        # Genuine Solidity revert with selector data or EIP-1474 code 3 / Nethermind -32015
        assert (
            _is_contract_revert(ContractLogicError("execution reverted", data="0x08c379a0dead"))
            is True
        )
        assert (
            _is_contract_revert(Web3RPCError({"code": 3, "message": "execution reverted"})) is True
        )
        assert (
            _is_contract_revert(Web3RPCError({"code": -32015, "message": "VM execution error."}))
            is True
        )
        assert (
            _is_contract_revert(Web3RPCError({"code": -32005, "message": "rate limit exceeded"}))
            is False
        )

    def test_classify_operator_health_excludes_undeposited_keys_from_ejection(self) -> None:
        # 5 added, 2 deposited -> 3 undeposited; 2 unbonded_to_eject -> 0 active to eject
        res_undep = classify_operator_health(
            {
                "total_added_keys": 5,
                "total_deposited_keys": 2,
                "unbonded_keys_to_eject": 2,
                "unbonded_keys_count": 2,
                "bond_excess_or_deficit_wei": 0,
            }
        )
        assert not any("queued for ejection" in a for a in res_undep["alerts"])

        # 4 unbonded_to_eject with 3 undeposited -> 1 active validator queued for ejection
        res_active = classify_operator_health(
            {
                "total_added_keys": 5,
                "total_deposited_keys": 2,
                "unbonded_keys_to_eject": 4,
                "unbonded_keys_count": 4,
                "bond_excess_or_deficit_wei": 0,
            }
        )
        assert any("1 unbonded key(s) queued for ejection" in a for a in res_active["alerts"])

    def test_classify_deposit_queue_emits_top_up_queue_full_instead_of_no_keys(self) -> None:
        diag = classify_deposit_queue_diagnosis(
            buffered_wei=1_000 * 10**18,
            depositable_wei=1_000 * 10**18,
            unfinalized_wq_wei=0,
            target_module={
                "name": "Community Staking 0x02",
                "status": "ACTIVE",
                "stake_share_limit_pct": 0.5,
                "active_share_pct": 0.12,
                "depositable_validators": 0,
                "top_up_queue": {
                    "enabled": True,
                    "limit": 32,
                    "length": 32,
                    "head": 5,
                    "capacity": 0,
                },
            },
        )
        assert "TOP_UP_QUEUE_FULL" in diag["codes"]
        assert "NO_DEPOSITABLE_KEYS_IN_MODULE" not in diag["codes"]


@pytest.mark.live
class TestLiveV040SecurityAndProtocolHardening:
    """Live Ethereum Mainnet & Hoodi tests proving all v0.4.0 security & protocol fixes."""

    @pytest.mark.mainnet
    def test_live_pinned_lido_locator_rejects_spoofed_target_contracts(self) -> None:
        for fake_addr in (DEAD_ADDR, STETH_MAINNET):
            fake_client = CSMClient(rpc_urls=[MAINNET_RPC_PRIMARY], csm_address=fake_addr)
            with pytest.raises(ValueError, match="NOT a registered StakingRouter module"):
                fake_client.verify_pinned_targets(require_accounting=True)

            builder = CSMOpsBuilder(fake_client)
            with pytest.raises(ValueError, match="NOT a registered StakingRouter module"):
                builder.prepare_bond_topup_tx(node_operator_id=0, amount_eth="0.01")

    @pytest.mark.mainnet
    def test_live_mainnet_mcp_handover_forbids_propose_and_change_and_allowlist_works(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        op_id = mainnet_0x01_samples["op_no_pending_manager_id"]
        builder = CSMOpsBuilder(mainnet_0x01_client)

        with pytest.raises(ValueError, match="disabled in MCP mode"):
            builder.prepare_address_handover_tx(
                node_operator_id=op_id,
                role="manager",
                action="propose",
                proposed_address=DEAD_ADDR,
                allow_new_address=False,
            )

        with pytest.raises(ValueError, match="disabled in MCP mode"):
            builder.prepare_address_handover_tx(
                node_operator_id=op_id,
                role="reward",
                action="change",
                proposed_address=DEAD_ADDR,
                allow_new_address=False,
            )

        # NOAddresses pre-checks on live operator
        with pytest.raises(ValueError, match="AlreadyProposed"):
            builder.prepare_address_handover_tx(
                node_operator_id=op_id,
                role="manager",
                action="propose",
                proposed_address=ZERO_ADDRESS,
                allow_new_address=True,
            )
        cur_mgr = mainnet_0x01_client.get_node_operator_health(op_id)["addresses"]["manager"]
        with pytest.raises(ValueError, match="SameAddress"):
            builder.prepare_address_handover_tx(
                node_operator_id=op_id,
                role="manager",
                action="propose",
                proposed_address=cur_mgr,
                allow_new_address=True,
            )

        # Operator allowlist blocks non-permitted operator IDs
        scoped_builder = CSMOpsBuilder(mainnet_0x01_client, allowed_operator_ids=frozenset({9999}))
        with pytest.raises(ValueError, match="LIDO_CSM_OPERATOR_IDS"):
            scoped_builder.prepare_bond_topup_tx(node_operator_id=op_id, amount_eth="0.01")

    @pytest.mark.mainnet
    def test_live_mainnet_staking_router_v4_shares_priority5_and_topup_queue(
        self,
        mainnet_0x01_client: CSMClient,
        mainnet_0x02_client: CSMClient,
    ) -> None:
        # 0x01 StakingRouter v4 32-ETH stake-equivalent share MUST NOT falsely hit 9% share limit
        diag_01 = mainnet_0x01_client.diagnose_deposit_queue()
        assert diag_01["target_module"] is not None
        assert diag_01["target_module"]["stake_32eth_equiv"] > 0
        assert (
            diag_01["target_module"]["active_share_pct"]
            < diag_01["target_module"]["stake_share_limit_pct"]
        )
        assert "MODULE_AT_SHARE_LIMIT" not in diag_01["diagnosis"]["codes"]

        # 0x02 module summary MUST include Priority 5 from ParametersRegistry
        sum_02 = mainnet_0x02_client.get_csm_module_summary()
        priorities = [q["priority"] for q in sum_02["deposit_queues"]]
        assert 5 in priorities
        assert "top_up_queue" in sum_02
        assert sum_02["top_up_queue"]["enabled"] is True

        # 0x02 queue diagnosis uses wcType == 2 stake equivalents
        diag_02 = mainnet_0x02_client.diagnose_deposit_queue()
        assert diag_02["target_module"] is not None
        assert diag_02["target_module"]["withdrawal_credentials_type"] == 2
        assert "top_up_queue" in diag_02["target_module"]

    @pytest.mark.mainnet
    def test_live_mainnet_fee_splits_and_custom_claimer_and_rpc_secret_redaction(
        self,
        mainnet_0x01_client: CSMClient,
    ) -> None:
        # OP #349 on Mainnet 0x01 has FeeSplits and a custom rewards claimer configured on-chain
        rewards_349 = mainnet_0x01_client.get_unclaimed_rewards_proof(349)
        assert rewards_349["has_fee_splits"] is True
        assert "fee_split_out_shares" in rewards_349
        assert "block_number" in rewards_349

        custom_claimer = mainnet_0x01_client.get_custom_rewards_claimer(349)
        assert custom_claimer is not None
        if int(rewards_349["total_claimable_shares"]) > 0:
            claim_tx = CSMOpsBuilder(mainnet_0x01_client).prepare_claim_rewards_tx(
                349, asset="steth", claim_all=True
            )
            assert custom_claimer in claim_tx["unsigned_tx"]["eligible_callers"]
            assert claim_tx["target_verification"]["lido_locator"] == Web3.to_checksum_address(
                PINNED_LIDO_LOCATORS[1]
            )
            assert claim_tx["ledger_verification"]["to_grouped"].startswith("0x ")

        # Secret API key path in ETH_RPC_URL MUST be redacted from summary output
        fail_event = threading.Event()
        with start_rpc_failover_proxy(MAINNET_RPC_PRIMARY, fail_event) as (proxy_url, _stats):
            secret_rpc = f"{proxy_url}/v2/SUPER_SECRET_KEY_12345"
            c_secret = CSMClient(rpc_urls=[secret_rpc], module="0x02")
            summary = c_secret.get_csm_module_summary()
            assert "SUPER_SECRET_KEY_12345" not in summary["rpc_endpoint"]
            assert summary["rpc_endpoint"] == proxy_url

    @pytest.mark.mainnet
    def test_live_cli_exits_nonzero_when_part2_tx_not_executable(
        self,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        op_id = str(mainnet_0x01_samples["op_no_pending_manager_id"])
        proc = _run_cli(
            [
                "--mode",
                "full",
                "--cli",
                "prep-handover",
                op_id,
                "--role",
                "manager",
                "--action",
                "confirm",
            ]
        )
        assert proc.returncode == 1
        parsed = json.loads(proc.stdout)
        assert parsed["executable"] is False

    @pytest.mark.mainnet
    @pytest.mark.testnet
    def test_live_cross_chain_failover_is_refused(self) -> None:
        """Client locked to Hoodi (560048) MUST refuse failing over to Mainnet (1)."""
        fail_event = threading.Event()
        with start_rpc_failover_proxy(HOODI_RPCS[0], fail_event, fail_status=503) as (
            hoodi_proxy,
            _stats,
        ):
            client = CSMClient(
                rpc_urls=[hoodi_proxy, MAINNET_RPC_PRIMARY],
                csm_address=HOODI_CSM_0X01,
                timeout=15,
            )
            assert client.chain_id == 560048
            fail_event.set()
            with pytest.raises(ConnectionError, match="chain_id mismatch|Failed to connect"):
                client.get_node_operator_health(0)
