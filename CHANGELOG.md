# Changelog

## 0.4.2 (2026-12-17)

Changes since [0.4.1](https://github.com/kannon007/lido-csm-mcp/releases/tag/v0.4.1).

### Read-only checks

- The existing `queue-diag` command now separates protocol, module and operator constraints. It reports initial deposit conditions separately from validator top-up capacity and suggests the next check. It cannot predict activation or show an individual validator’s queue position.
- `operator` now explains bond deficits, locks, debt, ownership and pending address changes. Claim permissions distinguish eligible callers from the payout recipient.
- The `0x01` and `0x02` aliases follow the RPC network on Mainnet and Hoodi. Check the chain ID and module together before interpreting an operator ID.

### Changes for existing integrations

- Specify a module for operator-specific MCP queries or set `LIDO_CSM_ADDRESS`. The CLI retains its default. To restrict builders by network, module and operator, see [client configuration](docs/mcp-clients.md).
- Pass `expected_chain_id` to MCP transaction builders and an explicit ETH amount to MCP top-ups. Set `LIDO_CSM_SENDER` to simulate the intended public account or Safe. A role-only check cannot establish wallet funding.
- Omitting a claim amount returns a preview. Use a cap or deliberately select `claim_all=true` (CLI `--claim-all`) to include all available excess bond. Only the local CLI and Python builder export cast commands.
- Within a claim RPC attempt, target verification, the on-chain rewards root and simulation use one block. The Ledger review lists network and chain ID next to the selector. See the [review checklist](README.md#verify-an-unsigned-claim-from-this-checkout).

### Verification

The [scenario log](docs/verification-0.4.2.md) distinguishes source tests, installed-wheel sessions, simulated state changes and operations still requiring a wallet. No transaction was signed or broadcast.
