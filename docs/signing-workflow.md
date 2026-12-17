# Non-Custodial Signing Workflow

`lido-csm-mcp` **never holds private keys and never broadcasts transactions**. Part 2 (`--mode full`) verifies every target against the hard-pinned `LidoLocator` at a single block, simulates live via `eth_call`, and can generate two unsigned outputs for review:

1. **Safe Transaction Builder v1.0 JSON** (`safe_tx_builder_json`) for multisig operators (exact `checksum.ts` parity + `"data": null` decoded view).
2. **Local CLI export only**. **Foundry `cast send --ledger`** (`cast_ledger_command`) for single-signer hardware wallet operators (cross-platform across Linux, macOS, and Windows PowerShell).

Before signing any transaction, review the full verification checklist in [SECURITY.md](../SECURITY.md).

---

## Transaction intent in 0.4.2

Set `LIDO_CSM_SENDER` in the local environment to your public Ledger account or the Safe contract address. Check that `simulation.caller_source` is `CONFIGURED`, and that `simulation.caller`, `unsigned_tx.from` and `ledger_verification.expected_caller` match the actual sender. A Safe import does not enforce this. Check the active Safe yourself. With no sender configured, `ROLE_ONLY` is an illustrative simulation. A configured address does not establish ownership, gas coverage or Safe execution approval.

Pass `expected_chain_id` to all MCP builders. It must match the verified network. If the module is neither supplied nor configured, the request stops before querying the operator. MCP requires an exact ETH value for top-ups. The CLI retains its automatic deficit option. A simulated top-up may use a balance override and does not prove that the signer has funds.

For a claim, omit both amount and `claim_all` to preview rewards, claimable bond, splits and the net balance at a specific block. This returns `CLAIM_INTENT_REQUIRED`, no signing payload and a nonzero CLI exit. Specify an exact amount in wstETH for wstETH or stETH for stETH and unstETH. A capped claim draws from a combined balance. It cannot guarantee a rewards-only withdrawal. Confirm the intended amount separately.

Use `claim_all=true` in MCP or Python, or CLI `--claim-all`, only to include all available excess bond. This can reduce the margin for future keys. Never combine this option with a specific amount. The amount may change before execution. A client flag cannot prove who consented.

MCP returns `cast_ledger_command: null` even after success. Failed simulations also withhold the Ledger summary, unsigned transaction and Safe batch on every interface. Stop on any result without `executable: true`.

## Step 1: Prepare & Simulate an Unsigned Transaction

These examples use Mainnet 0x02. Replace `YOUR_OPERATOR_ID` throughout with your ID in that module. Verify the network, module and operator together before preparing a transaction. Equivalent MCP tools require full mode.

```bash
# 1. Bond top-up (auto-calculates exact deficit + 0.0001 ETH stETH rounding buffer)
lido-csm-mcp --mode full --module 0x02 --allowed-operators YOUR_OPERATOR_ID --cli prep-topup YOUR_OPERATOR_ID > topup.json

# Or specify an explicit ETH amount:
lido-csm-mcp --mode full --module 0x02 --allowed-operators YOUR_OPERATOR_ID --cli prep-topup YOUR_OPERATOR_ID 0.5 > topup.json

# 2. Claim all available rewards/excess bond (rebase-safe UINT256_MAX)
lido-csm-mcp --mode full --module 0x02 --allowed-operators YOUR_OPERATOR_ID --cli prep-claim YOUR_OPERATOR_ID --claim-all --asset steth > claim.json

# Or claim a specific amount in wstETH or unstETH:
lido-csm-mcp --mode full --module 0x02 --allowed-operators YOUR_OPERATOR_ID --cli prep-claim YOUR_OPERATOR_ID 0.25 --asset wsteth > claim.json

# 3. Address handover (confirm / reset allowed via MCP or CLI; propose / change CLI-only)
lido-csm-mcp --mode full --module 0x02 --allowed-operators YOUR_OPERATOR_ID --cli prep-handover YOUR_OPERATOR_ID --role manager --action confirm > handover.json
lido-csm-mcp --mode full --module 0x02 --allowed-operators YOUR_OPERATOR_ID --cli prep-handover YOUR_OPERATOR_ID --role manager --action propose --proposed-address 0x... > propose.json
```

### Verify Simulation & Pinned Target Output First

Inspect the JSON output before proceeding. The CLI exits non-zero if `executable` is false. When there is no pending handover to confirm, the unsigned transaction, Ledger summary, Safe batch and cast command are all null.

- Confirm `"executable": true` and `"simulation": { "ok": true, ... }`.
- Confirm `"target_verification"` shows the official `lido_locator`, `staking_module_id`, and `block_number`.
- Match the intended chain ID (Mainnet `1`, Hoodi `560048`, or your custom chain ID) to `ledger_verification.chain_id`, `unsigned_tx.chain_id`, Safe `chainId` and, for CLI exports, cast `--chain`.
- Match `ledger_verification.block_number` to `target_verification.block_number`. For top-ups and handovers, `simulation.block_identifier` may say `latest` after a retry. Prepare again if you need a same-block comparison.
- Review `"warnings"` (e.g., expired bond lock `unlockExpiredLock` notice, Withdrawal Queue min/max bounds, or irreversible 1-step handover warnings).
- Check the sending account (the Safe address for multisig). Claims require a caller in `unsigned_tx.eligible_callers`. Handovers require `unsigned_tx.required_caller`.

### Check the claim snapshot and proof

`prep-claim` uses one RPC and one explicit block for target verification, the Fee Distributor's CID and root, proof and claimable amount calculations, and the transaction simulation. RPC failover restarts preparation. The builder rechecks the block hash before returning.

1. **Match the snapshot.** Require the same numeric block in `target_verification.block_number`, `merkle_proof_meta.block_number`, `ledger_verification.block_number` and `simulation.block_identifier`. Compare `block_hash` and `fee_distributor_address` in the target and proof metadata. Stop on any mismatch or a claim simulation at `latest`.
2. **Trace the proof.** In `merkle_proof_meta`, `tree_cid` identifies the IPFS report and `tree_root` is the on-chain commitment. For `proof_length > 0`, require both `root_verified_onchain` (the downloaded tree matches that root) and `locally_verified` (the double-Keccak leaf for the operator ID and `cumulative_fee_shares` verifies against that root) to be true.
3. **Check empty proofs.** A bond-only withdrawal can omit the proof when no new rewards are due (`proof_omitted_for_gas`). If `single_leaf_unsupported_onchain` is true, the distributor cannot release those rewards with an empty proof. Review the warnings before proceeding.

The simulation uses the configured eligible sender or defaults to the reward address for role-only checks. A different sending account requires a new simulation. Even a freshly prepared claim can revert later. If the report or operator state changes, prepare and review a new claim.

**Read-only diagnostics.** The standalone `rewards` command (`get_unclaimed_rewards_proof`) may retry follow-up calculations at `latest` when historical state is unavailable. Use the prepared claim's own evidence for signing.

---

## Step 2A: Execute via Safe Multisig (Transaction Builder v1.0)

When a transaction is prepared, its `safe_tx_builder_json` contains the following fields.

- Human-readable `contractMethod` and `contractInputsValues` with `"data": null` (so Safe UI renders decoded function names and parameters rather than raw hex), verified internally to re-encode byte-for-byte identically to `unsigned_tx.data`.
- A deterministic Keccak-256 `meta.checksum` matching Safe's official `checksum.ts` (`serializeJSONObject`) for comparison during import. Stop if Safe reports a checksum mismatch.

### Export the Safe Batch JSON

```bash
python -c "import json, sys; d = json.load(open(sys.argv[1])); print(json.dumps(d['safe_tx_builder_json'], indent=2))" claim.json > safe-batch.json
```

### Import & Sign in Safe Wallet

1. Open [app.safe.global](https://app.safe.global/) and select your operator Safe on the intended network. Confirm that the network and Transaction Builder are supported before proceeding. The examples below use Mainnet (`1`).
2. Navigate to **Apps -> Transaction Builder**.
3. Drag and drop `safe-batch.json` into the import area.
4. Confirm Safe displays **no checksum warning**.
5. Inspect the decoded transaction details:
   - **Target contract (`to`)**: Matches `ledger_verification.to_grouped` (`CSAccounting` or `CSModule`).
   - **Method name & arguments**: Matches your intended `nodeOperatorId`, `stETHAmount` / `wstETHAmount` (`UINT256_MAX` for rebase-safe full claims), `cumulativeFeeShares`, or `proposedAddress`.
   - **ETH value**: Exact top-up wei for `depositETH`; `0` for claims and handovers.
6. Click **Create Batch -> Send Batch**, simulate in Safe, and collect hardware-wallet signatures from your Safe signers.

---

## Step 2B: Execute via Ledger Hardware Wallet (`cast send --ledger`)

Successful CLI preparations include a `cast_ledger_command` string (Foundry `cast` natively reads `ETH_RPC_URL` on Linux, macOS, and Windows PowerShell):

```bash
# Bond top-up example (human-readable signature + wei value)
cast send --ledger --chain 1 --value 100000000000000000wei 0x<CSAccountingAddress> "depositETH(uint256)" YOUR_OPERATOR_ID

# Reward claim example (validated hex calldata with Merkle proof)
cast send --ledger --chain 1 --from 0x<RewardAddress> 0x<CSAccountingAddress> 0x8409d4fe...

# Address handover example (human-readable signature + --from required caller)
cast send --ledger --chain 1 --from 0x<PendingAddress> 0x<CSModuleAddress> "confirmNodeOperatorManagerAddressChange(uint256)" YOUR_OPERATOR_ID
```

### Ledger checklist

1. **Set a trusted RPC URL** in your shell (ideally your own execution client):
   ```bash
   # Bash / zsh
   export ETH_RPC_URL="https://your-trusted-mainnet-rpc"

   # Windows PowerShell
   $env:ETH_RPC_URL = "https://your-trusted-mainnet-rpc"
   ```
2. **Unlock your Ledger** and open the **Ethereum** app.
3. **Compare the command and `ledger_verification` with your intent.**
   - Check `--chain`, the selected Ledger account and `--from` if present. Verify every group in `to_grouped` against the independently confirmed contract address.
   - Check `function`, `node_operator_id` and the beneficiary, reward recipient or new address. Match `selector` to the first four bytes of `unsigned_tx.data`. For a hex claim, compare the full calldata and verify the decoded asset and amount.
   - Only `depositETH` should include `--value <N>wei`. Match it to `value_wei` and your intended top-up. Claims and handovers send zero ETH.
4. **Optionally specify your HD derivation path** if your operator key is not at index `0`:
   ```bash
   # Append --mnemonic-index <N> or --hd-path "m/44'/60'/0'/0/<N>"
   ```
5. **Run `cast send --ledger` only when you intend to send.** Check the device screen before approving. The tool generates the summary. Clear signing depends on the device, firmware, Ethereum app and decoding support. Reject the request if details conflict or you cannot independently verify them. Once you approve, cast can broadcast the transaction.
