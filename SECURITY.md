# Security Policy

`lido-csm-mcp` is designed from the ground up for **non-custodial, defense-in-depth** Ethereum staking operations on Lido Community Staking Module (`0x01` and `0x02` CSM v3).

## Non-Custodial Trust Model (5 Core Invariants)

1. **Single Root of Trust (`LidoLocator` Pinning & Chain Isolation)**:
   - Official `LidoLocator` proxies are hard-pinned per chain (`1`: `0xC1d0b3DE6792Bf6b4b37EccdcC24e45978Cfd2Eb`, Hoodi `560048`: `0xe2EF9536DAAAEBFf5b1c130957AB3E80056b06D8`; unknown chains fail closed unless `LIDO_LOCATOR_ADDRESS` is set explicitly).
   - Before preparing any Part 2 unsigned transaction, `CSMClient.verify_pinned_targets()` resolves `LidoLocator -> StakingRouter.getStakingModules() -> CSModule / ACCOUNTING()` at a single pinned block and refuses any target not registered in `StakingRouter`.
   - Configuring an explicit `ETH_RPC_URL` never appends Mainnet `DEFAULT_RPCS`, initial `chain_id` is locked against cross-chain failover, and cached contract addresses are cleared on RPC switches.
2. **Fail-Closed Execution Modes & Centralized Trust Boundary (`security.py`)**:
   - **Default Mode (`--mode read-only`)**: Fail-closed default. Registers only the **7 Part 1 read-only inspection tools** and blocks all Part 2 CLI builders before client initialization.
   - **Opt-In Ops Mode (`--mode full`)**: Adds the 3 Part 2 unsigned transaction builders annotated with `readOnlyHint=False, destructiveHint=True, idempotentHint=False`.
   - **CLI-Only New Handover Addresses**: To mitigate indirect prompt injection, the MCP `prepare_address_handover_tx` tool **physically omits `proposed_address`** and only permits `confirm` (existing on-chain pending address) or `reset` (resets manager to existing on-chain reward address). Introducing any new address (`propose` or `change`) is **CLI-only** (`lido-csm-mcp --mode full --cli prep-handover ...`).
   - **Operator Allowlist (`LIDO_CSM_OPERATOR_IDS` / `--allowed-operators`)**: Optional startup allowlist that blocks Part 2 transaction builders for any Node Operator ID outside the permitted set (preventing prompt-injected `depositETH` donations to arbitrary operator IDs).
   - **URL Secret Redaction & External Text Sanitization**: `ETH_RPC_URL` and `IPFS_GATEWAY_URL` credentials/API-key paths are stripped (`scheme://host[:port]`) from all tool outputs, logs, and exceptions. Untrusted on-chain strings (`StakingRouter.name`, `treeCid`, revert messages) are sanitized and truncated.
3. **Zero Custody (Enforced by Recursive AST Audit in CI)**:
   - The codebase never accepts private keys, mnemonics, or keystores, never imports signing libraries (`eth_account`, `eth_keys`) or `subprocess`, and never calls `eth_sendRawTransaction`.
4. **Full-Tree Merkle Integrity & Proxy-Safe IPFS Hardening (`merkle.py`)**:
   - Every IPFS Merkle tree is validated end-to-end **before caching**: all `tree[i]` entries strict `bytes32`, all internal nodes bottom-up `sorted_keccak(2i+1, 2i+2)`, unique `nodeOperatorId` and leaf `treeIndex` bijection, and every leaf `hash_oz_leaf == tree[treeIndex]` — defeating forged non-membership trees and cache poisoning.
   - Cache keys bind `(cid, expected_root)`. Redirects block `https -> http` downgrade, block remote-to-loopback/non-global-IP SSRF, cap at 3 hops, and close 3xx response streams without reading bodies (preventing 20 MiB cap bypass).
5. **Zero-Contradiction Safe & Ledger Clear-Signing Verification**:
   - Safe Transaction Builder v1.0 batches compute the exact `safe-global/safe-react-apps` `checksum.ts` (`serializeJSONObject`) Keccak-256 checksum, verify ABI re-encoding matches raw calldata byte-for-byte, and emit `"data": null` in ABI mode so Safe UI displays decoded parameters with zero checksum warnings.
   - Every Part 2 output includes `target_verification` and `ledger_verification` with 4-character grouped checksum addresses (`0x c143 c442 ...`), 4-byte selector, value, and pinned block number.
   - `"executable"` equals `bool(simulation["ok"])`, and CLI Part 2 commands exit non-zero whenever `executable` is `false`.

## Safe Multisig & Ledger Hardware Verification Checklist

Treat all AI-generated or tool-generated transaction payloads as **untrusted until verified independently on your Safe UI and hardware wallet screen**. Before signing any transaction prepared by `lido-csm-mcp`:

1. **Verify the Target Contract (`to`) Address** (using the 4-char grouped `ledger_verification.to_grouped` field):
   - **Address Handover (`CSModule`)**:
     - `0x01 CSM` Mainnet: `0xdA7dE2ECdDfccC6c3AF10108Db212ACBBf9EA83F`
     - `0x02 CSM` Mainnet: `0x792Cd25e4aE3578375031FB55e048E163A804F7B`
   - **Bond Top-Up & Reward Claims (`CSAccounting`)**:
     - Verified at `target_verification.block_number` against the pinned `LidoLocator` -> `StakingRouter` -> `CSModule.ACCOUNTING()`. Cross-check against Lido's official [deployed contracts documentation](https://docs.lido.fi/deployed-contracts/).
2. **Verify the 4-Byte Function Selector** (first 10 hex characters of `unsigned_tx.data` / `ledger_verification.selector`):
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
3. **Verify Decoded Safe `contractMethod` & `contractInputsValues`**:
   - When importing `safe_tx_builder_json` into Safe Transaction Builder, inspect the decoded method name, `nodeOperatorId`, `value` (ETH wei), and any `proposedAddress`/`newAddress` fields.
   - Confirm Safe UI displays **no checksum mismatch warning** (`meta.checksum` matches Safe `checksum.ts`).
   - For `prepare_claim_rewards_tx` with no explicit amount, `stETHAmount` / `wstETHAmount` is intentionally `UINT256_MAX` (`2^256 - 1`) for rebase-safe full claiming.
4. **Verify `--chain`, `--from`, & `--value` for Ledger (`cast send`)**:
   - Export `ETH_RPC_URL` in your shell (`cast` reads `ETH_RPC_URL` natively across Linux, macOS, and Windows PowerShell).
   - Confirm `--chain 1` (Ethereum Mainnet) matches your intended network.
   - Confirm `--value <N>wei` is present **only** for `depositETH` and matches your intended ETH top-up.
   - Confirm every character of the grouped target/beneficiary/new address on the physical Ledger device screen before approving.
5. **Confirm `executable == true`, `simulation.ok == true`, & Authorized Caller**:
   - Verify `executable` is `true`, inspect `warnings`, and verify your signing address is listed in `unsigned_tx.eligible_callers` (including custom rewards claimers) or matches `required_caller`.

## Reporting a Vulnerability

If you discover a security vulnerability in `lido-csm-mcp`:

1. **Do not open a public GitHub issue** for unpatched security bugs.
2. Report it privately via GitHub **Security Advisories** ("Report a vulnerability" under the repository's **Security** tab).
3. Include a clear description of the issue, reproduction steps or proof of concept, affected version/commit, and potential impact.

We aim to acknowledge reports within **48 hours** and coordinate a fix and disclosure timeline with the reporter.
