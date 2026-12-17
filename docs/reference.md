# CLI and MCP reference

Use `lido-csm-mcp --cli COMMAND --module 0x02` for a single JSON response. Replace `COMMAND` with a command and its arguments from the tables below. Angle brackets mark required arguments and square brackets mark optional arguments.

MCP requests that identify an operator require an explicit module or a configured `LIDO_CSM_ADDRESS`. See [client setup](mcp-clients.md).

## Read-only tools

| MCP Tool | Parameters | CLI Command | Description |
| :--- | :--- | :--- | :--- |
| `get_csm_module_summary` | `module=None` | `summary` | Live `0x01`/`0x02` CSM v3 metrics, contracts, validator counts, bond, deposit queues (including Priority 5), top-up queue, and `treeCid`. |
| `get_node_operator_health` | `node_operator_id`, `module=None` | `operator <id>` | Reports operator health, keys and addresses. `bond_assessment` explains the balance, locks and debt. `account_roles` identifies the owner and pending address changes. |
| `estimate_next_keys_bond` | `node_operator_id`, `additional_keys=1`, `module=None` | `bond <id> [n]` | Exact ETH/stETH bond required to upload `N` additional validator keys on the operator's bond curve. |
| `find_node_operators_by_address` | `address`, `max_scan=700`, `start_id=0`, `module=None` | `find <address>` | Paginated Multicall3 lookup of all Node Operator IDs linked to a manager, reward, or proposed address. |
| `scan_at_risk_operators` | `limit=20`, `max_scan=200`, `start_id=0`, `module=None` | `at-risk` | Paginated Multicall3 risk scan surfacing `ACTION_REQUIRED` and `WARNING` operators (including `bondDebt`) with explicit failed-ID reporting. |
| `get_unclaimed_rewards_proof` | `node_operator_id`, `module=None` | `rewards <id>` | Fetches and verifies the IPFS Merkle proof against on-chain `treeRoot()` and computes net claimable stETH/wstETH after `FeeSplits`. |
| `diagnose_deposit_queue` | `module=None`, `node_operator_id=None` | `queue-diag [id]` | Groups constraints by protocol, module and optional operator ID. Reports next checks and the limits of on-chain evidence. |

## Transaction builders

Use `--mode full` to enable these tools. MCP requires `expected_chain_id` and an explicit amount for top-ups. Amounts are decimal strings. The CLI and Python builder can export cast commands. The MCP server omits them.

| MCP Tool | Parameters | CLI Command | Description |
| :--- | :--- | :--- | :--- |
| `prepare_bond_topup_tx` | `node_operator_id`, `expected_chain_id`, `amount_eth: str \| None = None`, `module=None` | `prep-topup <id> [amount_eth]` | Verifies target via pinned `LidoLocator`, uses explicit ETH (CLI can also cover the deficit plus 0.0001 ETH), simulates `depositETH` live, and outputs Safe v1.0 JSON + `ledger_verification`. |
| `prepare_claim_rewards_tx` | `node_operator_id`, `expected_chain_id`, `amount=None`, `claim_all=False`, `asset="steth"`, `module=None` | `prep-claim <id> [amount or --claim-all] --asset <steth\|wsteth\|unsteth>` | Simulates `claimRewards{StETH,WstETH,UnstETH}` (`UINT256_MAX` only on explicit full claims) with verified Merkle proof, `FeeSplits`, custom claimers + Safe JSON + `ledger_verification`. |
| `prepare_address_handover_tx` | `node_operator_id`, `expected_chain_id`, `role="manager"`, `action="confirm"\|"reset"`, `module=None` *(CLI-only for `propose`/`change`)* | `prep-handover <id> [addr] --role <manager\|reward> --action <propose\|confirm\|reset\|change>` | Simulates `CSModule` handover with `NOAddresses` pre-checks + Safe JSON + `ledger_verification`. MCP omits `proposed_address` to prevent prompt injection. |

## Verify an unsigned claim

Without an amount, 0.4.2 returns a preview. Set `LIDO_CSM_SENDER` to the public sending account or Safe address to check that caller. An unconfigured role simulation cannot verify wallet funding. The explicit `--claim-all` example below simulates claiming all available funds including excess bond without signing or broadcasting. Replace `0` in both places with an operator that has a claimable balance.

```bash
lido-csm-mcp --version
lido-csm-mcp --mode full --module 0x02 --allowed-operators 0 --cli prep-claim 0 --asset steth --claim-all
```

Compare these fields in **one response**. A separate request can observe a later block.

| What to check | Expected relationship |
| --- | --- |
| Network | `ledger_verification.chain_id`, `unsigned_tx.chain_id`, Safe `chainId` (a string) and the cast `--chain` agree with your intended network. |
| Operation | The Ledger summary shows the operator ID, target and value. Its selector is the first four bytes of `unsigned_tx.data`. |
| Reward report | `merkle_proof_meta.block_number` equals `target_verification.block_number`. For a nonempty proof, both `root_verified_onchain` and `locally_verified` must be true. |
| Simulation | For claims, require `simulation.block_identifier` to equal the verified block number. Check `executable`, `simulation.ok` and warnings. |

See the [signing workflow](signing-workflow.md) for bond-only claims and cases with no unsigned payload.
