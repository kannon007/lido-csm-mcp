"""Zero-mock tests for MCP/CLI security, live E2E subprocesses, and static audits."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from lido_csm_mcp import __version__
from lido_csm_mcp.server import create_mcp_server

PART1_TOOLS = {
    "get_csm_module_summary",
    "get_node_operator_health",
    "estimate_next_keys_bond",
    "find_node_operators_by_address",
    "scan_at_risk_operators",
    "get_unclaimed_rewards_proof",
    "diagnose_deposit_queue",
    "get_operator_portfolio",
}

PART2_TOOLS = {
    "prepare_bond_topup_tx",
    "prepare_claim_rewards_tx",
    "prepare_address_handover_tx",
}

FORBIDDEN_CUSTODY_TOKENS = (
    "send_raw_transaction",
    "eth_sendRawTransaction",
    "sign_transaction",
    "sign_message",
    "sign_typed_data",
    "from_mnemonic",
    "Account.from_key",
    "--private-key",
)

FORBIDDEN_CUSTODY_IMPORTS = frozenset(
    {
        "eth_account",
        "eth_keys",
        "mnemonic",
        "subprocess",
    }
)

FORBIDDEN_MOCK_IDENTIFIERS = frozenset(
    {
        "Mock",
        "MagicMock",
        "AsyncMock",
        "PropertyMock",
        "NonCallableMock",
        "create_autospec",
        "patch",
        "mocker",
    }
)


def test_cli_reports_package_version() -> None:
    result = _run_cli_subprocess(["--version"])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"lido-csm-mcp {__version__}"


def _list_tool_names(server: object) -> set[str]:
    tools = asyncio.run(server.list_tools())  # type: ignore[attr-defined]
    return {t.name for t in tools}


def _run_cli_subprocess(
    args: list[str],
    *,
    extra_env: dict[str, str] | None = None,
    timeout: int = 45,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "lido_csm_mcp", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )


class TestMCPModeGatingAndCliLock:
    """Hard read-only security boundary tests across MCP and real CLI subprocesses."""

    def test_read_only_vs_full_tool_registration(self) -> None:
        ro_names = _list_tool_names(create_mcp_server("read-only"))
        assert ro_names == PART1_TOOLS
        assert ro_names.isdisjoint(PART2_TOOLS)

        full_names = _list_tool_names(create_mcp_server("full"))
        assert full_names == PART1_TOOLS | PART2_TOOLS

    def test_env_var_locks_mcp_server_and_cli_subprocess(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LIDO_CSM_MODE", "read-only")
        assert _list_tool_names(create_mcp_server()) == PART1_TOOLS

        proc = _run_cli_subprocess(
            ["--cli", "prep-topup", "0"],
            extra_env={"LIDO_CSM_MODE": "read-only"},
            timeout=15,
        )
        assert proc.returncode != 0
        assert "read-only" in proc.stderr.lower()

    @pytest.mark.parametrize(
        "argv",
        [
            ["--mode", "read-only", "--cli", "prep-topup", "0"],
            ["--mode", "read-only", "--cli", "prep-claim", "0"],
            ["--mode", "read-only", "--cli", "prep-handover", "0"],
        ],
    )
    def test_part2_cli_commands_blocked_in_read_only_subprocess(self, argv: list[str]) -> None:
        proc = _run_cli_subprocess(argv, timeout=15)
        assert proc.returncode != 0
        assert "read-only" in proc.stderr.lower()
        assert proc.stdout.strip() == ""


class TestStaticSecurityAndZeroMockAudits:
    """Static codebase invariants: 100% zero private keys and 100% zero mocks."""

    def test_zero_private_key_handling_in_source(self) -> None:
        src_dir = Path(__file__).resolve().parent.parent / "src" / "lido_csm_mcp"
        py_files = sorted(src_dir.rglob("*.py"))
        assert py_files

        violations: list[str] = []
        for path in py_files:
            content = path.read_text(encoding="utf-8")
            for token in FORBIDDEN_CUSTODY_TOKENS:
                if token in content:
                    violations.append(f"{path.name}: found forbidden token {token!r}")
            tree = ast.parse(content, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".")[0]
                        if root in FORBIDDEN_CUSTODY_IMPORTS:
                            violations.append(f"{path.name}:{node.lineno}: imports {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    root = (node.module or "").split(".")[0]
                    if root in FORBIDDEN_CUSTODY_IMPORTS:
                        violations.append(f"{path.name}:{node.lineno}: imports from {node.module}")

        assert not violations, "Zero-private-key audit failed:\n" + "\n".join(violations)

    def test_zero_mocks_in_test_suite(self) -> None:
        """AST audit enforcing zero unittest.mock / Mock / patch / monkeypatch.setattr."""
        tests_dir = Path(__file__).resolve().parent
        py_files = sorted(tests_dir.rglob("*.py"))
        assert py_files

        violations: list[str] = []
        for path in py_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if (
                            alias.name == "unittest.mock"
                            or alias.name.startswith("unittest.mock.")
                            or alias.name == "mock"
                        ):
                            violations.append(f"{path.name}:{node.lineno}: imports {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == "unittest.mock" or mod.startswith("unittest.mock.") or mod == "mock":
                        violations.append(f"{path.name}:{node.lineno}: imports from {mod}")
                    if mod == "unittest":
                        for alias in node.names:
                            if alias.name == "mock":
                                violations.append(
                                    f"{path.name}:{node.lineno}: imports mock from unittest"
                                )
                elif isinstance(node, ast.Name) and node.id in FORBIDDEN_MOCK_IDENTIFIERS:
                    violations.append(f"{path.name}:{node.lineno}: uses {node.id}")
                elif isinstance(node, ast.Attribute):
                    if node.attr in FORBIDDEN_MOCK_IDENTIFIERS:
                        violations.append(f"{path.name}:{node.lineno}: accesses .{node.attr}")
                    if node.attr == "setattr" and isinstance(node.value, ast.Name):
                        if node.value.id in ("monkeypatch", "MonkeyPatch"):
                            violations.append(
                                f"{path.name}:{node.lineno}: uses {node.value.id}.setattr to mock"
                            )

        assert not violations, "Zero-mock audit failed:\n" + "\n".join(violations)


@pytest.mark.live
@pytest.mark.mainnet
class TestLiveCliAndMcpStdioE2E:
    """Real subprocess end-to-end tests for CLI commands and MCP stdio JSON-RPC against Mainnet."""

    def test_live_cli_part1_and_part2_commands(
        self,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        deficit_id = str(mainnet_0x01_samples["op_deficit_id"])
        healthy_id = str(mainnet_0x01_samples["op_healthy_id"])
        mgr_addr = mainnet_0x01_samples["op_healthy_health"]["addresses"]["manager"]

        # Part 1: summary (0x02)
        p_sum = _run_cli_subprocess(["--cli", "summary", "--module", "0x02"])
        assert p_sum.returncode == 0, p_sum.stderr
        d_sum = json.loads(p_sum.stdout)
        assert d_sum["module"] == "0x02"
        assert d_sum["chain_id"] == 1

        # Part 1: operator, bond, find, at-risk, rewards
        p_op = _run_cli_subprocess(["--cli", "operator", deficit_id])
        assert p_op.returncode == 0, p_op.stderr
        d_op = json.loads(p_op.stdout)
        assert d_op["node_operator_id"] == int(deficit_id)
        assert d_op["bond_assessment"]["has_deficit"] == (
            int(d_op["bond"]["excess_or_deficit_wei"]) < 0
        )
        assert d_op["account_roles"]["owner_address"] in (
            d_op["addresses"]["manager"],
            d_op["addresses"]["reward"],
        )

        p_bond = _run_cli_subprocess(["--cli", "bond", healthy_id, "2"])
        assert p_bond.returncode == 0, p_bond.stderr
        assert json.loads(p_bond.stdout)["additional_keys"] == 2

        p_find = _run_cli_subprocess(["--cli", "find", mgr_addr, "--max-scan", "10"])
        assert p_find.returncode == 0, p_find.stderr
        assert json.loads(p_find.stdout)["failed_count"] == 0

        start = str(max(0, int(deficit_id) - 2))
        p_risk = _run_cli_subprocess(["--cli", "at-risk", "--start-id", start, "--max-scan", "10"])
        assert p_risk.returncode == 0, p_risk.stderr
        assert json.loads(p_risk.stdout)["counts"]["ACTION_REQUIRED"] >= 1

        # Part 2: prep-topup requires explicit --mode full (fail-closed default is read-only)
        p_topup = _run_cli_subprocess(["--mode", "full", "--cli", "prep-topup", deficit_id])
        assert p_topup.returncode == 0, p_topup.stderr
        d_topup = json.loads(p_topup.stdout)
        assert d_topup["summary"]["current_bond_eth"] is not None
        assert d_topup["summary"]["required_bond_eth"] is not None
        assert d_topup["simulation"]["ok"] is True
        assert d_topup["executable"] is True
        assert d_topup["target_verification"]["lido_locator"].startswith("0x")
        assert d_topup["ledger_verification"]["to_grouped"].startswith("0x ")

        # Part 2: prep-handover propose (CLI-only)
        p_ho = _run_cli_subprocess(
            [
                "--mode",
                "full",
                "--cli",
                "prep-handover",
                healthy_id,
                "--role",
                "manager",
                "--action",
                "propose",
                "--proposed-address",
                "0x1111111111111111111111111111111111111111",
            ]
        )
        assert p_ho.returncode == 0, p_ho.stderr
        d_ho = json.loads(p_ho.stdout)
        assert d_ho["simulation"]["ok"] is True
        assert d_ho["executable"] is True

    def test_live_mcp_stdio_handshake_list_and_live_tool_call(self) -> None:
        """Spawn real MCP stdio server, run JSON-RPC handshake + live tools/call on Mainnet 0x02."""
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(
            [sys.executable, "-m", "lido_csm_mcp", "--mode", "read-only"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        def _send(msg: dict[str, Any]) -> None:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        def _recv_jsonrpc() -> dict[str, Any]:
            line = proc.stdout.readline()
            assert line, f"Unexpected EOF from MCP stdout; stderr={proc.stderr.read()!r}"
            parsed = json.loads(line)
            assert isinstance(parsed, dict)
            assert parsed.get("jsonrpc") == "2.0"
            return parsed

        try:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "pytest-e2e", "version": "1.0.0"},
                    },
                }
            )
            init_resp = _recv_jsonrpc()
            assert init_resp.get("id") == 1
            assert "result" in init_resp
            assert init_resp["result"]["serverInfo"]["version"] == __version__

            _send({"jsonrpc": "2.0", "method": "notifications/initialized"})

            _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            list_resp = _recv_jsonrpc()
            assert list_resp.get("id") == 2
            tool_names = {t["name"] for t in list_resp["result"]["tools"]}
            assert tool_names == PART1_TOOLS

            _send(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "get_csm_module_summary",
                        "arguments": {"module": "0x02"},
                    },
                }
            )
            call_resp = _recv_jsonrpc()
            assert call_resp.get("id") == 3
            assert not call_resp["result"].get("isError", False)
            content_text = call_resp["result"]["content"][0]["text"]
            payload = json.loads(content_text)
            assert payload["module"] == "0x02"
            assert payload["chain_id"] == 1
            assert payload["initialized_version"] >= 3
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
