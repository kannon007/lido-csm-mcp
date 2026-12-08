# Non-Custodial Signing Workflow

`lido-csm-mcp` **never holds private keys and never broadcasts transactions**. Part 2 (`--mode full`) generates live-simulated, unsigned payloads in two ready-to-execute formats:

1. **Safe Transaction Builder v1.0 JSON** (`safe_tx_builder_json`) for multisig operators.
2. **Foundry `cast send --ledger`** (`cast_ledger_command`) for single-signer hardware wallet operators.

Before signing any transaction, review the full verification checklist in [SECURITY.md](../SECURITY.md).

---

## Step 1: Prepare & Simulate an Unsigned Transaction

Run via CLI (or invoke the equivalent MCP tool in Claude/Cursor/Codex):

```bash
# 1. Bond top-up (auto-calculates exact deficit + 0.0001 ETH stETH rounding buffer)
lido-csm-mcp --mode full --cli prep-topup 34 > topup.json

# Or specify an explicit ETH amount:
lido-csm-mcp --mode full --cli prep-topup 34 0.5 > topup.json

# 2. Claim all available rewards/excess bond (rebase-safe UINT256_MAX)
lido-csm-mcp --mode full --cli prep-claim 0 --asset steth > claim.json

# Or claim a specific amount in wstETH or unstETH:
lido-csm-mcp --mode full --cli prep-claim 0 0.25 --asset wsteth > claim.json

# 3. Address handover (propose / confirm / reset / change)
lido-csm-mcp --mode full --cli prep-handover 42 --role manager --action confirm > handover.json
```

### Verify Simulation Output First

Inspect the JSON output before proceeding:

- Confirm `"executable": true`.
- Confirm `"simulation": { "ok": true, ... }`.
- Confirm `"warnings"` is empty (or review any Withdrawal Queue min/max warnings for `unsteth`).
- Confirm `"merkle_proof_meta.locally_verified": true` for reward claims.
- Confirm your signing address is listed in `unsigned_tx.eligible_callers` (for claims) or matches `required_caller` (for handovers).

---

## Step 2A: Execute via Safe Multisig (Transaction Builder v1.0)

Every Part 2 response includes a `safe_tx_builder_json` object containing:

- Human-readable `contractMethod` and `contractInputsValues` (so Safe UI decodes function names and parameters clearly instead of raw hex).
- A deterministic Keccak-256 `meta.checksum` matching Safe Transaction Builder v1.0.

### Export the Safe Batch JSON

Extract `safe_tx_builder_json` into a standalone file:

```bash
python -c "import json, sys; d = json.load(open(sys.argv[1])); print(json.dumps(d['safe_tx_builder_json'], indent=2))" claim.json > safe-batch.json
```

### Import & Sign in Safe Wallet

1. Open [app.safe.global](https://app.safe.global/) and connect to your operator Safe on **Ethereum Mainnet** (`chainId: 1`).
2. Navigate to **Apps -> Transaction Builder**.
3. Drag and drop `safe-batch.json` into the import area.
4. Confirm Safe displays **no checksum warning**.
5. Inspect the decoded transaction details:
   - **Target contract (`to`)**: Matches official `CSAccounting` (for `depositETH` / `claimRewards*`) or `CSModule` (for handover).
   - **Method name & arguments**: Matches your intended `nodeOperatorId`, `stETHAmount` / `wstETHAmount` (`UINT256_MAX` for rebase-safe full claims), `cumulativeFeeShares`, or `proposedAddress`.
   - **ETH value**: Exact top-up wei for `depositETH`; `0` for claims and handovers.
6. Click **Create Batch -> Send Batch**, simulate in Safe (e.g., Tenderly), and collect hardware-wallet signatures from your Safe signers.

---

## Step 2B: Execute via Ledger Hardware Wallet (`cast send --ledger`)

Every Part 2 response includes a shell-safe `cast_ledger_command` string, for example:

```bash
# Bond top-up example (depositETH)
cast send --ledger --chain 1 0x<CSAccountingAddress> 0x5358fbda... --value 100000000000000000 --rpc-url "$ETH_RPC_URL"

# Reward claim example (claimRewardsStETH)
cast send --ledger --chain 1 0x<CSAccountingAddress> 0x8409d4fe... --rpc-url "$ETH_RPC_URL"
```

### Safe Execution Steps

1. **Set a trusted RPC URL** in your shell (ideally your own execution client):
   ```bash
   export ETH_RPC_URL="https://your-trusted-mainnet-rpc"
   ```
2. **Unlock your Ledger** and open the **Ethereum** app (enable Blind Signing / Clear Signing as required for contract calls).
3. **Verify the command before running**:
   - `--chain 1` matches Ethereum Mainnet.
   - The target address matches `CSAccounting` or `CSModule` for your module (`0x01` or `0x02`).
   - The first 10 characters of calldata match the expected 4-byte selector (see [SECURITY.md](../SECURITY.md)).
   - `--value <wei>` is present **only** for `depositETH`.
4. **Optionally specify your HD derivation path** if your operator key is not at index `0`:
   ```bash
   # Append --mnemonic-index <N> or --hd-path "m/44'/60'/0'/0/<N>"
   ```
5. **Run the `cast send --ledger` command** and verify the destination address, ETH value, and network on the physical Ledger screen before confirming.
