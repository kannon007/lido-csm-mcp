"""End-to-end claim snapshot checks using real loopback RPC and IPFS traffic."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler
from typing import Any

import pytest
from eth_abi import decode, encode
from web3 import Web3

from lido_csm_mcp.abi import MULTICALL3_ADDRESS, NODE_OPERATOR_ABI_TYPES, ZERO_ADDRESS
from lido_csm_mcp.client import CSMClient
from lido_csm_mcp.merkle import clear_ipfs_cache
from lido_csm_mcp.ops_builder import CSMOpsBuilder
from lido_csm_mcp.security import resolve_pinned_lido_locator
from tests.conftest import start_local_http_server
from tests.fixtures.sample_merkle_trees import build_oz_standard_v1_tree

_CID = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"
_CHAIN_ID = 560048


def _address(byte: int) -> str:
    return Web3.to_checksum_address(f"0x{byte:02x}" * 1 + f"{byte:02x}" * 19)


def _selector(signature: str) -> bytes:
    return bytes(Web3.keccak(text=signature)[:4])


_CSM, _ROUTER, _STETH, _REWARD = map(_address, (1, 2, 3, 4))
_FEES = "getFeesToDistribute(uint256,uint256,bytes32[])"
_CLAIM = "claimRewardsStETH(uint256,uint256,uint256,bytes32[])"
_CLAIM_UNSTETH = "claimRewardsUnstETH(uint256,uint256,uint256,bytes32[])"


class _Report:
    def __init__(
        self,
        block: int,
        *,
        unavailable: bool = False,
        reorg: bool = False,
        shares: int | None = None,
        transient_null_block_once: bool = False,
        transient_reorg_once: bool = False,
        always_reorg: bool = False,
    ):
        self.block = block
        self.shares = block if shares is None else shares
        self.accounting = _address(block + 1)
        self.distributor = _address(block + 2)
        self.tree = build_oz_standard_v1_tree([(0, self.shares), (1, 1)])
        self.root: str = self.tree["tree"][0]
        self.cid = _CID if block == 20 else _CID[:-1] + "a"
        self.calls: list[tuple[str, str, bytes]] = []
        self.senders: list[str] = []
        self.unavailable = unavailable
        self.reorg = reorg
        self.transient_null_block_once = transient_null_block_once
        self.transient_reorg_once = transient_reorg_once
        self.always_reorg = always_reorg
        self.header_queries = 0
        self.block_number_queries = 0
        self.ipfs_gets: list[str] = []
        uint = ["uint256"]
        addr = ["address"]
        locator = resolve_pinned_lido_locator(_CHAIN_ID)
        module_type = (
            "(uint24,address,uint16,uint16,uint16,uint8,string,uint64,uint256,"
            "uint256,uint16,uint64,uint64,uint8,uint64)[]"
        )
        self._responses = {
            locator: [("stakingRouter()", addr, [_ROUTER])],
            _ROUTER: [
                (
                    "getStakingModules()",
                    [module_type],
                    [[(4, _CSM, 0, 0, 0, 0, "CSM", 0, 0, 0, 0, 0, 0, 0, 0)]],
                )
            ],
            _CSM: [
                ("ACCOUNTING()", addr, [self.accounting]),
                ("FEE_DISTRIBUTOR()", addr, [self.distributor]),
                ("PARAMETERS_REGISTRY()", addr, [_address(7)]),
                ("EXIT_PENALTIES()", addr, [_address(8)]),
                ("STETH()", addr, [_STETH]),
                ("getNodeOperatorsCount()", uint, [2]),
                (
                    "getNodeOperator(uint256)",
                    NODE_OPERATOR_ABI_TYPES,
                    [0] * 10 + [_REWARD, ZERO_ADDRESS, _REWARD, ZERO_ADDRESS, False, False],
                ),
            ],
            self.distributor: [
                ("treeCid()", ["string"], [self.cid]),
                ("treeRoot()", ["bytes32"], [bytes.fromhex(self.root[2:])]),
                ("distributedShares(uint256)", uint, [0]),
                (_FEES, uint, [self.shares]),
            ],
            self.accounting: [
                ("getBondSummary(uint256)", uint * 2, [0, 0]),
                ("getClaimableBondShares(uint256)", uint, [0]),
                ("getNodeOperatorBondInfo(uint256)", uint * 5, [0] * 5),
                ("hasSplits(uint256)", ["bool"], [False]),
                (
                    "getClaimableRewardsAndBondShares(uint256,uint256,bytes32[])",
                    uint,
                    [self.shares],
                ),
                ("getUnbondedKeysCount(uint256)", uint, [0]),
                ("getUnbondedKeysCountToEject(uint256)", uint, [0]),
                ("getBondCurveId(uint256)", uint, [0]),
                ("getLockedBondInfo(uint256)", ["uint128", "uint128"], [0, 0]),
                ("isLockExpired(uint256)", ["bool"], [False]),
                ("getCustomRewardsClaimer(uint256)", addr, [ZERO_ADDRESS]),
                ("depositETH(uint256)", [], []),
                (_CLAIM, [], []),
                (_CLAIM_UNSTETH, uint, [42]),
            ],
        }

    def _eth_call(self, to: str, data: bytes, tag: str) -> bytes:
        self.calls.append((tag, to.lower(), data))
        if to.lower() == MULTICALL3_ADDRESS.lower():
            subcalls = decode(["(address,bool,bytes)[]"], data[4:])[0]
            return encode(
                ["(bool,bytes)[]"],
                [[(True, self._eth_call(target, payload, tag)) for target, _, payload in subcalls]],
            )
        if to.lower() == _STETH.lower() and data[:4] in (
            _selector("getPooledEthByShares(uint256)"),
            _selector("getSharesByPooledEth(uint256)"),
        ):
            return data[4:]
        if self.unavailable and data[:4] == _selector(_FEES) and tag != "latest":
            raise ValueError("missing trie node")
        address = Web3.to_checksum_address(to)
        for fn, types, values in self._responses.get(address, []):
            if data[:4] == _selector(fn):
                return encode(types, values)
        raise ValueError(f"Unhandled fixture call {to} {data[:4].hex()}")

    def handler(self) -> type[BaseHTTPRequestHandler]:
        report = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, result: Any) -> None:
                body = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                report.ipfs_gets.append(self.path)
                self._reply(report.tree)

            def do_POST(self) -> None:  # noqa: N802
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                response = {"jsonrpc": "2.0", "id": req["id"]}
                params = req.get("params", [])
                try:
                    match req["method"]:
                        case "eth_chainId":
                            result: Any = hex(_CHAIN_ID)
                        case "eth_blockNumber":
                            report.block_number_queries += 1
                            result = hex(report.block)
                        case "eth_getBlockByNumber":
                            assert params[0] == hex(report.block)
                            report.header_queries += 1
                            if report.transient_null_block_once and report.header_queries == 1:
                                result = None
                            elif report.always_reorg:
                                changed = report.header_queries % 2 == 0
                                result = {"hash": "0x" + ("bb" if changed else "aa") * 32}
                            elif report.transient_reorg_once:
                                changed = report.header_queries == 2
                                result = {"hash": "0x" + ("bb" if changed else "aa") * 32}
                            else:
                                changed = report.reorg and report.header_queries > 1
                                result = {"hash": "0x" + ("bb" if changed else "aa") * 32}
                        case "eth_call":
                            tx, tag = params
                            if "from" in tx:
                                report.senders.append(tx["from"])
                            result = Web3.to_hex(
                                report._eth_call(tx["to"], bytes.fromhex(tx["data"][2:]), tag)
                            )
                        case _:
                            raise ValueError(f"Unhandled fixture request {req['method']}")
                    self._reply({**response, "result": result})
                except ValueError as exc:
                    self._reply({**response, "error": {"code": -32000, "message": str(exc)}})

        return Handler


@pytest.mark.parametrize("failure", ["none", "missing trie node", "reorg"])
def test_claim_uses_one_report_per_rpc_attempt(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _Report(20, unavailable=failure == "missing trie node", reorg=failure == "reorg")
    backup = _Report(21)

    # A gateway serves both valid report CIDs. RPC failover cannot reuse the first report's root.
    class Gateway(first.handler()):  # type: ignore[misc]
        def do_GET(self) -> None:  # noqa: N802
            report = first if self.path.endswith(first.cid) else backup
            assert self.path.endswith(report.cid)
            report.ipfs_gets.append(self.path)
            self._reply(report.tree)

    clear_ipfs_cache()
    with (
        start_local_http_server(first.handler()) as (primary_url, _),
        start_local_http_server(backup.handler()) as (backup_url, _),
        start_local_http_server(Gateway) as (gateway_url, _),
    ):
        monkeypatch.setenv("IPFS_GATEWAY_URL", f"{gateway_url}/ipfs/{{cid}}")
        client = CSMClient(rpc_urls=[primary_url, backup_url], csm_address=_CSM)
        result = CSMOpsBuilder(client).prepare_claim_rewards_tx(0, claim_all=True)

    winner = first if failure == "none" else backup
    assert first.ipfs_gets == [f"/ipfs/{first.cid}"]
    assert backup.ipfs_gets == ([] if winner is first else [f"/ipfs/{backup.cid}"])
    assert result["executable"] is True
    target = result["target_verification"]
    proof = result["merkle_proof_meta"]
    ledger = result["ledger_verification"]
    tx = result["unsigned_tx"]
    assert target["block_number"] == proof["block_number"] == ledger["block_number"] == winner.block
    assert target["fee_distributor_address"] == winner.distributor
    assert proof["fee_distributor_address"] == winner.distributor
    assert proof["block_hash"] == target["block_hash"]
    assert result["simulation"]["block_identifier"] == winner.block
    assert proof["tree_root"] == winner.root and proof["tree_cid"] == winner.cid
    assert proof["root_verified_onchain"] and proof["locally_verified"]
    assert proof["cumulative_fee_shares"] == str(winner.block)
    assert ledger["chain_id"] == target["chain_id"] == tx["chain_id"] == _CHAIN_ID
    assert tx["to"] == ledger["to"] == winner.accounting
    assert ledger["selector"] == tx["data"][:10] == Web3.to_hex(_selector(_CLAIM))
    assert result["safe_tx_builder_json"]["chainId"] == str(_CHAIN_ID)
    assert f"--chain {_CHAIN_ID} " in result["cast_ledger_command"]
    assert any(
        to == winner.distributor.lower() and data == _selector("treeRoot()")
        for _, to, data in winner.calls
    )
    assert any(
        to == winner.accounting.lower() and Web3.to_hex(data) == tx["data"]
        for _, to, data in winner.calls
    )
    for report in (first, backup):
        assert all(tag == hex(report.block) for tag, _, _ in report.calls)


def test_claim_intent_and_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    report = _Report(20)
    clear_ipfs_cache()
    with start_local_http_server(report.handler()) as (url, _):
        monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
        client = CSMClient(rpc_urls=[url], csm_address=_CSM)
        monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", f"{_CHAIN_ID}:{_CSM}:0")
        builder = CSMOpsBuilder(client, expected_chain_id=_CHAIN_ID, export_cast=False)
        result = builder.prepare_claim_rewards_tx(0)
        assert result["status"] == "CLAIM_INTENT_REQUIRED"
        assert result["claim_preview"]["net_claimable_shares"] == "20"
        assert result["executable"] is False
        assert all(
            result[k] is None
            for k in (
                "unsigned_tx",
                "ledger_verification",
                "cast_ledger_command",
                "safe_tx_builder_json",
            )
        )
        with pytest.raises(ValueError, match="either"):
            builder.prepare_claim_rewards_tx(0, amount="1", claim_all=True)
        with pytest.raises(ValueError, match="exceeds"):
            builder.prepare_claim_rewards_tx(0, amount="1", asset="wsteth")
        with pytest.raises(ValueError, match="network"):
            CSMOpsBuilder(client, expected_chain_id=42).prepare_claim_rewards_tx(0, claim_all=True)
        for scope in (f"{_CHAIN_ID}:{_CSM}:1", f"{_CHAIN_ID}:{_ROUTER}:0", f"42:{_CSM}:0"):
            monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", scope)
            with pytest.raises(ValueError, match="OPERATOR_SCOPES"):
                CSMOpsBuilder(client).prepare_claim_rewards_tx(0, claim_all=True)
        assert not any(data[:4] == _selector(_CLAIM) for _, _, data in report.calls)
        monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", f"{_CHAIN_ID}:{_CSM}:0")
        result = builder.prepare_claim_rewards_tx(0, claim_all=True)
        assert result["executable"] and result["cast_ledger_command"] is None
        assert result["safe_tx_builder_json"] and result["ledger_verification"]


@pytest.mark.parametrize("sender", ["", "0x123", ZERO_ADDRESS, "0x" + "aB" * 20])
def test_invalid_sender_never_defaults_to_role(
    sender: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIDO_CSM_SENDER", sender)
    with pytest.raises(ValueError, match="LIDO_CSM_SENDER"):
        CSMOpsBuilder(CSMClient(rpc_urls=["http://127.0.0.1:1"], csm_address=_CSM))


def test_sender_is_bound_to_simulation_and_exports(monkeypatch: pytest.MonkeyPatch) -> None:
    report = _Report(20)
    clear_ipfs_cache()
    with start_local_http_server(report.handler()) as (url, _):
        monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
        client = CSMClient(rpc_urls=[url], csm_address=_CSM)
        monkeypatch.delenv("LIDO_CSM_SENDER", raising=False)
        role = CSMOpsBuilder(client).prepare_claim_rewards_tx(0, claim_all=True)
        assert role["simulation"]["caller_source"] == "ROLE_ONLY"
        monkeypatch.setenv("LIDO_CSM_SENDER", _address(9))
        builder = CSMOpsBuilder(client)
        with pytest.raises(ValueError, match="verified caller"):
            builder.prepare_claim_rewards_tx(0, claim_all=True)
        topup = builder.prepare_bond_topup_tx(0, amount_eth="0.01")
        assert any("withdrawal rights" in w for w in topup["warnings"])
        monkeypatch.setenv("LIDO_CSM_SENDER", _REWARD)
        claim = CSMOpsBuilder(client).prepare_claim_rewards_tx(0, claim_all=True)
        assert report.senders == [_REWARD, _address(9), _REWARD]
        for result, sender in [(topup, _address(9)), (claim, _REWARD)]:
            assert result["simulation"]["caller_source"] == "CONFIGURED"
            assert result["simulation"]["state_override_used"] is False
            assert result["simulation"]["caller"] == result["unsigned_tx"]["from"] == sender
            assert result["ledger_verification"]["expected_caller"] == sender
            assert f"--from {sender}" in result["cast_ledger_command"]


def test_h14_mcp_claim_all_strict_bool_matrix_and_single_rpc_transient_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from lido_csm_mcp.server import clear_client_cache, create_mcp_server

    # Part 1: MCP prepare_claim_rewards_tx claim_all parameter matrix (StrictBool preserved)
    report = _Report(20, shares=10**18)
    clear_ipfs_cache()
    clear_client_cache()
    with start_local_http_server(report.handler()) as (url, _):
        monkeypatch.setenv("ETH_RPC_URL", url)
        monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
        monkeypatch.setenv("LIDO_CSM_ADDRESS", _CSM)
        monkeypatch.delenv("LIDO_CSM_SENDER", raising=False)
        monkeypatch.delenv("LIDO_CSM_OPERATOR_SCOPES", raising=False)
        server = create_mcp_server("full")

        base_args: dict[str, Any] = {
            "node_operator_id": 0,
            "module": _CSM,
            "expected_chain_id": _CHAIN_ID,
            "asset": "unsteth",
            "amount": "0.1",
        }
        for valid_extra in ({}, {"claim_all": False}):
            res = asyncio.run(
                server.call_tool("prepare_claim_rewards_tx", {**base_args, **valid_extra})
            )
            data = (
                res.model_dump(by_alias=True)["structuredContent"]
                if hasattr(res, "model_dump")
                else json.loads(res[0][0].text)
            )
            assert data["executable"] is True
            assert data["ledger_verification"]["selector"] == Web3.to_hex(_selector(_CLAIM_UNSTETH))

        for invalid_claim_all in ("false", None):
            with pytest.raises(Exception, match="bool_type|valid boolean"):
                asyncio.run(
                    server.call_tool(
                        "prepare_claim_rewards_tx",
                        {**base_args, "claim_all": invalid_claim_all},
                    )
                )

    # Part 2: Single-RPC transient BlockNotFound and transient reorg recover in 1 rebuild
    for kwargs, expected_headers in (
        ({"transient_null_block_once": True}, 3),
        ({"transient_reorg_once": True}, 4),
    ):
        transient_report = _Report(20, shares=10**18, **kwargs)
        clear_ipfs_cache()
        clear_client_cache()
        with start_local_http_server(transient_report.handler()) as (url, _):
            monkeypatch.setenv("ETH_RPC_URL", url)
            monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
            monkeypatch.setenv("LIDO_CSM_ADDRESS", _CSM)
            server = create_mcp_server("full")
            res = asyncio.run(
                server.call_tool(
                    "prepare_claim_rewards_tx",
                    {
                        "node_operator_id": 0,
                        "module": _CSM,
                        "expected_chain_id": _CHAIN_ID,
                        "asset": "unsteth",
                        "amount": "0.1",
                    },
                )
            )
            data = (
                res.model_dump(by_alias=True)["structuredContent"]
                if hasattr(res, "model_dump")
                else json.loads(res[0][0].text)
            )
            assert data["executable"] is True
            assert transient_report.header_queries == expected_headers

    # Part 3: Persistent reorg stops after max 1 retry (4 header queries total)
    stuck_report = _Report(20, shares=10**18, always_reorg=True)
    clear_ipfs_cache()
    with start_local_http_server(stuck_report.handler()) as (url, _):
        monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
        client = CSMClient(rpc_urls=[url], csm_address=_CSM)
        with pytest.raises(RuntimeError, match="Claim snapshot block changed"):
            CSMOpsBuilder(client).prepare_claim_rewards_tx(0, amount="0.1", asset="unsteth")
        assert stuck_report.header_queries == 4
