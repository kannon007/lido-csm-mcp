# Architecture

The CLI and MCP server use the same Python client for Ethereum RPC calls and IPFS reward reports. Both default to read-only mode. Full mode adds unsigned transaction preparation. Signing and broadcasting happen outside this project.

For commands and example output, see the [operator FAQ](operator-faq.md). For the checks to perform on an unsigned transaction, see the [signing guide](signing-workflow.md).

<a name="2-part-modular-architecture"></a>

## Request flow

1. [`cli.py`](../src/lido_csm_mcp/cli.py) parses a one-shot command or starts the [MCP server](../src/lido_csm_mcp/server.py). The CLI prints JSON (or a rendered Markdown/text brief for `--cli portfolio --format markdown|text`). The server reserves stdout for JSON-RPC and sends diagnostics to stderr.
2. [`_runtime.py`](../src/lido_csm_mcp/_runtime.py) resolves the mode. Read-only mode exposes eight inspection tools and rejects CLI transaction commands before initializing a client. Full mode adds three MCP builders (11 tools total).
3. [`client.py`](../src/lido_csm_mcp/client.py) resolves the network and module, enforces any configured `LIDO_CSM_CHAIN_ID` fail-closed network lock before resolving aliases or caching connections, reads contracts and decodes results using [`abi.py`](../src/lido_csm_mcp/abi.py). The server caches up to 16 clients by module reference, RPC URL, and configured chain ID.
4. [`portfolio.py`](../src/lido_csm_mcp/portfolio.py) aggregates read-only health, keys, bond, locked bond (ETH wei), bond debt, and dual-unit claimable rewards across modules (`0x01`/`0x02`) up to a hard cap of 20 operators. It locks a single `(block_number, block_hash)` atomically via `eth_getBlockByNumber("latest")` across all modules (without coupling to `LidoLocator`), passes `allow_latest_fallback=False` to reward reads, rechecks the pinned block hash after all reads to flag reorgs, enforces same-chain isolation and non-offsetting shortfall accounting, and renders a zero-dependency 5-section health brief.
5. Read-only requests return observations and explanations. Transaction requests pass through [`ops_builder.py`](../src/lido_csm_mcp/ops_builder.py), which checks scope, verifies targets and simulates the proposed call before returning transaction data.

<a name="0x01-vs-0x02-csm-v3-contract-auto-discovery"></a>

## Network and contract discovery

A node operator ID identifies an operator within a specific chain and module. MCP requests that take an operator ID require an explicit module or `LIDO_CSM_ADDRESS`. The CLI defaults to `0x01`.

The client resolves `0x01` and `0x02` after reading the chain ID from the connected RPC. When `LIDO_CSM_CHAIN_ID` is configured, it is strictly validated as a positive ASCII decimal integer at startup/entry (0-RPC `INVALID_CHAIN_ID` on malformed values) and checked against `expected_chain_id`, the connected RPC `eth_chainId` (without cross-chain failover or connection caching), and the intersection with `LIDO_CSM_OPERATOR_SCOPES`. It rejects a known Mainnet module address on Hoodi and vice versa. Other networks require a full module address. The standalone Python address helper defaults to Mainnet.

For read-only queries, the client discovers related contracts through getters on the selected `CSModule`.

| Getter | Data used by the client |
| --- | --- |
| `ACCOUNTING()` | Bond balances, curves, locks and claimable shares |
| `FEE_DISTRIBUTOR()` | Rewards tree root, IPFS CID and distributed shares |
| `PARAMETERS_REGISTRY()` | Module parameters, including queue priority |
| `EXIT_PENALTIES()` | Exit penalties when the getter is available |
| `STETH()` | Conversion between stETH amounts and shares |

Before preparing a transaction, the client checks that the module is registered with the staking router resolved through the chain’s pinned `LidoLocator`. A custom chain requires an explicit `LIDO_LOCATOR_ADDRESS`. See the [security policy](../SECURITY.md) for the trust assumptions.

## How the read-only explanations work

Two modules interpret decoded observations without further network calls.

- [`queue_diagnosis.py`](../src/lido_csm_mcp/queue_diagnosis.py) separates protocol, module and operator constraints. The optional operator check uses the queue snapshot’s block number. Initial deposit eligibility and top-up capacity are independent. Neither predicts validator activation.
- [`operator_diagnostics.py`](../src/lido_csm_mcp/operator_diagnostics.py) derives health alerts, bond status (including `bond_curve_id`), ownership and 3-state claim permissions (`claim_permissions.explanation` distinguishes a configured `custom_rewards_claimer`, a confirmed zero address, and an unavailable check while noting that proceeds always go to Rewards). The claim builder uses the same eligible callers. Ownership and the right to initiate a claim are separate checks.

An unavailable lock or debt check can produce `null` in `bond_assessment`. Prefer those fields to the older boolean and numeric fields, which retain compatibility defaults. If `custom_claimer_checked` is false, the list of known callers may be incomplete.

<a name="atomic-multicall3-diagnostics"></a>

## Multicall snapshots

Operator health and batch scans use Multicall3 `aggregate3` calls at a numbered block. A scan can span multiple batches. Check `failed_operator_ids` before treating an empty scan as conclusive.

The client preserves wei and shares as integers or decimal strings and uses `Decimal` for display conversions. `BondLockData.amount` is denominated in ETH wei. It must be compared with a wei balance. The module share check compares integer units against a limit in basis points before rounding for display.

<a name="rpc-failover--adaptive-chunk-downsizing"></a>

## RPC selection and retries

The Python `rpc_urls` argument takes precedence over `ETH_RPC_URL`. With neither configured, the client uses its public Mainnet pool. An explicit endpoint never adds that pool as a fallback.

When an operation encounters a retryable RPC error, the client excludes that endpoint for the current operation, reconnects if another endpoint is available and rebuilds its contract bindings. A replacement endpoint must match the original chain ID. Recognized contract reverts stop the call. Large batch requests can halve their chunk size down to 10 calls when the provider rejects a batch.

The standalone `rewards` command may retry some calculations at `latest` when historical state is unavailable (`allow_latest_fallback=True` by default). Portfolio aggregation (`allow_latest_fallback=False`) and claim preparation never fall back to `latest`.

<a name="uint256_max-rebase-safe-reward-claiming"></a>

## Claim preparation

Each attempt uses one RPC connection and one numbered block.

1. Record the block hash. Resolve the staking router and module, then read `ACCOUNTING()`, `STETH()` and `FEE_DISTRIBUTOR()` at that block. The claim path bypasses cached discovery addresses.
2. Read the rewards root and CID. [`merkle.py`](../src/lido_csm_mcp/merkle.py) validates the downloaded tree against the root before caching it. The eight-entry cache uses the CID and expected root as its key.
3. Calculate claimable shares and fee splits. A preview stops before transaction encoding. For a requested claim, verify the caller and simulate with `eth_call` at the same block.
4. Recheck the block hash. On a retryable failure, a new attempt starts from target verification with a fresh snapshot. In single-RPC configurations, transient block drift or reorg errors (`BlockNotFound`, unavailable historical state, or a mid-preparation block hash change) allow at most one same-endpoint full-block rebuild from a fresh `block_number`. No individual claim read falls back to `latest`.

An explicit full claim encodes `UINT256_MAX`, allowing the contract to calculate the available amount at execution, including excess bond. A capped claim specifies an upper bound in the selected asset’s units. A bond-only claim can omit the rewards proof. `ledger_verification` surfaces `claim_mode`, `claim_all`, `amount_unit`, `amount_param_wei`, `requested_display`, `estimated_claim_wei`, `estimated_claim_display`, and `amount_basis_note` side by side from the pinned block state so reviewers can distinguish calldata caps from snapshot estimates. See [claim intent and units](signing-workflow.md#transaction-intent-in-042) for details.

A successful simulation describes the state at the observed block. A later block can have a different rewards report, balance or caller configuration.

## Pre-flight empirical probe results for `CSStrikes` and `CSExitPenalties` (v0.5.0)

Before implementing `0.5.0`, live read-only probes were executed against all four CSM v3 deployments (Ethereum Mainnet `0x01`/`0x02` at blocks `26675971`/`26675974` and Hoodi `0x01`/`0x02` at blocks `4255051`/`4255055`) to evaluate runtime integration of `CSStrikes` (Track A) and per-key `CSExitPenalties` scanning (Track B) inside `get_node_operator_health`.

### 4-target contract & ABI findings

| Target | Block | `EXIT_PENALTIES()` | `EXIT_PENALTIES.STRIKES()` | `CSModule.STRIKES()` | `STRIKES.treeCid()` | `getExitPenaltyInfo` |
| --- | ---: | --- | --- | --- | --- | --- |
| Mainnet `0x01` | `26675971` | `0x06cd...4193` (2087 B) | `0xaa32...637f` (2087 B) | Reverts (`0x`) | `QmSQ6k...xrYh` (252,833 B, 885 leaves) | 192 B (6 words / 3 `MarkedUint248`) |
| Mainnet `0x02` | `26675974` | `0xa960...10A5` (1777 B) | `0x89bd...df65` (1777 B) | Reverts (`0x`) | Empty (`""`, root `0x00...00`) | 192 B (6 words / 3 `MarkedUint248`) |
| Hoodi `0x01` | `4255051` | `0xD259...6800` (2071 B) | `0x8fba...693c` (2071 B) | Reverts (`0x`) | `QmSNpK...u7c1` (265,823 B, 930 leaves) | 192 B (non-zero sample: `0.172`/`0.258` ETH strikes + wei fee) |
| Hoodi `0x02` | `4255055` | `0x3A2a...2801` (1777 B) | `0x543f...4aa6` (1777 B) | Reverts (`0x`) | `Qmcyye...hkQ4` (7,651 B, 27 leaves) | 192 B (6 words / 3 `MarkedUint248`) |

### Go / No-Go decisions (both tracks deferred as `NO-GO` in v0.5.0)

- **Track A (`CSStrikes`) — `NO-GO`**: All three non-empty trees use `standard-v1` with `leafEncoding = ["uint256", "bytes", "uint256[]"]`, verify locally in `2.8–191.6 ms`, and stay well under the 20 MiB cap (`<= 265.8 KiB`). However, two of the three default IPFS gateways (`w3s.link`, `ipfs.io`) returned HTTP `429 Too Many Requests`, and the only succeeding gateway (`gateway.pinata.cloud`) took `5.97–7.76 s` across every cold and warm trial (exceeding the `5.0 s` hard cutoff), while Mainnet `0x02` currently publishes an empty tree.
- **Track B (`CSExitPenalties`) — `NO-GO`**: `CSExitPenalties` exposes no per-operator aggregate view method; inspecting up to 100 deposited keys requires `getSigningKeys(opId, 0, 100)` followed by a 100-call Multicall3 of `getExitPenaltyInfo(uint256,bytes)`. Across 13 live 100-key trials on all three default Mainnet RPCs (`publicnode.com`, `drpc.org`, `tenderly.co`) and Hoodi (`publicnode.com`), zero subcalls failed, but every trial exceeded the `2.0 s` Go threshold (`2.18–4.83 s`), with p95 latencies of `4.83 s` on default Mainnet RPC and `3.32 s` on Hoodi (both exceeding the `3.0 s` hard cutoff).

`get_csm_module_summary` retains `contracts.exit_penalties` for contract discovery, while `get_node_operator_health` stays fast and deterministic without incurring multi-second IPFS/per-key latency penalties. Operators needing continuous strike or exit-penalty monitoring should use [`lidofinance/sm-sentinel`](https://github.com/lidofinance/sm-sentinel) or the official Lido CSM widget.
