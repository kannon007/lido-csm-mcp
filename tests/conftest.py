"""Shared real-network fixtures and local TCP HTTP fault-injection servers (zero mocks)."""

from __future__ import annotations

import contextlib
import http.server
import ssl
import threading
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest
from eth_abi import decode as abi_decode

from lido_csm_mcp.abi import (
    NODE_OPERATOR_ABI_TYPES,
    ZERO_ADDRESS,
    encode_contract_call,
    parse_node_operator_tuple,
)
from lido_csm_mcp.client import CSMClient, _multicall_chunked

MAINNET_RPC_PRIMARY = "https://ethereum-rpc.publicnode.com"
HOODI_RPCS = ["https://ethereum-hoodi-rpc.publicnode.com"]
HOODI_CSM_0X01 = "0x79CEf36D84743222f37765204Bec41E92a93E59d"
HOODI_CSM_0X02 = "0xbb7dd81FAC80f3Effa10eA8b973c15AE65a4CAf9"


class _QuietThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


@contextlib.contextmanager
def start_local_http_server(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
) -> Iterator[tuple[str, _QuietThreadingHTTPServer]]:
    """Run a real local TCP HTTP server on 127.0.0.1:<ephemeral_port>."""
    server = _QuietThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    host, port = server.server_address[:2]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{port}", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextlib.contextmanager
def start_rpc_failover_proxy(
    upstream_url: str,
    fail_event: threading.Event,
    fail_status: int = 429,
) -> Iterator[tuple[str, dict[str, int]]]:
    """Run a real local JSON-RPC HTTP proxy that forwards to upstream until fail_event is set."""
    stats = {"forwarded": 0, "rejected": 0}
    stats_lock = threading.Lock()
    ssl_ctx = ssl.create_default_context()

    class _ProxyHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length > 0 else b""
            if fail_event.is_set():
                with stats_lock:
                    stats["rejected"] += 1
                payload = b'{"error": {"code": -32005, "message": "rate limit exceeded"}}'
                self.send_response(fail_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            req = urllib.request.Request(
                upstream_url,
                data=body,
                headers={"Content-Type": "application/json", "User-Agent": "lido-csm-mcp-test"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20, context=ssl_ctx) as resp:
                resp_body = resp.read()
                status = resp.status
            with stats_lock:
                stats["forwarded"] += 1
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

    with start_local_http_server(_ProxyHandler) as (base_url, _server):
        yield base_url, stats


@pytest.fixture(scope="session")
def mainnet_0x01_client() -> CSMClient:
    return CSMClient(module="0x01")


@pytest.fixture(scope="session")
def mainnet_0x02_client() -> CSMClient:
    return CSMClient(module="0x02")


@pytest.fixture(scope="session")
def hoodi_0x01_client() -> CSMClient:
    return CSMClient(rpc_urls=HOODI_RPCS, csm_address=HOODI_CSM_0X01)


@pytest.fixture(scope="session")
def hoodi_0x02_client() -> CSMClient:
    return CSMClient(rpc_urls=HOODI_RPCS, csm_address=HOODI_CSM_0X02)


@pytest.fixture(scope="session")
def mainnet_0x01_samples(mainnet_0x01_client: CSMClient) -> dict[str, Any]:
    """Dynamically discover real Mainnet 0x01 operators covering all on-chain states."""
    w3, contracts = mainnet_0x01_client._ensure_contracts()
    csm = contracts["csm"]
    acc = contracts["accounting"]
    block_number = int(w3.eth.block_number)
    total_ops = int(csm.functions.getNodeOperatorsCount().call(block_identifier=block_number))
    scan_n = min(100, total_ops)

    csm_addr = mainnet_0x01_client.csm_address
    acc_addr = mainnet_0x01_client.accounting_address

    calls: list[tuple[str, bytes]] = []
    for op_id in range(scan_n):
        calls.append((csm_addr, encode_contract_call(csm, "getNodeOperator", [op_id])))
        calls.append((acc_addr, encode_contract_call(acc, "getBondSummary", [op_id])))
        calls.append((acc_addr, encode_contract_call(acc, "getLockedBondInfo", [op_id])))

    mc_res = _multicall_chunked(w3, calls, chunk_size=120, block_identifier=block_number)

    op_healthy_id: int | None = None
    op_deficit_id: int | None = None
    op_locked_id: int | None = None
    op_extended_perms_id: int | None = None
    op_separate_mgr_rew_no_ext_id: int | None = None
    op_no_pending_manager_id: int | None = None

    for op_id in range(scan_n):
        ok_no, d_no = mc_res[op_id * 3]
        ok_bs, d_bs = mc_res[op_id * 3 + 1]
        ok_lk, d_lk = mc_res[op_id * 3 + 2]
        if not (ok_no and ok_bs and ok_lk and d_no and d_bs and d_lk):
            continue
        no = parse_node_operator_tuple(abi_decode(NODE_OPERATOR_ABI_TYPES, d_no))
        curr_wei, req_wei = (int(v) for v in abi_decode(["uint256", "uint256"], d_bs))
        locked_wei, _until = (int(v) for v in abi_decode(["uint128", "uint128"], d_lk))

        if op_healthy_id is None and curr_wei > req_wei and locked_wei == 0:
            op_healthy_id = op_id
        if op_deficit_id is None and curr_wei < req_wei:
            op_deficit_id = op_id
        if op_locked_id is None and locked_wei > 0:
            op_locked_id = op_id
        if op_extended_perms_id is None and no["extended_manager_permissions"]:
            op_extended_perms_id = op_id
        if (
            op_separate_mgr_rew_no_ext_id is None
            and not no["extended_manager_permissions"]
            and no["manager_address"].lower() != no["reward_address"].lower()
        ):
            op_separate_mgr_rew_no_ext_id = op_id
        if (
            op_no_pending_manager_id is None
            and no["proposed_manager_address"].lower() == ZERO_ADDRESS.lower()
        ):
            op_no_pending_manager_id = op_id

    assert op_healthy_id is not None, "Expected at least one healthy Mainnet 0x01 operator in 0..99"
    assert op_deficit_id is not None, "Expected at least one deficit Mainnet 0x01 operator in 0..99"
    assert op_locked_id is not None, "Expected at least one locked Mainnet 0x01 operator in 0..99"
    assert op_extended_perms_id is not None, "Expected an extendedManagerPermissions=True operator"
    assert op_separate_mgr_rew_no_ext_id is not None, (
        "Expected an operator with manager != reward and extendedManagerPermissions=False"
    )
    assert op_no_pending_manager_id is not None

    return {
        "op_healthy_id": op_healthy_id,
        "op_deficit_id": op_deficit_id,
        "op_locked_id": op_locked_id,
        "op_extended_perms_id": op_extended_perms_id,
        "op_separate_mgr_rew_no_ext_id": op_separate_mgr_rew_no_ext_id,
        "op_no_pending_manager_id": op_no_pending_manager_id,
        "op_healthy_health": mainnet_0x01_client.get_node_operator_health(op_healthy_id),
        "op_deficit_health": mainnet_0x01_client.get_node_operator_health(op_deficit_id),
        "op_healthy_rewards": mainnet_0x01_client.get_unclaimed_rewards_proof(op_healthy_id),
    }
