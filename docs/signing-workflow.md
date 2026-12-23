# Non-custodial signing workflow

Use this guide to review a bond top-up, reward claim or address handover before signing in Safe or with a Ledger. The CLI and MCP server prepare unsigned transactions. Neither signs nor broadcasts them.

> [!WARNING]
> A successful simulation cannot verify control of an account or guarantee execution. Never give the CLI, an MCP client or an AI assistant a private key, recovery phrase or keystore.

## Transaction intent in 0.4.2

Choose the network, module, operator ID and **sending account** before preparing a transaction. For a multisig, the sender is the Safe contract address, not an individual owner’s wallet. Set `LIDO_CSM_SENDER` to that public address in the process that prepares the transaction.

| Operation | What to specify | What to verify |
| --- | --- | --- |
| Bond top-up | An ETH amount. The local CLI can also calculate the deficit plus a 0.0001 ETH rounding buffer. | The intended operator receives the bond. The transaction sends the exact amount in wei. |
| Claim preview | Omit both the amount and the full-claim option. | `CLAIM_INTENT_REQUIRED` returns a breakdown without a transaction. The CLI exits with status 1. |
| Capped claim | Enter a wstETH amount for `wsteth`, or a stETH amount for `steth` and `unsteth`. | The cap applies to the combined balance. An `unsteth` claim requests a withdrawal and does not immediately pay ETH. |
| Full claim | Use `--claim-all` in the CLI, `claim_all=true` in MCP or `claim_all=True` in Python. Omit the amount. | The contract can use all available rewards and excess bond at execution. This may reduce the margin for future keys. |
| Address handover | Select the role and action. Only the CLI can introduce a new address through `propose` or `change`. | Check the current and proposed addresses on-chain. MCP supports only `confirm` and `reset`. |

A cap cannot reserve the excess bond or guarantee a rewards-only withdrawal. If you need to preserve that margin, stop at the preview and review the breakdown.

For MCP, enable full mode, provide `expected_chain_id` and specify the module explicitly or via `LIDO_CSM_ADDRESS`. MCP top-ups require an explicit ETH amount. See [client configuration](mcp-clients.md) for operator scopes.

<a name="step-1-prepare--simulate-an-unsigned-transaction"></a>

## Step 1. Prepare an unsigned transaction

The examples use Bash, Mainnet and `0x02`. Replace both placeholders with your public sending address and the operator ID in that module. Check which network your RPC serves before continuing.

```bash
export LIDO_CSM_CHAIN_ID=1
export LIDO_CSM_SENDER='YOUR_PUBLIC_SENDER_ADDRESS'
OPERATOR_ID='YOUR_OPERATOR_ID'
export LIDO_CSM_OPERATOR_SCOPES="1:0x02:$OPERATOR_ID"
```

Choose one operation. The examples write separate files so a later request cannot overwrite a different type of transaction.

```bash
# Add 0.5 ETH to the selected operator’s bond.
lido-csm-mcp --mode full --module 0x02 --cli prep-topup "$OPERATOR_ID" 0.5 > topup.json

# Preview the combined balance. Exit status 1 is expected for a preview.
lido-csm-mcp --mode full --module 0x02 --cli prep-claim "$OPERATOR_ID" > preview.json

# Request up to 0.25 wstETH.
lido-csm-mcp --mode full --module 0x02 --cli prep-claim "$OPERATOR_ID" 0.25 --asset wsteth > claim.json

# Confirm an existing proposal to change the manager address.
lido-csm-mcp --mode full --module 0x02 --cli prep-handover "$OPERATOR_ID" --role manager --action confirm > handover.json
```

<a name="verify-simulation--pinned-target-output-first"></a>

### Review the simulation and target

Read the JSON from the request you intend to use. Stop if a required field is missing, any warning is unresolved or the values differ from your intent.

1. Require `executable: true` and `simulation.ok: true`. An unsuccessful simulation withholds the unsigned transaction, Ledger summary, Safe batch and cast command. A confirmation with no pending proposal also has no payload.
2. Require `simulation.caller_source` to be `CONFIGURED`. Compare `simulation.caller`, `unsigned_tx.from` and `ledger_verification.expected_caller` with the sending account. A `ROLE_ONLY` simulation uses a sample role and may override its ETH balance for a top-up. It cannot establish funding.
3. Match the network and operator to `ledger_verification.chain_id` and `node_operator_id`. Confirm `unsigned_tx.chain_id` and Safe `chainId` agree. Mainnet is `1` and Hoodi is `560048`.
4. Compare `target_verification.lido_locator`, the module and the target with [Lido’s deployed contracts](https://docs.lido.fi/deployed-contracts/). Match the selector and arguments against the [function reference](../SECURITY.md#function-selectors). Check the transaction value in wei.
5. For a claim, confirm the sender appears in `unsigned_tx.eligible_callers` and check `recipient` independently. A custom rewards claimer can initiate a payout to the Rewards address. Compare `ledger_verification.claim_mode`, `claim_all`, `amount_param_wei`, `estimated_claim_wei`, `estimated_claim_display`, and `amount_basis_note` together so you distinguish the on-chain calldata cap (`UINT256_MAX` for `claim_all=true`) from the pinned-block estimate. For a handover, check `unsigned_tx.required_caller`.

### Check the claim snapshot and proof

A prepared claim must identify one numeric block in all four fields.

- `target_verification.block_number`
- `merkle_proof_meta.block_number`
- `simulation.block_identifier`
- `ledger_verification.block_number`

Compare `block_hash` and `fee_distributor_address` in the target and proof metadata. Stop if either differs or the simulation used `latest`. A separate `rewards` query can observe a later block.

For a nonempty proof, require `root_verified_onchain` and `locally_verified` to be true. The first checks the tree against the on-chain root. The second checks the leaf for this operator and cumulative fee amount.

An empty proof can be intentional for a bond-only claim when `proof_omitted_for_gas` is true. If `single_leaf_unsupported_onchain` is true, the distributor cannot release the rewards with that empty proof. Review the warnings before proceeding.

If the sender, report or operator state changes, prepare a new transaction and repeat these checks.

<a name="step-2a-execute-via-safe-multisig-transaction-builder-v10"></a>

## Step 2A. Review the transaction in Safe

### Export the Safe batch JSON

After reviewing `claim.json`, extract only its `safe_tx_builder_json` object. Substitute the relevant file for a top-up or handover. The following example requires [jq](https://jqlang.org/).

```bash
jq -e 'select(.executable == true and .simulation.ok == true and .simulation.caller_source == "CONFIGURED") | .safe_tx_builder_json | select(type == "object")' claim.json > safe-batch.json
```

Stop if extraction fails or the file is empty. In the decoded batch, `data: null` means the method and arguments are in `contractMethod` and `contractInputsValues`. The builder checks that these encode to the same calldata as `unsigned_tx.data`.

<a name="import--sign-in-safe-wallet"></a>

### Import and review the batch

1. Open [Safe Wallet](https://app.safe.global/). Confirm the active network and Safe address match the simulation. The import cannot enforce the sender for you.
2. Open Transaction Builder and import `safe-batch.json`. Stop on a checksum warning.
3. Inspect the target, method, operator ID, amount, recipient or new address, and ETH value. An explicit full claim uses `2^256 - 1` for the amount.
4. Simulate the batch in Safe if available. Follow your Safe’s approval process only after each signer has independently verified the transaction.

<a name="step-2b-execute-via-ledger-hardware-wallet-cast-send---ledger"></a>

## Step 2B. Review a Ledger command

The local CLI and Python builder can return `cast_ledger_command`. MCP always returns `null` for that field. [Foundry’s `cast send`](https://getfoundry.sh/cast/reference/send/) can broadcast a transaction after approval. Do not execute a command just to inspect it.

### Ledger checklist

1. Use a trusted `ETH_RPC_URL`. Match `--chain` and `--from` with the intended network and selected Ledger account.
2. Compare every group of `ledger_verification.to_grouped` with the independently verified target address. Check the first four bytes of `unsigned_tx.data` against `ledger_verification.selector`.
3. Verify the decoded method, operator ID and arguments. For a claim, compare `ledger_verification.claim_all`, `amount_param_wei`, and `estimated_claim_display` alongside the full calldata. Only a top-up should carry `--value`, and its amount must match `value_wei`.
4. Verify the details displayed on the device. The host summary cannot guarantee device decoding. Reject any request you cannot verify independently.
