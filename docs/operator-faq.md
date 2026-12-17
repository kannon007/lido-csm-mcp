# CSM operator FAQ

## Do I need a wallet or an AI client?

No. Run a single read-only command with [uv](https://docs.astral.sh/uv/). The default RPC pool connects to Ethereum Mainnet. Check `chain_id` before interpreting a result. The CLI never needs signing credentials.

```bash
uvx lido-csm-mcp --mode read-only --cli queue-diag --module 0x02
```

**Version note.** The queue explanations, `bond_assessment` and `account_roles` require 0.4.2 or later. Use `uvx lido-csm-mcp@0.4.2 --version` to check the pinned version.

## How do I find my operator ID?

Use your **public** manager or rewards address with `find`. Replace `PUBLIC_ADDRESS` with the full address before running this command.

```bash
uvx lido-csm-mcp --mode read-only --cli find PUBLIC_ADDRESS --module 0x02
```

Read `matches[].node_operator_id` and `roles`. A proposed address may also match. If `has_more` is true, repeat with `--start-id` set to `next_start_id`. Check `failed_operator_ids` before treating an empty page as conclusive.

Operator IDs are local to each module. The examples below use `0` as a sample ID. Replace it with your ID **in the specified module**. A beacon chain validator index refers to an individual validator.

## Why am I waiting for a deposit or a top-up?

```bash
uvx lido-csm-mcp --mode read-only --cli queue-diag 0 --module 0x02
```

Start with `diagnosis.codes` and `diagnosis.reasons`. In 0.4.2, `diagnosis.summary` and `diagnosis.constraints` group the findings below. Several conditions can coexist.

| Scope | What to check |
| --- | --- |
| Protocol | Is ETH available for new deposits after withdrawal demand? |
| Module | Is the module active and below its stake share limit? Is its top-up queue full? |
| Operator | Are keys depositable? Is there a bond deficit or are keys unbonded? |

Without an ID, `diagnosis.operator_assessment` is `NOT_CHECKED`. With an ID, `UNKNOWN` means incomplete data, `REVIEW_REQUIRED` flags observed issues and `NO_CONSTRAINT_DETECTED` means the checked operator conditions passed. Review `diagnosis.next_steps` and `diagnosis.limitations`. An empty list of operator constraints alone cannot establish that a key will receive a deposit.

`READY_FOR_DEPOSITS` applies only to the initial deposit checks. Read `diagnosis.top_up_queue_status` separately. `FULL` and `AVAILABLE` describe queue capacity, `DISABLED` means the queue is switched off, `NOT_APPLICABLE` identifies 0x01 and `UNKNOWN` means the snapshot cannot establish capacity.

## When will my validator activate or receive more ETH?

There is no reliable ETA. Your operator bond, the initial 32 ETH deposit supplied by Lido, Ethereum activation and later 0x02 top-ups are separate stages. The 32 ETH threshold for a new deposit does not predict the next top-up for an active validator. This check cannot see individual beacon chain activation progress or off-chain routing decisions. `diagnosis.estimated_wait_time` is `null`.

See Lido’s [guide to deposits and validator keys](https://docs.lido.fi/run-on-lido/csm/lido-csm-widget/upload-remove-view-validator-keys) and current official routing announcements.

## Do I need more bond? Is any of it locked?

```bash
uvx lido-csm-mcp --mode read-only --cli operator 0 --module 0x02
uvx lido-csm-mcp --mode read-only --cli bond 0 3 --module 0x02
```

The first command checks the operator at the reported block. A negative `bond.excess_or_deficit_wei` means current bond is below the requirement. Inspect `bond_assessment` together with `bond.locked_wei`, `locked_until`, `locked_expired` and `bond_debt_wei`. An expired lock can still appear in the recorded balance. A `null` value for `has_active_lock` or `has_bond_debt` means the check was inconclusive. Use these nullable assessments first. If `bond.lock_expiry_available` or `bond.bond_info_available` is false, the corresponding legacy false or zero value is a compatibility default.

The second command estimates the extra bond required for **three additional keys**. Use `required_additional_bond_wei` for the exact amount at the time of the query.

## Why can my excess bond and claimable amount differ?

```bash
uvx lido-csm-mcp --mode read-only --cli rewards 0 --module 0x02
```

Excess compares current and required bond. In 0.4.2 the operator report includes `claim_permissions`. Both Manager and Rewards can initiate reward claims regardless of extended manager permissions. A configured custom rewards claimer can also initiate a claim. Proceeds go to Rewards. If `custom_claimer_checked` is false the list of known callers may be incomplete. The rewards query checks the published reward tree when available, accounts for bond requirements and reports fee splits. Compare `claimable_bond_eth`, `unclaimed_rewards_eth`, `total_claimable_eth` and `warnings`. Separate queries may use different blocks.

## Which address owns my operator? Can I claim ICS?

Run `operator` for your module and ID. Compare `addresses` with `account_roles.owner_role` and `account_roles.owner_address`. The Rewards Address owns the operator in standard mode. The Manager Address owns it with extended manager permissions. A pending change has not yet taken effect.

For an existing operator, compare the owner with the address used for the application. Approval, inclusion in an updated list and claiming the operator type are separate steps. This tool cannot confirm application approval or promise a fixed bond release. Check [operator roles](https://docs.lido.fi/run-on-lido/csm/lido-csm-widget/operator-roles) and the [official ICS and IDVTC instructions](https://docs.lido.fi/run-on-lido/csm/lido-csm-widget/applying-for-ics-and-idvtc).

## Will I be notified about exit requests?

No. These checks run on demand. An operator health result cannot rule out a pending exit request. Use Lido’s [exit event monitoring guide](https://docs.lido.fi/run-on-lido/csm/alerts-and-monitoring/expert-custom-alerts) and [current penalty rules](https://docs.lido.fi/run-on-lido/csm/penalties).

## How do I check Hoodi?

In 0.4.1 the aliases resolve to Mainnet addresses. In 0.4.2 both aliases follow the connected network. For Hoodi, set `ETH_RPC_URL` to a Hoodi endpoint and specify the matching full module address. Confirm `chain_id` is `560048`. For example, in Bash or zsh use this one-command override.

```bash
ETH_RPC_URL=https://ethereum-hoodi-rpc.publicnode.com uvx lido-csm-mcp --mode read-only --cli queue-diag --module 0xbb7dd81FAC80f3Effa10eA8b973c15AE65a4CAf9
```

For Hoodi 0x01 use `0x79CEf36D84743222f37765204Bec41E92a93E59d`. For MCP, set the server’s `ETH_RPC_URL` and `LIDO_CSM_ADDRESS`, restart the server and omit the module argument to use that address.

## Can the MCP server sign for me?

No. Full mode can prepare unsigned transactions. Signing and broadcasting happen outside this tool. Review the [signing workflow](signing-workflow.md) before using any exported transaction.
