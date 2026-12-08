# Architecture

`lido-csm-mcp` is a 2-part, non-custodial MCP server and CLI for Lido Community Staking Module (`0x01` and `0x02` CSM v3).

## 2-Part Modular Architecture

```text
+-------------------------------------------------------------------+
|  MCP Client (Claude / Cursor / Codex)   or   CLI (--cli <cmd>)    |
+-------------------------------------------------------------------+
                 |  JSON-RPC over stdio (stdout pure; logs -> stderr)
                 v
+-------------------------------------------------------------------+
|  cli.py / server.py                                               |
|  - Mode Gate: --mode read-only | full  (LIDO_CSM_MODE)            |
|  - Bounded Thread-Safe CSMClient LRU Cache (max 16 entries)       |
+-------------------------------------------------------------------+
          |                                       |
          | Part 1 (Always Registered)            | Part 2 (--mode full only)
          v                                       v
+------------------------------------+  +------------------------------------+
|  client.py + merkle.py             |  |  ops_builder.py                    |
|  6 Read-Only Inspection Tools      |  |  3 Unsigned Transaction Builders   |
|  - get_csm_module_summary          |  |  - prepare_bond_topup_tx           |
|  - get_node_operator_health        |  |  - prepare_claim_rewards_tx        |
|  - estimate_next_keys_bond         |  |  - prepare_address_handover_tx     |
|  - find_node_operators_by_address  |  |                                    |
|  - scan_at_risk_operators          |  |  Outputs:                          |
|  - get_unclaimed_rewards_proof     |  |  - eth_call simulation result      |
+------------------------------------+  |  - Safe TX Builder v1.0 JSON       |
          |                             |  - cast send --ledger command      |
          v                             +------------------------------------+
+-------------------------------------------------------------------+
|  abi.py                                                           |
|  - 0x01 & 0x02 CSM v3 addresses, minimal read/write ABIs          |
|  - 16-field NodeOperator decoder, exact Decimal/wei arithmetic    |
+-------------------------------------------------------------------+
          |                                       |
          v                                       v
+----------------------------------+   +----------------------------------+
|  Ethereum RPC + Multicall3       |   |  IPFS Gateways (HTTPS-only)      |
|  - Auto-failover RPC pool        |   |  - Pinata / w3s.link / ipfs.io   |
|  - Adaptive chunk halving        |   |  - 20 MiB cap + 8-entry LRU      |
|  - CSModule / CSAccounting /     |   |  - OpenZeppelin standard-v1      |
|    CSFeeDistributor / stETH      |   |    double-keccak local verify    |
+----------------------------------+   +----------------------------------+
```

## `0x01` vs `0x02` CSM v3 Contract Auto-Discovery

Lido operates two Mainnet Community Staking Modules sharing the CSM v3 architecture:

| Module Alias | Mainnet `CSModule` Address |
| :--- | :--- |
| `0x01` (default) | `0xdA7dE2ECdDfccC6c3AF10108Db212ACBBf9EA83F` |
| `0x02` | `0x792Cd25e4aE3578375031FB55e048E163A804F7B` |

Users can pass `--module 0x01`, `--module 0x02`, or any custom checksummed `CSModule` address (or set `LIDO_CSM_ADDRESS`). On first connection, `CSMClient._ensure_contracts()` queries the `CSModule` contract directly to auto-discover all satellite contracts:

- `ACCOUNTING()` — `CSAccounting` (bond balances, curves, locks, deposits, reward claims)
- `FEE_DISTRIBUTOR()` — `CSFeeDistributor` (Merkle `treeRoot`, `treeCid`, distributed shares)
- `PARAMETERS_REGISTRY()` — `CSParametersRegistry`
- `EXIT_PENALTIES()` — `CSExitPenalties` (falls back gracefully to `ZERO_ADDRESS` if a module reverts on this getter)
- `STETH()` — Lido `stETH` token contract (for `getPooledEthByShares` / `getSharesByPooledEth` conversions)

This eliminates hardcoded satellite contract addresses that can drift across module upgrades or deployments.

## Atomic Multicall3 Diagnostics

Single-operator and batch diagnostics use the canonical Ethereum Multicall3 contract (`0xcA11bde05977b3631167028862bE2a173976CA11`) via `aggregate3`:

- **Block-Pinned Consistency**: `get_node_operator_health` and batch scans pin a single `block_number` so that `CSModule.getNodeOperator` (16-field tuple), `CSAccounting.getBondSummary`, `getClaimableBondShares`, `getUnbondedKeysCount`, `getLockedBondInfo`, and `CSFeeDistributor.distributedShares` are evaluated against the exact same EVM state.
- **Exact Integer & Decimal Precision**: All wei and share values are preserved as exact integers/strings alongside formatted ETH strings via `Decimal` (`wei_to_eth_str`, `eth_to_wei`), avoiding IEEE-754 floating-point drift. Note that `BondLockData.amount` is returned by `CSAccounting` in ETH wei (not stETH shares) and handled accordingly.
- **Health Classification (`classify_operator_health`)**: Evaluates unbonded keys to eject, unbonded keys, stuck validators, bond deficit, bond debt, active vs. expired locked bond penalties, pending manager/reward handovers, unvetted keys, and target validator limits to assign `ACTION_REQUIRED`, `WARNING`, or `HEALTHY`.

## RPC Failover & Adaptive Chunk Downsizing

`CSMClient` is thread-safe (`threading.RLock`) and resilient to public RPC flakiness:

1. **Ordered RPC Pool**: Prepends `ETH_RPC_URL` (if set) ahead of built-in Mainnet public fallbacks (`ethereum-rpc.publicnode.com`, `1rpc.io/eth`, `eth.llamarpc.com`), deduplicating entries.
2. **Smart Failover (`_call_with_failover`)**: On network errors, timeouts, or rate limits, the failing endpoint is excluded for the current operation and the client seamlessly reconnects and re-binds contracts on the next healthy RPC.
3. **Revert Preservation**: On-chain contract reverts (`ContractLogicError`, `BadFunctionCallOutput`, or `"execution reverted"` errors) are **never** retried across RPCs; they surface immediately.
4. **Adaptive Multicall Chunk Halving (`_multicall_chunked`)**: Large batch scans (`find_node_operators_by_address`, `scan_at_risk_operators`) start with a configurable chunk size (e.g., 100 calls) and automatically halve the chunk size down to a floor of `_MIN_MULTICALL_CHUNK = 10` if an RPC node rejects a payload for gas or size limits.

## `UINT256_MAX` Rebase-Safe Reward Claiming

Lido `stETH` rebases daily, which causes an operator's ETH-denominated claimable balance to change between transaction preparation and on-chain execution (especially in multi-hour Safe Multisig signing flows).

`CSMOpsBuilder.prepare_claim_rewards_tx()` handles this safely:

- **Default Full Claim (`amount=None`)**: Encodes `UINT256_MAX` (`2^256 - 1`) as `stETHAmount` / `wstETHAmount`. `CSAccounting` automatically clamps the claim to the exact maximum claimable excess bond + unclaimed rewards at execution time, preventing reverts or dust left behind after a rebase.
- **Partial Claim (`amount=<value>`)**: Converts the exact `Decimal` amount to integer wei via `eth_to_wei()` (rejecting sub-wei precision beyond 18 decimals).
- **Gas Optimization for Bond-Only Claims**: When `unclaimed_rewards_shares == 0` (the operator only has excess bond to withdraw), `cumulativeFeeShares` is set to `0` and `rewardsProof` is omitted (`[]`), saving calldata and Merkle verification gas.
- **Withdrawal Queue Guardrails (`asset="unsteth"`)**: Checks the requested withdrawal against Lido's Withdrawal Queue bounds (`100 wei` minimum, `1000 stETH` single-request maximum) and attaches explicit warnings if a transaction would revert on-chain.
- **State-Override Simulation**: `prepare_bond_topup_tx()` simulates `depositETH(uint256)` with an `eth_call` balance state override (`value_wei + 1 ETH`) so simulation succeeds even before funds are moved to the caller wallet, falling back cleanly to plain `eth_call` on RPCs that do not support state overrides.
