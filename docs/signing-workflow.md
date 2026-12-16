# Non-Custodial Signing Workflow

`lido-csm-mcp` **never holds private keys and never broadcasts transactions**. Part 2 (`--mode full`) verifies every target against the hard-pinned `LidoLocator` at a single block, simulates live via `eth_call`, and generates unsigned payloads in two ready-to-execute formats:

1. **Safe Transaction Builder v1.0 JSON** (`safe_tx_builder_json`) for multisig operators (exact `checksum.ts` parity + `"data": null` decoded view).
2. **Foundry `cast send --ledger`** (`cast_ledger_command`) for single-signer hardware wallet operators (cross-platform across Linux, macOS, and Windows PowerShell).

Before signing any transaction, review the full verification checklist in [SECURITY.md](../SECURITY.md).

---

## Step 1: Prepare & Simulate an Unsigned Transaction

Run via CLI (or invoke the equivalent MCP tool in Claude/Cursor/Codex with `--mode full`):

```bash
# 1. Bond top-up (auto-calculates exact deficit + 0.0001 ETH stETH rounding buffer)
lido-csm-mcp --mode full --allowed-operators 34 --cli prep-topup 34 > topup.json

# Or specify an explicit ETH amount:
lido-csm-mcp --mode full --allowed-operators 34 --cli prep-topup 34 0.5 > topup.json

# 2. Claim all available rewards/excess bond (rebase-safe UINT256_MAX)
lido-csm-mcp --mode full --allowed-operators 0 --cli prep-claim 0 --asset steth > claim.json

# Or claim a specific amount in wstETH or unstETH:
lido-csm-mcp --mode full --allowed-operators 0 --cli prep-claim 0 0.25 --asset wsteth > claim.json

# 3. Address handover (confirm / reset allowed via MCP or CLI; propose / change CLI-only)
lido-csm-mcp --mode full --cli prep-handover 42 --role manager --action confirm > handover.json
lido-csm-mcp --mode full --cli prep-handover 42 --role manager --action propose --proposed-address 0x... > propose.json
```

### Verify Simulation & Pinned Target Output First

Inspect the JSON output before proceeding (CLI exits non-zero if `"executable"` is `false`):

- Confirm `"executable": true` and `"simulation": { "ok": true, ... }`.
- Confirm `"target_verification"` shows the official `lido_locator`, `staking_module_id`, and `block_number`.
- Cross-check `"ledger_verification.to_grouped"` (4-char grouped checksum address), `selector`, and beneficiary/new address fields.
- Review `"warnings"` (e.g., expired bond lock `unlockExpiredLock` notice, Withdrawal Queue min/max bounds, or irreversible 1-step handover warnings).
- Confirm `"merkle_proof_meta.locally_verified": true` for reward claims.
- Confirm your signing address is listed in `unsigned_tx.eligible_callers` (for claims, including custom rewards claimers) or matches `required_caller` (for handovers).

---

## Step 2A: Execute via Safe Multisig (Transaction Builder v1.0)

Every Part 2 response includes a `safe_tx_builder_json` object containing:

- Human-readable `contractMethod` and `contractInputsValues` with `"data": null` (so Safe UI renders decoded function names and parameters rather than raw hex), verified internally to re-encode byte-for-byte identically to `unsigned_tx.data`.
- A deterministic Keccak-256 `meta.checksum` matching Safe's official `checksum.ts` (`serializeJSONObject`) so Safe UI imports cleanly with zero tampering warnings.

### Export the Safe Batch JSON

```bash
python -c "import json, sys; d = json.load(open(sys.argv[1])); print(json.dumps(d['safe_tx_builder_json'], indent=2))" claim.json > safe-batch.json
```

### Import & Sign in Safe Wallet

1. Open [app.safe.global](https://app.safe.global/) and connect to your operator Safe on **Ethereum Mainnet** (`chainId: 1`).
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

Every Part 2 response includes a shell-safe, cross-platform `cast_ledger_command` string (Foundry `cast` natively reads `ETH_RPC_URL` on Linux, macOS, and Windows PowerShell):

```bash
# Bond top-up example (human-readable signature + wei value)
cast send --ledger --chain 1 --value 100000000000000000wei 0x<CSAccountingAddress> "depositETH(uint256)" 34

# Reward claim example (validated hex calldata with Merkle proof)
cast send --ledger --chain 1 --from 0x<RewardAddress> 0x<CSAccountingAddress> 0x8409d4fe...

# Address handover example (human-readable signature + --from required caller)
cast send --ledger --chain 1 --from 0x<PendingAddress> 0x<CSModuleAddress> "confirmNodeOperatorManagerAddressChange(uint256)" 42
```

### Safe Execution Steps

1. **Set a trusted RPC URL** in your shell (ideally your own execution client):
   ```bash
   # Bash / zsh
   export ETH_RPC_URL="https://your-trusted-mainnet-rpc"

   # Windows PowerShell
   $env:ETH_RPC_URL = "https://your-trusted-mainnet-rpc"
   ```
2. **Unlock your Ledger** and open the **Ethereum** app (enable Blind Signing / Clear Signing as required for contract calls).
3. **Verify the command against `ledger_verification`**:
   - `--chain 1` matches Ethereum Mainnet.
   - Target `to` matches `ledger_verification.to_grouped`.
   - `--value <N>wei` is present **only** for `depositETH`.
4. **Optionally specify your HD derivation path** if your operator key is not at index `0`:
   ```bash
   # Append --mnemonic-index <N> or --hd-path "m/44'/60'/0'/0/<N>"
   ```
5. **Run the `cast send --ledger` command** and verify every character of the grouped address, ETH value, and network on the physical Ledger screen before confirming.
