# Changelog

This file follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Each version links to the changes since the previous release.

## [Unreleased]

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

[Unreleased]: https://github.com/kannon007/lido-csm-mcp/compare/v0.4.2...HEAD
[0.4.2]: https://github.com/kannon007/lido-csm-mcp/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/kannon007/lido-csm-mcp/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/kannon007/lido-csm-mcp/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/kannon007/lido-csm-mcp/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/kannon007/lido-csm-mcp/releases/tag/v0.3.0
