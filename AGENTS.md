# AGENTS.md — Contributor & AI Agent Guide

`lido-csm-mcp` is an open-source, non-custodial MCP server and CLI for Lido Community Staking Module (`0x01` & `0x02` CSM v3).

## Repository Layout

- `src/lido_csm_mcp/abi.py` — Mainnet CSM v3 addresses (`0x01`, `0x02`), minimal read/write ABIs, 16-field `NodeOperator` decoder, and exact `Decimal`/integer `wei` helpers.
- `src/lido_csm_mcp/client.py` — Thread-safe `CSMClient` with on-chain contract auto-discovery, RPC failover, atomic Multicall3 diagnostics, adaptive chunk halving, and operator health classification.
- `src/lido_csm_mcp/merkle.py` — Bounded HTTPS-only IPFS fetcher and OpenZeppelin `standard-v1` double-keccak Merkle proof verifier.
- `src/lido_csm_mcp/ops_builder.py` — Part 2 `CSMOpsBuilder` for `eth_call`-simulated unsigned transactions, Safe Transaction Builder v1.0 JSON (with deterministic checksum), and `cast send --ledger` commands.
- `src/lido_csm_mcp/portfolio.py` — Multi-module (`0x01`/`0x02`) read-only operator portfolio aggregator (`MAX_PORTFOLIO_OPERATORS = 20`), exact non-offsetting wei/shares accounting, partial-failure transparency, and zero-dependency Markdown/text health brief renderer.
- `src/lido_csm_mcp/server.py` — MCP server factory, `--mode` gating, `stderr`-only logging setup, and bounded `CSMClient` cache.
- `src/lido_csm_mcp/cli.py` & `__main__.py` — Console script (`lido-csm-mcp`) and `python -m lido_csm_mcp` entrypoint for stdio MCP and `--cli` one-shot JSON commands.
- `tests/` — 100% zero-mock test suite: live Ethereum Mainnet (`0x01`/`0x02`) & Hoodi Testnet (`0x01`/`0x02`) read-only integration tests, real local TCP HTTP fault-injection servers, real subprocess CLI/MCP stdio E2E tests, and pure deterministic logic/crypto tests.
- `docs/` — Architecture, MCP client configs, and non-custodial signing workflow guides.

## Non-Negotiable Engineering & Security Invariants

1. **Zero Custody**: Never accept private keys, mnemonics, keystores, or signing credentials, and never broadcast transactions. Part 2 tools only output simulated unsigned calldata, Safe Transaction Builder JSON, and `cast send --ledger` commands.
2. **Hard Read-Only Lock**: `--mode read-only` (or `LIDO_CSM_MODE=read-only`) must prevent registration of all Part 2 MCP tools (`prepare_bond_topup_tx`, `prepare_claim_rewards_tx`, `prepare_address_handover_tx`) and reject Part 2 `--cli` commands (`prep-topup`, `prep-claim`, `prep-handover`) before any execution.
3. **MCP Stdio Stdout Purity**: Library and MCP server code must never print non-JSON-RPC output to `sys.stdout`. Route all logs and Python warnings exclusively to `sys.stderr` via `configure_stderr_logging()` and `_stderr_showwarning()`.
4. **Exact `Decimal` / Integer `wei` Arithmetic**: Never convert ETH to wei with `float * 10**18`. Use `eth_to_wei()`, `wei_to_eth_decimal()`, and `wei_to_eth_str()` in `abi.py`. Note that `BondLockData.amount` is denominated in ETH wei (not stETH shares).
5. **ABI & Merkle Integrity**: Maintain full compatibility with the CSM v3 16-field `NodeOperator` tuple across both `0x01` and `0x02` modules. Always validate IPFS CIDs, enforce HTTPS-only gateways (or loopback `http://`) across redirects with the 20 MiB response cap, verify `tree[0] == FEE_DISTRIBUTOR.treeRoot()`, and run local OpenZeppelin double-keccak proof verification before trusting any reward claim payload.
6. **Zero-Mock Real Testing**: Never use `unittest.mock`, `MagicMock`, `AsyncMock`, `patch`, or `monkeypatch.setattr` in `tests/` (enforced by AST audit in `tests/test_security_and_mcp.py`). Test RPC/IPFS resilience using real local TCP HTTP servers and test on-chain behavior directly against live Ethereum Mainnet / Hoodi Testnet read-only RPCs.

## Local Verification Commands

Run before every pull request (runs full zero-mock suite including live Mainnet & Hoodi read-only tests):

```bash
ruff check .
ruff format --check .
mypy src
pytest -v
```

To run only local deterministic / loopback-HTTP tests in an air-gapped environment:

```bash
pytest -m "not live" -v
```

## Hygiene Rules

- Never commit secrets, API keys with private credentials, or personal local machine paths.
- Keep `pyproject.toml`, `README.md`, `SECURITY.md`, and `docs/` synchronized whenever CLI flags, MCP tool signatures, or contract addresses change.
