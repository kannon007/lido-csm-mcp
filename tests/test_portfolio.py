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
    ) -> None:
        self.chain_id = chain_id
        self.block = 4200000
        self.share_rate_num = share_rate_num
        self.share_rate_den = share_rate_den
        self.fail_ipfs_cids = set(fail_ipfs_cids or ())
        self.fail_health_ops = {(a.lower(), i) for a, i in (fail_health_ops or ())}
        self.fail_discovery_ops = {(a.lower(), i) for a, i in (fail_discovery_ops or ())}
        self.rpc_requests = 0
        self.ipfs_requests = 0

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
                if method == "eth_call":
                    tx = req["params"][0]
                    ok, ret = node._eth_call(tx["to"], bytes.fromhex(tx["data"][2:]))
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
        assert set(res["modules_snapshot"].keys()) == {"0x01", "0x02"}
        assert res["counts"]["succeeded_health"] == 2
        assert len(res["operators"]) == 2
        assert all(op["bond_curve_id"] is not None for op in res["operators"])
        assert isinstance(res["health_brief"], str)

        mgr_addr = mainnet_0x01_samples["op_healthy_health"]["addresses"]["manager"]
        addr_res = get_operator_portfolio(
            address=mgr_addr,
            modules=["0x01", "0x02"],
            max_scan=20,
            include_rewards=False,
        )
        assert addr_res["chain_id"] == 1
        assert addr_res["mode"] == "address"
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
        assert set(res["modules_snapshot"].keys()) == {"0x01", "0x02"}
        assert res["counts"]["succeeded_health"] == 2
        assert res["totals"]["claimable_rewards"]["rewards_status"] == "SKIPPED"
        assert isinstance(res["health_brief"], str)
