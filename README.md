# lido-csm-mcp

**Ask your AI agent to monitor Lido `0x01` & `0x02` CSM v3 validators, verify IPFS reward proofs, and prepare live-simulated Safe / Ledger transactions — with 100% zero private keys.**

[![CI](https://github.com/kannon007/lido-csm-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/kannon007/lido-csm-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/lido-csm-mcp?style=flat-square&color=00A3FF)](https://pypi.org/project/lido-csm-mcp/)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Lido CSM v3](https://img.shields.io/badge/Lido%20CSM%20v3-0x01%20%26%200x02-00A3FF?style=flat-square)
![Zero Custody](https://img.shields.io/badge/custody-zero%20private%20keys-2EA043?style=flat-square)
![Zero-Mock Tests](https://img.shields.io/badge/tests-127%20zero--mock%20live-2EA043?style=flat-square)
![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)

<p align="center">
  <img src="docs/assets/demo.gif" alt="lido-csm-mcp live Ethereum Mainnet demo" width="100%" />
</p>

---

## Why `lido-csm-mcp`?

Running Lido Community Staking Module validators across both **`0x01 CSM`** and **`0x02 CSM` (v3)** means watching bond deficits, locked bond penalties, unbonded keys queued for ejection, IPFS Merkle reward trees, and multisig / hardware-wallet execution. `lido-csm-mcp` turns that entire workflow into verifiable MCP tools and CLI commands:

| Operator Pain Point | How `lido-csm-mcp` Solves It |
| :--- | :--- |
| **Missed bond deficits, locks, or ejection alerts across `0x01` & `0x02`** | Single atomic Multicall3 snapshot reads the full **16-field CSM v3 `NodeOperator`** struct (including `usedPriorityQueue`), exact ETH wei `BondLockData.amount`, `isLockExpired`, `bondDebt`, and `unbondedKeysCountToEject`. |
| **Reward claiming pitfalls (stETH rebase dust, `wstETH` unit confusion, deficit absorption)** | Fetches the IPFS `standard-v1` tree over HTTPS-only gateways (20 MiB cap), verifies `tree[0] == FEE_DISTRIBUTOR.treeRoot()` + local OpenZeppelin double-keccak proofs, queries on-chain `getClaimableRewardsAndBondShares`, and defaults to rebase-safe `type(uint256).max`. |
| **Refusal to give AI agents private keys or blind-sign raw hex** | **Strict 2-part security boundary**: `--mode read-only` physically removes all write builders; `--mode full` simulates live via `eth_call` (with balance state override) and exports human-readable **Safe Transaction Builder v1.0 JSON** (with `contractMethod` + checksum) and **`cast send --ledger --chain`** commands. |

---

## Live Mainnet Verified Outputs

### 1. Live-Simulated Bond Top-Up (`lido-csm-mcp --cli prep-topup 34`)

```json
{
  "action": "bond_topup",
  "module": "0x01",
  "chain_id": 1,
  "node_operator_id": 34,
  "executable": true,
  "summary": {
    "current_bond_eth": 16.082665,
    "required_bond_eth": 16.297734,
    "excess_or_deficit_eth": -0.215068,
    "excess_or_deficit_wei": "-215068251255265372",
    "topup_eth": "0.215168",
    "topup_wei": "215168251255265372"
  },
  "simulation": {
    "ok": true,
    "state_override_used": true,
    "return_data": "0x"
  },
  "cast_ledger_command": "cast send --ledger --chain 1 0x4d72BFF1BeaC69925F8Bd12526a39BAAb069e5Da 0x5358fbda0000000000000000000000000000000000000000000000000000000000000022 --value 215168251255265372 --rpc-url \"$ETH_RPC_URL\""
}
```

### 2. Verified IPFS Merkle Proof + Full `UINT256_MAX` Claim (`lido-csm-mcp --cli prep-claim 0 --asset steth`)

```json
{
  "action": "claim_rewards",
  "module": "0x01",
  "chain_id": 1,
  "asset": "steth",
  "claim_mode": "full_max_uint256",
  "amount_unit": "steth",
  "requested_display": "all available (~0.545141 stETH)",
  "merkle_proof_meta": {
    "tree_cid": "QmQyUsazRXwCbT7sVY55enQMWcrCVx3UUbFzyRs8jr8un9",
    "proof_length": 9,
    "locally_verified": true
  },
  "simulation": {
    "ok": true,
    "return_data": "0x000000000000000000000000000000000000000000000000060bbf1e1226ffed"
  }
}
```

---

## 60-Second Setup

### 1. Install

```bash
pip install lido-csm-mcp
# or zero-install via uvx:
uvx lido-csm-mcp --mode read-only --cli summary --module 0x02
```

<details>
<summary>Or install from source</summary>

```bash
git clone https://github.com/kannon007/lido-csm-mcp.git
cd lido-csm-mcp
pip install -e .
```

</details>

### 2. Connect to Claude Desktop / Cursor / Codex

Start in **`--mode read-only`** for pure monitoring (recommended), or switch to **`--mode full`** to enable non-custodial Safe / Ledger transaction builders:

```json
{
  "mcpServers": {
    "lido-csm": {
      "command": "lido-csm-mcp",
      "args": ["--mode", "read-only"],
      "env": {
        "ETH_RPC_URL": "https://ethereum-rpc.publicnode.com"
      }
    }
  }
}
```

> Full client recipes for Claude Desktop, Cursor, Codex, `python -m`, and MCP Inspector: [docs/mcp-clients.md](docs/mcp-clients.md).

### 3. Or Run Directly via CLI

```bash
# Part 1 — Read-Only Diagnostics (Mainnet 0x01 & 0x02 CSM v3)
lido-csm-mcp --mode read-only --cli summary --module 0x02
lido-csm-mcp --mode read-only --cli queue-diag --module 0x02
lido-csm-mcp --mode read-only --cli operator 34
lido-csm-mcp --mode read-only --cli rewards 0
lido-csm-mcp --mode read-only --cli at-risk --start-id 0 --max-scan 100

# Part 2 — Non-Custodial Unsigned Transaction Preparation (Zero Private Keys)
lido-csm-mcp --mode full --cli prep-topup 34
lido-csm-mcp --mode full --cli prep-claim 0 --asset wsteth
lido-csm-mcp --mode full --cli prep-handover 5 --role reward --action change --proposed-address 0x...
```

> **Hoodi Testnet (`chain_id = 560048`)** is also natively supported via `ETH_RPC_URL=https://ethereum-hoodi-rpc.publicnode.com` and `--module 0x79CEf36D84743222f37765204Bec41E92a93E59d` (`0x01`) or `0xbb7dd81FAC80f3Effa10eA8b973c15AE65a4CAf9` (`0x02`). Dynamic `chainId` is propagated automatically to Safe JSON and `cast --chain`.

---

## Built Natively for CSM v3 & Security-First

- **Exact CSM v3 Contract Parity**: Auto-discovers `ACCOUNTING`, `FEE_DISTRIBUTOR`, `PARAMETERS_REGISTRY`, `EXIT_PENALTIES`, and `STETH` directly from Mainnet **`0x01 CSM`** (`0xdA7dE2ECdDfccC6c3AF10108Db212ACBBf9EA83F`) and **`0x02 CSM`** (`0x792Cd25e4aE3578375031FB55e048E163A804F7B`). Correctly handles the 16-field `NodeOperator` tuple (`usedPriorityQueue`), ETH-wei `BondLockData.amount`, `pendingSharesToSplit`, and `extendedManagerPermissions`.
- **Zero-Custody by Construction**: Enforced by an automated static audit in CI — never accepts private keys, mnemonics, or keystores and never broadcasts transactions.
- **Hard `--mode read-only` Lock**: Enforced across both MCP tool registration and CLI execution (`--mode read-only` or `LIDO_CSM_MODE=read-only`).
- **Exact `Decimal` / Integer `wei` Math**: Zero `float * 10**18` conversions anywhere in the codebase.
- **Resilient RPC & Hardened IPFS**: Automatic mid-session RPC failover on transport/429 errors (never retrying contract reverts), adaptive Multicall3 chunk halving, CIDv0/CIDv1 validation, HTTPS-only gateways (blocking cross-scheme redirects), 20 MiB response cap, and pre-cache root validation.

Deep dive: [SECURITY.md](SECURITY.md) · [docs/architecture.md](docs/architecture.md) · [docs/signing-workflow.md](docs/signing-workflow.md).

---

## Tools & CLI Reference

### Part 1 — Read-Only Diagnostics (Always Registered)

| MCP Tool | Parameters | CLI Command | Description |
| :--- | :--- | :--- | :--- |
| `get_csm_module_summary` | `module="0x01"` | `summary` | Live `0x01`/`0x02` CSM v3 metrics, auto-discovered contracts, validator counts, total bond, deposit queues, and `treeCid`. |
| `get_node_operator_health` | `node_operator_id`, `module="0x01"` | `operator <id>` | Atomic Multicall3 health report: 16-field `NodeOperator`, bond excess/deficit, claimable/locked bond, `bondDebt`, and `HEALTHY`/`WARNING`/`ACTION_REQUIRED` alerts. |
| `estimate_next_keys_bond` | `node_operator_id`, `additional_keys=1`, `module="0x01"` | `bond <id> [n]` | Exact ETH/stETH bond required to upload `N` additional validator keys on the operator's bond curve. |
| `find_node_operators_by_address` | `address`, `max_scan=700`, `start_id=0`, `module="0x01"` | `find <address>` | Paginated Multicall3 lookup of all Node Operator IDs linked to a manager, reward, or proposed address. |
| `scan_at_risk_operators` | `limit=20`, `max_scan=200`, `start_id=0`, `module="0x01"` | `at-risk` | Paginated Multicall3 risk scan surfacing `ACTION_REQUIRED` and `WARNING` operators with explicit failed-ID reporting. |
| `get_unclaimed_rewards_proof` | `node_operator_id`, `module="0x01"` | `rewards <id>` | Fetches & locally verifies the IPFS Merkle proof against on-chain `treeRoot()` and computes net claimable stETH/wstETH. |
| `diagnose_deposit_queue` | `module="0x02"`, `node_operator_id=None` | `queue-diag [id]` | Auto-discovers `LidoLocator`, `StakingRouter`, and `WithdrawalQueue` to explain why keys are waiting (buffered vs. unfinalized WQ ETH, module share limits, and optional operator queue state). |

### Part 2 — Non-Custodial Ops Builders (`--mode full` only)

| MCP Tool | Parameters | CLI Command | Description |
| :--- | :--- | :--- | :--- |
| `prepare_bond_topup_tx` | `node_operator_id`, `amount_eth=None`, `module="0x01"` | `prep-topup <id> [amount_eth]` | Computes exact deficit (+ 0.0001 ETH buffer) or uses explicit ETH, simulates `CSAccounting.depositETH` live, and outputs Safe v1.0 JSON + `cast send --ledger`. |
| `prepare_claim_rewards_tx` | `node_operator_id`, `amount=None`, `asset="steth"`, `module="0x01"` | `prep-claim <id> [amount] --asset <steth\|wsteth\|unsteth>` | Simulates `claimRewards{StETH,WstETH,UnstETH}` (`UINT256_MAX` rebase-safe full claim by default) with verified Merkle proof + Safe JSON + `cast send --ledger`. |
| `prepare_address_handover_tx` | `node_operator_id`, `role="manager"`, `action="confirm"`, `proposed_address=None`, `module="0x01"` | `prep-handover <id> [addr] --role <manager\|reward> --action <propose\|confirm\|reset\|change>` | Simulates `CSModule` manager/reward handover (`propose`, `confirm`, `reset`, and `extendedManagerPermissions` `change`) + Safe JSON + `cast send --ledger`. |

---

## Verification — 100% Zero-Mock Real Test Suite

All **127 tests** are **100% zero-mock** (enforced by an AST audit in `tests/test_security_and_mcp.py` that forbids `unittest.mock`, `MagicMock`, `patch`, and `monkeypatch.setattr`):

- **Live Ethereum Mainnet (`0x01` & `0x02`) + Hoodi Testnet (`chain_id = 560048`)** read-only integration & `eth_call` simulations
- **Live IPFS** Merkle tree fetch + local double-keccak + on-chain `treeRoot()` verification
- **Real local TCP HTTP servers** for HTTP 429 RPC mid-session failover, 20 MiB oversized IPFS rejection, cache-poisoning prevention, and HTTP 302 redirect blocking
- **Real subprocess E2E tests** for CLI commands, `--mode read-only` blocking, and MCP stdio JSON-RPC framing (`initialize` → `tools/list` → live `tools/call`)

```bash
pip install -e ".[dev]"
ruff check .
ruff format --check .
pytest -v

# Optional air-gapped subset (skip live RPC/IPFS tests)
pytest -m "not live" -v
```

---

## Roadmap

- **`v0.3` (Shipped)**: Dual-module (`0x01` & `0x02`) CSM v3 diagnostics, IPFS Merkle proof verification, non-custodial Safe v1.0 & Ledger builders, Hoodi testnet support, and 123 zero-mock real tests.
- **`v0.4` (Next)**: PyPI release for zero-install `uvx lido-csm-mcp`, CSM v3 **Strikes / Exit Penalties / Performance Oracle** diagnostics, and batch multi-operator Safe top-up bundles.
- **`v0.5`**: Turnkey guides & scheduled read-only alert recipes for **DappNode**, **Eth-Docker**, and **Stereum** home stakers.

## Documentation & License

- [SECURITY.md](SECURITY.md) — Threat model, Safe/Ledger verification checklist, vulnerability disclosure.
- [docs/architecture.md](docs/architecture.md) — 2-part modular architecture & RPC/IPFS resilience design.
- [docs/mcp-clients.md](docs/mcp-clients.md) — Claude Desktop, Cursor, Codex, and MCP Inspector configs.
- [docs/signing-workflow.md](docs/signing-workflow.md) — Safe Transaction Builder & Ledger signing walkthrough.
- [AGENTS.md](AGENTS.md) — Open-source contributor & AI agent invariants.

MIT License — see [LICENSE](LICENSE).
