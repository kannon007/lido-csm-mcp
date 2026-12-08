# Security Policy

`lido-csm-mcp` is designed from the ground up for **non-custodial** Ethereum staking operations on Lido Community Staking Module (`0x01` and `0x02` CSM v3).

## Non-Custodial Trust Model

`lido-csm-mcp` enforces a strict two-part architectural boundary:

- **Part 1 — Read-Only Diagnostics (`--mode read-only`)**:
  - Executes only Ethereum `eth_call` reads (including Multicall3 `aggregate3`) and bounded IPFS Merkle tree fetches.
  - Registers only the 6 inspection MCP tools and allows only the 6 read-only `--cli` commands.
  - Recommended default for automated monitoring, alert bots, and untrusted or shared LLM sessions.
- **Part 2 — Unsigned Transaction Preparation (`--mode full`)**:
  - Adds 3 non-custodial transaction builders (`prepare_bond_topup_tx`, `prepare_claim_rewards_tx`, `prepare_address_handover_tx`).
  - Simulates every transaction via `eth_call` (using state-override balance simulation for `depositETH`), then emits unsigned calldata, a Safe Transaction Builder v1.0 JSON batch, and a Foundry `cast send --ledger` command.
  - **Zero custody**: The codebase never accepts private keys, mnemonics, or keystore files, never signs transactions, and never calls `eth_sendRawTransaction`.

### Hard Read-Only Lock

Setting `--mode read-only` on the command line or `LIDO_CSM_MODE=read-only` in the environment enforces a hard startup lock:

- In MCP server mode, Part 2 tools are **never registered** on the MCP server instance, so an LLM client cannot discover or invoke them.
- In CLI mode, `prep-topup`, `prep-claim`, and `prep-handover` immediately exit with a non-zero error before initializing RPC clients or builders.

## Safe Multisig & Ledger Hardware Verification Checklist

Treat all AI-generated or tool-generated transaction payloads as **untrusted until verified independently on your Safe UI and hardware wallet screen**. Before signing any transaction prepared by `lido-csm-mcp`:

1. **Verify the Target Contract (`to`) Address**:
   - **Address Handover (`CSModule`)**:
     - `0x01 CSM` Mainnet: `0xdA7dE2ECdDfccC6c3AF10108Db212ACBBf9EA83F`
     - `0x02 CSM` Mainnet: `0x792Cd25e4aE3578375031FB55e048E163A804F7B`
   - **Bond Top-Up & Reward Claims (`CSAccounting`)**:
     - Auto-discovered on-chain via `CSModule.ACCOUNTING()`. Cross-check the `to` address against Lido's official [deployed contracts documentation](https://docs.lido.fi/deployed-contracts/) and Etherscan verified source.
2. **Verify the 4-Byte Function Selector** (first 10 hex characters of `data`):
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
   - Verify the Safe UI does not warn of a checksum mismatch (`meta.checksum` is a deterministic Keccak-256 digest of the batch).
   - For `prepare_claim_rewards_tx` with no explicit amount, `stETHAmount` / `wstETHAmount` is intentionally `UINT256_MAX` (`2^256 - 1`) for rebase-safe full claiming.
4. **Verify `--chain` Flag & `value` for Ledger (`cast send`)**:
   - Confirm `--chain 1` (Ethereum Mainnet) matches your intended network.
   - Confirm `--value <wei>` is present **only** for `depositETH` and equals your exact intended ETH top-up in wei (all claim and handover transactions must have `value = 0`).
   - Confirm the target contract, ETH value, and selector/calldata hash on the Ledger device screen before approving.
5. **Confirm `simulation.ok == true` & Authorized Caller**:
   - Verify that `simulation.ok` is `true` and that you are signing from an authorized `required_caller` / `eligible_callers` address (e.g., pending address for `confirm`, reward/manager address for `claimRewards*`).

## IPFS & RPC Threat Model

### IPFS Merkle Tree Hardening (`src/lido_csm_mcp/merkle.py`)

Because reward Merkle trees are fetched from public IPFS gateways, `lido-csm-mcp` treats every IPFS response as untrusted input:

- **Strict CID Validation**: Accepts only valid CIDv0 (`Qm...`, 46 base58 chars) or base32 CIDv1 (`b...`) identifiers before constructing any URL.
- **HTTPS-Only Gateway Policy**: Only `https://` gateway URLs are allowed (with an explicit exception for `http://` strictly on loopback hosts `127.0.0.1`, `localhost`, and `::1` for local IPFS daemons). Custom redirect handlers enforce the same policy on every HTTP redirect hop, preventing SSRF or protocol downgrade attacks.
- **Bounded Downloads & Memory**: Streams responses in 64 KiB chunks with a hard **20 MiB** (`MAX_IPFS_RESPONSE_BYTES`) cap and an LRU cache bounded to 8 entries.
- **Cryptographic Proof Verification**:
  1. Validates OpenZeppelin `standard-v1` schema (`leafEncoding == ["uint256", "uint256"]`, odd-length `tree`, consistent leaf count).
  2. Verifies `tree[0]` matches on-chain `FEE_DISTRIBUTOR.treeRoot()` (case-insensitive `bytes32` equality).
  3. Recomputes the double-keccak leaf hash `keccak256(keccak256(abi.encode(nodeOperatorId, cumulativeFeeShares)))` and locally verifies the sorted-pair Merkle proof against `treeRoot`.
  4. Cross-checks claimable shares on-chain via `FEE_DISTRIBUTOR.getFeesToDistribute(...)` and `ACCOUNTING.getClaimableBondShares(...)`.

### Ethereum RPC Threat Model (`src/lido_csm_mcp/client.py`)

- **Malicious or Stale RPC Protection**: A compromised public RPC could return stale state or forged `eth_call` results. For high-value operations, configure `ETH_RPC_URL` to your own Ethereum execution client (e.g., Reth, Geth, Nethermind, Besu) or a trusted authenticated provider.
- **Contract Revert vs. Transport Fault Separation**: On-chain reverts (`ContractLogicError`, `BadFunctionCallOutput`, revert messages) are surfaced immediately and never silently masked by RPC failover.
- **No Sensitive Output on Stdout**: Logs and warnings are written exclusively to `stderr` to prevent JSON-RPC framing corruption or injection in MCP stdio transports.

## Reporting a Vulnerability

If you discover a security vulnerability in `lido-csm-mcp`:

1. **Do not open a public GitHub issue** for unpatched security bugs.
2. Report it privately via GitHub **Security Advisories** ("Report a vulnerability" under the repository's **Security** tab).
3. Include a clear description of the issue, reproduction steps or proof of concept, affected version/commit, and potential impact.

We aim to acknowledge reports within **48 hours** and coordinate a fix and disclosure timeline with the reporter.
