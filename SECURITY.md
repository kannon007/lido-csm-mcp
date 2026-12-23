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
| Network lock | Optional `LIDO_CSM_CHAIN_ID` strictly validates a positive ASCII decimal chain ID at startup/entry and fails closed (`INVALID_CHAIN_ID` / `CHAIN_MISMATCH`) if the RPC `eth_chainId` or `expected_chain_id` disagrees, intersecting with `LIDO_CSM_OPERATOR_SCOPES`. | Set `LIDO_CSM_CHAIN_ID` (e.g., `1` for Mainnet or `560048` for Hoodi) alongside a trusted RPC endpoint; it does not exempt MCP `expected_chain_id`. |
| Portfolio bounds | Locks a single `(block_number, block_hash)` across modules (`0x01`/`0x02`) and participating endpoints, disables `'latest'` fallback for portfolio rewards, rechecks every participating endpoint's block hash after all reads to surface forks or reorgs, caps aggregation at 20 operators (and up to 4 modules in address discovery mode), enforces same-chain consistency, and redacts endpoint credentials in `failed_reads`. | Inspect `block_number`, `block_hash`, `partial_failure`, `totals_complete`, `truncated`, and `discovery.has_more` before relying on totals. |
| Target verification | Resolves the module through the staking router at a numbered block. Mainnet and Hoodi have fixed `LidoLocator` addresses. | Check the network, module and destination against [Lido’s contract registry](https://docs.lido.fi/deployed-contracts/). Custom networks require your own trusted `LIDO_LOCATOR_ADDRESS`. |
| Operator restrictions | `LIDO_CSM_OPERATOR_SCOPES` restricts builders by chain, module and operator (strictly intersected with `LIDO_CSM_CHAIN_ID` when both are set). A numeric allowlist further limits the permitted IDs. | Confirm the operator and beneficiary. An allowlist cannot establish ownership or consent. |
| Reward verification | Validates the IPFS tree against the on-chain root before caching it. Claim preparation uses one numbered block per RPC attempt (allowing at most one single-RPC full-block rebuild on transient block drift/reorg). | Review the claim amount, fee splits, recipient and proof metadata. A later state change can invalidate a simulation. |
| Transaction review | Checks Safe arguments against encoded calldata and supplies a `ledger_verification` summary (including `claim_mode`, `claim_all`, `amount_param_wei`, `estimated_claim_wei`, `estimated_claim_display`, and `amount_basis_note` for claims). MCP cannot introduce a new handover address or export a cast command. | Verify the actual Safe account or device display. A checksum cannot prove that a transaction matches your intent. |

The client restricts IPFS redirects and caps reward reports at 20 MiB. Treat external text, AI responses and generated commands as untrusted. Review logs before sharing them even when the client redacts endpoint credentials.

For configuration examples, see [MCP clients](docs/mcp-clients.md). For details on snapshot retries and caching, see [Architecture](docs/architecture.md).

<a name="safe-multisig--ledger-hardware-verification-checklist"></a>

## Before you sign

- **Network and sender.** Compare the chain ID, module, operator ID and sending account with your wallet or Safe. Require `simulation.caller_source` to be `CONFIGURED`. A role-only top-up may override the simulated balance.
- **Method and amount.** Check the target, [selector](#function-selectors), complete arguments and ETH value. Only a bond top-up transfers ETH to the target. For claims, compare `ledger_verification.claim_all`, `amount_param_wei`, `estimated_claim_display`, and `amount_basis_note` together: a full claim encodes `UINT256_MAX` and can withdraw excess bond, while a capped claim cannot guarantee a rewards-only withdrawal.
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
