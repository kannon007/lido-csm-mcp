"""Zero-mock tests for multi-module operator portfolio aggregation, CLI, and MCP."""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import subprocess
import sys
from typing import Any

import pytest
from eth_abi import decode, encode
from web3 import Web3

from lido_csm_mcp.abi import (
    CSM_DEPLOYMENTS,
    MULTICALL3_ADDRESS,
    NODE_OPERATOR_ABI_TYPES,
    ZERO_ADDRESS,
    ModuleNetworkError,
)
from lido_csm_mcp.client import CSMClient
from lido_csm_mcp.merkle import clear_ipfs_cache
from lido_csm_mcp.portfolio import (
    MAX_PORTFOLIO_OPERATORS,
    PortfolioOperatorRef,
    get_operator_portfolio,
    render_portfolio_brief,
)
from lido_csm_mcp.security import PINNED_LIDO_LOCATORS, TransactionRequestError
from lido_csm_mcp.server import clear_client_cache, create_mcp_server
from tests.conftest import HOODI_CSM_0X01, HOODI_CSM_0X02, HOODI_RPCS, start_local_http_server
from tests.fixtures.sample_merkle_trees import build_oz_standard_v1_tree

_CHAIN_ID = 560048
_CID_01 = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"
_CID_02 = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzda"


def _addr(byte: int) -> str:
    return Web3.to_checksum_address("0x" + f"{byte:02x}" * 20)


def _sel(sig: str) -> bytes:
    return bytes(Web3.keccak(text=sig)[:4])


_OWNER_A = _addr(0xA1)
_OWNER_B = _addr(0xB2)
_OTHER = _addr(0xC3)
_STETH = _addr(0x55)
_PARAMS = _addr(0x56)
_EXIT_PEN = _addr(0x57)
_SPLIT_RECIPIENT = _addr(0x58)


class _PortfolioNode:
    """Real loopback JSON-RPC + IPFS node hosting two CSM modules (0x01 & 0x02)."""

    def __init__(
        self,
        *,
        chain_id: int = _CHAIN_ID,
        mod1_addr: str = HOODI_CSM_0X01,
        mod2_addr: str = HOODI_CSM_0X02,
        ops_mod1: list[dict[str, Any]] | None = None,
        ops_mod2: list[dict[str, Any]] | None = None,
        fail_ipfs_cids: set[str] | None = None,
        fail_health_ops: set[tuple[str, int]] | None = None,
        fail_discovery_ops: set[tuple[str, int]] | None = None,
        share_rate_num: int = 12,
        share_rate_den: int = 10,
        advance_block_after_latest_header: bool = False,
        prune_rewards_at_pinned_block: bool = False,
        reorg_on_verify: bool = False,
        fail_latest_header: bool = False,
    ) -> None:
        self.chain_id = chain_id
        self.block = 4200000
        self.initial_block = self.block
        self.block_hash = "0x" + "aa" * 32
        self.reorg_hash = "0x" + "ee" * 32
        self.share_rate_num = share_rate_num
        self.share_rate_den = share_rate_den
        self.fail_ipfs_cids = set(fail_ipfs_cids or ())
        self.fail_health_ops = {(a.lower(), i) for a, i in (fail_health_ops or ())}
        self.fail_discovery_ops = {(a.lower(), i) for a, i in (fail_discovery_ops or ())}
        self.advance_block_after_latest_header = advance_block_after_latest_header
        self.prune_rewards_at_pinned_block = prune_rewards_at_pinned_block
        self.reorg_on_verify = reorg_on_verify
        self.fail_latest_header = fail_latest_header
        self.rpc_requests = 0
        self.ipfs_requests = 0
        self.latest_header_queries = 0
        self.verify_header_queries = 0
        self.eth_call_tags: list[str] = []

        self.modules: dict[str, dict[str, Any]] = {}
        for idx, (csm_addr, ops, cid) in enumerate(
            [
                (mod1_addr, ops_mod1 or [], _CID_01),
                (mod2_addr, ops_mod2 or [], _CID_02),
            ]
        ):
            acc_addr = _addr(0x60 + idx * 2)
            fd_addr = _addr(0x61 + idx * 2)
            leaves = [
                (i, int(op.get("cum_fee_shares", 0)))
                for i, op in enumerate(ops)
                if int(op.get("cum_fee_shares", 0)) > 0
            ]
            if len(leaves) < 2:
                # Ensure >= 2 leaves so CSFeeDistributor proofs are non-empty when needed.
                existing_ids = {x[0] for x in leaves}
                for pad_id in (9990, 9991):
                    if len(leaves) >= 2:
                        break
                    if pad_id not in existing_ids:
                        leaves.append((pad_id, 1))
            tree = build_oz_standard_v1_tree(leaves)
            self.modules[Web3.to_checksum_address(csm_addr).lower()] = {
                "csm": Web3.to_checksum_address(csm_addr),
                "acc": acc_addr,
                "fd": fd_addr,
                "ops": ops,
                "cid": cid,
                "tree": tree,
                "root": tree["tree"][0],
            }

        self.by_acc = {m["acc"].lower(): m for m in self.modules.values()}
        self.by_fd = {m["fd"].lower(): m for m in self.modules.values()}
        self.by_cid = {m["cid"]: m for m in self.modules.values()}

    def _shares_to_wei(self, shares: int) -> int:
        return (shares * self.share_rate_num) // self.share_rate_den

    def _eth_call(self, to: str, data: bytes) -> tuple[bool, bytes]:
        to_l = to.lower()
        if to_l == MULTICALL3_ADDRESS.lower():
            subcalls = decode(["(address,bool,bytes)[]"], data[4:])[0]
            out_pairs: list[tuple[bool, bytes]] = []
            for target, allow_fail, payload in subcalls:
                ok, ret = self._eth_call(target, payload)
                if not ok and not allow_fail:
                    return False, b""
                out_pairs.append((ok, ret))
            return True, encode(["(bool,bytes)[]"], [out_pairs])

        if to_l == _STETH.lower():
            if data[:4] == _sel("getPooledEthByShares(uint256)"):
                shares = int(decode(["uint256"], data[4:])[0])
                return True, encode(["uint256"], [self._shares_to_wei(shares)])
            return False, b""

        if to_l in self.modules:
            m = self.modules[to_l]
            sig = data[:4]
            if sig == _sel("ACCOUNTING()"):
                return True, encode(["address"], [m["acc"]])
            if sig == _sel("FEE_DISTRIBUTOR()"):
                return True, encode(["address"], [m["fd"]])
            if sig == _sel("PARAMETERS_REGISTRY()"):
                return True, encode(["address"], [_PARAMS])
            if sig == _sel("EXIT_PENALTIES()"):
                return True, encode(["address"], [_EXIT_PEN])
            if sig == _sel("STETH()"):
                return True, encode(["address"], [_STETH])
            if sig == _sel("getNodeOperatorsCount()"):
                return True, encode(["uint256"], [len(m["ops"])])
            if sig == _sel("getNodeOperator(uint256)"):
                op_id = int(decode(["uint256"], data[4:])[0])
                if (to_l, op_id) in self.fail_discovery_ops or (
                    to_l,
                    op_id,
                ) in self.fail_health_ops:
                    return False, b""
                op = m["ops"][op_id]
                vals = [
                    int(op.get("added", 2)),
                    int(op.get("withdrawn", 0)),
                    int(op.get("deposited", 2)),
                    int(op.get("vetted", 2)),
                    int(op.get("stuck", 0)),
                    int(op.get("depositable", 0)),
                    int(op.get("target_limit", 0)),
                    int(op.get("target_limit_mode", 0)),
                    int(op.get("exited", 0)),
                    int(op.get("enqueued", 0)),
                    op.get("manager", _OWNER_A),
                    op.get("proposed_manager", ZERO_ADDRESS),
                    op.get("reward", _OWNER_A),
                    op.get("proposed_reward", ZERO_ADDRESS),
                    bool(op.get("extended", False)),
                    bool(op.get("used_pq", False)),
                ]
                return True, encode(NODE_OPERATOR_ABI_TYPES, vals)
            return False, b""

        if to_l in self.by_acc:
            m = self.by_acc[to_l]
            sig = data[:4]
            op_id = int(decode(["uint256"], data[4:36])[0])
            if (m["csm"].lower(), op_id) in self.fail_health_ops:
                return False, b""
            op = m["ops"][op_id]
            if sig == _sel("getBondSummary(uint256)"):
                return True, encode(
                    ["uint256", "uint256"],
                    [
                        int(op.get("current_wei", 4 * 10**18)),
                        int(op.get("required_wei", 4 * 10**18)),
                    ],
                )
            if sig == _sel("getClaimableBondShares(uint256)"):
                return True, encode(["uint256"], [int(op.get("claimable_bond_shares", 0))])
            if sig == _sel("getUnbondedKeysCount(uint256)"):
                return True, encode(["uint256"], [int(op.get("unbonded", 0))])
            if sig == _sel("getUnbondedKeysCountToEject(uint256)"):
                return True, encode(["uint256"], [int(op.get("unbonded_to_eject", 0))])
            if sig == _sel("getBondCurveId(uint256)"):
                return True, encode(["uint256"], [int(op.get("curve_id", 0))])
            if sig == _sel("getLockedBondInfo(uint256)"):
                return True, encode(
                    ["uint128", "uint128"],
                    [int(op.get("locked_wei", 0)), int(op.get("locked_until", 0))],
                )
            if sig == _sel("isLockExpired(uint256)"):
                if op.get("lock_expired") is None:
                    return False, b""
                return True, encode(["bool"], [bool(op["lock_expired"])])
            if sig == _sel("getNodeOperatorBondInfo(uint256)"):
                if op.get("bond_debt_wei") is None:
                    return False, b""
                return True, encode(
                    ["uint256"] * 5,
                    [
                        int(op.get("current_wei", 4 * 10**18)),
                        int(op.get("required_wei", 4 * 10**18)),
                        int(op.get("locked_wei", 0)),
                        int(op.get("bond_debt_wei", 0)),
                        int(op.get("pending_split", 0)),
                    ],
                )
            if sig == _sel("getCustomRewardsClaimer(uint256)"):
                return True, encode(["address"], [op.get("custom_claimer", ZERO_ADDRESS)])
            if sig == _sel("hasSplits(uint256)"):
                return True, encode(["bool"], [int(op.get("split_out_shares", 0)) > 0])
            if sig == _sel("getClaimableRewardsAndBondShares(uint256,uint256,bytes32[])"):
                bond_sh = int(op.get("claimable_bond_shares", 0))
                unclaimed_sh = int(op.get("unclaimed_rewards_shares", 0))
                return True, encode(["uint256"], [bond_sh + unclaimed_sh])
            if sig == _sel("getFeeSplitTransfers(uint256,uint256)"):
                split_out = int(op.get("split_out_shares", 0))
                if split_out <= 0:
                    return True, encode(["(address,uint256)[]"], [[]])
                return True, encode(["(address,uint256)[]"], [[(_SPLIT_RECIPIENT, split_out)]])
            return False, b""

        if to_l in self.by_fd:
            m = self.by_fd[to_l]
            sig = data[:4]
            if sig == _sel("treeCid()"):
                return True, encode(["string"], [m["cid"]])
            if sig == _sel("treeRoot()"):
                return True, encode(["bytes32"], [bytes.fromhex(m["root"][2:])])
            if sig == _sel("distributedShares(uint256)"):
                op_id = int(decode(["uint256"], data[4:])[0])
                op = m["ops"][op_id]
                return True, encode(["uint256"], [int(op.get("distributed_shares", 0))])
            if sig == _sel("getFeesToDistribute(uint256,uint256,bytes32[])"):
                op_id = int(decode(["uint256"], data[4:36])[0])
                op = m["ops"][op_id]
                return True, encode(["uint256"], [int(op.get("unclaimed_rewards_shares", 0))])
            return False, b""

        return False, b""

    def handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        node = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def _send_json(self, status: int, obj: Any) -> None:
                body = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                node.ipfs_requests += 1
                cid = self.path.rsplit("/", 1)[-1]
                if cid in node.fail_ipfs_cids:
                    self._send_json(500, {"error": "ipfs gateway unavailable"})
                    return
                mod = node.by_cid.get(cid)
                if mod is None:
                    self._send_json(404, {"error": "not found"})
                    return
                self._send_json(200, mod["tree"])

            def do_POST(self) -> None:  # noqa: N802
                node.rpc_requests += 1
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                resp: dict[str, Any] = {"jsonrpc": "2.0", "id": req["id"]}
                method = req["method"]
                if method == "eth_chainId":
                    self._send_json(200, {**resp, "result": hex(node.chain_id)})
                    return
                if method == "eth_blockNumber":
                    self._send_json(200, {**resp, "result": hex(node.block)})
                    return
                if method == "eth_getBlockByNumber":
                    tag = req["params"][0]
                    if tag == "latest":
                        node.latest_header_queries += 1
                        if node.fail_latest_header:
                            self._send_json(200, {**resp, "result": None})
                            return
                        current_blk = node.block
                        if node.advance_block_after_latest_header:
                            node.block += 1
                        self._send_json(
                            200,
                            {
                                **resp,
                                "result": {
                                    "number": hex(current_blk),
                                    "hash": node.block_hash,
                                },
                            },
                        )
                        return
                    node.verify_header_queries += 1
                    blk_hash = node.reorg_hash if node.reorg_on_verify else node.block_hash
                    self._send_json(
                        200,
                        {
                            **resp,
                            "result": {
                                "number": tag,
                                "hash": blk_hash,
                            },
                        },
                    )
                    return
                if method == "eth_call":
                    tx = req["params"][0]
                    tag = req["params"][1] if len(req["params"]) > 1 else "latest"
                    node.eth_call_tags.append(str(tag))
                    raw_data = bytes.fromhex(tx["data"][2:])
                    if (
                        node.prune_rewards_at_pinned_block
                        and str(tag) != "latest"
                        and raw_data[:4] == _sel("getFeesToDistribute(uint256,uint256,bytes32[])")
                    ):
                        self._send_json(
                            200,
                            {**resp, "error": {"code": -32000, "message": "missing trie node"}},
                        )
                        return
                    ok, ret = node._eth_call(tx["to"], raw_data)
                    if not ok:
                        self._send_json(
                            200,
                            {**resp, "error": {"code": 3, "message": "execution reverted"}},
                        )
                        return
                    self._send_json(200, {**resp, "result": Web3.to_hex(ret)})
                    return
                self._send_json(
                    200, {**resp, "error": {"code": -32601, "message": f"unknown {method}"}}
                )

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


class TestPortfolioValidationAndCapsPure:
    """Strict input validation and pre-RPC cap enforcement (zero RPC traffic)."""

    def test_mutual_exclusion_and_parameter_validation(self) -> None:
        with pytest.raises(ValueError, match="Either 'address' or 'operators'"):
            get_operator_portfolio()
        with pytest.raises(ValueError, match="not both"):
            get_operator_portfolio(
                address=_OWNER_A,
                operators=[PortfolioOperatorRef(module="0x01", node_operator_id=0)],
            )
        with pytest.raises(ValueError, match="cannot be combined"):
            get_operator_portfolio(
                operators=[PortfolioOperatorRef(module="0x01", node_operator_id=0)],
                modules=["0x01"],
            )
        with pytest.raises(ValueError, match="non-empty list"):
            get_operator_portfolio(operators=[])
        with pytest.raises(ValueError, match="Invalid Ethereum address"):
            get_operator_portfolio(address="not-an-address")
        with pytest.raises(ValueError, match="max_scan"):
            get_operator_portfolio(address=_OWNER_A, max_scan=0)
        with pytest.raises(ValueError, match="max_scan"):
            get_operator_portfolio(address=_OWNER_A, max_scan=2001)
        with pytest.raises(ValueError, match="maximum of 4"):
            get_operator_portfolio(
                address=_OWNER_A,
                modules=[_addr(1), _addr(2), _addr(3), _addr(4), _addr(5)],
            )
        with pytest.raises(ValueError, match="brief_format"):
            get_operator_portfolio(address=_OWNER_A, brief_format="html")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="include_rewards"):
            get_operator_portfolio(address=_OWNER_A, include_rewards="true")  # type: ignore[arg-type]

    def test_explicit_over_20_rejected_before_any_rpc_call(self) -> None:
        node = _PortfolioNode()
        with start_local_http_server(node.handler()) as (url, _):
            ops = [
                PortfolioOperatorRef(module="0x01", node_operator_id=i)
                for i in range(MAX_PORTFOLIO_OPERATORS + 1)
            ]
            with pytest.raises(ValueError, match="hard cap of 20"):
                get_operator_portfolio(
                    operators=ops,
                    client_factory=lambda mod: CSMClient(rpc_urls=[url], module=mod),
                )
        assert node.rpc_requests == 0
        assert node.ipfs_requests == 0


class TestPortfolioLoopbackIntegration:
    """Real local TCP RPC + IPFS tests covering accounting, truncation, fault injection, CLI."""

    def setup_method(self) -> None:
        clear_ipfs_cache()
        clear_client_cache()

    def teardown_method(self) -> None:
        clear_ipfs_cache()
        clear_client_cache()

    def test_exact_wei_shares_non_offsetting_shortfall_locks_debt_and_dedupe(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 3 operators across 0x01 and 0x02 with exact sub-micro-ETH wei & 1.2x stETH share rate
        ops_01 = [
            {
                # Op 0x01 #0: +10.000000000000000001 ETH excess, active lock 1 ETH, debt 0.2 ETH
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "curve_id": 2,
                "added": 4,
                "vetted": 4,
                "deposited": 4,
                "current_wei": 14 * 10**18 + 1,
                "required_wei": 4 * 10**18,
                "locked_wei": 1 * 10**18,
                "locked_until": 1900000000,
                "lock_expired": False,
                "bond_debt_wei": 2 * 10**17,
                "claimable_bond_shares": 1 * 10**18,
                "cum_fee_shares": 5 * 10**17,
                "unclaimed_rewards_shares": 5 * 10**17,
                "split_out_shares": 1 * 10**17,
            },
            {
                # Op 0x01 #1: -2.000000000000000003 ETH deficit, expired lock 0.5 ETH, debt unknown
                "manager": _OTHER,
                "reward": _OWNER_A,
                "curve_id": 0,
                "added": 3,
                "vetted": 3,
                "deposited": 2,
                "unbonded": 1,
                "current_wei": 2 * 10**18,
                "required_wei": 4 * 10**18 + 3,
                "locked_wei": 5 * 10**17,
                "locked_until": 1700000000,
                "lock_expired": True,
                "bond_debt_wei": None,  # unavailable
                "claimable_bond_shares": 0,
                "cum_fee_shares": 0,
                "unclaimed_rewards_shares": 0,
            },
        ]
        ops_02 = [
            {
                # Op 0x02 #0: exact requirement, unknown lock expiry 0.25 ETH, bond debt 0.3 ETH
                "manager": _OWNER_A,
                "reward": _OWNER_B,
                "curve_id": 1,
                "added": 2,
                "vetted": 2,
                "deposited": 2,
                "current_wei": 3 * 10**18,
                "required_wei": 3 * 10**18,
                "locked_wei": 25 * 10**16,
                "locked_until": 1800000000,
                "lock_expired": None,  # unavailable
                "bond_debt_wei": 3 * 10**17,
                "claimable_bond_shares": 0,
                "cum_fee_shares": 10**18,
                "unclaimed_rewards_shares": 10**18,
            },
        ]
        node = _PortfolioNode(
            ops_mod1=ops_01, ops_mod2=ops_02, share_rate_num=12, share_rate_den=10
        )
        with start_local_http_server(node.handler()) as (url, _):
            monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
            factory = lambda mod: CSMClient(rpc_urls=[url], module=mod)  # noqa: E731

            # Explicit mode with duplicate (0x01, 0) + (HOODI_CSM_0X01, 0) tests canonical dedupe
            res = get_operator_portfolio(
                operators=[
                    PortfolioOperatorRef(module="0x01", node_operator_id=0),
                    PortfolioOperatorRef(module=HOODI_CSM_0X01, node_operator_id=0),
                    PortfolioOperatorRef(module="0x01", node_operator_id=1),
                    PortfolioOperatorRef(module="0x02", node_operator_id=0),
                ],
                client_factory=factory,
            )

        assert res["chain_id"] == _CHAIN_ID
        assert res["mode"] == "explicit"
        assert res["deduplicated_count"] == 1
        assert len(res["operators"]) == 3
        assert res["portfolio_status"] == "ACTION_REQUIRED"
        assert res["partial_failure"] is False
        assert res["totals_complete"] is False  # bond_debt & lock_expiry unknown on ops
        assert set(res["modules_snapshot"].keys()) == {"0x01", "0x02"}

        # Bond: exact integer wei, shortfall NOT offset by excess
        bond_t = res["totals"]["bond"]
        assert bond_t["unit"] == "eth_wei"
        assert bond_t["total_current_wei"] == str(19 * 10**18 + 1)
        assert bond_t["total_required_wei"] == str(11 * 10**18 + 3)
        assert bond_t["total_shortfall_wei"] == str(2 * 10**18 + 3)
        assert bond_t["total_excess_wei"] == str(10 * 10**18 + 1)
        assert bond_t["net_margin_wei"] == str(8 * 10**18 - 2)
        assert "cannot offset" in bond_t["net_margin_note"].lower()

        # Locked bond: 3 states strictly separated in ETH wei
        locked_t = res["totals"]["locked_bond"]
        assert locked_t["unit"] == "eth_wei"
        assert locked_t["total_active_locked_wei"] == str(1 * 10**18)
        assert locked_t["total_expired_locked_wei"] == str(5 * 10**17)
        assert locked_t["total_unknown_expiry_locked_wei"] == str(25 * 10**16)
        assert locked_t["total_locked_wei"] == str(175 * 10**16)

        # Debt: sums known debt and tracks unknown count
        debt_t = res["totals"]["debt_and_penalties"]
        assert debt_t["total_bond_debt_wei"] == str(5 * 10**17)
        assert debt_t["bond_debt_unknown_count"] == 1

        # Dual rewards accounting: shares vs ETH wei (1.2x rate) strictly separated
        rew_t = res["totals"]["claimable_rewards"]
        assert rew_t["rewards_status"] == "COMPLETE"
        assert rew_t["shares"]["total_claimable_bond_shares"] == str(10**18)
        assert rew_t["shares"]["total_unclaimed_rewards_shares"] == str(15 * 10**17)
        assert rew_t["shares"]["total_fee_split_out_shares"] == str(10**17)
        # Net shares = (1.0 + 0.5 - 0.1) + 0 + 1.0 = 2.4e18 shares
        assert rew_t["shares"]["total_net_claimable_shares"] == str(24 * 10**17)
        # ETH wei = 1.2x of shares: bond=1.2e18, unclaimed=1.8e18, net=2.88e18
        assert rew_t["eth_wei"]["total_claimable_bond_eth_wei"] == str(12 * 10**17)
        assert rew_t["eth_wei"]["total_unclaimed_rewards_eth_wei"] == str(18 * 10**17)
        assert rew_t["eth_wei"]["total_net_claimable_eth_wei"] == str(288 * 10**16)

        # Health brief renders INCOMPLETE SNAPSHOT + sm-sentinel/RoundBeat footer
        brief = res["health_brief"]
        assert isinstance(brief, str)
        assert "INCOMPLETE SNAPSHOT" in brief
        assert "sm-sentinel" in brief and "RoundBeat" in brief
        assert render_portfolio_brief(res, fmt="none") is None
        text_brief = render_portfolio_brief(res, fmt="text")
        assert isinstance(text_brief, str) and "PORTFOLIO SUMMARY" in text_brief

    def test_address_discovery_truncation_has_more_and_failed_ids(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 23 healthy operators on 0x01 owned by _OWNER_A -> truncated to 20!
        ops_01 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            }
            for _ in range(23)
        ]
        node = _PortfolioNode(ops_mod1=ops_01, ops_mod2=[])
        with start_local_http_server(node.handler()) as (url, _):
            monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
            factory = lambda mod: CSMClient(rpc_urls=[url], module=mod)  # noqa: E731

            res = get_operator_portfolio(
                address=_OWNER_A,
                include_rewards=False,
                client_factory=factory,
            )
            assert res["modules_source"] == "DEFAULT_ALL_MODULES"
            assert res["truncated"] is True
            assert len(res["operators"]) == MAX_PORTFOLIO_OPERATORS
            assert len(res["omitted_operators"]) == 3
            assert res["portfolio_status"] == "WARNING"  # never HEALTHY when truncated
            assert res["totals_complete"] is False
            assert res["totals"]["claimable_rewards"]["rewards_status"] == "SKIPPED"
            assert node.ipfs_requests == 0
            assert "custom_rewards_claimer" in res["discovery"]["note"]

            # Test max_scan < total_ops -> has_more=True + failed_operator_ids
            node_gap = _PortfolioNode(
                ops_mod1=ops_01[:5],
                ops_mod2=[],
                fail_discovery_ops={(HOODI_CSM_0X01, 1)},
            )
            with start_local_http_server(node_gap.handler()) as (gap_url, _):
                gap_res = get_operator_portfolio(
                    address=_OWNER_A,
                    modules=["0x01"],
                    max_scan=3,
                    include_rewards=False,
                    client_factory=lambda mod: CSMClient(rpc_urls=[gap_url], module=mod),
                )
            assert gap_res["discovery"]["has_more"] is True
            assert gap_res["discovery"]["next_start_id"] == {"0x01": 3}
            assert gap_res["discovery"]["failed_operator_ids"] == [
                {"module": "0x01", "node_operator_id": 1}
            ]
            assert gap_res["portfolio_status"] == "WARNING"
            assert gap_res["totals_complete"] is False

    def test_partial_health_and_rewards_failure_and_empty_portfolio(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops_01 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
                "cum_fee_shares": 10**18,
                "unclaimed_rewards_shares": 10**18,
            },
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            },
        ]
        # Fail IPFS for 0x01 -> health succeeds, rewards fails
        node_rew_fail = _PortfolioNode(ops_mod1=ops_01, ops_mod2=[], fail_ipfs_cids={_CID_01})
        with start_local_http_server(node_rew_fail.handler()) as (url, _):
            monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/v2/SECRET_TOKEN/ipfs/{{cid}}")
            res = get_operator_portfolio(
                operators=[
                    PortfolioOperatorRef(module="0x01", node_operator_id=0),
                    PortfolioOperatorRef(module="0x01", node_operator_id=999),  # out of range
                ],
                client_factory=lambda mod: CSMClient(rpc_urls=[url], module=mod),
            )
        assert res["partial_failure"] is True
        assert res["totals_complete"] is False
        assert res["portfolio_status"] == "WARNING"
        assert res["totals"]["claimable_rewards"]["rewards_status"] == "PARTIAL"
        assert len(res["operators"]) == 1
        assert res["operators"][0]["rewards"] is None
        assert "rewards_error" in res["operators"][0]
        assert "SECRET_TOKEN" not in res["operators"][0]["rewards_error"]
        stages = {fr["stage"] for fr in res["failed_reads"]}
        assert stages == {"health", "rewards"}
        assert all("SECRET_TOKEN" not in fr["error"] for fr in res["failed_reads"])

        # Empty portfolio (address matches 0 operators, no failures)
        node_empty = _PortfolioNode(ops_mod1=ops_01, ops_mod2=[])
        with start_local_http_server(node_empty.handler()) as (url, _):
            empty_res = get_operator_portfolio(
                address=_OWNER_B,
                include_rewards=False,
                client_factory=lambda mod: CSMClient(rpc_urls=[url], module=mod),
            )
        assert empty_res["portfolio_status"] == "EMPTY"
        assert empty_res["totals_complete"] is True
        assert empty_res["operators"] == []

    def test_cross_module_chain_id_mismatch_and_custom_chain_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        node_mainnet = _PortfolioNode(
            chain_id=1,
            mod1_addr=CSM_DEPLOYMENTS[1]["0x01"],
            mod2_addr=CSM_DEPLOYMENTS[1]["0x02"],
        )
        node_hoodi = _PortfolioNode(chain_id=560048)
        with (
            start_local_http_server(node_mainnet.handler()) as (url_m, _),
            start_local_http_server(node_hoodi.handler()) as (url_h, _),
        ):

            def _mixed_factory(mod: str) -> CSMClient:
                return (
                    CSMClient(rpc_urls=[url_m], module="0x01")
                    if mod == "0x01"
                    else CSMClient(rpc_urls=[url_h], module="0x02")
                )

            with pytest.raises(ModuleNetworkError, match="Cross-module chain_id mismatch"):
                get_operator_portfolio(
                    operators=[
                        PortfolioOperatorRef(module="0x01", node_operator_id=0),
                        PortfolioOperatorRef(module="0x02", node_operator_id=0),
                    ],
                    client_factory=_mixed_factory,
                )

        # Custom chain 31337 with LIDO_CSM_ADDRESS falls back to CONFIGURED
        custom_csm = _addr(0x77)
        node_custom = _PortfolioNode(
            chain_id=31337,
            mod1_addr=custom_csm,
            ops_mod1=[
                {
                    "manager": _OWNER_A,
                    "reward": _OWNER_A,
                    "current_wei": 4 * 10**18,
                    "required_wei": 4 * 10**18,
                    "lock_expired": False,
                    "bond_debt_wei": 0,
                }
            ],
        )
        with start_local_http_server(node_custom.handler()) as (url_c, _):
            monkeypatch.setenv("LIDO_CSM_ADDRESS", custom_csm)
            res = get_operator_portfolio(
                address=_OWNER_A,
                include_rewards=False,
                client_factory=lambda mod: CSMClient(rpc_urls=[url_c], csm_address=mod),
            )
            assert res["chain_id"] == 31337
            assert res["modules_source"] == "CONFIGURED"
            assert res["portfolio_status"] == "HEALTHY"
            assert len(res["operators"]) == 1

    def test_cli_portfolio_formats_and_stdout_purity(self) -> None:
        ops_01 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
                "cum_fee_shares": 10**18,
                "unclaimed_rewards_shares": 10**18,
            }
        ]
        node = _PortfolioNode(ops_mod1=ops_01, ops_mod2=[])
        with start_local_http_server(node.handler()) as (url, _):
            env = {
                "ETH_RPC_URL": url,
                "IPFS_GATEWAY_URL": f"{url}/ipfs/{{cid}}",
                "LIDO_CSM_MODE": "read-only",
            }
            # Default JSON format via address
            p_json = _run_cli(["--cli", "portfolio", _OWNER_A, "--no-rewards"], extra_env=env)
            assert p_json.returncode == 0, p_json.stderr
            data = json.loads(p_json.stdout)
            assert data["portfolio_status"] == "HEALTHY"
            assert isinstance(data["health_brief"], str)

            # Markdown format prints ONLY brief to stdout (not JSON)
            p_md = _run_cli(
                [
                    "--cli",
                    "portfolio",
                    "--operators",
                    "0x01:0",
                    "--no-rewards",
                    "--format",
                    "markdown",
                ],
                extra_env=env,
            )
            assert p_md.returncode == 0, p_md.stderr
            assert p_md.stdout.startswith("# Lido CSM Operator Portfolio Brief (HEALTHY)")
            assert not p_md.stdout.lstrip().startswith("{")

            # Text format prints ONLY plain text brief to stdout
            p_txt = _run_cli(
                [
                    "--cli",
                    "portfolio",
                    _OWNER_A,
                    "--modules",
                    "0x01",
                    "--no-rewards",
                    "--format",
                    "text",
                ],
                extra_env=env,
            )
            assert p_txt.returncode == 0, p_txt.stderr
            assert p_txt.stdout.startswith("LIDO CSM OPERATOR PORTFOLIO BRIEF (HEALTHY)")

            # Conflicting --module and --modules rejected
            p_bad = _run_cli(
                ["--cli", "portfolio", _OWNER_A, "--module", "0x01", "--modules", "0x01,0x02"],
                extra_env=env,
            )
            assert p_bad.returncode != 0
            assert "cannot combine" in p_bad.stderr.lower()

    def test_mcp_get_operator_portfolio_end_to_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ops_01 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            }
        ]
        node = _PortfolioNode(ops_mod1=ops_01, ops_mod2=[])
        with start_local_http_server(node.handler()) as (url, _):
            monkeypatch.setenv("ETH_RPC_URL", url)
            monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
            clear_client_cache()
            server = create_mcp_server("read-only")
            res = asyncio.run(
                server.call_tool(
                    "get_operator_portfolio",
                    {"address": _OWNER_A, "include_rewards": False, "brief_format": "markdown"},
                )
            )
            data = (
                res.model_dump(by_alias=True)["structuredContent"]
                if hasattr(res, "model_dump")
                else json.loads(res[0][0].text)
            )
            assert data["portfolio_status"] == "HEALTHY"
            assert data["counts"]["succeeded_health"] == 1
            assert data["totals"]["claimable_rewards"]["rewards_status"] == "SKIPPED"

    @pytest.mark.parametrize("mode", ["address", "explicit"])
    def test_cross_module_single_block_pinning_and_brief_header(
        self, mode: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops_01 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
                "cum_fee_shares": 5 * 10**17,
                "unclaimed_rewards_shares": 5 * 10**17,
            }
        ]
        ops_02 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
                "cum_fee_shares": 2 * 10**17,
                "unclaimed_rewards_shares": 2 * 10**17,
            }
        ]
        node = _PortfolioNode(
            ops_mod1=ops_01,
            ops_mod2=ops_02,
            advance_block_after_latest_header=True,
        )
        with start_local_http_server(node.handler()) as (url, _):
            monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
            factory = lambda mod: CSMClient(rpc_urls=[url], module=mod)  # noqa: E731
            if mode == "address":
                res = get_operator_portfolio(address=_OWNER_A, client_factory=factory)
            else:
                res = get_operator_portfolio(
                    operators=[
                        PortfolioOperatorRef(module="0x01", node_operator_id=0),
                        PortfolioOperatorRef(module="0x02", node_operator_id=0),
                    ],
                    client_factory=factory,
                )

        assert node.block == node.initial_block + 1
        assert node.latest_header_queries == 1
        assert node.verify_header_queries == 1
        assert node.eth_call_tags
        assert all(tag == hex(node.initial_block) for tag in node.eth_call_tags)

        assert res["block_number"] == node.initial_block
        assert res["block_hash"] == node.block_hash
        assert res["modules_snapshot"]["0x01"]["block_number"] == node.initial_block
        assert res["modules_snapshot"]["0x02"]["block_number"] == node.initial_block
        assert len(res["operators"]) == 2
        assert all(op["block_number"] == node.initial_block for op in res["operators"])
        assert all(op["rewards"]["block_number"] == node.initial_block for op in res["operators"])
        assert res["partial_failure"] is False
        assert res["totals_complete"] is True

        md_brief = res["health_brief"]
        assert isinstance(md_brief, str)
        assert md_brief.startswith("# Lido CSM Operator Portfolio Brief (HEALTHY)")
        assert f"- Snapshot Block: {node.initial_block}" in md_brief
        assert f"- Snapshot Block Hash: {node.block_hash}" in md_brief

        txt_brief = render_portfolio_brief(res, fmt="text")
        assert isinstance(txt_brief, str)
        assert txt_brief.startswith("LIDO CSM OPERATOR PORTFOLIO BRIEF (HEALTHY)")
        assert f"Snapshot Block: {node.initial_block}" in txt_brief
        assert f"Snapshot Block Hash: {node.block_hash}" in txt_brief

    def test_pruned_block_forbids_latest_fallback_in_portfolio_but_standalone_compat(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops_01 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
                "cum_fee_shares": 10**18,
                "unclaimed_rewards_shares": 10**18,
            }
        ]
        node = _PortfolioNode(
            ops_mod1=ops_01,
            ops_mod2=[],
            prune_rewards_at_pinned_block=True,
        )
        with start_local_http_server(node.handler()) as (url, _):
            monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
            res = get_operator_portfolio(
                operators=[PortfolioOperatorRef(module="0x01", node_operator_id=0)],
                include_rewards=True,
                client_factory=lambda mod: CSMClient(rpc_urls=[url], module=mod),
            )
            assert all(tag == hex(node.initial_block) for tag in node.eth_call_tags)
            assert res["partial_failure"] is True
            assert res["totals_complete"] is False
            assert res["totals"]["claimable_rewards"]["rewards_status"] == "PARTIAL"
            assert any(fr["stage"] == "rewards" for fr in res["failed_reads"])
            assert "INCOMPLETE SNAPSHOT" in (res["health_brief"] or "")

            # Standalone get_unclaimed_rewards_proof retains allow_latest_fallback=True compat
            standalone_client = CSMClient(rpc_urls=[url], module="0x01")
            standalone = standalone_client.get_unclaimed_rewards_proof(
                0, block_identifier=node.initial_block
            )
            assert standalone["unclaimed_rewards_shares"] == str(10**18)
            assert "latest" in node.eth_call_tags

    def test_end_of_read_reorg_and_all_snapshot_failure_paths(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops_01 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            }
        ]
        # Reorg detected at end-of-read block hash verification
        node_reorg = _PortfolioNode(ops_mod1=ops_01, ops_mod2=[], reorg_on_verify=True)
        with start_local_http_server(node_reorg.handler()) as (url, _):
            res_reorg = get_operator_portfolio(
                operators=[PortfolioOperatorRef(module="0x01", node_operator_id=0)],
                include_rewards=False,
                client_factory=lambda mod: CSMClient(rpc_urls=[url], module=mod),
            )
        assert res_reorg["partial_failure"] is True
        assert res_reorg["totals_complete"] is False
        assert res_reorg["portfolio_status"] == "WARNING"
        assert any(
            fr["module"] == "portfolio"
            and fr["node_operator_id"] is None
            and fr["stage"] == "snapshot"
            and fr["error_type"] == "SnapshotReorgError"
            for fr in res_reorg["failed_reads"]
        )
        assert any("reorg" in w.lower() or "retry" in w.lower() for w in res_reorg["warnings"])
        assert "INCOMPLETE SNAPSHOT" in (res_reorg["health_brief"] or "")

        # Snapshot resolution fails on all modules -> block_number=None, block_hash=None
        node_fail = _PortfolioNode(ops_mod1=ops_01, ops_mod2=[], fail_latest_header=True)
        with start_local_http_server(node_fail.handler()) as (url, _):
            res_fail = get_operator_portfolio(
                address=_OWNER_A,
                include_rewards=False,
                client_factory=lambda mod: CSMClient(rpc_urls=[url], module=mod),
            )
        assert res_fail["block_number"] is None
        assert res_fail["block_hash"] is None
        assert res_fail["portfolio_status"] == "WARNING"
        assert res_fail["partial_failure"] is True
        assert res_fail["totals_complete"] is False
        assert any(fr["stage"] == "snapshot" for fr in res_fail["failed_reads"])
        assert "Snapshot Block: unavailable" in (res_fail["health_brief"] or "")
        assert "Snapshot Block Hash:" not in (res_fail["health_brief"] or "")

    def test_block_scoped_contract_cache_picks_up_upgraded_accounting_across_blocks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Block 4200000: ACCOUNTING() -> ACC_V1 (4 ETH / HEALTHY).
        # Block 4200001: ACCOUNTING() -> ACC_V2 (1 ETH / ACTION_REQUIRED), while ACC_V1 stays live.
        ops_v1 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            }
        ]
        node = _PortfolioNode(ops_mod1=ops_v1, ops_mod2=[])
        mod1 = node.modules[HOODI_CSM_0X01.lower()]
        acc_v1 = mod1["acc"]
        acc_v2 = _addr(0x88)
        ops_v2 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 1 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            }
        ]
        # Register ACC_V2 with deficit state while ACC_V1 keeps 4 ETH healthy state
        node.by_acc[acc_v2.lower()] = {**mod1, "acc": acc_v2, "ops": ops_v2}

        orig_eth_call = node._eth_call
        block_state = {"current_tag": hex(4200000)}

        def _upgraded_eth_call(to: str, data: bytes) -> tuple[bool, bytes]:
            if to.lower() == HOODI_CSM_0X01.lower() and data[:4] == _sel("ACCOUNTING()"):
                acc_addr = acc_v2 if int(block_state["current_tag"], 16) >= 4200001 else acc_v1
                return True, encode(["address"], [acc_addr])
            return orig_eth_call(to, data)

        class _UpgradeHandler(node.handler()):  # type: ignore[misc]
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                if req["method"] == "eth_call":
                    tag = req["params"][1] if len(req["params"]) > 1 else "latest"
                    block_state["current_tag"] = hex(node.block) if tag == "latest" else str(tag)
                    node._eth_call = _upgraded_eth_call  # type: ignore[method-assign]
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        with start_local_http_server(_UpgradeHandler) as (url, _):
            monkeypatch.setenv("ETH_RPC_URL", url)
            monkeypatch.delenv("LIDO_CSM_CHAIN_ID", raising=False)
            clear_client_cache()

            # Warm default client cache on block 4200000 -> 4 ETH / HEALTHY
            res_b0 = get_operator_portfolio(
                operators=[PortfolioOperatorRef(module="0x01", node_operator_id=0)],
                include_rewards=False,
            )
            assert res_b0["block_number"] == 4200000
            assert res_b0["portfolio_status"] == "HEALTHY"
            assert res_b0["totals"]["bond"]["total_current_wei"] == str(4 * 10**18)
            assert res_b0["totals_complete"] is True

            # Advance chain to block 4200001 with new hash WITHOUT clearing cache (warm cache!)
            node.block = 4200001
            node.block_hash = "0x" + "bb" * 32
            res_warm = get_operator_portfolio(
                operators=[PortfolioOperatorRef(module="0x01", node_operator_id=0)],
                include_rewards=False,
            )
            assert res_warm["block_number"] == 4200001
            assert res_warm["portfolio_status"] == "ACTION_REQUIRED"
            assert res_warm["totals"]["bond"]["total_current_wei"] == str(1 * 10**18)
            assert res_warm["totals_complete"] is True

            # Cold cache at block 4200001 MUST match warm cache identically
            clear_client_cache()
            res_cold = get_operator_portfolio(
                operators=[PortfolioOperatorRef(module="0x01", node_operator_id=0)],
                include_rewards=False,
            )
            assert res_cold["totals"]["bond"]["total_current_wei"] == str(1 * 10**18)
            assert res_cold["portfolio_status"] == res_warm["portfolio_status"]

    def test_cross_endpoint_failover_and_secondary_module_fork_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops_01 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            }
        ]
        ops_02_fork = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 5 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            }
        ]
        # Subcase 1: Primary (0xaa...) fails on 0x02 health -> failover to forked backup (0xee...)
        primary = _PortfolioNode(ops_mod1=ops_01, ops_mod2=ops_02_fork)
        backup = _PortfolioNode(ops_mod1=ops_01, ops_mod2=ops_02_fork)
        backup.block_hash = "0x" + "ee" * 32
        mod2_acc = primary.modules[HOODI_CSM_0X02.lower()]["acc"].lower()

        class _PrimaryFail02Health(primary.handler()):  # type: ignore[misc]
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                if req["method"] == "eth_call":
                    tx = req["params"][0]
                    # Trigger failover on Multicall3 health call targeting 0x02 accounting
                    if (
                        tx["to"].lower() == MULTICALL3_ADDRESS.lower()
                        and mod2_acc[2:] in tx["data"].lower()
                    ):
                        self._send_json(
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": req["id"],
                                "error": {"code": -32000, "message": "upstream timeout"},
                            },
                        )
                        return
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        with (
            start_local_http_server(_PrimaryFail02Health) as (p_url, _),
            start_local_http_server(backup.handler()) as (b_url, _),
        ):
            res_fork = get_operator_portfolio(
                operators=[
                    PortfolioOperatorRef(module="0x01", node_operator_id=0),
                    PortfolioOperatorRef(module="0x02", node_operator_id=0),
                ],
                include_rewards=False,
                client_factory=lambda mod: CSMClient(rpc_urls=[p_url, b_url], module=mod),
            )

        # Forked backup MUST have been checked via eth_getBlockByNumber and rejected
        assert backup.verify_header_queries >= 1
        assert res_fork["totals"]["bond"]["total_current_wei"] == str(4 * 10**18)
        assert res_fork["partial_failure"] is True
        assert res_fork["totals_complete"] is False
        assert res_fork["portfolio_status"] == "WARNING"
        assert any(
            fr["stage"] == "snapshot" and fr["error_type"] == "SnapshotReorgError"
            for fr in res_fork["failed_reads"]
        )
        assert "INCOMPLETE SNAPSHOT" in (res_fork["health_brief"] or "")

        # Subcase 2: Distinct endpoints per module; 0x02 endpoint reorgs before final verification
        node_a = _PortfolioNode(ops_mod1=ops_01, ops_mod2=ops_02_fork)
        node_b = _PortfolioNode(ops_mod1=ops_01, ops_mod2=ops_02_fork)
        b_verify_count = {"n": 0}

        class _NodeBReorgOnSecondVerify(node_b.handler()):  # type: ignore[misc]
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                if req["method"] == "eth_getBlockByNumber" and req["params"][0] != "latest":
                    b_verify_count["n"] += 1
                    if b_verify_count["n"] >= 2:
                        node_b.reorg_on_verify = True
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        with (
            start_local_http_server(node_a.handler()) as (url_a, _),
            start_local_http_server(_NodeBReorgOnSecondVerify) as (url_b, _),
        ):
            res_reorg_b = get_operator_portfolio(
                operators=[
                    PortfolioOperatorRef(module="0x01", node_operator_id=0),
                    PortfolioOperatorRef(module="0x02", node_operator_id=0),
                ],
                include_rewards=False,
                client_factory=lambda mod: (
                    CSMClient(rpc_urls=[url_a], module=mod)
                    if mod == "0x01"
                    else CSMClient(rpc_urls=[url_b], module=mod)
                ),
            )

        assert b_verify_count["n"] == 2
        assert res_reorg_b["partial_failure"] is True
        assert res_reorg_b["totals_complete"] is False
        assert res_reorg_b["portfolio_status"] == "WARNING"
        assert any(
            fr["module"] == "portfolio"
            and fr["stage"] == "snapshot"
            and fr["error_type"] == "SnapshotReorgError"
            for fr in res_reorg_b["failed_reads"]
        )
        assert "INCOMPLETE SNAPSHOT" in (res_reorg_b["health_brief"] or "")

    def test_explicit_20_operators_bounds_snapshot_header_failures(self) -> None:
        ops_01 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            }
            for _ in range(MAX_PORTFOLIO_OPERATORS)
        ]
        node = _PortfolioNode(ops_mod1=ops_01, ops_mod2=[], fail_latest_header=True)
        with start_local_http_server(node.handler()) as (url, _):
            res = get_operator_portfolio(
                operators=[
                    PortfolioOperatorRef(module="0x01", node_operator_id=i)
                    for i in range(MAX_PORTFOLIO_OPERATORS)
                ],
                include_rewards=False,
                client_factory=lambda mod: CSMClient(rpc_urls=[url], module=mod),
            )
        # Must NOT amplify latest-header RPC calls or failed_reads across 20 operators
        assert node.latest_header_queries == 1
        assert len(res["failed_reads"]) == 1
        assert res["failed_reads"][0]["stage"] == "snapshot"
        assert res["block_number"] is None
        assert res["block_hash"] is None
        assert res["partial_failure"] is True
        assert res["totals_complete"] is False
        assert res["portfolio_status"] == "WARNING"
        assert "INCOMPLETE SNAPSHOT" in (res["health_brief"] or "")

    @pytest.mark.parametrize("advance_after_block_query", [1, 2])
    def test_standalone_reads_bind_contracts_and_queries_to_single_block_across_upgrade(
        self, advance_after_block_query: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Block 4200000: ACCOUNTING() -> ACC_V1 (4 ETH / HEALTHY).
        # Block 4200001: ACCOUNTING() -> ACC_V2 (1 ETH / ACTION_REQUIRED); ACC_V1 stays readable.
        ops_v1 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            }
        ]
        ops_v2 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 1 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            }
        ]
        acc_v2 = _addr(0x89)
        monkeypatch.delenv("LIDO_CSM_CHAIN_ID", raising=False)

        for method_name in ("health", "at_risk", "find"):
            node = _PortfolioNode(ops_mod1=ops_v1, ops_mod2=[])
            mod1 = node.modules[HOODI_CSM_0X01.lower()]
            acc_v1 = mod1["acc"]
            node.by_acc[acc_v2.lower()] = {**mod1, "acc": acc_v2, "ops": ops_v2}
            orig_eth_call = node._eth_call
            state = {"block_queries": 0, "current_tag": hex(4200000)}

            def _upgraded_call(
                to: str,
                data: bytes,
                *,
                _orig: Any = orig_eth_call,
                _st: dict[str, Any] = state,
                _v1: str = acc_v1,
            ) -> tuple[bool, bytes]:
                if to.lower() == HOODI_CSM_0X01.lower() and data[:4] == _sel("ACCOUNTING()"):
                    addr_out = acc_v2 if int(_st["current_tag"], 16) >= 4200001 else _v1
                    return True, encode(["address"], [addr_out])
                return _orig(to, data)

            def _make_advancing_handler(
                target_node: _PortfolioNode,
                target_state: dict[str, Any],
                call_fn: Any,
                threshold: int,
            ) -> type[http.server.BaseHTTPRequestHandler]:
                base_cls = target_node.handler()

                class _AdvancingHandler(base_cls):  # type: ignore[valid-type,misc]
                    def do_POST(self) -> None:  # noqa: N802
                        raw = self.rfile.read(int(self.headers["Content-Length"]))
                        req = json.loads(raw)
                        if req["method"] == "eth_blockNumber":
                            target_state["block_queries"] += 1
                            blk = target_node.block
                            if target_state["block_queries"] == threshold:
                                target_node.block = 4200001
                            self._send_json(
                                200, {"jsonrpc": "2.0", "id": req["id"], "result": hex(blk)}
                            )
                            return
                        if req["method"] == "eth_call":
                            tag = req["params"][1] if len(req["params"]) > 1 else "latest"
                            target_state["current_tag"] = (
                                hex(target_node.block) if tag == "latest" else str(tag)
                            )
                            target_node._eth_call = call_fn  # type: ignore[method-assign]
                        import io

                        self.rfile = io.BytesIO(raw)
                        self.headers["Content-Length"] = str(len(raw))
                        super().do_POST()

                return _AdvancingHandler

            handler_cls = _make_advancing_handler(
                node, state, _upgraded_call, advance_after_block_query
            )
            with start_local_http_server(handler_cls) as (url, _):
                client = CSMClient(rpc_urls=[url], module="0x01")
                if method_name == "health":
                    res = client.get_node_operator_health(0)
                    expected_blk = res["block_number"]
                    assert node.eth_call_tags
                    assert set(node.eth_call_tags) == {hex(expected_blk)}
                    if expected_blk == 4200001:
                        assert res["bond"]["current_wei"] == str(1 * 10**18)
                        assert res["health"]["status"] == "ACTION_REQUIRED"
                    else:
                        assert expected_blk == 4200000
                        assert res["bond"]["current_wei"] == str(4 * 10**18)
                        assert res["health"]["status"] == "HEALTHY"
                elif method_name == "at_risk":
                    res = client.scan_at_risk_operators(limit=10, max_scan=5)
                    expected_blk = res["block_number"]
                    assert node.eth_call_tags
                    assert set(node.eth_call_tags) == {hex(expected_blk)}
                    if expected_blk == 4200001:
                        assert res["counts"]["ACTION_REQUIRED"] == 1
                    else:
                        assert expected_blk == 4200000
                        assert res["counts"]["HEALTHY"] == 1
                else:
                    res = client.find_node_operators_by_address(_OWNER_A, max_scan=5)
                    expected_blk = res["block_number"]
                    assert node.eth_call_tags
                    assert set(node.eth_call_tags) == {hex(expected_blk)}
                    assert res["matches_count"] == 1

    def test_concurrent_summary_and_health_preserve_block_local_contracts_and_rpc(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        monkeypatch.delenv("LIDO_CSM_CHAIN_ID", raising=False)
        ops_v1 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            }
        ]
        ops_v2 = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 1 * 10**18,
                "required_wei": 4 * 10**18,
                "lock_expired": False,
                "bond_debt_wei": 0,
            }
        ]
        node = _PortfolioNode(ops_mod1=ops_v1, ops_mod2=[], share_rate_num=1, share_rate_den=1)
        mod1 = node.modules[HOODI_CSM_0X01.lower()]
        acc_v1 = mod1["acc"]
        acc_v2 = _addr(0x73)
        node.by_acc[acc_v2.lower()] = {**mod1, "acc": acc_v2, "ops": ops_v2}

        summary_paused = threading.Event()
        release_summary = threading.Event()
        orig_eth_call = node._eth_call
        tag_local = threading.local()

        def _summary_capable_call(to: str, data: bytes) -> tuple[bool, bytes]:
            to_l = to.lower()
            sig = data[:4]
            cur_tag = getattr(tag_local, "tag", hex(4200000))
            blk_i = int(cur_tag, 16)
            if to_l == HOODI_CSM_0X01.lower():
                if sig == _sel("ACCOUNTING()"):
                    return True, encode(["address"], [acc_v2 if blk_i >= 4200001 else acc_v1])
                if sig == _sel("getType()"):
                    # Pause thread 1 mid-summary at block 4200000 until thread 2 finishes 4200001
                    if blk_i == 4200000 and not summary_paused.is_set():
                        summary_paused.set()
                        release_summary.wait(timeout=5.0)
                    return True, encode(["bytes32"], [b"community-onchain-v1".ljust(32, b"\x00")])
                if sig == _sel("getInitializedVersion()"):
                    return True, encode(["uint64"], [3])
                if sig == _sel("getActiveNodeOperatorsCount()"):
                    return True, encode(["uint256"], [1])
                if sig == _sel("getStakingModuleSummary()"):
                    return True, encode(["uint256", "uint256", "uint256"], [0, 2, 0])
                if sig == _sel("QUEUE_LOWEST_PRIORITY()"):
                    return True, encode(["uint256"], [4])
                if sig == _sel("getTopUpQueue()"):
                    return False, b""
                if sig == _sel("depositQueuePointers(uint256)"):
                    return True, encode(["uint128", "uint128"], [0, 0])
            if to_l == _PARAMS.lower() and sig == _sel("QUEUE_LOWEST_PRIORITY()"):
                return True, encode(["uint256"], [5])
            if to_l == acc_v1.lower() and sig == _sel("totalBondShares()"):
                return True, encode(["uint256"], [4 * 10**18])
            if to_l == acc_v2.lower() and sig == _sel("totalBondShares()"):
                return True, encode(["uint256"], [1 * 10**18])
            if to_l == mod1["fd"].lower():
                if sig == _sel("totalClaimableShares()"):
                    return True, encode(["uint256"], [0])
                if sig == _sel("pendingSharesToDistribute()"):
                    return True, encode(["uint256"], [0])
            return orig_eth_call(to, data)

        node._eth_call = _summary_capable_call  # type: ignore[method-assign]
        base_cls = node.handler()

        class _ConcurrentHandler(base_cls):  # type: ignore[valid-type,misc]
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                if req["method"] == "eth_call":
                    tag = req["params"][1] if len(req["params"]) > 1 else "latest"
                    tag_local.tag = hex(node.block) if tag == "latest" else str(tag)
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        with start_local_http_server(_ConcurrentHandler) as (url, _):
            shared_client = CSMClient(rpc_urls=[url], module="0x01")
            t1_out: dict[str, Any] = {}

            def _run_summary() -> None:
                try:
                    t1_out["summary"] = shared_client.get_csm_module_summary()
                except Exception as exc:
                    t1_out["error"] = exc

            t1 = threading.Thread(target=_run_summary, daemon=True)
            t1.start()
            assert summary_paused.wait(timeout=5.0), "Thread 1 did not reach summary pause point"

            # Advance block to 4200001 and mutate shared_client via health + accounting_address
            node.block = 4200001
            health_res = shared_client.get_node_operator_health(0)
            acc_latest = shared_client.accounting_address
            release_summary.set()
            t1.join(timeout=10.0)
            assert not t1.is_alive()

        assert "error" not in t1_out, t1_out.get("error")
        summary_res = t1_out["summary"]
        # Thread 1 MUST retain block 4200000 contracts (ACC_V1), 4 ETH, and matching rpc_endpoint
        assert summary_res["block_number"] == 4200000
        assert summary_res["total_bond_wei"] == str(4 * 10**18)
        assert summary_res["contracts"]["accounting"] == acc_v1
        assert summary_res["rpc_endpoint"] == url

        # Thread 2 MUST see block 4200001 ACC_V2 / 1 ETH / ACTION_REQUIRED
        assert health_res["block_number"] == 4200001
        assert health_res["bond"]["current_wei"] == str(1 * 10**18)
        assert health_res["health"]["status"] == "ACTION_REQUIRED"
        assert acc_latest == acc_v2

    def test_pruned_custom_claimer_and_round_trip_failover_single_block_and_rebuild(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("LIDO_CSM_CHAIN_ID", raising=False)
        claimer_b0 = _addr(0x31)
        claimer_b1_new = _addr(0x32)
        claimer_b1_stale_acc = _addr(0x33)

        def _make_pruned_node(
            *,
            prune_block_4200000: bool,
            advance_on_prune: bool = False,
            advance_on_steth_call: bool = False,
        ) -> tuple[_PortfolioNode, dict[str, Any]]:
            ops_b0 = [{"custom_claimer": claimer_b0}]
            node = _PortfolioNode(ops_mod1=ops_b0, ops_mod2=[], share_rate_num=1, share_rate_den=1)
            mod1 = node.modules[HOODI_CSM_0X01.lower()]
            acc_v1 = mod1["acc"]
            acc_v2 = _addr(0x74)
            state: dict[str, Any] = {"tags": [], "steth_calls": 0}
            orig_eth_call = node._eth_call

            def _custom_call(to: str, data: bytes) -> tuple[bool, bytes]:
                to_l = to.lower()
                sig = data[:4]
                blk_i = int(state["cur_tag"], 16) if state["cur_tag"] != "latest" else node.block
                if to_l == HOODI_CSM_0X01.lower() and sig == _sel("ACCOUNTING()"):
                    return True, encode(["address"], [acc_v2 if blk_i >= 4200001 else acc_v1])
                if to_l == acc_v1.lower() and sig == _sel("getCustomRewardsClaimer(uint256)"):
                    addr_out = claimer_b1_stale_acc if blk_i >= 4200001 else claimer_b0
                    return True, encode(["address"], [addr_out])
                if to_l == acc_v2.lower() and sig == _sel("getCustomRewardsClaimer(uint256)"):
                    return True, encode(["address"], [claimer_b1_new])
                if to_l == _STETH.lower():
                    # Block 4200002 has inflated rate 1.000001 vs 1.0 on 4200000/4200001
                    val = int(decode(["uint256"], data[4:])[0])
                    if sig == _sel("getSharesByPooledEth(uint256)"):
                        return True, encode(["uint256"], [val])
                    if sig == _sel("getPooledEthByShares(uint256)"):
                        out = (val * 1_000_001) // 1_000_000 if blk_i >= 4200002 else val
                        return True, encode(["uint256"], [out])
                return orig_eth_call(to, data)

            node._eth_call = _custom_call  # type: ignore[method-assign]
            base_cls = node.handler()

            class _PruneHandler(base_cls):  # type: ignore[valid-type,misc]
                def do_POST(self) -> None:  # noqa: N802
                    raw = self.rfile.read(int(self.headers["Content-Length"]))
                    req = json.loads(raw)
                    if req["method"] == "eth_call":
                        tx = req["params"][0]
                        tag = str(req["params"][1] if len(req["params"]) > 1 else "latest")
                        state["tags"].append(tag)
                        state["cur_tag"] = tag
                        sig = bytes.fromhex(tx["data"][2:])[:4]
                        is_target_call = sig in (
                            _sel("getCustomRewardsClaimer(uint256)"),
                            _sel("getSharesByPooledEth(uint256)"),
                        )
                        if prune_block_4200000 and is_target_call and tag == hex(4200000):
                            if advance_on_prune:
                                node.block = 4200001
                            self._send_json(
                                200,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req["id"],
                                    "error": {"code": -32000, "message": "missing trie node"},
                                },
                            )
                            return
                        if advance_on_steth_call and tx["to"].lower() == _STETH.lower():
                            state["steth_calls"] += 1
                            if state["steth_calls"] == 1:
                                node.block = 4200002
                    import io

                    self.rfile = io.BytesIO(raw)
                    self.headers["Content-Length"] = str(len(raw))
                    super().do_POST()

            node._prune_handler = _PruneHandler  # type: ignore[attr-defined]
            return node, state

        # Scenario 1: Primary prunes 4200000 + Backup serves 4200000 (both None & explicit 4200000)
        for blk_arg in (None, 4200000):
            p_node, p_state = _make_pruned_node(prune_block_4200000=True)
            b_node, b_state = _make_pruned_node(prune_block_4200000=False)
            with (
                start_local_http_server(p_node._prune_handler) as (p_url, _),  # type: ignore[attr-defined]
                start_local_http_server(b_node._prune_handler) as (b_url, _),  # type: ignore[attr-defined]
            ):
                c1 = CSMClient(rpc_urls=[p_url, b_url], module="0x01")
                assert c1.get_custom_rewards_claimer(0, block_identifier=blk_arg) == claimer_b0
                c2 = CSMClient(rpc_urls=[p_url, b_url], module="0x01")
                assert c2.round_trip_steth_shares_wei(10**18, block_identifier=blk_arg) == 10**18
            assert "latest" not in p_state["tags"]
            assert "latest" not in b_state["tags"]
            assert hex(4200000) in b_state["tags"]

        # Scenario 2: Single endpoint prunes 4200000 + block_identifier=None -> 1 clean rebuild
        s_node, s_state = _make_pruned_node(
            prune_block_4200000=True,
            advance_on_prune=True,
            advance_on_steth_call=True,
        )
        with start_local_http_server(s_node._prune_handler) as (s_url, _):  # type: ignore[attr-defined]
            cs1 = CSMClient(rpc_urls=[s_url], module="0x01")
            assert cs1.get_custom_rewards_claimer(0) == claimer_b1_new

            s_node.block = 4200000
            s_state["steth_calls"] = 0
            cs2 = CSMClient(rpc_urls=[s_url], module="0x01")
            # Must NOT mix block 4200001 and 4200002 (which would return 1000001000000000000)
            assert cs2.round_trip_steth_shares_wei(10**18) == 10**18
        assert "latest" not in s_state["tags"]

        # Scenario 3: Single endpoint prunes 4200000 + explicit block_identifier -> fail-closed
        e_node, e_state = _make_pruned_node(prune_block_4200000=True, advance_on_prune=True)
        with start_local_http_server(e_node._prune_handler) as (e_url, _):  # type: ignore[attr-defined]
            ce = CSMClient(rpc_urls=[e_url], module="0x01")
            with pytest.raises(Exception, match="missing trie node"):
                ce.get_custom_rewards_claimer(0, block_identifier=4200000)
            with pytest.raises(Exception, match="missing trie node"):
                ce.round_trip_steth_shares_wei(10**18, block_identifier=4200000)
        assert "latest" not in e_state["tags"]

    def test_pruned_rebuild_rechecks_chain_id_and_blocks_wrong_chain_cache_poisoning(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P1-1: Same URL switches chain before pruned rebuild -> CHAIN_MISMATCH, 0 poisoning."""
        monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
        claimer_v1 = _addr(0x31)
        acc_v2 = _addr(0x75)

        ops_v1 = [
            {
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "custom_claimer": claimer_v1,
            }
        ]
        node = _PortfolioNode(ops_mod1=ops_v1, ops_mod2=[], share_rate_num=1, share_rate_den=1)
        mod1 = node.modules[HOODI_CSM_0X01.lower()]
        acc_v1 = mod1["acc"]
        orig_eth_call = node._eth_call
        state: dict[str, Any] = {
            "cur_tag": hex(4200000),
            "chain1_eth_calls": 0,
            "prune_armed": True,
        }

        def _custom_call(to: str, data: bytes) -> tuple[bool, bytes]:
            to_l = to.lower()
            sig = data[:4]
            tag = str(state["cur_tag"])
            blk_i = node.block if tag == "latest" else int(tag, 16)
            if to_l == HOODI_CSM_0X01.lower() and sig == _sel("ACCOUNTING()"):
                # On chain 1 (attack), endpoint would return stale acc_v1 at 4200001;
                # on chain 560048 at 4200001, it returns upgraded acc_v2!
                if node.chain_id == 560048 and blk_i >= 4200001:
                    return True, encode(["address"], [acc_v2])
                return True, encode(["address"], [acc_v1])
            if to_l == acc_v2.lower():
                if sig == _sel("getBondSummary(uint256)"):
                    return True, encode(["uint256", "uint256"], [1 * 10**18, 4 * 10**18])
                if sig == _sel("getNodeOperatorBondInfo(uint256)"):
                    return True, encode(["uint256"] * 5, [1 * 10**18, 4 * 10**18, 0, 0, 0])
                return orig_eth_call(acc_v1, data)
            if to_l == _STETH.lower():
                if sig in (
                    _sel("getSharesByPooledEth(uint256)"),
                    _sel("getPooledEthByShares(uint256)"),
                ):
                    val = int(decode(["uint256"], data[4:])[0])
                    return True, encode(["uint256"], [val])
            return orig_eth_call(to, data)

        node._eth_call = _custom_call  # type: ignore[method-assign]
        base_cls = node.handler()

        class _SwitchOnPruneHandler(base_cls):  # type: ignore[valid-type,misc]
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                if req["method"] == "eth_call":
                    tx = req["params"][0]
                    tag = str(req["params"][1] if len(req["params"]) > 1 else "latest")
                    state["cur_tag"] = tag
                    if node.chain_id == 1:
                        state["chain1_eth_calls"] += 1
                    sig = bytes.fromhex(tx["data"][2:])[:4]
                    if (
                        state["prune_armed"]
                        and tag == hex(4200000)
                        and sig
                        in (
                            _sel("getCustomRewardsClaimer(uint256)"),
                            _sel("getSharesByPooledEth(uint256)"),
                        )
                    ):
                        # Flip same URL to chain 1 and advance block before rebuild round
                        node.chain_id = 1
                        node.block = 4200001
                        self._send_json(
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": req["id"],
                                "error": {"code": -32000, "message": "missing trie node"},
                            },
                        )
                        return
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        with start_local_http_server(_SwitchOnPruneHandler) as (url, _):
            for label, invoke in (
                ("get_custom_rewards_claimer", lambda c: c.get_custom_rewards_claimer(0)),
                (
                    "round_trip_steth_shares_wei",
                    lambda c: c.round_trip_steth_shares_wei(10**18),
                ),
            ):
                node.chain_id = 560048
                node.block = 4200000
                state["chain1_eth_calls"] = 0
                state["prune_armed"] = True

                client = CSMClient(rpc_urls=[url], module="0x01")
                with pytest.raises(TransactionRequestError, match="network") as ei:
                    invoke(client)
                assert ei.value.status == "CHAIN_MISMATCH", label
                assert state["chain1_eth_calls"] == 0, label
                assert client._w3 is None, label
                assert client._chain_id is None, label
                assert client._contracts == {}, label
                assert client._contract_cache == {}, label

                # Restore same URL to 560048 at block 4200001: warm client & cold client
                # must both bind ACC_V2 and report 1 ETH / ACTION_REQUIRED (no stale ACC_V1!)
                state["prune_armed"] = False
                node.chain_id = 560048
                node.block = 4200001

                warm_health = client.get_node_operator_health(0)
                cold_health = CSMClient(rpc_urls=[url], module="0x01").get_node_operator_health(0)
                for h in (warm_health, cold_health):
                    assert h["chain_id"] == 560048, label
                    assert h["block_number"] == 4200001, label
                    assert h["bond"]["current_wei"] == str(1 * 10**18), label
                    assert h["health"]["status"] == "ACTION_REQUIRED", label

    def test_pruned_primary_backup_wrong_chain_and_mixed_transient_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P2-1: Backup CHAIN_MISMATCH and mixed [transient, pruned] never falsely rebuild."""

        def _make_node(
            *,
            chain_id: int,
            mode: str,
        ) -> tuple[_PortfolioNode, dict[str, Any]]:
            # mode in {"pruned", "wrong_chain", "transient_call"}
            node = _PortfolioNode(
                chain_id=chain_id,
                ops_mod1=[{"custom_claimer": _addr(0x31)}],
                ops_mod2=[],
                share_rate_num=1,
                share_rate_den=1,
            )
            orig_eth_call = node._eth_call
            stats: dict[str, Any] = {
                "block_4200001_calls": 0,
                "discovery_calls": 0,
                "target_calls": 0,
            }

            def _steth_call(to: str, data: bytes) -> tuple[bool, bytes]:
                if to.lower() == _STETH.lower() and data[:4] == _sel(
                    "getSharesByPooledEth(uint256)"
                ):
                    val = int(decode(["uint256"], data[4:])[0])
                    return True, encode(["uint256"], [val])
                return orig_eth_call(to, data)

            node._eth_call = _steth_call  # type: ignore[method-assign]
            base_cls = node.handler()

            class _ModeHandler(base_cls):  # type: ignore[valid-type,misc]
                def do_POST(self) -> None:  # noqa: N802
                    raw = self.rfile.read(int(self.headers["Content-Length"]))
                    req = json.loads(raw)
                    if req["method"] == "eth_call":
                        tx = req["params"][0]
                        tag = str(req["params"][1] if len(req["params"]) > 1 else "latest")
                        if tag == hex(4200001):
                            stats["block_4200001_calls"] += 1
                        sig = bytes.fromhex(tx["data"][2:])[:4]
                        if tx["to"].lower() == MULTICALL3_ADDRESS.lower():
                            stats["discovery_calls"] += 1
                        if sig in (
                            _sel("getCustomRewardsClaimer(uint256)"),
                            _sel("getSharesByPooledEth(uint256)"),
                        ):
                            stats["target_calls"] += 1
                            if mode == "pruned" and tag == hex(4200000):
                                node.block = 4200001
                                self._send_json(
                                    200,
                                    {
                                        "jsonrpc": "2.0",
                                        "id": req["id"],
                                        "error": {
                                            "code": -32000,
                                            "message": "missing trie node",
                                        },
                                    },
                                )
                                return
                            if mode == "transient_call":
                                self._send_json(500, {"error": "temporary rpc 500"})
                                return
                    import io

                    self.rfile = io.BytesIO(raw)
                    self.headers["Content-Length"] = str(len(raw))
                    super().do_POST()

            node._mode_handler = _ModeHandler  # type: ignore[attr-defined]
            return node, stats

        # (a) Primary 560048 prunes N + Backup is chain 1 -> immediate CHAIN_MISMATCH, 0 rebuilds
        monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
        for label, invoke in (
            ("get_custom_rewards_claimer", lambda c: c.get_custom_rewards_claimer(0)),
            ("round_trip_steth_shares_wei", lambda c: c.round_trip_steth_shares_wei(10**18)),
        ):
            p_node, p_stats = _make_node(chain_id=560048, mode="pruned")
            b_node, b_stats = _make_node(chain_id=1, mode="wrong_chain")
            with (
                start_local_http_server(p_node._mode_handler) as (p_url, _),  # type: ignore[attr-defined]
                start_local_http_server(b_node._mode_handler) as (b_url, _),  # type: ignore[attr-defined]
            ):
                client = CSMClient(rpc_urls=[p_url, b_url], module="0x01")
                with pytest.raises(TransactionRequestError, match="network") as ei:
                    invoke(client)
                assert ei.value.status == "CHAIN_MISMATCH", label
            assert p_stats["block_4200001_calls"] == 0, label
            assert p_stats["discovery_calls"] == 1, label
            assert b_stats["discovery_calls"] == 0, label

        # (b) Mixed [transient, pruned] and [pruned, transient] -> both raise consistently,
        # never falsely claim all-pool prune or rebuild at 4200001.
        monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
        for order in (("transient_call", "pruned"), ("pruned", "transient_call")):
            for label, invoke in (
                ("get_custom_rewards_claimer", lambda c: c.get_custom_rewards_claimer(0)),
                (
                    "round_trip_steth_shares_wei",
                    lambda c: c.round_trip_steth_shares_wei(10**18),
                ),
            ):
                n1, s1 = _make_node(chain_id=560048, mode=order[0])
                n2, s2 = _make_node(chain_id=560048, mode=order[1])
                with (
                    start_local_http_server(n1._mode_handler) as (u1, _),  # type: ignore[attr-defined]
                    start_local_http_server(n2._mode_handler) as (u2, _),  # type: ignore[attr-defined]
                ):
                    client = CSMClient(rpc_urls=[u1, u2], module="0x01")
                    with pytest.raises(Exception, match="missing trie node|500|Server Error"):
                        invoke(client)
                assert s1["block_4200001_calls"] == 0, (order, label)
                assert s2["block_4200001_calls"] == 0, (order, label)

    def test_concurrent_chain_switch_preserves_inflight_chain_id_and_never_repollutes_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P2-2: Concurrent chain switch/reset keeps in-flight chain_id and never repollutes."""
        import threading

        monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
        locator_addr = Web3.to_checksum_address(PINNED_LIDO_LOCATORS[560048])
        sr_addr = _addr(0x81)
        wq_addr = _addr(0x82)

        ops = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "claimable_bond_shares": 0,
                "distributed_shares": 0,
                "cum_fee_shares": 0,
            }
        ]
        node = _PortfolioNode(ops_mod1=ops, ops_mod2=[], share_rate_num=1, share_rate_den=1)
        mod1 = node.modules[HOODI_CSM_0X01.lower()]
        mod1["cid"] = ""  # Zero-claimable-rewards path: no post-base read() calls
        orig_eth_call = node._eth_call

        sr_tuple_type = (
            "(uint24,address,uint16,uint16,uint16,uint8,string,"
            "uint64,uint256,uint256,uint16,uint64,uint64,uint8,uint64)[]"
        )

        def _full_read_call(to: str, data: bytes) -> tuple[bool, bytes]:
            to_l = to.lower()
            sig = data[:4]
            if to_l == mod1["acc"].lower() and sig == _sel(
                "getRequiredBondForNextKeys(uint256,uint256)"
            ):
                return True, encode(["uint256"], [2 * 10**18])
            if to_l == _STETH.lower():
                if sig == _sel("getBufferedEther()"):
                    return True, encode(["uint256"], [100 * 10**18])
                if sig == _sel("getDepositableEther()"):
                    return True, encode(["uint256"], [100 * 10**18])
            if to_l == locator_addr.lower():
                if sig == _sel("stakingRouter()"):
                    return True, encode(["address"], [sr_addr])
                if sig == _sel("withdrawalQueue()"):
                    return True, encode(["address"], [wq_addr])
            if to_l == wq_addr.lower() and sig == _sel("unfinalizedStETH()"):
                return True, encode(["uint256"], [0])
            if to_l == sr_addr.lower():
                if sig == _sel("getStakingModules()"):
                    return True, encode(
                        [sr_tuple_type],
                        [
                            [
                                (
                                    3,
                                    HOODI_CSM_0X01,
                                    600,
                                    400,
                                    1000,
                                    0,
                                    "Community Staking",
                                    0,
                                    0,
                                    0,
                                    0,
                                    10,
                                    1,
                                    1,
                                    0,
                                )
                            ]
                        ],
                    )
                if sig == _sel("getStakingModuleSummary(uint256)"):
                    return True, encode(["uint256", "uint256", "uint256"], [0, 2, 0])
            if to_l == HOODI_CSM_0X01.lower() and sig == _sel("getTopUpQueue()"):
                return True, encode(["bool", "uint128", "uint128", "uint128"], [False, 0, 0, 0])
            return orig_eth_call(to, data)

        node._eth_call = _full_read_call  # type: ignore[method-assign]

        pause_cfg: dict[str, Any] = {
            "active": False,
            "match_fn": None,
            "entered": threading.Event(),
            "release": threading.Event(),
        }
        base_cls = node.handler()

        class _PauseBeforeLastRespHandler(base_cls):  # type: ignore[valid-type,misc]
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                if req["method"] == "eth_call" and pause_cfg["active"]:
                    tx = req["params"][0]
                    matcher = pause_cfg["match_fn"]
                    if matcher is not None and matcher(tx):
                        pause_cfg["active"] = False
                        pause_cfg["entered"].set()
                        pause_cfg["release"].wait(timeout=5.0)
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()

        def _is_multicall_with_len(expected_len: int) -> Any:
            def _match(tx: dict[str, Any]) -> bool:
                if tx["to"].lower() != MULTICALL3_ADDRESS.lower():
                    return False
                subcalls = decode(["(address,bool,bytes)[]"], bytes.fromhex(tx["data"][2:])[4:])[0]
                return len(subcalls) == expected_len

            return _match

        cases: list[tuple[str, Any, Any]] = [
            (
                "get_node_operator_health",
                lambda c: c.get_node_operator_health(0),
                _is_multicall_with_len(11),
            ),
            (
                "find_node_operators_by_address",
                lambda c: c.find_node_operators_by_address(_OWNER_A),
                _is_multicall_with_len(1),
            ),
            (
                "scan_at_risk_operators",
                lambda c: c.scan_at_risk_operators(),
                _is_multicall_with_len(7),
            ),
            (
                "estimate_next_keys_bond",
                lambda c: c.estimate_next_keys_bond(0, 1),
                lambda tx: (
                    tx["to"].lower() == mod1["acc"].lower()
                    and bytes.fromhex(tx["data"][2:])[:4] == _sel("getBondSummary(uint256)")
                ),
            ),
            (
                "get_unclaimed_rewards_proof_zero_rewards",
                lambda c: c.get_unclaimed_rewards_proof(0),
                _is_multicall_with_len(7),
            ),
            (
                "diagnose_deposit_queue",
                lambda c: c.diagnose_deposit_queue(),
                lambda tx: (
                    tx["to"].lower() == HOODI_CSM_0X01.lower()
                    and bytes.fromhex(tx["data"][2:])[:4] == _sel("getTopUpQueue()")
                ),
            ),
        ]

        with start_local_http_server(_PauseBeforeLastRespHandler) as (url, _):
            for label, invoke, matcher in cases:
                node.chain_id = 560048
                node.block = 4200000
                client = CSMClient(rpc_urls=[url], module="0x01")
                # Warm connection + contract cache on 560048
                assert client.chain_id == 560048
                assert client.accounting_address == mod1["acc"]

                pause_cfg["entered"].clear()
                pause_cfg["release"].clear()
                pause_cfg["match_fn"] = matcher
                pause_cfg["active"] = True

                t1_out: dict[str, Any] = {}

                def _worker(
                    inv: Any = invoke,
                    cli: CSMClient = client,
                    out: dict[str, Any] = t1_out,
                ) -> None:
                    try:
                        out["result"] = inv(cli)
                    except Exception as exc:
                        out["error"] = exc

                t1 = threading.Thread(target=_worker, daemon=True)
                t1.start()
                assert pause_cfg["entered"].wait(timeout=5.0), f"{label} did not hit pause point"

                # Thread 2 flips same URL to chain 1, triggers CHAIN_MISMATCH and clears caches
                node.chain_id = 1
                with pytest.raises(TransactionRequestError, match="network") as ei:
                    _ = client.chain_id
                assert ei.value.status == "CHAIN_MISMATCH", label
                assert client._chain_id is None, label
                assert client._w3 is None, label

                # Release Thread 1's final business response
                pause_cfg["release"].set()
                t1.join(timeout=10.0)
                assert not t1.is_alive(), label

                assert "error" not in t1_out, (label, t1_out.get("error"))
                assert t1_out["result"]["chain_id"] == 560048, label
                # Cleared client._chain_id MUST NEVER be repolluted to 1!
                assert client._chain_id is None, label
                assert client._w3 is None, label

    def test_two_stage_reads_reject_same_url_chain_switch_in_python(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Round 6 P1: Two-stage rewards/queue/claim/portfolio reads reject mid-read chain flip."""
        from lido_csm_mcp.ops_builder import CSMOpsBuilder

        locator_addr = Web3.to_checksum_address(PINNED_LIDO_LOCATORS[560048])
        sr_addr = _addr(0x83)
        wq_addr = _addr(0x84)
        sr_tuple_type = (
            "(uint24,address,uint16,uint16,uint16,uint8,string,"
            "uint64,uint256,uint256,uint16,uint64,uint64,uint8,uint64)[]"
        )

        ops = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 1 * 10**18,
                "required_wei": 4 * 10**18,
                "claimable_bond_shares": 0,
                "distributed_shares": 0,
                "cum_fee_shares": 2 * 10**18,
                "unclaimed_rewards_shares": 2 * 10**18,
            },
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "claimable_bond_shares": 0,
                "distributed_shares": 0,
                "cum_fee_shares": 0,
                "unclaimed_rewards_shares": 0,
            },
        ]
        node = _PortfolioNode(ops_mod1=ops, ops_mod2=[], share_rate_num=1, share_rate_den=1)
        mod1 = node.modules[HOODI_CSM_0X01.lower()]
        orig_eth_call = node._eth_call
        switch_state: dict[str, Any] = {
            "flip_on_ipfs": False,
            "flip_on_topup_queue": False,
            "chain1_eth_calls": 0,
        }

        def _two_stage_call(to: str, data: bytes) -> tuple[bool, bytes]:
            to_l = to.lower()
            sig = data[:4]
            if to_l == _STETH.lower():
                if sig == _sel("getPooledEthByShares(uint256)"):
                    shares = int(decode(["uint256"], data[4:])[0])
                    # Chain 1 deliberately inflates 2 ETH -> 4 ETH if ever queried!
                    mult = 2 if node.chain_id == 1 else 1
                    return True, encode(["uint256"], [shares * mult])
                if sig in (_sel("getBufferedEther()"), _sel("getDepositableEther()")):
                    return True, encode(["uint256"], [100 * 10**18])
            if to_l == mod1["acc"].lower() and sig == _sel("getBondSummary(uint256)"):
                op_i = int(decode(["uint256"], data[4:36])[0])
                if node.chain_id == 1:
                    # Chain 1 deliberately hides the -3 ETH deficit as HEALTHY!
                    return True, encode(["uint256", "uint256"], [4 * 10**18, 4 * 10**18])
                op_rec = mod1["ops"][op_i]
                return True, encode(
                    ["uint256", "uint256"],
                    [int(op_rec["current_wei"]), int(op_rec["required_wei"])],
                )
            if to_l == locator_addr.lower():
                if sig == _sel("stakingRouter()"):
                    return True, encode(["address"], [sr_addr])
                if sig == _sel("withdrawalQueue()"):
                    return True, encode(["address"], [wq_addr])
            if to_l == wq_addr.lower() and sig == _sel("unfinalizedStETH()"):
                return True, encode(["uint256"], [0])
            if to_l == sr_addr.lower():
                if sig == _sel("getStakingModules()"):
                    return True, encode(
                        [sr_tuple_type],
                        [
                            [
                                (
                                    3,
                                    HOODI_CSM_0X01,
                                    600,
                                    400,
                                    1000,
                                    0,
                                    "Community Staking",
                                    0,
                                    0,
                                    0,
                                    0,
                                    10,
                                    1,
                                    1,
                                    0,
                                )
                            ]
                        ],
                    )
                if sig == _sel("getStakingModuleSummary(uint256)"):
                    return True, encode(["uint256", "uint256", "uint256"], [0, 2, 0])
            if to_l == HOODI_CSM_0X01.lower() and sig == _sel("getTopUpQueue()"):
                return True, encode(["bool", "uint128", "uint128", "uint128"], [False, 0, 0, 0])
            return orig_eth_call(to, data)

        node._eth_call = _two_stage_call  # type: ignore[method-assign]
        base_cls = node.handler()

        class _TwoStageSwitchHandler(base_cls):  # type: ignore[valid-type,misc]
            def do_GET(self) -> None:  # noqa: N802
                if switch_state["flip_on_ipfs"]:
                    node.chain_id = 1
                super().do_GET()

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                flip_after = False
                if req["method"] == "eth_call":
                    if node.chain_id == 1:
                        switch_state["chain1_eth_calls"] += 1
                    tx = req["params"][0]
                    if (
                        switch_state["flip_on_topup_queue"]
                        and tx["to"].lower() == HOODI_CSM_0X01.lower()
                        and bytes.fromhex(tx["data"][2:])[:4] == _sel("getTopUpQueue()")
                    ):
                        flip_after = True
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()
                if flip_after:
                    node.chain_id = 1

        with start_local_http_server(_TwoStageSwitchHandler) as (url, _):
            monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")

            # 1) Stable network baseline: accurate 2 ETH rewards and ACTION_REQUIRED (-3 ETH)
            clear_ipfs_cache()
            stable_client = CSMClient(rpc_urls=[url], module="0x01")
            rew_ok = stable_client.get_unclaimed_rewards_proof(0)
            assert rew_ok["chain_id"] == 560048
            assert rew_ok["total_claimable_eth_wei"] == str(2 * 10**18)
            q_ok = stable_client.diagnose_deposit_queue(0)
            assert q_ok["chain_id"] == 560048
            assert q_ok["operator"]["health_status"] == "ACTION_REQUIRED"
            assert q_ok["operator"]["bond_excess_or_deficit_wei"] == str(-3 * 10**18)

            # 2) get_unclaimed_rewards_proof flips to chain 1 during IPFS GET (None & explicit blk)
            for blk_arg in (None, 4200000):
                for lock_val in ("560048", None):
                    if lock_val is None:
                        monkeypatch.delenv("LIDO_CSM_CHAIN_ID", raising=False)
                    else:
                        monkeypatch.setenv("LIDO_CSM_CHAIN_ID", lock_val)
                    clear_ipfs_cache()
                    node.chain_id = 560048
                    switch_state["flip_on_ipfs"] = True
                    switch_state["flip_on_topup_queue"] = False
                    switch_state["chain1_eth_calls"] = 0

                    c = CSMClient(rpc_urls=[url], module="0x01")
                    with pytest.raises(TransactionRequestError, match="network") as ei:
                        c.get_unclaimed_rewards_proof(0, block_identifier=blk_arg)
                    assert ei.value.status == "CHAIN_MISMATCH", (blk_arg, lock_val)
                    assert switch_state["chain1_eth_calls"] == 0, (blk_arg, lock_val)
                    assert c._w3 is None, (blk_arg, lock_val)
                    assert c._chain_id is None, (blk_arg, lock_val)
                    assert c._contracts == {}, (blk_arg, lock_val)
                    assert c._contract_cache == {}, (blk_arg, lock_val)

            # 3) prepare_claim_rewards_tx (_snapshot mode) flips to chain 1 during IPFS GET
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
            monkeypatch.setenv("LIDO_CSM_OPERATOR_SCOPES", f"560048:{HOODI_CSM_0X01}:0")
            clear_ipfs_cache()
            node.chain_id = 560048
            switch_state["flip_on_ipfs"] = True
            switch_state["flip_on_topup_queue"] = False
            switch_state["chain1_eth_calls"] = 0
            c_claim = CSMClient(rpc_urls=[url], module="0x01")
            with pytest.raises(TransactionRequestError, match="network") as ei_cl:
                CSMOpsBuilder(c_claim, expected_chain_id=560048).prepare_claim_rewards_tx(
                    0, claim_all=True
                )
            assert ei_cl.value.status == "CHAIN_MISMATCH"
            assert switch_state["chain1_eth_calls"] == 0
            assert c_claim._w3 is None
            assert c_claim._chain_id is None

            # 4) diagnose_deposit_queue(0) flips to chain 1 after stage-1 getTopUpQueue()
            for lock_val in ("560048", None):
                if lock_val is None:
                    monkeypatch.delenv("LIDO_CSM_CHAIN_ID", raising=False)
                else:
                    monkeypatch.setenv("LIDO_CSM_CHAIN_ID", lock_val)
                node.chain_id = 560048
                switch_state["flip_on_ipfs"] = False
                switch_state["flip_on_topup_queue"] = True
                switch_state["chain1_eth_calls"] = 0

                c_q = CSMClient(rpc_urls=[url], module="0x01")
                with pytest.raises(TransactionRequestError, match="network") as ei_q:
                    c_q.diagnose_deposit_queue(0)
                assert ei_q.value.status == "CHAIN_MISMATCH", lock_val
                assert switch_state["chain1_eth_calls"] == 0, lock_val
                assert c_q._w3 is None, lock_val
                assert c_q._chain_id is None, lock_val
                assert c_q._contracts == {}, lock_val
                assert c_q._contract_cache == {}, lock_val

            # 5) portfolio flips to chain 1 during operator 0's IPFS GET -> CHAIN_MISMATCH
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
            clear_ipfs_cache()
            node.chain_id = 560048
            switch_state["flip_on_ipfs"] = True
            switch_state["flip_on_topup_queue"] = False
            switch_state["chain1_eth_calls"] = 0
            with pytest.raises(TransactionRequestError, match="network") as ei_p:
                get_operator_portfolio(
                    operators=[
                        PortfolioOperatorRef(module="0x01", node_operator_id=0),
                        PortfolioOperatorRef(module="0x01", node_operator_id=1),
                    ],
                    include_rewards=True,
                    client_factory=lambda mod: CSMClient(rpc_urls=[url], module=mod),
                )
            assert ei_p.value.status == "CHAIN_MISMATCH"
            assert switch_state["chain1_eth_calls"] == 0

    def test_two_stage_reads_reject_same_url_chain_switch_in_cli_and_mcp_stdio(
        self,
    ) -> None:
        """Round 6 P1: Real read-only CLI & MCP stdio subprocesses reject mid-read chain flip."""
        locator_addr = Web3.to_checksum_address(PINNED_LIDO_LOCATORS[560048])
        sr_addr = _addr(0x85)
        wq_addr = _addr(0x86)
        sr_tuple_type = (
            "(uint24,address,uint16,uint16,uint16,uint8,string,"
            "uint64,uint256,uint256,uint16,uint64,uint64,uint8,uint64)[]"
        )

        ops = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 1 * 10**18,
                "required_wei": 4 * 10**18,
                "claimable_bond_shares": 0,
                "distributed_shares": 0,
                "cum_fee_shares": 2 * 10**18,
                "unclaimed_rewards_shares": 2 * 10**18,
            }
        ]
        node = _PortfolioNode(ops_mod1=ops, ops_mod2=[], share_rate_num=1, share_rate_den=1)
        mod1 = node.modules[HOODI_CSM_0X01.lower()]
        orig_eth_call = node._eth_call
        switch_state: dict[str, Any] = {
            "flip_on_ipfs": False,
            "flip_on_topup_queue": False,
            "chain1_eth_calls": 0,
        }

        def _two_stage_call(to: str, data: bytes) -> tuple[bool, bytes]:
            to_l = to.lower()
            sig = data[:4]
            if to_l == _STETH.lower():
                if sig == _sel("getPooledEthByShares(uint256)"):
                    shares = int(decode(["uint256"], data[4:])[0])
                    return True, encode(["uint256"], [shares * (2 if node.chain_id == 1 else 1)])
                if sig in (_sel("getBufferedEther()"), _sel("getDepositableEther()")):
                    return True, encode(["uint256"], [100 * 10**18])
            if to_l == mod1["acc"].lower() and sig == _sel("getBondSummary(uint256)"):
                if node.chain_id == 1:
                    return True, encode(["uint256", "uint256"], [4 * 10**18, 4 * 10**18])
                return True, encode(["uint256", "uint256"], [1 * 10**18, 4 * 10**18])
            if to_l == locator_addr.lower():
                if sig == _sel("stakingRouter()"):
                    return True, encode(["address"], [sr_addr])
                if sig == _sel("withdrawalQueue()"):
                    return True, encode(["address"], [wq_addr])
            if to_l == wq_addr.lower() and sig == _sel("unfinalizedStETH()"):
                return True, encode(["uint256"], [0])
            if to_l == sr_addr.lower():
                if sig == _sel("getStakingModules()"):
                    return True, encode(
                        [sr_tuple_type],
                        [
                            [
                                (
                                    3,
                                    HOODI_CSM_0X01,
                                    600,
                                    400,
                                    1000,
                                    0,
                                    "Community Staking",
                                    0,
                                    0,
                                    0,
                                    0,
                                    10,
                                    1,
                                    1,
                                    0,
                                )
                            ]
                        ],
                    )
                if sig == _sel("getStakingModuleSummary(uint256)"):
                    return True, encode(["uint256", "uint256", "uint256"], [0, 2, 0])
            if to_l == HOODI_CSM_0X01.lower() and sig == _sel("getTopUpQueue()"):
                return True, encode(["bool", "uint128", "uint128", "uint128"], [False, 0, 0, 0])
            return orig_eth_call(to, data)

        node._eth_call = _two_stage_call  # type: ignore[method-assign]
        base_cls = node.handler()

        class _SubprocSwitchHandler(base_cls):  # type: ignore[valid-type,misc]
            def do_GET(self) -> None:  # noqa: N802
                if switch_state["flip_on_ipfs"]:
                    node.chain_id = 1
                super().do_GET()

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                flip_after = False
                if req["method"] == "eth_call":
                    if node.chain_id == 1:
                        switch_state["chain1_eth_calls"] += 1
                    tx = req["params"][0]
                    if (
                        switch_state["flip_on_topup_queue"]
                        and tx["to"].lower() == HOODI_CSM_0X01.lower()
                        and bytes.fromhex(tx["data"][2:])[:4] == _sel("getTopUpQueue()")
                    ):
                        flip_after = True
                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()
                if flip_after:
                    node.chain_id = 1

        def _make_subproc_env(url: str) -> dict[str, str]:
            env = dict(os.environ)
            env["PYTHONUNBUFFERED"] = "1"
            env["NO_PROXY"] = "127.0.0.1,localhost"
            env["no_proxy"] = "127.0.0.1,localhost"
            env["ETH_RPC_URL"] = url
            env["IPFS_GATEWAY_URL"] = f"{url}/ipfs/{{cid}}"
            env["LIDO_CSM_CHAIN_ID"] = "560048"
            env.pop("LIDO_CSM_MODE", None)
            return env

        with start_local_http_server(_SubprocSwitchHandler) as (url, _):
            env = _make_subproc_env(url)

            # A) Real read-only CLI subprocess: rewards (flip on IPFS GET)
            node.chain_id = 560048
            switch_state["flip_on_ipfs"] = True
            switch_state["flip_on_topup_queue"] = False
            switch_state["chain1_eth_calls"] = 0
            p_rew = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "lido_csm_mcp",
                    "--mode",
                    "read-only",
                    "--cli",
                    "rewards",
                    "0",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
                check=False,
            )
            assert p_rew.returncode == 1
            assert p_rew.stdout == ""
            assert "CHAIN_MISMATCH" in p_rew.stderr
            assert switch_state["chain1_eth_calls"] == 0

            # B) Real read-only CLI subprocess: queue-diag (flip after stage-1 getTopUpQueue)
            node.chain_id = 560048
            switch_state["flip_on_ipfs"] = False
            switch_state["flip_on_topup_queue"] = True
            switch_state["chain1_eth_calls"] = 0
            p_q = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "lido_csm_mcp",
                    "--mode",
                    "read-only",
                    "--cli",
                    "queue-diag",
                    "0",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
                check=False,
            )
            assert p_q.returncode == 1
            assert p_q.stdout == ""
            assert "CHAIN_MISMATCH" in p_q.stderr
            assert switch_state["chain1_eth_calls"] == 0

            # C) Real read-only MCP stdio subprocess: both get_unclaimed_rewards_proof & queue-diag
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

            def _recv() -> dict[str, Any]:
                line = proc.stdout.readline()
                assert line, f"Unexpected EOF from MCP stdout; stderr={proc.stderr.read()!r}"
                return dict(json.loads(line))

            try:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {},
                            "clientInfo": {"name": "pytest-r6", "version": "1.0.0"},
                        },
                    }
                )
                assert _recv().get("id") == 1
                _send({"jsonrpc": "2.0", "method": "notifications/initialized"})

                # C1) MCP get_unclaimed_rewards_proof (flip on IPFS GET)
                node.chain_id = 560048
                switch_state["flip_on_ipfs"] = True
                switch_state["flip_on_topup_queue"] = False
                switch_state["chain1_eth_calls"] = 0
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "get_unclaimed_rewards_proof",
                            "arguments": {"node_operator_id": 0, "module": "0x01"},
                        },
                    }
                )
                r_rew = _recv()
                assert r_rew.get("id") == 2
                d_rew = json.loads(r_rew["result"]["content"][0]["text"])
                assert d_rew["status"] == "CHAIN_MISMATCH"
                assert d_rew["executable"] is False
                assert "unsigned_tx" not in d_rew
                assert "network" in d_rew["next_step"].lower()
                assert switch_state["chain1_eth_calls"] == 0

                # C2) MCP diagnose_deposit_queue (flip after stage-1 getTopUpQueue)
                node.chain_id = 560048
                switch_state["flip_on_ipfs"] = False
                switch_state["flip_on_topup_queue"] = True
                switch_state["chain1_eth_calls"] = 0
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "diagnose_deposit_queue",
                            "arguments": {"node_operator_id": 0, "module": "0x01"},
                        },
                    }
                )
                r_q = _recv()
                assert r_q.get("id") == 3
                d_q = json.loads(r_q["result"]["content"][0]["text"])
                assert d_q["status"] == "CHAIN_MISMATCH"
                assert d_q["executable"] is False
                assert "unsigned_tx" not in d_q
                assert "network" in d_q["next_step"].lower()
                assert switch_state["chain1_eth_calls"] == 0
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

    @pytest.mark.parametrize(
        "stage",
        ["snapshot", "total_ops", "discovery", "health", "rewards"],
    )
    def test_portfolio_all_five_stage_boundaries_reject_same_url_chain_switch(
        self,
        stage: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Round 7 Proof 3: All 5 portfolio cross-stage boundaries reject same-URL chain switch."""
        ops = [
            {
                "manager": _OWNER_A,
                "reward": _OWNER_A,
                "current_wei": 4 * 10**18,
                "required_wei": 4 * 10**18,
                "claimable_bond_shares": 0,
                "distributed_shares": 0,
                "cum_fee_shares": 2 * 10**18,
                "unclaimed_rewards_shares": 2 * 10**18,
            }
        ]
        node = _PortfolioNode(ops_mod1=ops, ops_mod2=[], share_rate_num=1, share_rate_den=1)
        stage_state: dict[str, Any] = {
            "flipped": False,
            "chain_id_responses": 0,
            "chain1_eth_calls": 0,
            "latest_header_calls": 0,
        }
        base_cls = node.handler()

        class _PortfolioStageSwitchHandler(base_cls):  # type: ignore[valid-type,misc]
            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                req = json.loads(raw)
                method = req["method"]
                flip_after = False

                if method == "eth_chainId":
                    stage_state["chain_id_responses"] += 1
                    # Stage 1 (snapshot): flip right after _bind_module's 1st eth_chainId
                    # before _resolve_portfolio_snapshot calls eth_getBlockByNumber("latest").
                    if (
                        stage == "snapshot"
                        and not stage_state["flipped"]
                        and stage_state["chain_id_responses"] == 1
                    ):
                        flip_after = True
                elif method == "eth_getBlockByNumber":
                    tag = str(req["params"][0])
                    if tag == "latest":
                        stage_state["latest_header_calls"] += 1
                        # Stage 2 (total_ops): flip right after snapshot header before total_ops.
                        if stage == "total_ops" and not stage_state["flipped"]:
                            flip_after = True
                elif method == "eth_call":
                    if node.chain_id != 560048:
                        stage_state["chain1_eth_calls"] += 1
                    tx = req["params"][0]
                    data = bytes.fromhex(tx["data"][2:])
                    sig = data[:4]
                    if (
                        stage == "discovery"
                        and not stage_state["flipped"]
                        and tx["to"].lower() == HOODI_CSM_0X01.lower()
                        and sig == _sel("getNodeOperatorsCount()")
                    ):
                        # Stage 3 (discovery): flip right after _read_module_total_ops.
                        flip_after = True
                    elif (
                        not stage_state["flipped"]
                        and tx["to"].lower() == MULTICALL3_ADDRESS.lower()
                    ):
                        subcalls = decode(["(address,bool,bytes)[]"], data[4:])[0]
                        if stage == "health" and len(subcalls) == 1:
                            # Stage 4 (health): flip right after discovery Multicall3.
                            flip_after = True
                        elif stage == "rewards" and len(subcalls) == 11:
                            # Stage 5 (rewards): flip right after health Multicall3.
                            flip_after = True

                import io

                self.rfile = io.BytesIO(raw)
                self.headers["Content-Length"] = str(len(raw))
                super().do_POST()
                if flip_after:
                    stage_state["flipped"] = True
                    node.chain_id = 1

        clear_ipfs_cache()
        created_clients: list[CSMClient] = []

        def _factory(mod: str) -> CSMClient:
            c = CSMClient(rpc_urls=[url], module=mod)
            created_clients.append(c)
            return c

        with start_local_http_server(_PortfolioStageSwitchHandler) as (url, _):
            monkeypatch.setenv("LIDO_CSM_CHAIN_ID", "560048")
            monkeypatch.setenv("IPFS_GATEWAY_URL", f"{url}/ipfs/{{cid}}")

            with pytest.raises(TransactionRequestError, match="network") as ei:
                get_operator_portfolio(
                    address=_OWNER_A,
                    modules=["0x01"],
                    include_rewards=True,
                    client_factory=_factory,
                )
            assert ei.value.status == "CHAIN_MISMATCH", stage
            assert stage_state["flipped"] is True, stage
            assert stage_state["chain1_eth_calls"] == 0, stage
            if stage == "snapshot":
                assert stage_state["latest_header_calls"] == 0
            assert len(created_clients) >= 1
            for c in created_clients:
                assert c._w3 is None, stage
                assert c._chain_id is None, stage
                assert c._contracts == {}, stage
                assert c._contract_cache == {}, stage


@pytest.mark.live
class TestLivePortfolioMainnetAndHoodi:
    """Live Ethereum Mainnet and Hoodi cross-module (0x01 + 0x02) portfolio tests."""

    @pytest.mark.mainnet
    def test_live_mainnet_cross_module_portfolio_explicit_and_address(
        self,
        mainnet_0x01_samples: dict[str, Any],
    ) -> None:
        res = get_operator_portfolio(
            operators=[
                PortfolioOperatorRef(module="0x01", node_operator_id=0),
                PortfolioOperatorRef(module="0x02", node_operator_id=0),
            ],
            include_rewards=True,
        )
        assert res["chain_id"] == 1
        assert res["mode"] == "explicit"
        assert isinstance(res["block_number"], int) and res["block_number"] > 0
        assert isinstance(res["block_hash"], str) and res["block_hash"].startswith("0x")
        assert set(res["modules_snapshot"].keys()) == {"0x01", "0x02"}
        assert res["modules_snapshot"]["0x01"]["block_number"] == res["block_number"]
        assert res["modules_snapshot"]["0x02"]["block_number"] == res["block_number"]
        assert res["counts"]["succeeded_health"] == 2
        assert len(res["operators"]) == 2
        assert all(op["block_number"] == res["block_number"] for op in res["operators"])
        assert all(
            op["rewards"]["block_number"] == res["block_number"]
            for op in res["operators"]
            if op["rewards"] is not None
        )
        assert all(op["bond_curve_id"] is not None for op in res["operators"])
        assert isinstance(res["health_brief"], str)
        assert f"Snapshot Block: {res['block_number']}" in res["health_brief"]
        assert f"Snapshot Block Hash: {res['block_hash']}" in res["health_brief"]

        mgr_addr = mainnet_0x01_samples["op_healthy_health"]["addresses"]["manager"]
        addr_res = get_operator_portfolio(
            address=mgr_addr,
            modules=["0x01", "0x02"],
            max_scan=20,
            include_rewards=False,
        )
        assert addr_res["chain_id"] == 1
        assert addr_res["mode"] == "address"
        assert isinstance(addr_res["block_number"], int)
        assert addr_res["modules_snapshot"]["0x01"]["block_number"] == addr_res["block_number"]
        assert addr_res["modules_snapshot"]["0x02"]["block_number"] == addr_res["block_number"]
        assert "custom_rewards_claimer" in addr_res["discovery"]["note"]
        assert addr_res["totals"]["claimable_rewards"]["rewards_status"] == "SKIPPED"

    @pytest.mark.testnet
    def test_live_hoodi_cross_module_portfolio(self) -> None:
        res = get_operator_portfolio(
            operators=[
                PortfolioOperatorRef(module="0x01", node_operator_id=0),
                PortfolioOperatorRef(module="0x02", node_operator_id=0),
            ],
            include_rewards=False,
            client_factory=lambda mod: CSMClient(rpc_urls=HOODI_RPCS, module=mod),
        )
        assert res["chain_id"] == 560048
        assert isinstance(res["block_number"], int) and res["block_number"] > 0
        assert isinstance(res["block_hash"], str) and res["block_hash"].startswith("0x")
        assert set(res["modules_snapshot"].keys()) == {"0x01", "0x02"}
        assert res["modules_snapshot"]["0x01"]["block_number"] == res["block_number"]
        assert res["modules_snapshot"]["0x02"]["block_number"] == res["block_number"]
        assert res["counts"]["succeeded_health"] == 2
        assert all(op["block_number"] == res["block_number"] for op in res["operators"])
        assert res["totals"]["claimable_rewards"]["rewards_status"] == "SKIPPED"
        assert isinstance(res["health_brief"], str)
        assert f"Snapshot Block: {res['block_number']}" in res["health_brief"]
