# lido-csm-mcp

**Check Lido CSM v3 bond health, deposit queues and rewards from a terminal or MCP client.** Read-only mode is the default. Opt in to prepare unsigned transactions for Safe or Ledger. You keep the keys and decide whether to sign.

[![CI](https://github.com/kannon007/lido-csm-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/kannon007/lido-csm-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/lido-csm-mcp?style=flat-square&color=00A3FF)](https://pypi.org/project/lido-csm-mcp/)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Lido CSM v3](https://img.shields.io/badge/Lido%20CSM%20v3-0x01%20%26%200x02-00A3FF?style=flat-square)
![Zero Custody](https://img.shields.io/badge/custody-zero%20private%20keys-2EA043?style=flat-square)
![Zero-Mock Tests](https://img.shields.io/badge/tests-local%20%2B%20live-2EA043?style=flat-square)
![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)

## Why are my 0x02 deposits waiting?

Try this read-only Mainnet check with [uv](https://docs.astral.sh/uv/). It uses a public RPC by default. No wallet, AI client or private key is required.

```bash
uvx lido-csm-mcp@0.4.2 --mode read-only --cli queue-diag --module 0x02
```

Check `chain_id` and `block_number` first. On Mainnet at block **26646878**, the command returned `BLOCKED_OR_WAITING` with two independent observations.

| `diagnosis.codes` | What the operator could verify at that block |
| --- | --- |
| `WITHDRAWAL_QUEUE_ABSORBING_BUFFER` | Unfinalized withdrawals exceeded buffered ETH. Depositable ETH was zero. |
| `TOP_UP_QUEUE_FULL` | The 0x02 top-up queue was at capacity (32/32). |

Read `diagnosis.reasons` for current figures. The module check alone cannot assess your bond or predict when your validator will receive funds. To include your operator, replace `0` below with your public **Node Operator ID** in that module.

```bash
uvx lido-csm-mcp@0.4.2 --mode read-only --cli queue-diag 0 --module 0x02
uvx lido-csm-mcp --mode read-only --cli operator 0 --module 0x02
```

### What changed in 0.4.2?

Run `uvx lido-csm-mcp@0.4.2 --version` to check the release. For an existing pip installation, run `python -m pip install --upgrade lido-csm-mcp`.

| Operator question | Where to look in 0.4.2 |
| --- | --- |
| Is there something I can fix while my keys wait? | `queue-diag` groups constraints by protocol, module and operator. Check `operator_assessment` and `next_steps`. Initial deposits and subsequent top-ups are assessed separately. |
| Is my bond short, locked or affected by debt? | `operator` explains the balance in `bond_assessment`. An unknown result means a check was incomplete. |
| Who can claim and where does the payout go? | Compare `claim_permissions.eligible_callers` with `claim_permissions.recipient`. A configured custom claimer can initiate a claim. Proceeds still go to the Rewards address. |

[Operator FAQ](docs/operator-faq.md) · [Find my operator ID](docs/operator-faq.md#how-do-i-find-my-operator-id) · [Hoodi setup](docs/operator-faq.md#how-do-i-check-hoodi) · [Tested scenarios](#tested-scenarios) · [Upgrade notes](CHANGELOG.md)

## Verify an unsigned claim from this checkout

Without an amount, 0.4.2 returns a preview. Set `LIDO_CSM_SENDER` to the public sending account or Safe address to check that caller. An unconfigured role simulation cannot verify wallet funding. The explicit `--claim-all` example below simulates claiming all available funds including excess bond without signing or broadcasting. Replace `0` in both places with an operator that has a claimable balance.

```bash
lido-csm-mcp --version
lido-csm-mcp --mode full --module 0x02 --allowed-operators 0 --cli prep-claim 0 --asset steth --claim-all
```

Compare these fields in **one response**. A separate request can observe a later block.

| What to check | Expected relationship |
| --- | --- |
| Network | `ledger_verification.chain_id`, `unsigned_tx.chain_id`, Safe `chainId` (a string) and the cast `--chain` agree with your intended network. |
| Operation | The Ledger summary shows the operator ID, target and value. Its selector is the first four bytes of `unsigned_tx.data`. |
| Reward report | `merkle_proof_meta.block_number` equals `target_verification.block_number`. For a nonempty proof, both `root_verified_onchain` and `locally_verified` must be true. |
| Simulation | For claims, require `simulation.block_identifier` to equal the verified block number. Check `executable`, `simulation.ok` and warnings. |

See the [signing workflow](docs/signing-workflow.md) for bond-only claims and cases with no unsigned payload.

---

## Setup

### 1. Install

This checkout uses Python 3.10+, Web3.py 7.x and the MCP Python SDK 1.30 or later. The CLI and the MCP initialization response report the running package version.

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

### 2. Connect an MCP client (optional)

Start with `--mode read-only` for the seven inspection tools. Operator IDs are local to a network and module. Supply the module explicitly or configure `LIDO_CSM_ADDRESS` for MCP operator requests. See [Codex, Claude Desktop and Cursor setup](docs/mcp-clients.md) for configuration, approvals and operator scopes.

### 3. Run read-only commands

The following Mainnet examples use operator ID `0` in `0x01`. Substitute your own module and operator ID together.

```bash
lido-csm-mcp --mode read-only --cli summary --module 0x01
lido-csm-mcp --mode read-only --cli operator 0 --module 0x01
lido-csm-mcp --mode read-only --cli rewards 0 --module 0x01
lido-csm-mcp --mode read-only --cli at-risk --start-id 0 --max-scan 100 --module 0x01
```

For opt-in transaction preparation, see the [signing workflow](docs/signing-workflow.md).

> **Hoodi Testnet (`chain_id = 560048`)** is natively supported via `ETH_RPC_URL=https://ethereum-hoodi-rpc.publicnode.com` and `--module 0x79CEf36D84743222f37765204Bec41E92a93E59d` (`0x01`) or `0xbb7dd81FAC80f3Effa10eA8b973c15AE65a4CAf9` (`0x02`), with Hoodi's official `LidoLocator` hard-pinned. Setting `ETH_RPC_URL` never silently falls back to Mainnet RPCs.

---

## Tools & CLI Reference

### Part 1 — Read-Only Diagnostics (Always Registered)

| MCP Tool | Parameters | CLI Command | Description |
| :--- | :--- | :--- | :--- |
| `get_csm_module_summary` | `module=None` | `summary` | Live `0x01`/`0x02` CSM v3 metrics, contracts, validator counts, bond, deposit queues (including Priority 5), top-up queue, and `treeCid`. |
| `get_node_operator_health` | `node_operator_id`, `module=None` | `operator <id>` | Reports operator health, keys and addresses. `bond_assessment` explains the balance, locks and debt. `account_roles` identifies the owner and pending address changes. |
| `estimate_next_keys_bond` | `node_operator_id`, `additional_keys=1`, `module=None` | `bond <id> [n]` | Exact ETH/stETH bond required to upload `N` additional validator keys on the operator's bond curve. |
| `find_node_operators_by_address` | `address`, `max_scan=700`, `start_id=0`, `module=None` | `find <address>` | Paginated Multicall3 lookup of all Node Operator IDs linked to a manager, reward, or proposed address. |
| `scan_at_risk_operators` | `limit=20`, `max_scan=200`, `start_id=0`, `module=None` | `at-risk` | Paginated Multicall3 risk scan surfacing `ACTION_REQUIRED` and `WARNING` operators (including `bondDebt`) with explicit failed-ID reporting. |
| `get_unclaimed_rewards_proof` | `node_operator_id`, `module=None` | `rewards <id>` | Fetches & full-tree verifies the IPFS Merkle proof against on-chain `treeRoot()` and computes net claimable stETH/wstETH after `FeeSplits`. |
| `diagnose_deposit_queue` | `module=None`, `node_operator_id=None` | `queue-diag [id]` | Groups constraints by protocol, module and optional operator ID. Reports next checks and the limits of on-chain evidence. |

### Part 2 — Non-Custodial Ops Builders (`--mode full` only)

| MCP Tool | Parameters | CLI Command | Description |
| :--- | :--- | :--- | :--- |
| `prepare_bond_topup_tx` | `node_operator_id`, `expected_chain_id`, `amount_eth: str \| None = None`, `module=None` | `prep-topup <id> [amount_eth]` | Verifies target via pinned `LidoLocator`, uses explicit ETH (CLI can also cover the deficit plus 0.0001 ETH), simulates `depositETH` live, and outputs Safe v1.0 JSON + `ledger_verification`. |
| `prepare_claim_rewards_tx` | `node_operator_id`, `expected_chain_id`, `amount=None`, `claim_all=False`, `asset="steth"`, `module=None` | `prep-claim <id> [amount or --claim-all] --asset <steth\|wsteth\|unsteth>` | Simulates `claimRewards{StETH,WstETH,UnstETH}` (`UINT256_MAX` only on explicit full claims) with verified Merkle proof, `FeeSplits`, custom claimers + Safe JSON + `ledger_verification`. |
| `prepare_address_handover_tx` | `node_operator_id`, `expected_chain_id`, `role="manager"`, `action="confirm"\|"reset"`, `module=None` *(CLI-only for `propose`/`change`)* | `prep-handover <id> [addr] --role <manager\|reward> --action <propose\|confirm\|reset\|change>` | Simulates `CSModule` handover with `NOAddresses` pre-checks + Safe JSON + `ledger_verification`. MCP physically omits `proposed_address` to prevent prompt injection. |

---

## Tested scenarios

On 2026-12-17, the **0.4.2 development checkout before final cleanup** passed 212 pytest cases on Python 3.13 with no skips. Of these, 32 carried the `live` marker. Ruff checks, formatting and mypy also passed. A separate **Codex CLI 0.178.0** run exercised all ten MCP tools across 22 Hoodi scenarios using an installed wheel in fresh working directories.

| Test environment | What was checked | Observed result |
| --- | --- | --- |
| [Live RPC and IPFS](tests/test_live_client.py) | Mainnet and Hoodi reads across modules `0x01` and `0x02`, operator and module data, rewards proofs | Checked tree integrity against the on-chain root and read bond and reward data. Coverage varies by module. |
| [Transaction builders](tests/test_live_ops_builder.py) | Mainnet `0x01` top-ups, claims and address handovers, Hoodi top-up | Checked unsigned output and contract simulation, including chain and target checks. |
| Hoodi `0x02` via Codex | Health, queue diagnosis, proof and address lookup, three-key bond estimate, risk scan | Scanned ten operators without read failures. The top-up queue was enabled on `0x02` and disabled on `0x01`. |
| Hoodi `0x02` independent replay | ETH top-up, capped and full stETH claims, custom claimer, wstETH and unstETH | Six simulations matched the expected callers, destinations and state changes. The unstETH case created a simulated withdrawal request. |
| Hoodi safeguards | Missing amount or claim intent, sender mismatch, scope limits, excessive amount, tiny withdrawal, absent manager proposal, read-only mode | No executable export in these cases. A separate role-only simulation warned that it could not verify wallet funding. |
| [Local processes](tests/test_security_and_mcp.py) and [HTTP tests](tests/test_v0_4_0_security_hardening.py) | CLI exits, MCP stdio and tool availability, RPC failover, invalid trees, redirects and oversized responses | Checked failure handling with subprocesses and local HTTP servers. |

**CLI answer review.** In H5 the server correctly rejected the sender, but the CLI answer incorrectly limited claims to the manager and rewards address. H11 verified that a configured custom rewards claimer could also initiate a claim. Check `claim_permissions.eligible_callers` in the health response.

**Execution boundary.** No signing or broadcasting took place. Public operator samples do not establish wallet ownership. Safe import and execution, hardware signing, operator registration, validator activation and duties, transaction receipts and final withdrawal settlement remain unverified.

See the [0.4.2 scenario log](docs/verification-0.4.2.md) for the wheel digest, block numbers and case outcomes. To run the source suite locally, use the following commands.

```bash
python -m pip install -e ".[dev]"
ruff check .
ruff format --check .
mypy src
pytest -v

# Count live integration cases separately, then run the local subset
pytest --collect-only -q -m live
pytest -m "not live" -v
```

---

## Documentation & License

- [Operator FAQ](docs/operator-faq.md) — Queue delays, bond balances, account roles and monitoring limits.
- [SECURITY.md](SECURITY.md) — Threat model, Safe/Ledger verification checklist, vulnerability disclosure.
- [docs/v0.4.0-security-hardening.md](docs/v0.4.0-security-hardening.md) — Detailed v0.4.0 architectural hardening & audit remediation notes.
- [docs/architecture.md](docs/architecture.md) — 2-part modular architecture & RPC/IPFS resilience design.
- [docs/mcp-clients.md](docs/mcp-clients.md) — Claude Desktop, Cursor, Codex, and MCP Inspector configs.
- [docs/signing-workflow.md](docs/signing-workflow.md) — Safe Transaction Builder & Ledger signing walkthrough.
- [AGENTS.md](AGENTS.md) — Open-source contributor & AI agent invariants.

MIT License — see [LICENSE](LICENSE).
