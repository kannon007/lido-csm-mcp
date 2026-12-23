"""Zero-mock tests for LIDO_CSM_CHAIN_ID fail-closed network lock across all entrypoints."""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import subprocess
import sys
from typing import Any

import pytest

from lido_csm_mcp import parse_configured_chain_id
from lido_csm_mcp.abi import UINT256_MAX
from lido_csm_mcp.client import CSMClient
from lido_csm_mcp.ops_builder import CSMOpsBuilder
from lido_csm_mcp.portfolio import PortfolioOperatorRef, get_operator_portfolio
from lido_csm_mcp.security import TransactionRequestError
from lido_csm_mcp.server import clear_client_cache, create_mcp_server, get_client
from tests.conftest import HOODI_CSM_0X01, start_local_http_server
from tests.test_claim_snapshot import _CSM, _REWARD, _Report

INVALID_CHAIN_ID_STRINGS: tuple[str, ...] = (
    "",
    " ",
    " 1",
    "1 ",
    "0",
    "01",
    "-1",
    "+1",
    "0x1",
    "1,560048",
    "true",
    "false",
    "1.0",
    "1e0",
    "１",
    "١",
    str(UINT256_MAX + 1),
    "9" * 4301,
    "1\n",
)


def _unpack_mcp_result(result: Any) -> dict[str, Any]:
    if hasattr(result, "model_dump"):
        return dict(result.model_dump(by_alias=True)["structuredContent"])
    return dict(json.loads(result[0][0].text))


def _make_chain_rpc_handler(
    chain_id_int: int,
    stats: dict[str, Any],
) -> type[http.server.BaseHTTPRequestHandler]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = req["method"]
            stats["requests"] += 1
            stats["methods"].append(method)
            if method == "eth_chainId":
                res: Any = hex(chain_id_int)
            elif method == "eth_blockNumber":
                res = "0x100"
            else:
                res = "0x"
            body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return _Handler


def _run_cli(
    args: list[str],
    *,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env.pop("ETH_RPC_URL", None)
    env.pop("LIDO_CSM_CHAIN_ID", None)
    env.pop("LIDO_CSM_MODE", None)
    env.pop("LIDO_CSM_OPERATOR_SCOPES", None)
    env.pop("LIDO_CSM_OPERATOR_IDS", None)
    env.pop("LIDO_CSM_SENDER", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "lido_csm_mcp", *args],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=False,
    )


class TestParseConfiguredChainIdPure:
    """Strict syntax validation for LIDO_CSM_CHAIN_ID with zero RPC calls."""

    def test_unset_and_valid_positive_decimal_values(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("LIDO_CSM_CHAIN_ID", raising=False)
        assert parse_configured_chain_id() is None
        assert parse_configured_chain_id(None) is None

        for raw, expected in (("1", 1), ("560048", 560048), (str(UINT256_MAX), UINT256_MAX)):
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", raw)
            assert parse_configured_chain_id() == expected
            assert parse_configured_chain_id(raw) == expected

    @pytest.mark.parametrize("bad_raw", INVALID_CHAIN_ID_STRINGS)
    def test_all_malformed_strings_rejected_with_zero_rpc(
        self, bad_raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stats: dict[str, Any] = {"requests": 0, "methods": []}
        with start_local_http_server(_make_chain_rpc_handler(1, stats)) as (url, _):
            monkeypatch.setenv("ETH_RPC_URL", url)
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", bad_raw)
            clear_client_cache()

            with pytest.raises(TransactionRequestError) as ei:
                parse_configured_chain_id()
            assert ei.value.status == "INVALID_CHAIN_ID"

            with pytest.raises(TransactionRequestError) as ei_client:
                CSMClient(rpc_urls=[url], module="0x01")
            assert ei_client.value.status == "INVALID_CHAIN_ID"

            with pytest.raises(TransactionRequestError) as ei_port:
                get_operator_portfolio(
                    operators=[PortfolioOperatorRef(module="0x01", node_operator_id=0)],
                    client_factory=lambda mod: CSMClient(rpc_urls=[url], module=mod),
                )
            assert ei_port.value.status == "INVALID_CHAIN_ID"

            with pytest.raises(TransactionRequestError) as ei_srv:
                create_mcp_server("read-only")
            assert ei_srv.value.status == "INVALID_CHAIN_ID"

        assert stats["requests"] == 0

    @pytest.mark.parametrize("bad_non_str", [1, True, False, 1.5, ["1"]])
    def test_non_string_direct_arguments_rejected(self, bad_non_str: object) -> None:
        with pytest.raises(TransactionRequestError) as ei:
            parse_configured_chain_id(bad_non_str)
        assert ei.value.status == "INVALID_CHAIN_ID"

    def test_mcp_tool_schemas_do_not_expose_lido_csm_chain_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("LIDO_CSM_CHAIN_ID", raising=False)
        tools = asyncio.run(create_mcp_server("full").list_tools())
        assert len(tools) == 11
        for tool in tools:
            props = tool.model_dump(by_alias=True)["inputSchema"]["properties"]
            assert "LIDO_CSM_CHAIN_ID" not in props
            assert "lido_csm_chain_id" not in props


class TestChainIdGuardMatrixLoopback:
    """4-way consistency, cache isolation, scope intersection, MCP, and CLI semantics."""

    def setup_method(self) -> None:
        clear_client_cache()

    def teardown_method(self) -> None:
        clear_client_cache()

    def test_rpc_mismatch_fails_closed_without_caching_or_failover(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        primary_stats: dict[str, Any] = {"requests": 0, "methods": []}
        backup_stats: dict[str, Any] = {"requests": 0, "methods": []}
        with (
            start_local_http_server(_make_chain_rpc_handler(560048, primary_stats)) as (p_url, _),
            start_local_http_server(_make_chain_rpc_handler(1, backup_stats)) as (b_url, _),
        ):
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "1")
            client = CSMClient(rpc_urls=[p_url, b_url], module="0x01")
            with pytest.raises(TransactionRequestError, match="network") as ei:
                client.get_csm_module_summary()
            assert ei.value.status == "CHAIN_MISMATCH"
            assert backup_stats["requests"] == 0
            assert client._w3 is None
            assert client._chain_id is None
            assert client._contracts == {}
            assert "eth_call" not in primary_stats["methods"]

    def test_same_process_env_switch_invalidates_client_cache_and_cached_instance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stats: dict[str, Any] = {"requests": 0, "methods": []}
        with start_local_http_server(_make_chain_rpc_handler(560048, stats)) as (url, _):
            monkeypatch.setenv("ETH_RPC_URL", url)
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
            clear_client_cache()

            c_hoodi = get_client("0x01")
            assert c_hoodi.chain_id == 560048

            # Switch env in same process to Mainnet (1):
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "1")
            c_mainnet = get_client("0x01")
            assert c_mainnet is not c_hoodi

            # Even reusing the previously connected client MUST re-check LIDO_CSM_CHAIN_ID!
            with pytest.raises(TransactionRequestError, match="network") as ei:
                _ = c_hoodi.chain_id
            assert ei.value.status == "CHAIN_MISMATCH"

            with pytest.raises(TransactionRequestError, match="network") as ei2:
                c_hoodi.get_csm_module_summary()
            assert ei2.value.status == "CHAIN_MISMATCH"

            # Switching to invalid value also blocks cached client with 0 new RPC calls
            reqs_before = stats["requests"]
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "0x1")
            with pytest.raises(TransactionRequestError) as ei3:
                _ = c_hoodi.chain_id
            assert ei3.value.status == "INVALID_CHAIN_ID"
            assert stats["requests"] == reqs_before

    def test_mcp_all_8_part1_tools_return_structured_chain_mismatch_without_keyerror(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stats: dict[str, Any] = {"requests": 0, "methods": []}
        with start_local_http_server(_make_chain_rpc_handler(560048, stats)) as (url, _):
            monkeypatch.setenv("ETH_RPC_URL", url)
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "1")
            monkeypatch.delenv("LIDO_CSM_ADDRESS", raising=False)
            clear_client_cache()
            server = create_mcp_server("read-only")

            part1_calls: list[tuple[str, dict[str, Any]]] = [
                ("get_csm_module_summary", {"module": "0x01"}),
                ("get_node_operator_health", {"node_operator_id": 0, "module": "0x01"}),
                ("estimate_next_keys_bond", {"node_operator_id": 0, "module": "0x01"}),
                (
                    "find_node_operators_by_address",
                    {"address": "0x1111111111111111111111111111111111111111", "module": "0x01"},
                ),
                ("scan_at_risk_operators", {"module": "0x01"}),
                ("get_unclaimed_rewards_proof", {"node_operator_id": 0, "module": "0x01"}),
                ("diagnose_deposit_queue", {"module": "0x01"}),
                (
                    "get_operator_portfolio",
                    {"operators": [{"module": "0x01", "node_operator_id": 0}]},
                ),
            ]
            for tool_name, arguments in part1_calls:
                data = _unpack_mcp_result(asyncio.run(server.call_tool(tool_name, arguments)))
                assert data["status"] == "CHAIN_MISMATCH", tool_name
                assert data["executable"] is False, tool_name
                assert "unsigned_tx" not in data, tool_name

            assert "eth_call" not in stats["methods"]

    def test_mcp_part2_4way_consistency_and_scopes_intersection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Part A: 0-RPC checks with unreachable RPC
        stats: dict[str, Any] = {"requests": 0, "methods": []}
        with start_local_http_server(_make_chain_rpc_handler(560048, stats)) as (url, _):
            monkeypatch.setenv("ETH_RPC_URL", url)
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "1")
            monkeypatch.delenv("LIDO_CSM_OPERATOR_SCOPES", raising=False)
            monkeypatch.delenv("LIDO_CSM_SENDER", raising=False)
            clear_client_cache()
            server = create_mcp_server("full")

            # 1) Setting LIDO_CSM_CHAIN_ID does NOT exempt expected_chain_id -> CHAIN_REQUIRED
            for p2_tool, extra in (
                ("prepare_bond_topup_tx", {"amount_eth": "0.1"}),
                ("prepare_claim_rewards_tx", {"claim_all": True}),
                ("prepare_address_handover_tx", {"role": "manager", "action": "confirm"}),
            ):
                res_req = _unpack_mcp_result(
                    asyncio.run(
                        server.call_tool(
                            p2_tool, {"node_operator_id": 0, "module": "0x01", **extra}
                        )
                    )
                )
                assert res_req["status"] == "CHAIN_REQUIRED"
                assert res_req["executable"] is False
                assert all(
                    res_req[k] is None
                    for k in (
                        "unsigned_tx",
                        "ledger_verification",
                        "safe_tx_builder_json",
                        "cast_ledger_command",
                    )
                )

            # 2) expected_chain_id != LIDO_CSM_CHAIN_ID -> 0-RPC CHAIN_MISMATCH
            for p2_tool, extra in (
                ("prepare_bond_topup_tx", {"amount_eth": "0.1"}),
                ("prepare_claim_rewards_tx", {"claim_all": True}),
                ("prepare_address_handover_tx", {"role": "manager", "action": "confirm"}),
            ):
                res_mm = _unpack_mcp_result(
                    asyncio.run(
                        server.call_tool(
                            p2_tool,
                            {
                                "node_operator_id": 0,
                                "module": "0x01",
                                "expected_chain_id": 560048,
                                **extra,
                            },
                        )
                    )
                )
                assert res_mm["status"] == "CHAIN_MISMATCH"
                assert "network" in res_mm["next_step"].lower()
                assert res_mm["executable"] is False
                assert res_mm["unsigned_tx"] is None

            # 3) Empty intersection with LIDO_CSM_OPERATOR_SCOPES -> 0-RPC OPERATOR_SCOPE_DENIED
            monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", f"560048:{HOODI_CSM_0X01}:0")
            res_empty = _unpack_mcp_result(
                asyncio.run(
                    server.call_tool(
                        "prepare_claim_rewards_tx",
                        {
                            "node_operator_id": 0,
                            "module": "0x01",
                            "expected_chain_id": 1,
                            "claim_all": True,
                        },
                    )
                )
            )
            assert res_empty["status"] == "OPERATOR_SCOPE_DENIED"
            assert res_empty["executable"] is False
            assert stats["requests"] == 0

            # 4) expected_chain_id == LIDO_CSM_CHAIN_ID == 1, scope matches chain 1,
            #    but RPC returns 560048 -> CHAIN_MISMATCH
            monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", "1:0x01:0")
            res_rpc_mm = _unpack_mcp_result(
                asyncio.run(
                    server.call_tool(
                        "prepare_claim_rewards_tx",
                        {
                            "node_operator_id": 0,
                            "module": "0x01",
                            "expected_chain_id": 1,
                            "claim_all": True,
                        },
                    )
                )
            )
            assert res_rpc_mm["status"] == "CHAIN_MISMATCH"
            assert res_rpc_mm["executable"] is False
            assert "eth_call" not in stats["methods"]

        # Part B: Matching Hoodi loopback report + LIDO_CSM_OPERATOR_SCOPES intersection
        report = _Report(20, shares=10**18)
        with start_local_http_server(report.handler()) as (url, _):
            monkeypatch.setenv("ETH_RPC_URL", url)
            monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
            monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", f"1:0x01:0,560048:{_CSM}:0")
            clear_client_cache()
            client = CSMClient(rpc_urls=[url], csm_address=_CSM)

            # Same chain (560048), operator 1 not in intersection -> OPERATOR_SCOPE_DENIED
            with pytest.raises(TransactionRequestError) as ei_denied:
                CSMOpsBuilder(client, expected_chain_id=560048).prepare_claim_rewards_tx(
                    1, claim_all=True
                )
            assert ei_denied.value.status == "OPERATOR_SCOPE_DENIED"

            # Same chain (560048), operator 0 in intersection -> ALLOWED
            res_ok = CSMOpsBuilder(client, expected_chain_id=560048).prepare_claim_rewards_tx(
                0, claim_all=True
            )
            assert res_ok["executable"] is True

    def test_cli_part1_part2_readonly_and_mcp_stdio_startup_gates(self) -> None:
        # 1) MCP stdio startup with invalid LIDO_CSM_CHAIN_ID -> stderr only, stdout == "", exit 1
        p_stdio = _run_cli(["--mode", "read-only"], extra_env={"LIDO_CSM_CHAIN_ID": "0x1"})
        assert p_stdio.returncode == 1
        assert p_stdio.stdout == ""
        assert "Error: INVALID_CHAIN_ID:" in p_stdio.stderr

        # 2) CLI Part 2 in read-only mode with invalid LIDO_CSM_CHAIN_ID -> read-only wins first!
        p_ro = _run_cli(
            ["--mode", "read-only", "--cli", "prep-topup", "0"],
            extra_env={"LIDO_CSM_CHAIN_ID": "0x1"},
        )
        assert p_ro.returncode != 0
        assert p_ro.stdout == ""
        assert "read-only" in p_ro.stderr.lower()

        # 3) CLI Part 1 with invalid LIDO_CSM_CHAIN_ID -> stdout == "", stderr Error, exit 1
        for cmd in (["--cli", "summary"], ["--cli", "portfolio", "--operators", "0x01:0"]):
            p_p1_bad = _run_cli(cmd, extra_env={"LIDO_CSM_CHAIN_ID": "01"})
            assert p_p1_bad.returncode == 1
            assert p_p1_bad.stdout == ""
            assert "Error: INVALID_CHAIN_ID:" in p_p1_bad.stderr

        # 4) CLI Part 2 full mode with invalid LIDO_CSM_CHAIN_ID -> withheld JSON + stderr + exit 1
        p_p2_bad = _run_cli(
            ["--mode", "full", "--cli", "prep-topup", "0", "0.1"],
            extra_env={"LIDO_CSM_CHAIN_ID": "bad"},
        )
        assert p_p2_bad.returncode == 1
        assert "Error: INVALID_CHAIN_ID:" in p_p2_bad.stderr
        d_p2_bad = json.loads(p_p2_bad.stdout)
        assert d_p2_bad["status"] == "INVALID_CHAIN_ID"
        assert d_p2_bad["executable"] is False
        assert all(
            d_p2_bad[k] is None
            for k in (
                "unsigned_tx",
                "ledger_verification",
                "safe_tx_builder_json",
                "cast_ledger_command",
            )
        )

        # 5) Wrong-chain RPC via CLI Part 1 and Part 2
        stats: dict[str, Any] = {"requests": 0, "methods": []}
        with start_local_http_server(_make_chain_rpc_handler(560048, stats)) as (url, _):
            p_p1_mm = _run_cli(
                ["--cli", "summary"],
                extra_env={"ETH_RPC_URL": url, "LIDO_CSM_CHAIN_ID": "1"},
            )
            assert p_p1_mm.returncode == 1
            assert p_p1_mm.stdout == ""
            assert "Error: CHAIN_MISMATCH:" in p_p1_mm.stderr

            p_p2_mm = _run_cli(
                ["--mode", "full", "--cli", "prep-topup", "0", "0.1"],
                extra_env={"ETH_RPC_URL": url, "LIDO_CSM_CHAIN_ID": "1"},
            )
            assert p_p2_mm.returncode == 1
            assert "Error: CHAIN_MISMATCH:" in p_p2_mm.stderr
            d_p2_mm = json.loads(p_p2_mm.stdout)
            assert d_p2_mm["status"] == "CHAIN_MISMATCH"
            assert d_p2_mm["executable"] is False
            assert d_p2_mm["unsigned_tx"] is None

    def test_overlong_4301_digit_chain_id_cli_part2_no_traceback(self) -> None:
        proc = _run_cli(
            ["--mode", "full", "--cli", "prep-topup", "0", "0.1"],
            extra_env={"LIDO_CSM_CHAIN_ID": "9" * 4301},
        )
        assert proc.returncode == 1
        assert "Traceback" not in proc.stderr
        assert "Error: INVALID_CHAIN_ID:" in proc.stderr
        data = json.loads(proc.stdout)
        assert data["status"] == "INVALID_CHAIN_ID"
        assert data["executable"] is False
        assert all(
            data[k] is None
            for k in (
                "unsigned_tx",
                "ledger_verification",
                "safe_tx_builder_json",
                "cast_ledger_command",
            )
        )

    def test_empty_scope_intersection_blocks_with_zero_rpc_without_expected_chain_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stats: dict[str, Any] = {"requests": 0, "methods": []}
        with start_local_http_server(_make_chain_rpc_handler(1, stats)) as (url, _):
            monkeypatch.setenv("ETH_RPC_URL", url)
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "1")
            monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", f"560048:{HOODI_CSM_0X01}:0")
            monkeypatch.delenv("LIDO_CSM_SENDER", raising=False)
            clear_client_cache()

            # Python direct call without expected_chain_id -> 0 RPC OPERATOR_SCOPE_DENIED
            client = CSMClient(rpc_urls=[url], module="0x01")
            with pytest.raises(TransactionRequestError) as ei:
                CSMOpsBuilder(client).prepare_bond_topup_tx(0, amount_eth="0.1")
            assert ei.value.status == "OPERATOR_SCOPE_DENIED"
            assert stats["requests"] == 0

            # Conflicting expected_chain_id still reports CHAIN_MISMATCH first at 0 RPC
            with pytest.raises(TransactionRequestError, match="network") as ei_mm:
                CSMOpsBuilder(client, expected_chain_id=560048).prepare_bond_topup_tx(
                    0, amount_eth="0.1"
                )
            assert ei_mm.value.status == "CHAIN_MISMATCH"
            assert stats["requests"] == 0

            # CLI Part 2 without expected_chain_id -> 0 RPC OPERATOR_SCOPE_DENIED
            proc = _run_cli(
                ["--mode", "full", "--cli", "prep-topup", "0", "0.1"],
                extra_env={
                    "ETH_RPC_URL": url,
                    "LIDO_CSM_CHAIN_ID": "1",
                    "LIDO_CSM_OPERATOR_SCOPES": f"560048:{HOODI_CSM_0X01}:0",
                },
            )
            assert proc.returncode == 1
            assert "Error: OPERATOR_SCOPE_DENIED:" in proc.stderr
            data = json.loads(proc.stdout)
            assert data["status"] == "OPERATOR_SCOPE_DENIED"
            assert data["executable"] is False
            assert data["unsigned_tx"] is None
            assert stats["requests"] == 0

    def test_cached_connection_rechecks_live_chain_id_on_endpoint_switch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from lido_csm_mcp.merkle import clear_ipfs_cache

        report = _Report(20, shares=10**18)
        state = {"chain_id": 560048, "chain_id_calls": 0, "eth_call_calls": 0}
        base_cls = report.handler()

        class _SwitchableChainHandler(base_cls):  # type: ignore[valid-type,misc]
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                if req["method"] == "eth_chainId":
                    state["chain_id_calls"] += 1
                    self._reply(
                        {"jsonrpc": "2.0", "id": req["id"], "result": hex(state["chain_id"])}
                    )
                    return
                if req["method"] == "eth_call":
                    state["eth_call_calls"] += 1
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        clear_ipfs_cache()
        clear_client_cache()
        with start_local_http_server(_SwitchableChainHandler) as (url, _):
            monkeypatch.setenv("ETH_RPC_URL", url)
            monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
            monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", f"560048:{_CSM}:0")
            monkeypatch.delenv("LIDO_CSM_SENDER", raising=False)

            server = create_mcp_server("full")
            client = get_client(_CSM)
            # First request succeeds on 560048 and warms the connection cache
            res_ok = _unpack_mcp_result(
                asyncio.run(
                    server.call_tool(
                        "prepare_claim_rewards_tx",
                        {
                            "node_operator_id": 0,
                            "module": _CSM,
                            "expected_chain_id": 560048,
                            "claim_all": True,
                        },
                    )
                )
            )
            assert res_ok["executable"] is True
            assert res_ok["unsigned_tx"]["chain_id"] == 560048
            # web3.py v7 validation middleware emits 2 eth_chainId calls per eth_call;
            # our client adds at most 3 (1 at request boundary + 1 after external IPFS GET
            # + 1 before tx export).
            assert state["chain_id_calls"] - 2 * state["eth_call_calls"] <= 3

            # Same URL silently switches to Mainnet (chain_id=1) while contracts stay responsive
            state["chain_id"] = 1

            # 1) MCP prepare_claim_rewards_tx MUST reject with CHAIN_MISMATCH and clear cache
            res_switched = _unpack_mcp_result(
                asyncio.run(
                    server.call_tool(
                        "prepare_claim_rewards_tx",
                        {
                            "node_operator_id": 0,
                            "module": _CSM,
                            "expected_chain_id": 560048,
                            "claim_all": True,
                        },
                    )
                )
            )
            assert res_switched["status"] == "CHAIN_MISMATCH"
            assert "network" in res_switched["next_step"].lower()
            assert res_switched["executable"] is False
            assert res_switched["unsigned_tx"] is None
            assert client._w3 is None
            assert client._chain_id is None
            assert client._contracts == {}

            # 2) Direct client.chain_id also detects switch when cached on 560048
            state["chain_id"] = 560048
            assert client.chain_id == 560048
            state["chain_id"] = 1
            with pytest.raises(TransactionRequestError, match="network") as ei_cid:
                _ = client.chain_id
            assert ei_cid.value.status == "CHAIN_MISMATCH"
            assert client._w3 is None
            assert client._chain_id is None

    def test_simulation_never_swallows_or_rewrites_chain_mismatch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from web3 import Web3

        deposit_sel = bytes(Web3.keccak(text="depositETH(uint256)")[:4])
        report = _Report(20, shares=10**18)
        sim_mode = {"fail_override": True, "fail_plain_pruned": False}
        base_cls = report.handler()

        class _PrimaryHandler(base_cls):  # type: ignore[valid-type,misc]
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                if req["method"] == "eth_call":
                    params = req.get("params", [])
                    tx = params[0]
                    data = bytes.fromhex(tx["data"][2:])
                    if data[:4] == deposit_sel:
                        if sim_mode["fail_override"] and len(params) >= 3:
                            self._reply(
                                {
                                    "jsonrpc": "2.0",
                                    "id": req["id"],
                                    "error": {
                                        "code": -32602,
                                        "message": "state override not supported",
                                    },
                                }
                            )
                            return
                        if sim_mode["fail_plain_pruned"] and len(params) == 2:
                            self._reply(
                                {
                                    "jsonrpc": "2.0",
                                    "id": req["id"],
                                    "error": {"code": -32000, "message": "missing trie node"},
                                }
                            )
                            return
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        backup_stats: dict[str, Any] = {"requests": 0, "methods": []}
        with (
            start_local_http_server(_PrimaryHandler) as (primary_url, _),
            start_local_http_server(_make_chain_rpc_handler(1, backup_stats)) as (backup_url, _),
        ):
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
            monkeypatch.delenv("LIDO_CSM_OPERATOR_SCOPES", raising=False)

            # Case 1: No sender -> primary rejects state_override -> backup returns chain 1
            # Must NOT fall back to plain eth_call and export unsigned_tx!
            monkeypatch.delenv("LIDO_CSM_SENDER", raising=False)
            client_1 = CSMClient(rpc_urls=[primary_url, backup_url], csm_address=_CSM)
            with pytest.raises(TransactionRequestError, match="network") as ei1:
                CSMOpsBuilder(client_1, expected_chain_id=560048).prepare_bond_topup_tx(
                    0, amount_eth="0.01"
                )
            assert ei1.value.status == "CHAIN_MISMATCH"

            # Case 2: Configured sender -> primary returns missing trie node -> backup returns 1
            # Must NOT rewrite CHAIN_MISMATCH into SIMULATION_FAILED!
            sim_mode["fail_override"] = False
            sim_mode["fail_plain_pruned"] = True
            monkeypatch.setenv("LIDO_CSM_SENDER", _REWARD)
            client_2 = CSMClient(rpc_urls=[primary_url, backup_url], csm_address=_CSM)
            with pytest.raises(TransactionRequestError, match="network") as ei2:
                CSMOpsBuilder(client_2, expected_chain_id=560048).prepare_bond_topup_tx(
                    0, amount_eth="0.01"
                )
            assert ei2.value.status == "CHAIN_MISMATCH"

    @pytest.mark.parametrize(
        ("op_kind", "use_sender"),
        [
            ("topup", False),
            ("topup", True),
            ("handover", False),
            ("handover", True),
        ],
    )
    def test_topup_and_handover_never_approve_primary_simulation_via_backup_chain_id(
        self,
        op_kind: str,
        use_sender: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from web3 import Web3

        from tests.test_claim_snapshot import _address

        sim_sel = bytes(
            Web3.keccak(
                text=(
                    "depositETH(uint256)"
                    if op_kind == "topup"
                    else "proposeNodeOperatorManagerAddressChange(uint256,address)"
                )
            )[:4]
        )

        primary_report = _Report(20, shares=10**18)
        primary_report._responses[_CSM].append(
            ("proposeNodeOperatorManagerAddressChange(uint256,address)", [], [])
        )
        backup_report = _Report(20, shares=10**18)
        backup_report._responses[_CSM].append(
            ("proposeNodeOperatorManagerAddressChange(uint256,address)", [], [])
        )

        # Attack state: primary switches to chain 1 on sim eth_call, returns empty success,
        # then fails (or returns chain 1) on the explicit post-simulation eth_chainId check.
        attack = {
            "sim_seen": False,
            "post_sim_chain_calls": 0,
            "post_sim_mode": "rpc_error",  # "rpc_error" or "wrong_chain"
            "backup_chain_calls": 0,
        }

        primary_base = primary_report.handler()
        backup_base = backup_report.handler()

        class _AttackPrimaryHandler(primary_base):  # type: ignore[valid-type,misc]
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                method = req["method"]
                if method == "eth_call":
                    tx = req["params"][0]
                    data = bytes.fromhex(tx["data"][2:])
                    if data[:4] == sim_sel:
                        attack["sim_seen"] = True
                        self._reply({"jsonrpc": "2.0", "id": req["id"], "result": "0x"})
                        return
                elif method == "eth_chainId" and attack["sim_seen"]:
                    attack["post_sim_chain_calls"] += 1
                    # 1st post-sim call is web3.py v7's eth_call ValidationMiddleware;
                    # 2nd post-sim call is our explicit _verify_live_chain_id_on_w3 check.
                    if (
                        attack["post_sim_chain_calls"] >= 2
                        and attack["post_sim_mode"] == "rpc_error"
                    ):
                        self._reply(
                            {
                                "jsonrpc": "2.0",
                                "id": req["id"],
                                "error": {"code": -32000, "message": "chainId temporarily down"},
                            }
                        )
                        return
                    self._reply({"jsonrpc": "2.0", "id": req["id"], "result": hex(1)})
                    return
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        class _CompleteBackupHandler(backup_base):  # type: ignore[valid-type,misc]
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                if req["method"] == "eth_chainId":
                    attack["backup_chain_calls"] += 1
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        with (
            start_local_http_server(_AttackPrimaryHandler) as (p_url, _),
            start_local_http_server(_CompleteBackupHandler) as (b_url, _),
        ):
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
            monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", f"560048:{_CSM}:0")
            if use_sender:
                monkeypatch.setenv("LIDO_CSM_SENDER", _REWARD)
            else:
                monkeypatch.delenv("LIDO_CSM_SENDER", raising=False)

            # Mode 1: Primary fails post-sim eth_chainId while complete backup is 560048.
            # Must fail closed (withheld, all 4 payloads None) and NEVER ask backup for chainId!
            client = CSMClient(rpc_urls=[p_url, b_url], csm_address=_CSM)
            builder = CSMOpsBuilder(client, expected_chain_id=560048)
            if op_kind == "topup":
                res = builder.prepare_bond_topup_tx(0, amount_eth="0.01")
            else:
                res = builder.prepare_address_handover_tx(
                    0, role="manager", action="propose", proposed_address=_address(9)
                )
            assert attack["sim_seen"] is True
            assert attack["backup_chain_calls"] == 0
            assert res["executable"] is False
            assert res["simulation"]["ok"] is False
            assert all(
                res[k] is None
                for k in (
                    "unsigned_tx",
                    "ledger_verification",
                    "safe_tx_builder_json",
                    "cast_ledger_command",
                )
            )
            assert client._w3 is None
            assert client._chain_id is None
            assert client._contracts == {}

            # Mode 2: Primary returns wrong chain 1 on post-sim eth_chainId -> CHAIN_MISMATCH
            attack["sim_seen"] = False
            attack["post_sim_chain_calls"] = 0
            attack["post_sim_mode"] = "wrong_chain"
            client2 = CSMClient(rpc_urls=[p_url, b_url], csm_address=_CSM)
            builder2 = CSMOpsBuilder(client2, expected_chain_id=560048)
            with pytest.raises(TransactionRequestError, match="network") as ei:
                if op_kind == "topup":
                    builder2.prepare_bond_topup_tx(0, amount_eth="0.01")
                else:
                    builder2.prepare_address_handover_tx(
                        0, role="manager", action="propose", proposed_address=_address(9)
                    )
            assert ei.value.status == "CHAIN_MISMATCH"
            assert attack["backup_chain_calls"] == 0
            assert client2._w3 is None
            assert client2._chain_id is None

    def test_all_public_read_methods_and_properties_recheck_chain_id_on_cached_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from web3 import Web3

        report = _Report(20, shares=10**18)
        state = {"chain_id": 560048, "wrong_chain_eth_calls": 0}
        base_cls = report.handler()

        class _SwitchableReadHandler(base_cls):  # type: ignore[valid-type,misc]
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                if req["method"] == "eth_chainId":
                    self._reply(
                        {"jsonrpc": "2.0", "id": req["id"], "result": hex(state["chain_id"])}
                    )
                    return
                if req["method"] == "eth_call" and state["chain_id"] != 560048:
                    state["wrong_chain_eth_calls"] += 1
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        acc_sel = "0x" + Web3.keccak(text="ACCOUNTING()")[:4].hex()
        checks: list[tuple[str, Any]] = [
            ("get_custom_rewards_claimer", lambda c: c.get_custom_rewards_claimer(0)),
            ("round_trip_steth_shares_wei", lambda c: c.round_trip_steth_shares_wei(125)),
            ("eth_call", lambda c: c.eth_call({"to": _CSM, "data": acc_sel}, 20)),
            ("accounting_address", lambda c: c.accounting_address),
            ("csm_address", lambda c: c.csm_address),
            ("w3", lambda c: c.w3),
            ("chain_id", lambda c: c.chain_id),
        ]

        with start_local_http_server(_SwitchableReadHandler) as (url, _):
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
            for label, invoke in checks:
                state["chain_id"] = 560048
                state["wrong_chain_eth_calls"] = 0
                client = CSMClient(rpc_urls=[url], csm_address=_CSM)
                # Warm connection + contract cache on 560048
                assert client.get_node_operator_health(0)["chain_id"] == 560048
                assert client._w3 is not None

                # Switch same URL to chain 1
                state["chain_id"] = 1
                with pytest.raises(TransactionRequestError, match="network") as ei:
                    invoke(client)
                assert ei.value.status == "CHAIN_MISMATCH", label
                assert state["wrong_chain_eth_calls"] == 0, label
                assert client._w3 is None, label
                assert client._chain_id is None, label
                assert client._contracts == {}, label

    @pytest.mark.parametrize("op_kind", ["topup", "handover"])
    def test_topup_and_handover_target_verification_to_health_chain_switch(
        self,
        op_kind: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 7 Proof 1: Chain switch after target_verification before stage-2 health."""
        from web3 import Web3

        from tests.test_claim_snapshot import _address

        steth_sel = bytes(Web3.keccak(text="STETH()")[:4])
        report = _Report(20, shares=10**18)
        report._responses[_CSM].append(
            ("proposeNodeOperatorManagerAddressChange(uint256,address)", [], [])
        )
        state = {
            "chain_id": 560048,
            "flipped": False,
            "chain1_eth_calls": 0,
        }
        base_cls = report.handler()

        class _FlipAfterTargetVerifyHandler(base_cls):  # type: ignore[valid-type,misc]
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                method = req["method"]
                if method == "eth_chainId":
                    self._reply(
                        {"jsonrpc": "2.0", "id": req["id"], "result": hex(state["chain_id"])}
                    )
                    return
                flip_after = False
                if method == "eth_call":
                    if state["chain_id"] != 560048:
                        state["chain1_eth_calls"] += 1
                    tx = req["params"][0]
                    if (
                        not state["flipped"]
                        and tx["to"].lower() == _CSM.lower()
                        and bytes.fromhex(tx["data"][2:])[:4] == steth_sel
                    ):
                        flip_after = True
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()
                if flip_after:
                    state["flipped"] = True
                    state["chain_id"] = 1

        with start_local_http_server(_FlipAfterTargetVerifyHandler) as (url, _):
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
            monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", f"560048:{_CSM}:0")
            monkeypatch.delenv("LIDO_CSM_SENDER", raising=False)

            client = CSMClient(rpc_urls=[url], csm_address=_CSM)
            builder = CSMOpsBuilder(client, expected_chain_id=560048)
            with pytest.raises(TransactionRequestError, match="network") as ei:
                if op_kind == "topup":
                    builder.prepare_bond_topup_tx(0, amount_eth="0.01")
                else:
                    builder.prepare_address_handover_tx(
                        0, role="manager", action="propose", proposed_address=_address(9)
                    )
            assert ei.value.status == "CHAIN_MISMATCH"
            assert state["flipped"] is True
            assert state["chain1_eth_calls"] == 0
            assert client._w3 is None
            assert client._chain_id is None
            assert client._contracts == {}
            assert client._contract_cache == {}

    @pytest.mark.parametrize("op_kind", ["topup", "handover"])
    def test_topup_and_handover_post_health_pre_simulation_chain_switch(
        self,
        op_kind: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 7 Proof 2a: Chain switch after stage-2 health before _simulate_call."""
        from eth_abi import decode as abi_decode
        from web3 import Web3

        from lido_csm_mcp.abi import MULTICALL3_ADDRESS
        from tests.test_claim_snapshot import _address

        sim_sel = bytes(
            Web3.keccak(
                text=(
                    "depositETH(uint256)"
                    if op_kind == "topup"
                    else "proposeNodeOperatorManagerAddressChange(uint256,address)"
                )
            )[:4]
        )
        primary_report = _Report(20, shares=10**18)
        primary_report._responses[_CSM].append(
            ("proposeNodeOperatorManagerAddressChange(uint256,address)", [], [])
        )
        backup_report = _Report(20, shares=10**18)
        backup_report._responses[_CSM].append(
            ("proposeNodeOperatorManagerAddressChange(uint256,address)", [], [])
        )
        state = {
            "chain_id": 560048,
            "flipped": False,
            "sim_eth_calls": 0,
            "chain1_eth_calls": 0,
            "backup_calls": 0,
        }
        primary_base = primary_report.handler()
        backup_base = backup_report.handler()

        class _FlipAfterHealthHandler(primary_base):  # type: ignore[valid-type,misc]
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                method = req["method"]
                if method == "eth_chainId":
                    self._reply(
                        {"jsonrpc": "2.0", "id": req["id"], "result": hex(state["chain_id"])}
                    )
                    return
                flip_after = False
                if method == "eth_call":
                    tx = req["params"][0]
                    data = bytes.fromhex(tx["data"][2:])
                    if data[:4] == sim_sel:
                        state["sim_eth_calls"] += 1
                    if state["chain_id"] != 560048:
                        state["chain1_eth_calls"] += 1
                    if not state["flipped"] and tx["to"].lower() == MULTICALL3_ADDRESS.lower():
                        subcalls = abi_decode(["(address,bool,bytes)[]"], data[4:])[0]
                        if len(subcalls) == 11:
                            flip_after = True
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()
                if flip_after:
                    state["flipped"] = True
                    state["chain_id"] = 1

        class _CountingBackupHandler(backup_base):  # type: ignore[valid-type,misc]
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                state["backup_calls"] += 1
                super().do_POST()

        with (
            start_local_http_server(_FlipAfterHealthHandler) as (p_url, _),
            start_local_http_server(_CountingBackupHandler) as (b_url, _),
        ):
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
            monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", f"560048:{_CSM}:0")
            monkeypatch.delenv("LIDO_CSM_SENDER", raising=False)

            client = CSMClient(rpc_urls=[p_url, b_url], csm_address=_CSM)
            builder = CSMOpsBuilder(client, expected_chain_id=560048)
            with pytest.raises(TransactionRequestError, match="network") as ei:
                if op_kind == "topup":
                    builder.prepare_bond_topup_tx(0, amount_eth="0.01")
                else:
                    builder.prepare_address_handover_tx(
                        0, role="manager", action="propose", proposed_address=_address(9)
                    )
            assert ei.value.status == "CHAIN_MISMATCH"
            assert state["flipped"] is True
            assert state["sim_eth_calls"] == 0
            assert state["chain1_eth_calls"] == 0
            assert state["backup_calls"] == 0
            assert client._w3 is None
            assert client._chain_id is None
            assert client._contracts == {}
            assert client._contract_cache == {}

    @pytest.mark.parametrize("op_kind", ["topup", "handover"])
    @pytest.mark.parametrize("use_sender", [False, True])
    @pytest.mark.parametrize("post_sim_mode", ["wrong_chain", "rpc_error"])
    def test_topup_and_handover_inflight_client_rotation_still_verifies_sim_w3(
        self,
        op_kind: str,
        use_sender: bool,
        post_sim_mode: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 7 Proof 2b: In-flight real failover to backup never bypasses sim_w3 chain check."""
        import threading

        from web3 import Web3

        from tests.test_claim_snapshot import _address

        sim_sel = bytes(
            Web3.keccak(
                text=(
                    "depositETH(uint256)"
                    if op_kind == "topup"
                    else "proposeNodeOperatorManagerAddressChange(uint256,address)"
                )
            )[:4]
        )
        acc_sel_bytes = bytes(Web3.keccak(text="ACCOUNTING()")[:4])
        acc_sel_hex = "0x" + acc_sel_bytes.hex()

        primary_report = _Report(20, shares=10**18)
        primary_report._responses[_CSM].append(
            ("proposeNodeOperatorManagerAddressChange(uint256,address)", [], [])
        )
        backup_report = _Report(20, shares=10**18)
        backup_report._responses[_CSM].append(
            ("proposeNodeOperatorManagerAddressChange(uint256,address)", [], [])
        )

        sim_paused = threading.Event()
        release_sim = threading.Event()
        state: dict[str, Any] = {
            "primary_transient_fail_acc": False,
            "post_sim_armed": False,
            "primary_post_sim_chain_calls": 0,
            "backup_chain_calls": 0,
            "backup_eth_calls": 0,
        }
        primary_base = primary_report.handler()
        backup_base = backup_report.handler()

        class _InflightSimPrimaryHandler(primary_base):  # type: ignore[valid-type,misc]
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                method = req["method"]
                if method == "eth_call":
                    tx = req["params"][0]
                    data = bytes.fromhex(tx["data"][2:])
                    if data[:4] == sim_sel:
                        sim_paused.set()
                        assert release_sim.wait(timeout=10.0)
                        self._reply({"jsonrpc": "2.0", "id": req["id"], "result": "0x"})
                        return
                    if (
                        state["primary_transient_fail_acc"]
                        and tx["to"].lower() == _CSM.lower()
                        and data[:4] == acc_sel_bytes
                    ):
                        body = json.dumps({"error": "temporary primary 500"}).encode("utf-8")
                        self.send_response(500)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                elif method == "eth_chainId" and state["post_sim_armed"]:
                    state["primary_post_sim_chain_calls"] += 1
                    # 1st post-sim eth_chainId is web3.py v7 ValidationMiddleware;
                    # 2nd post-sim eth_chainId is our explicit _verify_live_chain_id_on_w3 check.
                    if state["primary_post_sim_chain_calls"] >= 2:
                        if post_sim_mode == "rpc_error":
                            self._reply(
                                {
                                    "jsonrpc": "2.0",
                                    "id": req["id"],
                                    "error": {
                                        "code": -32000,
                                        "message": "chainId temporarily down",
                                    },
                                }
                            )
                            return
                        self._reply({"jsonrpc": "2.0", "id": req["id"], "result": hex(1)})
                        return
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        class _CompleteBackupHandler(backup_base):  # type: ignore[valid-type,misc]
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                if req["method"] == "eth_chainId":
                    state["backup_chain_calls"] += 1
                elif req["method"] == "eth_call":
                    state["backup_eth_calls"] += 1
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        with (
            start_local_http_server(_InflightSimPrimaryHandler) as (p_url, _),
            start_local_http_server(_CompleteBackupHandler) as (b_url, _),
        ):
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
            monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", f"560048:{_CSM}:0")
            if use_sender:
                monkeypatch.setenv("LIDO_CSM_SENDER", _REWARD)
            else:
                monkeypatch.delenv("LIDO_CSM_SENDER", raising=False)

            client = CSMClient(rpc_urls=[p_url, b_url], csm_address=_CSM)
            builder = CSMOpsBuilder(client, expected_chain_id=560048)
            t1_out: dict[str, Any] = {}

            def _run_prepare() -> None:
                try:
                    if op_kind == "topup":
                        t1_out["result"] = builder.prepare_bond_topup_tx(0, amount_eth="0.01")
                    else:
                        t1_out["result"] = builder.prepare_address_handover_tx(
                            0, role="manager", action="propose", proposed_address=_address(9)
                        )
                except Exception as exc:
                    t1_out["error"] = exc

            t1 = threading.Thread(target=_run_prepare, daemon=True)
            t1.start()
            assert sim_paused.wait(timeout=5.0), "Simulation did not reach primary pause point"
            assert client._active_rpc == p_url

            # Actively rotate the shared client to the complete 560048 backup via a real failover
            state["primary_transient_fail_acc"] = True
            raw_acc = client.eth_call({"to": _CSM, "data": acc_sel_hex}, 20)
            assert len(raw_acc) == 32
            assert client._active_rpc == b_url
            state["primary_transient_fail_acc"] = False

            # Record backup baseline AFTER rotation; backup must receive 0 calls from post-sim check
            backup_chain_base = state["backup_chain_calls"]
            backup_eth_call_base = state["backup_eth_calls"]

            # Arm primary's post-sim eth_chainId fault/mismatch and release simulation response
            state["post_sim_armed"] = True
            release_sim.set()
            t1.join(timeout=10.0)
            assert not t1.is_alive()

            assert state["primary_post_sim_chain_calls"] >= 2
            assert state["backup_chain_calls"] == backup_chain_base
            assert state["backup_eth_calls"] == backup_eth_call_base
            assert client._w3 is None
            assert client._chain_id is None
            assert client._contracts == {}
            assert client._contract_cache == {}

            if post_sim_mode == "wrong_chain":
                assert "error" in t1_out
                err = t1_out["error"]
                assert isinstance(err, TransactionRequestError)
                assert err.status == "CHAIN_MISMATCH"
                assert "network" in str(err).lower()
            else:
                assert "error" not in t1_out, t1_out.get("error")
                res = t1_out["result"]
                assert res["status"] == "SIMULATION_FAILED"
                assert res["executable"] is False
                assert res["simulation"]["ok"] is False
                assert all(
                    res[k] is None
                    for k in (
                        "unsigned_tx",
                        "ledger_verification",
                        "safe_tx_builder_json",
                        "cast_ledger_command",
                    )
                )


@pytest.mark.live
@pytest.mark.mainnet
class TestLiveChainIdGuardMainnet:
    """Live Mainnet regression: LIDO_CSM_CHAIN_ID=1 passes, 560048 fails closed."""

    def test_live_mainnet_chain_id_lock_allows_1_and_blocks_560048(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Use default multi-RPC Mainnet failover pool (not a single pinned endpoint).
        monkeypatch.delenv("ETH_RPC_URL", raising=False)
        monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "1")
        clear_client_cache()
        client_ok = CSMClient(module="0x02")
        summary = client_ok.get_csm_module_summary()
        assert summary["chain_id"] == 1

        # Flip to Hoodi chain ID against live Mainnet RPC pool -> fail-closed CHAIN_MISMATCH
        monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
        clear_client_cache()
        client_wrong = CSMClient(module="0x01")
        with pytest.raises(TransactionRequestError, match="network") as ei:
            client_wrong.get_csm_module_summary()
        assert ei.value.status == "CHAIN_MISMATCH"

        with pytest.raises(TransactionRequestError, match="network") as ei_p:
            get_operator_portfolio(
                operators=[PortfolioOperatorRef(module="0x01", node_operator_id=0)],
                include_rewards=False,
                client_factory=lambda mod: CSMClient(module=mod),
            )
        assert ei_p.value.status == "CHAIN_MISMATCH"

        # CLI live check against Mainnet RPC pool with LIDO_CSM_CHAIN_ID=560048
        p_cli = _run_cli(
            ["--cli", "summary"],
            extra_env={"LIDO_CSM_CHAIN_ID": "560048"},
        )
        assert p_cli.returncode == 1
        assert p_cli.stdout == ""
        assert "Error: CHAIN_MISMATCH:" in p_cli.stderr
