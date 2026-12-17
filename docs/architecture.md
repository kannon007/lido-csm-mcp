# Architecture

The CLI and MCP server use the same Python client for Ethereum RPC calls and IPFS reward reports. Both default to read-only mode. Full mode adds unsigned transaction preparation. Signing and broadcasting happen outside this project.

For commands and example output, see the [operator FAQ](operator-faq.md). For the checks to perform on an unsigned transaction, see the [signing guide](signing-workflow.md).

<a name="2-part-modular-architecture"></a>

## Request flow

1. [`cli.py`](../src/lido_csm_mcp/cli.py) parses a one-shot command or starts the [MCP server](../src/lido_csm_mcp/server.py). The CLI prints JSON. The server reserves stdout for JSON-RPC and sends diagnostics to stderr.
2. [`_runtime.py`](../src/lido_csm_mcp/_runtime.py) resolves the mode. Read-only mode exposes seven inspection tools and rejects CLI transaction commands before initializing a client. Full mode adds three MCP builders.
3. [`client.py`](../src/lido_csm_mcp/client.py) resolves the network and module, reads contracts and decodes results using [`abi.py`](../src/lido_csm_mcp/abi.py). The server caches up to 16 clients by module reference and RPC configuration.
4. Read-only requests return observations and explanations. Transaction requests pass through [`ops_builder.py`](../src/lido_csm_mcp/ops_builder.py), which checks scope, verifies targets and simulates the proposed call before returning transaction data.

<a name="0x01-vs-0x02-csm-v3-contract-auto-discovery"></a>

## Network and contract discovery

A node operator ID identifies an operator within a specific chain and module. MCP requests that take an operator ID require an explicit module or `LIDO_CSM_ADDRESS`. The CLI defaults to `0x01`.

The client resolves `0x01` and `0x02` after reading the chain ID from the connected RPC. It rejects a known Mainnet module address on Hoodi and vice versa. Other networks require a full module address. The standalone Python address helper defaults to Mainnet.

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
- [`operator_diagnostics.py`](../src/lido_csm_mcp/operator_diagnostics.py) derives health alerts, bond status, ownership and claim permissions. The claim builder uses the same eligible callers. Ownership and the right to initiate a claim are separate checks.

An unavailable lock or debt check can produce `null` in `bond_assessment`. Prefer those fields to the older boolean and numeric fields, which retain compatibility defaults. If `custom_claimer_checked` is false, the list of known callers may be incomplete.

<a name="atomic-multicall3-diagnostics"></a>

## Multicall snapshots

Operator health and batch scans use Multicall3 `aggregate3` calls at a numbered block. A scan can span multiple batches. Check `failed_operator_ids` before treating an empty scan as conclusive.

The client preserves wei and shares as integers or decimal strings and uses `Decimal` for display conversions. `BondLockData.amount` is denominated in ETH wei. It must be compared with a wei balance. The module share check compares integer units against a limit in basis points before rounding for display.

<a name="rpc-failover--adaptive-chunk-downsizing"></a>

## RPC selection and retries

The Python `rpc_urls` argument takes precedence over `ETH_RPC_URL`. With neither configured, the client uses its public Mainnet pool. An explicit endpoint never adds that pool as a fallback.

When an operation encounters a retryable RPC error, the client excludes that endpoint for the current operation, reconnects if another endpoint is available and rebuilds its contract bindings. A replacement endpoint must match the original chain ID. Recognized contract reverts stop the call. Large batch requests can halve their chunk size down to 10 calls when the provider rejects a batch.

The standalone `rewards` command may retry some calculations at `latest` when historical state is unavailable. Claim preparation uses the stricter snapshot rules below.

<a name="uint256_max-rebase-safe-reward-claiming"></a>

## Claim preparation

Each attempt uses one RPC connection and one numbered block.

1. Record the block hash. Resolve the staking router and module, then read `ACCOUNTING()`, `STETH()` and `FEE_DISTRIBUTOR()` at that block. The claim path bypasses cached discovery addresses.
2. Read the rewards root and CID. [`merkle.py`](../src/lido_csm_mcp/merkle.py) validates the downloaded tree against the root before caching it. The eight-entry cache uses the CID and expected root as its key.
3. Calculate claimable shares and fee splits. A preview stops before transaction encoding. For a requested claim, verify the caller and simulate with `eth_call` at the same block.
4. Recheck the block hash. On a retryable failure, a new attempt starts from target verification with a fresh snapshot. No individual claim read falls back to `latest`.

An explicit full claim encodes `UINT256_MAX`, allowing the contract to calculate the available amount at execution, including excess bond. A capped claim specifies an upper bound in the selected asset’s units. A bond-only claim can omit the rewards proof. See [claim intent and units](signing-workflow.md#transaction-intent-in-042) for details.

A successful simulation describes the state at the observed block. A later block can have a different rewards report, balance or caller configuration.
