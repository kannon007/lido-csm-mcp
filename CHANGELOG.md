# Changelog

This file follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Each version links to the changes since the previous release.

## [Unreleased]

## [0.5.1] - 2026-12-22

### Added

- **`LIDO_CSM_CHAIN_ID` fail-closed network lock**: strictly parses a positive ASCII decimal integer (0-RPC `INVALID_CHAIN_ID` on malformed values), enforces 4-way consistency across `LIDO_CSM_CHAIN_ID`, `expected_chain_id`, connected RPC `eth_chainId`, and `LIDO_CSM_OPERATOR_SCOPES` intersection, and isolates the `CSMClient` cache by configured chain ID.
- **Claim review parity inside `ledger_verification`**: `prepare_claim_rewards_tx` now includes `claim_mode`, `claim_all`, `amount_unit`, `amount_param_wei`, `requested_display`, `estimated_claim_wei`, `estimated_claim_display`, and `amount_basis_note` directly inside `ledger_verification` without altering calldata, Safe batch checksums, or `cast` commands.

### Changed

- **Cross-module single-block portfolio snapshots**: `get_operator_portfolio` now locks one `(block_number, block_hash)` atomically via `eth_getBlockByNumber("latest")` across all modules (`0x01` and `0x02`), disables `'latest'` fallback for portfolio reward reads (`allow_latest_fallback=False`), verifies the block hash at the end of the run to flag reorgs, surfaces top-level `block_number` / `block_hash`, and prints `Snapshot Block` and `Snapshot Block Hash` in Markdown/text health briefs.
- Updated MCP server instructions to prompt clients to present `claim_all`, `amount_param_wei`, and `estimated_claim_display` alongside target/Merkle block numbers in claim reviews.

## [0.5.0] - 2026-12-21

### Added

- **`portfolio` / `get_operator_portfolio`** (8th read-only tool): aggregates read-only health, keys, bond, locked bond (ETH wei), bond debt, and dual-unit claimable rewards (shares/wstETH + ETH/stETH wei) across CSM modules (`0x01` and `0x02` by default on Mainnet/Hoodi) by public address or explicit `module:id` list (hard cap: 20 operators).
- Zero-dependency 5-section health brief renderer (`--format json|markdown|text`, `--no-rewards`, MCP `brief_format`), surfacing `INCOMPLETE SNAPSHOT` banners, non-offsetting shortfall accounting, `failed_reads`, and on-demand snapshot boundaries.
- Surfaced `bond_curve_id` at the top level of `get_node_operator_health` and inside `bond_assessment` (zero additional RPC calls, retaining `bond.curve_id` for backward compatibility).

### Changed

- `claim_permissions.explanation` now dynamically reflects all three on-chain states for `custom_rewards_claimer` (configured non-zero address, confirmed unset, or unavailable check) while always clarifying that proceeds go to Rewards.
- `prepare_claim_rewards_tx` keeps strict JSON boolean validation on `claim_all` (`StrictBool = False`) and clarifies its schema description so clients omit `claim_all` when passing an explicit `amount`.
- Updated monitoring recommendations in `docs/operator-faq.md` to reference official [`lidofinance/sm-sentinel`](https://github.com/lidofinance/sm-sentinel) (replacing archived `skhomuti/csm-sentinel`) and `RoundBeat` for 24/7 alerting.
- Documented pre-flight Mainnet/Hoodi empirical probe findings for `CSStrikes` and `CSExitPenalties` in `docs/architecture.md` and `docs/operator-faq.md`; both tracks were intentionally deferred (`NO-GO`) due to public IPFS gateway latency/429s and 100-key public RPC latencies exceeding hard thresholds.

### Fixed

- Single-RPC claim preparation now performs at most one clean full-block snapshot rebuild on transient block drift or reorg (`BlockNotFound`, unavailable block state, or mid-preparation block hash change) while preserving single-block consistency.
- `get_unclaimed_rewards_proof` now includes exact integer `unclaimed_rewards_wei` and `claimable_bond_wei` alongside existing fields.

## [0.4.2] - 2026-12-17

### Added

- `queue-diag` groups constraints by protocol, module and operator. It reports top-up capacity separately from initial deposit eligibility and suggests what to check next.
- `operator` explains bond deficits, locks, debt, account ownership and pending changes. The claim report distinguishes eligible callers from the payout recipient.
- `LIDO_CSM_SENDER` selects the public account or Safe used for simulation. Without it, the output identifies a role-only check.
- `LIDO_CSM_OPERATOR_SCOPES` restricts transaction preparation by chain, module and operator ID.
- Ledger review output includes the network and chain ID alongside the selector.

### Changed

Existing integrations should review these changes before upgrading.

- **Claims** now return a preview when the amount is omitted. Supply a cap or explicitly set `claim_all=true` (CLI `--claim-all`) to include all available excess bond.
- **MCP transaction builders** require `expected_chain_id`. Bond top-ups also require an explicit ETH amount. Only the local CLI and Python builder export cast commands.
- **Operator-specific MCP requests** require a module argument or a configured `LIDO_CSM_ADDRESS`. The CLI keeps its default.

### Fixed

- On Hoodi, the `0x01` and `0x02` aliases resolve to the corresponding Hoodi contracts.
- Claim preparation uses one block per RPC attempt for the target lookup, on-chain rewards root and simulation. A retry rebuilds the snapshot.

[Upgrade guide](docs/mcp-clients.md) · [Claim review](docs/reference.md#verify-an-unsigned-claim) · [Test results](docs/verification-0.4.2.md)

## [0.4.1] - 2026-12-16

### Changed

- Batched reward reads with Multicall3 and simplified HTTP requests and ABI decoding.

## [0.4.0] - 2026-12-16

### Added

- Added contract target checks through LidoLocator, full rewards-tree verification, operator allowlists and Safe transaction checksums.
- Added support for CSM v3 fee splits and StakingRouter v4 data.

### Changed

- Read-only mode became the default. New handover addresses must be supplied through the CLI.

See the [0.4.0 security notes](docs/v0.4.0-security-hardening.md).

## [0.3.1] - 2026-12-11

### Added

- Added the `queue-diag` command and `diagnose_deposit_queue` MCP tool to inspect deposit and withdrawal conditions.

## [0.3.0] - 2026-12-08

### Added

- Published the CLI and MCP server for the `0x01` and `0x02` CSM modules.

[Unreleased]: https://github.com/kannon007/lido-csm-mcp/compare/v0.5.1...HEAD
[0.5.1]: https://github.com/kannon007/lido-csm-mcp/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/kannon007/lido-csm-mcp/compare/v0.4.2...v0.5.0
[0.4.2]: https://github.com/kannon007/lido-csm-mcp/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/kannon007/lido-csm-mcp/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/kannon007/lido-csm-mcp/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/kannon007/lido-csm-mcp/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/kannon007/lido-csm-mcp/releases/tag/v0.3.0
