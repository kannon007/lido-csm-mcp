# CSM operator FAQ

Use these read-only checks to investigate delayed deposits, review your bond, and verify who can claim rewards. The examples use [uv](https://docs.astral.sh/uv/guides/tools/) and pin [lido-csm-mcp 0.5.1](https://pypi.org/project/lido-csm-mcp/0.5.1/).

## Do I need a wallet or an AI client?

No. To check the entire `0x02` module, run this command in a terminal.

```bash
uvx lido-csm-mcp@0.5.1 --mode read-only --cli queue-diag --module 0x02
```

Check `chain_id` and `block_number` before reading the result. The default RPC pool connects to Ethereum Mainnet (`1`). If you set `ETH_RPC_URL`, your endpoint selects the network. See [Check Hoodi](#how-do-i-check-hoodi) for a testnet example.

The RPC provider can see your queries. You can run these commands on a separate computer without access to your validator host.

## How do I find my operator ID?

Replace `PUBLIC_ADDRESS` with your public Manager or Rewards address. Use the module where you registered.

```bash
uvx lido-csm-mcp@0.5.1 --mode read-only --cli find PUBLIC_ADDRESS --module 0x02
```

1. Check `matches[].node_operator_id` and `matches[].roles`. A proposed address can also match.
2. If `has_more` is true, repeat the command with `--start-id` set to `next_start_id`.
3. Check `failed_operator_ids`. A failed lookup leaves gaps in the results.

The remaining examples use **operator ID 0**. Replace it with your ID on the same network and module. A beacon chain validator index identifies an individual validator.

## How do I check all my operators across `0x01` and `0x02` at once?

Use the `portfolio` command with your public Manager or Rewards address, or pass explicit `module:id` pairs (up to 20 operators):

```bash
uvx lido-csm-mcp@0.5.1 --mode read-only --cli portfolio PUBLIC_ADDRESS --format markdown
uvx lido-csm-mcp@0.5.1 --mode read-only --cli portfolio --operators 0x01:0,0x02:0 --no-rewards
```

- On Mainnet and Hoodi, omitting `--modules` scans both `0x01` and `0x02` at a single locked `(block_number, block_hash)` snapshot (printed at the top of the Markdown/text brief as `Snapshot Block` and `Snapshot Block Hash`), disables `'latest'` fallback for rewards, and rechecks the block hash after all reads to flag reorgs.
- Shortfalls are summed independently of excess bond on other operators (excess on one operator cannot cover a deficit on another).
- Locked bond totals are reported in ETH wei (not stETH shares), while claimable rewards report stETH shares/wstETH and ETH/stETH wei side by side.
- Address discovery matches Manager, Rewards, and proposed addresses only (it does not find operators where the address is solely a `custom_rewards_claimer`). Check `partial_failure`, `totals_complete`, `truncated`, and `discovery.has_more` before relying on totals.

## Why am I waiting for a deposit or a top-up?

Include your operator ID to check whether your bond or keys need attention.

```bash
uvx lido-csm-mcp@0.5.1 --mode read-only --cli queue-diag 0 --module 0x02
```

Start with `diagnosis.summary` and `diagnosis.next_steps`. If several conditions apply, use `diagnosis.constraints` to identify where to look.

| Scope | What to check |
| --- | --- |
| Protocol | Is ETH available for new deposits after withdrawal demand? |
| Module | Is the module active and below its stake share limit? Are any keys available for initial deposits? |
| Operator | Are your keys eligible for a deposit? Are any keys unbonded? Is your bond below the requirement? |

Read `diagnosis.operator_assessment` before making changes.

| Result | Next step |
| --- | --- |
| `NOT_CHECKED` | Include an operator ID. |
| `UNKNOWN` | Retry the query. The operator data was incomplete. |
| `REVIEW_REQUIRED` | Review the operator constraints and compare them with your key counts and bond. |
| `NO_CONSTRAINT_DETECTED` | The operator checks passed. Review protocol and module conditions. |

**Initial deposits and later top-ups have separate checks.** For example, the top-up queue can have space while your operator has no keys eligible for an initial deposit. Compare the numbers of added, vetted, and deposited keys before assuming a bond top-up will help.

`READY_FOR_DEPOSITS` applies to initial deposits. For later top-ups, read `diagnosis.top_up_queue_status`. The queue can be `FULL`, `AVAILABLE`, or `DISABLED`. The result is `NOT_APPLICABLE` for `0x01` and `UNKNOWN` when capacity cannot be established.

## When will my validator activate or receive more ETH?

The report cannot predict an activation date or a validator's queue position. It returns `null` for `diagnosis.estimated_wait_time`.

The operator bond, Lido's initial 32 ETH deposit, Ethereum activation, and subsequent `0x02` top-ups are separate stages. The snapshot cannot track individual beacon chain activation or off-chain routing decisions. Check [Lido's guide to deposits and validator keys](https://docs.lido.fi/run-on-lido/csm/lido-csm-widget/upload-remove-view-validator-keys) and current routing announcements.

## Do I need more bond? Is any of it locked?

Check your current balance and requirement first.

```bash
uvx lido-csm-mcp@0.5.1 --mode read-only --cli operator 0 --module 0x02
```

- **Curve ID.** Inspect `bond_curve_id` (also mirrored in `bond_assessment.bond_curve_id` and `bond.curve_id`) to see your active on-chain bond curve ID without extra RPC calls.
- **Shortfall.** A negative `bond.excess_or_deficit_wei` means your bond falls below the current requirement.
- **Locks.** Check `bond_assessment.has_active_lock` and `bond.locked_until`. An expired lock can still appear in `bond.locked_wei`.
- **Debt.** Check `bond_assessment.has_bond_debt` and `bond.bond_debt_wei`.

A `null` assessment means the check was inconclusive. If `bond.lock_expiry_available` or `bond.bond_info_available` is false, the corresponding legacy fields may contain default values such as false or zero.

To estimate the additional bond for **three more keys**, run the following command and read `required_additional_bond_wei`.

```bash
uvx lido-csm-mcp@0.5.1 --mode read-only --cli bond 0 3 --module 0x02
```

## Why can my excess bond and claimable amount differ?

Excess bond is the difference between your current and required bond. Claimable funds can also reflect unclaimed rewards, a bond shortfall, and fee splits.

```bash
uvx lido-csm-mcp@0.5.1 --mode read-only --cli rewards 0 --module 0x02
```

Compare `claimable_bond_eth`, `unclaimed_rewards_eth`, and `total_claimable_eth`. Check `bond_deficit_absorbed`, `fee_split_out_shares`, and `warnings` for deductions or incomplete data. Separate queries can observe different blocks.

## Who can claim rewards, and who receives them?

Run the [operator check](#do-i-need-more-bond-is-any-of-it-locked) and inspect `claim_permissions`.

- `eligible_callers` lists the Manager, Rewards, and any configured custom rewards claimer. The same address can hold multiple roles.
- `recipient` identifies the Rewards address. A custom claimer can initiate a claim without becoming the recipient.
- If `custom_claimer_checked` is false, the list of callers may be incomplete.

## Which address owns my operator? Can I claim ICS?

Check `account_roles.owner_role` and `account_roles.owner_address` in the operator report. The Rewards address owns the operator in standard mode. The Manager address owns it when extended manager permissions are enabled. Pending changes have no effect until confirmed.

Compare the current owner with the address used in your application. The report cannot confirm approval, inclusion in an eligibility list, or a bond release. See [operator roles](https://docs.lido.fi/run-on-lido/csm/lido-csm-widget/operator-roles) and [Lido's ICS and IDVTC instructions](https://docs.lido.fi/run-on-lido/csm/lido-csm-widget/applying-for-ics-and-idvtc).

## Will I be notified about exit requests, strikes, or exit penalties?

No. `lido-csm-mcp` is strictly an **on-demand, read-only point-in-time snapshot diagnostic tool**, not a 24/7 alerting daemon. A healthy operator snapshot cannot rule out a newly submitted exit request, validator strikes, or per-key exit penalties.

- **24/7 continuous alerting:** Use Lido's official [**`lidofinance/sm-sentinel`**](https://github.com/lidofinance/sm-sentinel) (the maintained successor to the archived `skhomuti/csm-sentinel`) or **RoundBeat**, alongside Lido's [exit event monitoring guide](https://docs.lido.fi/run-on-lido/csm/alerts-and-monitoring/expert-custom-alerts) and [penalty rules](https://docs.lido.fi/run-on-lido/csm/penalties).
- **Why `operator` does not query `CSStrikes` IPFS or per-key `CSExitPenalties` in 0.5.0:** Live Mainnet/Hoodi probes showed public IPFS gateways returning HTTP `429` or `5.97–7.76 s` download times for `CSStrikes` trees (with Mainnet `0x02` currently empty) and `2.18–4.83 s` (p95 `4.83 s` on default Mainnet RPC) for 100-key `CSExitPenalties` Multicall3 scans. See [Architecture](architecture.md#pre-flight-empirical-probe-results-for-csstrikes-and-csexitpenalties-v050) for full measurements; `summary` still reports `contracts.exit_penalties`, and you can review active strikes or per-key penalties in the official CSM widget or via `sm-sentinel`.

## How do I check Hoodi?

Set a Hoodi execution RPC for this command. In Bash or Zsh, run the following.

```bash
ETH_RPC_URL=https://ethereum-hoodi-rpc.publicnode.com \
LIDO_CSM_CHAIN_ID=560048 \
  uvx lido-csm-mcp@0.5.1 --mode read-only --cli queue-diag --module 0x02
```

Verify that `chain_id` is **560048**. In 0.4.2, both aliases resolve on the connected network. Older versions such as 0.4.1 resolve the aliases to Mainnet addresses.

| Hoodi module | Contract address |
| --- | --- |
| `0x01` | `0x79CEf36D84743222f37765204Bec41E92a93E59d` |
| `0x02` | `0xbb7dd81FAC80f3Effa10eA8b973c15AE65a4CAf9` |

For an [MCP client](mcp-clients.md#choosing-a-module-in-042), set `ETH_RPC_URL`, `LIDO_CSM_ADDRESS`, and update `LIDO_CSM_CHAIN_ID` to `"560048"` (plus update `LIDO_CSM_OPERATOR_SCOPES` to `560048:...` and pass `expected_chain_id=560048` in `full` mode) in the server environment, then restart the server.

## Can the MCP server sign for me?

No. Full mode prepares unsigned transactions. Keep your private keys and recovery phrase outside the client and server. Follow the [signing workflow](signing-workflow.md) before using any exported transaction.
