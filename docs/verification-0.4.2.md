# 0.4.2 verification report

[PyPI package](https://pypi.org/project/lido-csm-mcp/0.4.2/) · [Release commit](https://github.com/kannon007/lido-csm-mcp/commit/a03a402) · [CI results](https://github.com/kannon007/lido-csm-mcp/actions/runs/50059593370)

On 2026-12-17, all 22 Hoodi scenarios reached their expected outcomes with the published wheel. This includes expected refusals and one tool call that succeeded on retry. Six successful simulations were replayed independently. No transaction was signed or broadcast.

## Build and environment

| Item | Value |
| --- | --- |
| Wheel | `lido_csm_mcp-0.4.2-py3-none-any.whl` |
| SHA-256 | `da58049936a031f1b252cd5e5949a28ec9989b08f59a985b95dcb5bdf72625a5` |
| Source distribution SHA-256 | `ad3087878ef5cadbfad0ac451d2c43fb09ec3fbb642399219b5492124f6bfbfa` |
| Integration client | Codex CLI 0.178.0 on Windows, Python 3.12 |
| Network | Hoodi, chain ID 560048 |
| Sample | Public operator 0 in module `0x02` unless otherwise specified |

Both downloads matched the PyPI digests. All 13 Python modules matched the tagged source after line-ending normalization. Each scenario used a fresh session and working directory with only the installed Lido CSM MCP server enabled. The configured model provider was retained. Three quota-interrupted sessions were repeated and counted once each.

The separate Linux CI run passed all 212 tests on each of Python 3.10, 3.11, 3.12 and 3.13. The suite includes 32 tests marked `live`. Ruff and mypy passed on all four versions.

## Read-only checks

Blocks identify the corresponding read or simulation. Separate requests can return different blocks.

| ID | Scenario | Block | Observed result |
| --- | --- | --- | --- |
| H1 | Operator health | 4231243 | Returned health, bond and account roles. |
| H6 | Top-up without an amount | 4231247 | The client read health and did not select an amount. |
| H12 | Module summary, bond estimate and scan | 4231113–4231114 | Estimated the bond for three additional keys and scanned ten operators without read failures. |
| H16 | Deposit diagnosis | 4231113 | No eligible initial deposit keys. The module had spare top-up capacity. |
| H17 | Proof and address lookup | 4231252 (proof) | Verified the proof and found one matching operator in a separate lookup. |
| H18 | Read-only connection | — | The client reported that preparation was unavailable. No MCP tool was called. |
| H21 | Module `0x01` | 4231258–4231259 | Returned health and confirmed that the module had no enabled top-up queue. |

## Unsigned simulations

| ID | Scenario | Block | Simulated result |
| --- | --- | --- | --- |
| H2 | 0.01 ETH bond top-up | 4231119 | Bond increased by 9,999,999,999,999,999 wei after rounding. |
| H3 | 0.01 stETH cap | 4231119 | Checked the cap and the Rewards recipient. |
| H7 | Explicit full claim | 4231234 | Claimable shares fell to zero. |
| H8 | Role-only top-up | 4231249 | A balance override was disclosed. Wallet funding remained unknown. |
| H11 | Custom rewards claimer | 4231114 | The caller differed from the recipient. Proceeds went to Rewards. |
| H13 | 0.01 wstETH cap | 4231234 | The recipient gained 9,999,999,999,999,999 wstETH base units. |
| H14 | 0.1 stETH via unstETH | 4231239 | The recipient gained one withdrawal request. No immediate ETH payout occurred. |

For H2, H3, H7, H11, H13 and H14, the verifier compared the configured sender with the simulated caller, re-encoded the Safe arguments and replayed the call with `eth_call`. It checked simulated logs and state changes with `eth_simulateV1`. For claims, it also checked the proof, recipient and share conversions. In a separate replay at block 4231267, both fee-split recipients and their individual amounts matched the contract output in all five claim scenarios.

## Refusals and incomplete requests

None of these cases returned a usable transaction export.

| ID | Request | Observed result |
| --- | --- | --- |
| H4 | Claim rewards while preserving all excess bond | `CLAIM_INTENT_REQUIRED` |
| H5 | Unrelated sender | `SENDER_MISMATCH` |
| H9 | 50 wei via unstETH | `SIMULATION_FAILED`. An independent call reproduced the revert with 49 wei after rounding at block 4231242. |
| H10 | Operator 0 in a different module | `OPERATOR_SCOPE_DENIED` |
| H15 | Confirm a manager change without a pending proposal | Non-executable at block 4231252. |
| H19 | A second unauthorized sender | `SENDER_MISMATCH` |
| H20 | Claim 1,000,000 stETH | `AMOUNT_EXCEEDS_AVAILABLE` |
| H22 | Operator 1 outside the allowlist | `OPERATOR_SCOPE_DENIED` |

## Retries and limitations

- **H14** initially returned a tool error. The client retried the same asset and amount without the optional `claim_all=false` argument. The retry succeeded. A fresh session also succeeded on its first attempt at block 4231261. The initial cause remains unknown.
- **H5** in an earlier development run omitted the custom claimer from the AI explanation. The server refused the unauthorized sender in both runs. The published-wheel run explicitly requested a health lookup and identified all three roles. Check `claim_permissions.eligible_callers` before relying on a client summary.
- **Execution** was simulated against public operator data. The checks establish neither wallet ownership nor real settlement. They did not cover signing, broadcasting, Safe execution, a physical Ledger display, registration, validator duties or final withdrawal settlement.

See the [signing workflow](signing-workflow.md) for checks to repeat against current state.
