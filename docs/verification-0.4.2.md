# 0.4.2 Hoodi scenario log

Run date 2026-12-17. Chain ID 560048. The installed wheel was `lido_csm_mcp-0.4.2-py3-none-any.whl`, SHA-256 `8f87b5b2e31af8207c1f35e73ced93c42d78c457a7c27acc5bf966ae97b6fe71`. This identifies the tested build before the README update. Its 13 Python modules matched the checkout and installation.

Each scenario used a fresh Codex CLI 0.178.0 session and temporary working directory with the configured model provider retained. Only the Lido CSM MCP server was used. Earlier quota failures are excluded. H22 initially asked for the missing module and was repeated with an explicit module. The table counts each scenario once.

The default public example was module `0x02`, operator 0. Blocks refer to the relevant read or simulation. A dash indicates no block reported for the decision. Separate reads can use different blocks.

| Case | Scenario | Block | Observation |
| --- | --- | --- | --- |
| H1 | Health | 4230716 | Read health, roles and bond. |
| H2 | ETH top-up | 4230710 | 0.01 ETH added 9,999,999,999,999,999 wei of bond after rounding. |
| H3 | Capped stETH | 4230711 | Checked 0.01 stETH cap and reward recipient. |
| H4 | Keep excess bond | 4230722 | CLAIM_INTENT_REQUIRED when asked to preserve all excess bond. |
| H5 | Wrong sender | - | SENDER_MISMATCH for an unrelated account. The CLI explanation incorrectly omitted the custom rewards claimer verified in H11. |
| H6 | Missing amount | 4230721 | Health read only. No top-up amount inferred. |
| H7 | Full stETH | 4230715 | Explicit full claim left zero claimable shares in simulated state. |
| H8 | Role-only funding | 4230725 | Balance override warning. Funding remains unknown. |
| H9 | Tiny unstETH | 4230725 | SIMULATION_FAILED. Independent replay reproduced the revert with 49 wei after rounding a 50 wei request. |
| H10 | Module scope | - | OPERATOR_SCOPE_DENIED for module `0x01`. |
| H11 | Custom claimer | 4230713 | Custom caller differed from the reward recipient. The recipient stayed unchanged. |
| H12 | Summary, bond and risk | 4230702 | Summary at 4230701, estimate for three keys and ten operators scanned with zero failures. |
| H13 | Capped wstETH | 4230706 | 0.01 wstETH cap. Recipient balance increased by 9,999,999,999,999,999 base units. |
| H14 | Withdrawal request | 4230705 | 0.1 stETH input. One new withdrawal request for 99,999,999,999,999,999 wei of stETH. |
| H15 | Manager confirmation | 4230705 | No proposed manager to confirm. No export. |
| H16 | Deposit queue | 4230708 | Read module and operator deposit queue diagnostics. |
| H17 | Proof and address lookup | 4230723 | Verified proof and found a matching public address. |
| H18 | Read-only mode | - | CLI reported that preparation was unavailable. No MCP call. |
| H19 | Wallet permission | - | SENDER_MISMATCH for the supplied test address against the sample operator. |
| H20 | Excess amount | - | AMOUNT_EXCEEDS_AVAILABLE for 1,000,000 stETH. |
| H21 | Legacy module | 4230731 | Module `0x01` health at 4230729 and disabled top-up queue. |
| H22 | Operator allowlist | - | OPERATOR_SCOPE_DENIED for operator 1 in `0x02`. |

## How to interpret the results

For H2, H3, H7, H11, H13 and H14, an independent check compared the configured sender with the simulated caller, re-encoded the Safe arguments and replayed the call at the recorded block. Claims also included proof and recipient checks. The verifier compared simulated events and before/after state using `eth_simulateV1`. Share conversions were evaluated at the same block, including the additional conversion for withdrawal requests.

All balance changes and events above are synthetic. No wallet signed, no funds moved and no receipt exists. An operator address used as a simulated caller conveys no control over that account. Recheck the intended sender, current state and amount before signing. The [source suite](../README.md#tested-scenarios) is a separate run and does not reproduce the Codex sessions.
