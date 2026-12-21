# Security policy

## Reporting a vulnerability

**Do not disclose an unpatched vulnerability in a public issue, forum post or chat.**

Use **Report a vulnerability** on the [repository’s Security tab](https://github.com/kannon007/lido-csm-mcp/security) if available. If the option is missing, ask the maintainer for a private reporting channel in a [new issue](https://github.com/kannon007/lido-csm-mcp/issues/new). Include only the request for a private channel. Wait for a private contact method before sharing details.

In your private report, include the affected version or commit, expected and observed behavior, minimal reproduction steps and potential impact. Remove credentials, private RPC URLs, wallet backups and identifying details from logs. Never send private keys or recovery phrases.

We aim to acknowledge reports within 48 hours and coordinate a fix and disclosure timeline with the reporter.

<a name="non-custodial-trust-model-5-core-invariants"></a>

## Security boundaries

The CLI and MCP server read public chain data and can prepare unsigned transactions. Signing, approval and broadcasting happen outside this project. An RPC provider can observe requests and return incorrect data. Use a trusted endpoint and independently verify the transaction before approving it.

| Control | What it does | What you still need to check |
| --- | --- | --- |
| Read-only mode | Exposes only the 8 Part 1 inspection tools (including `get_operator_portfolio`), omits all 3 MCP transaction builders, and rejects CLI preparation commands. | Keep full mode disabled unless you intend to review an unsigned transaction. |
| Portfolio bounds | Caps explicit/discovered portfolio aggregation at 20 operators (and 4 modules), enforces same-chain consistency, and redacts endpoint credentials in `failed_reads`. | Inspect `partial_failure`, `totals_complete`, `truncated`, and `discovery.has_more` before relying on totals. |
| Target verification | Resolves the module through the staking router at a numbered block. Mainnet and Hoodi have fixed `LidoLocator` addresses. | Check the network, module and destination against [Lido’s contract registry](https://docs.lido.fi/deployed-contracts/). Custom networks require your own trusted `LIDO_LOCATOR_ADDRESS`. |
| Operator restrictions | `LIDO_CSM_OPERATOR_SCOPES` restricts builders by chain, module and operator. A numeric allowlist further limits the permitted IDs. | Confirm the operator and beneficiary. An allowlist cannot establish ownership or consent. |
| Reward verification | Validates the IPFS tree against the on-chain root before caching it. Claim preparation uses one numbered block per RPC attempt (allowing at most one single-RPC full-block rebuild on transient block drift/reorg). | Review the claim amount, fee splits, recipient and proof metadata. A later state change can invalidate a simulation. |
| Transaction review | Checks Safe arguments against encoded calldata and supplies a Ledger review summary. MCP cannot introduce a new handover address or export a cast command. | Verify the actual Safe account or device display. A checksum cannot prove that a transaction matches your intent. |

The client restricts IPFS redirects and caps reward reports at 20 MiB. Treat external text, AI responses and generated commands as untrusted. Review logs before sharing them even when the client redacts endpoint credentials.

For configuration examples, see [MCP clients](docs/mcp-clients.md). For details on snapshot retries and caching, see [Architecture](docs/architecture.md).

<a name="safe-multisig--ledger-hardware-verification-checklist"></a>

## Before you sign

- **Network and sender.** Compare the chain ID, module, operator ID and sending account with your wallet or Safe. Require `simulation.caller_source` to be `CONFIGURED`. A role-only top-up may override the simulated balance.
- **Method and amount.** Check the target, [selector](#function-selectors), complete arguments and ETH value. Only a bond top-up transfers ETH to the target. A full claim can withdraw excess bond. A capped claim cannot guarantee a rewards-only withdrawal.
- **Result.** Require `executable: true` and `simulation.ok: true`. Stop if a field is missing or a warning is unresolved. Check the [claim snapshot](docs/signing-workflow.md#check-the-claim-snapshot-and-proof) for a reward claim.

Follow the [signing workflow](docs/signing-workflow.md) for the full Safe and Ledger checks. To review the limits of the test evidence, see [tested scenarios](README.md#tested-scenarios).

## Function selectors

Compare the first four bytes of `unsigned_tx.data` with `ledger_verification.selector`. Matching selectors identify the intended method only in the context of a verified contract. Check all arguments separately.

| Operation | Solidity Signature | 4-Byte Selector | Target Contract |
| :--- | :--- | :--- | :--- |
| Bond top-up | `depositETH(uint256)` | `0x5358fbda` | `CSAccounting` |
| Claim stETH | `claimRewardsStETH(uint256,uint256,uint256,bytes32[])` | `0x8409d4fe` | `CSAccounting` |
| Claim wstETH | `claimRewardsWstETH(uint256,uint256,uint256,bytes32[])` | `0x5097ef59` | `CSAccounting` |
| Claim unstETH | `claimRewardsUnstETH(uint256,uint256,uint256,bytes32[])` | `0x3df6c438` | `CSAccounting` |
| Propose manager | `proposeNodeOperatorManagerAddressChange(uint256,address)` | `0x8cabe959` | `CSModule` |
| Confirm manager | `confirmNodeOperatorManagerAddressChange(uint256)` | `0x6bb1bfdf` | `CSModule` |
| Reset manager | `resetNodeOperatorManagerAddress(uint256)` | `0x6a6304cc` | `CSModule` |
| Propose reward | `proposeNodeOperatorRewardAddressChange(uint256,address)` | `0x1b40b231` | `CSModule` |
| Confirm reward | `confirmNodeOperatorRewardAddressChange(uint256)` | `0x5204281c` | `CSModule` |
| Change reward (EMP) | `changeNodeOperatorRewardAddress(uint256,address)` | `0x75a401da` | `CSModule` |
