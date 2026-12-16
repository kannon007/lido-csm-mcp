# lido-csm-mcp

**Ask your AI agent to monitor Lido `0x01` & `0x02` CSM v3 validators, verify IPFS reward proofs, and prepare LidoLocator-pinned, live-simulated Safe / Ledger transactions — with 100% zero private keys.**

[![CI](https://github.com/kannon007/lido-csm-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/kannon007/lido-csm-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/lido-csm-mcp?style=flat-square&color=00A3FF)](https://pypi.org/project/lido-csm-mcp/)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Lido CSM v3](https://img.shields.io/badge/Lido%20CSM%20v3-0x01%20%26%200x02-00A3FF?style=flat-square)
![Zero Custody](https://img.shields.io/badge/custody-zero%20private%20keys-2EA043?style=flat-square)
![Zero-Mock Tests](https://img.shields.io/badge/tests-150%20zero--mock%20live-2EA043?style=flat-square)
![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)

<p align="center">
  <img src="docs/assets/demo.gif" alt="lido-csm-mcp live Ethereum Mainnet demo" width="100%" />
</p>

---

## Why `lido-csm-mcp`?

Running Lido Community Staking Module validators across both **`0x01 CSM`** and **`0x02 CSM` (v3)** means watching bond deficits, locked bond penalties, unbonded keys queued for ejection, `StakingRouter` v4 share limits, `0x02` top-up queues, `FeeSplits`, IPFS Merkle reward trees, and multisig / hardware-wallet execution. `lido-csm-mcp` turns that entire workflow into verifiable MCP tools and CLI commands:

| Operator Pain Point | How `lido-csm-mcp` Solves It |
| :--- | :--- |
| **Missed bond deficits, locks, or queue bottlenecks across `0x01` & `0x02`** | Single atomic Multicall3 snapshot reads the full **16-field CSM v3 `NodeOperator`** struct, ETH-wei `BondLockData`, `isLockExpired`, `bondDebt`, `ParametersRegistry.QUEUE_LOWEST_PRIORITY()` (including Priority 5), `0x02` `getTopUpQueue()`, and `StakingRouter` v4 32-ETH stake-equivalent module shares. |
| **Reward claiming pitfalls (forged IPFS trees, `FeeSplits`, stETH rebase dust, `wstETH` units)** | Fetches the IPFS `standard-v1` tree over HTTPS-only gateways (20 MiB cap, SSRF-hardened redirects), verifies **full-tree Merkle integrity** against on-chain `treeRoot()` before caching, computes exact `FeeSplits` deductions via `hasSplits`/`getFeeSplitTransfers`, and defaults to rebase-safe `type(uint256).max`. |
| **Refusal to give AI agents private keys or risk prompt-injected addresses** | **Fail-closed default (`--mode read-only`)** physically omits all tx builders. `--mode full` pins every target `to` against official **`LidoLocator -> StakingRouter`**, restricts new handover addresses (`propose`/`change`) to **CLI-only**, supports `LIDO_CSM_OPERATOR_IDS` allowlists, and exports **Safe TX Builder v1.0 JSON** (exact `checksum.ts` parity + `"data": null` decoded view) + **`cast send --ledger`** + 4-char grouped `ledger_verification`. |

---

## Live Mainnet Verified Outputs (`v0.4.0`)

### 1. LidoLocator-Pinned, Live-Simulated Bond Top-Up (`lido-csm-mcp --mode full --cli prep-topup 34`)

```json
{
  "action": "bond_topup",
  "module": "0x01",
  "chain_id": 1,
  "node_operator_id": 34,
  "executable": true,
  "target_verification": {
    "chain_id": 1,
    "lido_locator": "0xC1d0b3DE6792Bf6b4b37EccdcC24e45978Cfd2Eb",
    "staking_module_id": 3,
    "csm_address": "0xdA7dE2ECdDfccC6c3AF10108Db212ACBBf9EA83F",
    "accounting_address": "0x4d72BFF1BeaC69925F8Bd12526a39BAAb069e5Da"
  },
  "ledger_verification": {
    "to_grouped": "0x 4d72 BFF1 BeaC 6992 5F8B d125 26a3 9BAA b069 e5Da",
    "selector": "0x5358fbda",
    "function": "depositETH(uint256)"
  },
  "simulation": {
    "ok": true,
    "state_override_used": true,
    "return_data": "0x"
  },
  "cast_ledger_command": "cast send --ledger --chain 1 --value 215168251255265372wei 0x4d72BFF1BeaC69925F8Bd12526a39BAAb069e5Da \"depositETH(uint256)\" 34"
}
```

### 2. Full-Tree Verified IPFS Proof + `UINT256_MAX` Claim (`lido-csm-mcp --mode full --cli prep-claim 0 --asset steth`)

```json
{
  "action": "claim_rewards",
  "module": "0x01",
  "chain_id": 1,
  "asset": "steth",
  "claim_mode": "full_max_uint256",
  "executable": true,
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
uvx lido-csm-mcp --cli summary --module 0x02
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

Default mode is **fail-closed `read-only`** (7 inspection tools only). Explicitly pass `--mode full` (and optionally `LIDO_CSM_OPERATOR_IDS`) to enable Part 2 unsigned transaction builders:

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

> Full client recipes (including `LIDO_CSM_OPERATOR_IDS`, `LIDO_CSM_ADDRESS`, and MCP Inspector): [docs/mcp-clients.md](docs/mcp-clients.md).

### 3. Or Run Directly via CLI

```bash
# Part 1 — Read-Only Diagnostics (default fail-closed mode)
lido-csm-mcp --cli summary --module 0x02
lido-csm-mcp --cli queue-diag --module 0x02
lido-csm-mcp --cli operator 34
lido-csm-mcp --cli rewards 0
lido-csm-mcp --cli at-risk --start-id 0 --max-scan 100

# Part 2 — Non-Custodial Unsigned Transaction Preparation (requires --mode full)
lido-csm-mcp --mode full --allowed-operators 0,34 --cli prep-topup 34
lido-csm-mcp --mode full --allowed-operators 0,34 --cli prep-claim 0 --asset wsteth

# Introducing new handover addresses (propose/change) is CLI-only (blocked in MCP):
lido-csm-mcp --mode full --cli prep-handover 5 --role reward --action propose --proposed-address 0x...
```

> **Hoodi Testnet (`chain_id = 560048`)** is natively supported via `ETH_RPC_URL=https://ethereum-hoodi-rpc.publicnode.com` and `--module 0x79CEf36D84743222f37765204Bec41E92a93E59d` (`0x01`) or `0xbb7dd81FAC80f3Effa10eA8b973c15AE65a4CAf9` (`0x02`), with Hoodi's official `LidoLocator` hard-pinned. Setting `ETH_RPC_URL` never silently falls back to Mainnet RPCs.

---

## Security & Protocol Hardening (`v0.4.0`)

- **Hard-Pinned `LidoLocator` Target Verification**: Every Part 2 builder verifies `LidoLocator -> StakingRouter -> CSModule / ACCOUNTING()` at a single pinned block before encoding any transaction.
- **Prompt-Injection Defenses**: Default mode is fail-closed `read-only`; MCP `prepare_address_handover_tx` physically omits `proposed_address` (`propose`/`change` are CLI-only); `LIDO_CSM_OPERATOR_IDS` constrains Part 2 to operator-owned IDs; `ETH_RPC_URL` secrets are redacted from outputs and logs; external strings are sanitized.
- **Exact CSM v3 & StakingRouter v4 Parity**: Uses 15-field `StakingRouter` v4 ABI with `getTotalModuleStake()` 32-ETH stake equivalents, `ParametersRegistry.QUEUE_LOWEST_PRIORITY()` (covering Priority 5), `getTopUpQueue()` (`TOP_UP_QUEUE_FULL`), `FeeSplits` (`hasSplits`/`getFeeSplitTransfers`), `getCustomRewardsClaimer`, and `NOAddresses` pre-checks.
- **Safe & Ledger Clear-Signing Parity**: Exact Safe `checksum.ts` (`serializeJSONObject`) implementation, `"data": null` decoded Safe batches with ABI re-encoding cross-verification, cross-platform `cast send --ledger` (Linux/macOS/Windows PowerShell), and 4-char grouped `ledger_verification`.
- **Full-Tree Merkle Integrity & Zero-Custody Audits**: Validates every internal node and leaf before caching IPFS trees; CI enforces recursive AST zero-custody and zero-mock audits.

Deep dive: [SECURITY.md](SECURITY.md) · [docs/v0.4.0-security-hardening.md](docs/v0.4.0-security-hardening.md) · [docs/architecture.md](docs/architecture.md) · [docs/signing-workflow.md](docs/signing-workflow.md).

---

## Tools & CLI Reference

### Part 1 — Read-Only Diagnostics (Always Registered)

| MCP Tool | Parameters | CLI Command | Description |
| :--- | :--- | :--- | :--- |
| `get_csm_module_summary` | `module=None` | `summary` | Live `0x01`/`0x02` CSM v3 metrics, contracts, validator counts, bond, deposit queues (including Priority 5), top-up queue, and `treeCid`. |
| `get_node_operator_health` | `node_operator_id`, `module=None` | `operator <id>` | Atomic Multicall3 health report: 16-field `NodeOperator`, bond excess/deficit, claimable/locked bond, `bondDebt`, and `HEALTHY`/`WARNING`/`ACTION_REQUIRED` alerts. |
| `estimate_next_keys_bond` | `node_operator_id`, `additional_keys=1`, `module=None` | `bond <id> [n]` | Exact ETH/stETH bond required to upload `N` additional validator keys on the operator's bond curve. |
| `find_node_operators_by_address` | `address`, `max_scan=700`, `start_id=0`, `module=None` | `find <address>` | Paginated Multicall3 lookup of all Node Operator IDs linked to a manager, reward, or proposed address. |
| `scan_at_risk_operators` | `limit=20`, `max_scan=200`, `start_id=0`, `module=None` | `at-risk` | Paginated Multicall3 risk scan surfacing `ACTION_REQUIRED` and `WARNING` operators (including `bondDebt`) with explicit failed-ID reporting. |
| `get_unclaimed_rewards_proof` | `node_operator_id`, `module=None` | `rewards <id>` | Fetches & full-tree verifies the IPFS Merkle proof against on-chain `treeRoot()` and computes net claimable stETH/wstETH after `FeeSplits`. |
| `diagnose_deposit_queue` | `module=None`, `node_operator_id=None` | `queue-diag [id]` | Checks Lido buffered vs. unfinalized WQ ETH, `StakingRouter` v4 32-ETH stake-equivalent module shares/caps, `0x02` top-up queue capacity, and operator queue state. |

### Part 2 — Non-Custodial Ops Builders (`--mode full` only)

| MCP Tool | Parameters | CLI Command | Description |
| :--- | :--- | :--- | :--- |
| `prepare_bond_topup_tx` | `node_operator_id`, `amount_eth: str \| None = None`, `module=None` | `prep-topup <id> [amount_eth]` | Verifies target via pinned `LidoLocator`, computes exact deficit (+ 0.0001 ETH buffer) or uses explicit ETH, simulates `depositETH` live, and outputs Safe v1.0 JSON + `cast send --ledger` + `ledger_verification`. |
| `prepare_claim_rewards_tx` | `node_operator_id`, `amount: str \| None = None`, `asset="steth"`, `module=None` | `prep-claim <id> [amount] --asset <steth\|wsteth\|unsteth>` | Simulates `claimRewards{StETH,WstETH,UnstETH}` (`UINT256_MAX` default) with verified Merkle proof, `FeeSplits`, custom claimers + Safe JSON + `cast send --ledger` + `ledger_verification`. |
| `prepare_address_handover_tx` | `node_operator_id`, `role="manager"`, `action="confirm"\|"reset"`, `module=None` *(CLI-only for `propose`/`change`)* | `prep-handover <id> [addr] --role <manager\|reward> --action <propose\|confirm\|reset\|change>` | Simulates `CSModule` handover with `NOAddresses` pre-checks + Safe JSON + `cast send --ledger` + `ledger_verification`. MCP physically omits `proposed_address` to prevent prompt injection. |

---

## Verification — 100% Zero-Mock Real Test Suite

Every test is **100% zero-mock** (enforced by a recursive AST audit in `tests/test_security_and_mcp.py` forbidding `unittest.mock`, `Mock`, `MagicMock`, `patch`, `mocker`, and `monkeypatch.setattr`):

- **Live Ethereum Mainnet (`0x01` & `0x02`) + Hoodi Testnet (`chain_id = 560048`)** read-only integration, `LidoLocator` target-pinning rejection, `StakingRouter` v4 shares, `FeeSplits`, and `eth_call` simulations
- **Live IPFS** Merkle tree fetch + full-tree double-keccak + on-chain `treeRoot()` verification
- **Real local TCP HTTP servers** for HTTP 429 RPC mid-session failover, forged non-membership Merkle rejection, 20 MiB oversized IPFS & 302 body OOM prevention, and SSRF redirect blocking
- **Real subprocess E2E tests** for fail-closed CLI defaults, `--mode full`, `--allowed-operators`, excess-arg rejection, non-zero exit on non-executable TX, and MCP stdio JSON-RPC framing

```bash
pip install -e ".[dev]"
ruff check .
ruff format --check .
mypy src
pytest -v

# Optional air-gapped subset (skip live RPC/IPFS tests)
pytest -m "not live" -v
```

---

## Roadmap

- **`v0.3` (Shipped)**: Dual-module (`0x01` & `0x02`) CSM v3 diagnostics, PyPI release, deposit queue diagnostics, Hoodi testnet support.
- **`v0.4` (Shipped)**: Comprehensive security & protocol hardening — `LidoLocator` target pinning, CLI-only handover address changes, fail-closed `read-only` default, `LIDO_CSM_OPERATOR_IDS` allowlist, exact Safe `checksum.ts` parity, full-tree Merkle verification, `StakingRouter` v4 & `FeeSplits` parity, and grouped `ledger_verification`.
- **`v0.5` (Next)**: CSM v3 **Strikes / Exit Penalties / Performance Oracle** diagnostics, batch multi-operator Safe top-up bundles, and turnkey read-only alert recipes for **DappNode**, **Eth-Docker**, and **Stereum**.

## Documentation & License

- [SECURITY.md](SECURITY.md) — Threat model, Safe/Ledger verification checklist, vulnerability disclosure.
- [docs/v0.4.0-security-hardening.md](docs/v0.4.0-security-hardening.md) — Detailed v0.4.0 architectural hardening & audit remediation notes.
- [docs/architecture.md](docs/architecture.md) — 2-part modular architecture & RPC/IPFS resilience design.
- [docs/mcp-clients.md](docs/mcp-clients.md) — Claude Desktop, Cursor, Codex, and MCP Inspector configs.
- [docs/signing-workflow.md](docs/signing-workflow.md) — Safe Transaction Builder & Ledger signing walkthrough.
- [AGENTS.md](AGENTS.md) — Open-source contributor & AI agent invariants.

MIT License — see [LICENSE](LICENSE).
