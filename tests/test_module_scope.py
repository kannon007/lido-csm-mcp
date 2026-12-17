"""Exercise scoped tools and deployment selection without network access."""

import asyncio
import json

import pytest

from lido_csm_mcp.abi import (
    CSM_MODULES,
    ZERO_ADDRESS,
    ModuleNetworkError,
    resolve_csm_address,
)
from lido_csm_mcp.operator_diagnostics import claim_permissions
from lido_csm_mcp.server import create_mcp_server, get_client
from tests.conftest import HOODI_CSM_0X01, HOODI_CSM_0X02


@pytest.mark.parametrize("alias,hoodi", [("0x01", HOODI_CSM_0X01), ("0x02", HOODI_CSM_0X02)])
def test_network_binding(alias: str, hoodi: str) -> None:
    assert resolve_csm_address(alias.upper(), chain_id=560048) == hoodi
    assert resolve_csm_address(alias, chain_id=1) == CSM_MODULES[alias]
    with pytest.raises(ModuleNetworkError):
        resolve_csm_address(hoodi.lower(), chain_id=1)
    with pytest.raises(ModuleNetworkError):
        resolve_csm_address(CSM_MODULES[alias], chain_id=560048)
    with pytest.raises(ModuleNetworkError):
        resolve_csm_address(alias, chain_id=31337)
    assert resolve_csm_address(hoodi, chain_id=31337) == hoodi


def test_cache_keeps_alias_distinct_from_address_and_rpc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ETH_RPC_URL", "http://localhost:10001")
    first = get_client("0x02")
    assert first is get_client(" 0X02 ")
    assert first is not get_client(CSM_MODULES["0x02"])
    monkeypatch.setenv("ETH_RPC_URL", "http://localhost:10002")
    assert first is not get_client("0x02")


def test_all_operator_tools_require_scope_before_rpc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LIDO_CSM_ADDRESS", raising=False)
    monkeypatch.setenv("ETH_RPC_URL", "http://localhost:1")
    server = create_mcp_server("full")
    count = 0
    for tool in asyncio.run(server.list_tools()):
        props = tool.model_dump(by_alias=True)["inputSchema"]["properties"]
        assert "module-local" in props["module"]["description"]
        if "node_operator_id" not in props:
            continue
        count += 1
        params = {"node_operator_id": 0}
        if "role" in props:
            params.update(role="manager", action="confirm")
        result = asyncio.run(server.call_tool(tool.name, params))
        if hasattr(result, "model_dump"):
            data = result.model_dump(by_alias=True)["structuredContent"]
        else:
            data = json.loads(result[0][0].text)
        assert data["status"] == "MODULE_REQUIRED"
        assert data["executable"] is False
        assert "unsigned_tx" not in data
    assert count == 7


@pytest.mark.parametrize("extended", [False, True])
def test_claim_roles_are_independent_of_ownership(extended: bool) -> None:
    reward, manager = CSM_MODULES.values()
    roles = {"reward": reward, "manager": manager, "extended_manager_permissions": extended}
    unknown = claim_permissions(roles, None)
    assert unknown["custom_claimer_checked"] is False
    for custom in (ZERO_ADDRESS, reward, manager):
        result = claim_permissions(roles, custom)
        assert result["custom_claimer_checked"] is True
        assert result["eligible_callers"] == [reward, manager]
        assert result["recipient"] == reward
    roles["manager"] = reward
    assert claim_permissions(roles, HOODI_CSM_0X01)["eligible_callers"] == [reward, HOODI_CSM_0X01]


@pytest.mark.parametrize("raw", ["", "0:0x01:0", "1:0x03:0", "1:0x02:-1", "1:0x02:0,", "３:0x01:0"])
def test_invalid_scope_stops_preparation(raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from lido_csm_mcp.security import operator_scopes

    monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", raw)
    with pytest.raises(ValueError):
        operator_scopes()


def test_chain_qualified_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    from lido_csm_mcp.security import operator_scopes

    monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", "1:0x02:0,560048:0x01:34")
    assert operator_scopes() == {(1, CSM_MODULES["0x02"], 0), (560048, HOODI_CSM_0X01, 34)}


def test_mcp_requires_chain_and_topup_amount(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ETH_RPC_URL", "http://localhost:1")
    server = create_mcp_server("full")
    for tool in asyncio.run(server.list_tools()):
        if not tool.name.startswith("prepare_"):
            continue
        args = {"module": "0x02", "node_operator_id": 0}
        result = asyncio.run(server.call_tool(tool.name, args))
        data = (
            result.model_dump(by_alias=True)["structuredContent"]
            if hasattr(result, "model_dump")
            else json.loads(result[0][0].text)
        )
        assert data["status"] == "CHAIN_REQUIRED"
        assert not data["executable"] and data["unsigned_tx"] is None
    result = asyncio.run(
        server.call_tool(
            "prepare_bond_topup_tx",
            {
                "module": "0x02",
                "node_operator_id": 0,
                "expected_chain_id": 1,
            },
        )
    )
    data = (
        result.model_dump(by_alias=True)["structuredContent"]
        if hasattr(result, "model_dump")
        else json.loads(result[0][0].text)
    )
    assert data["status"] == "TOPUP_AMOUNT_REQUIRED"
    assert not data["executable"]


def test_denied_operator_is_a_structured_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ETH_RPC_URL", "http://localhost:1")
    server = create_mcp_server("full", allowed_operator_ids=frozenset({34}))
    result = asyncio.run(
        server.call_tool(
            "prepare_claim_rewards_tx",
            {
                "node_operator_id": 0,
                "module": "0x02",
                "expected_chain_id": 1,
                "claim_all": True,
            },
        )
    )
    data = (
        result.model_dump(by_alias=True)["structuredContent"]
        if hasattr(result, "model_dump")
        else json.loads(result[0][0].text)
    )
    assert data["status"] == "OPERATOR_SCOPE_DENIED"
    assert data["executable"] is False and data["unsigned_tx"] is None
