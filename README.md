# lido-csm-mcp

[![CI](https://github.com/kannon007/lido-csm-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/kannon007/lido-csm-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/lido-csm-mcp)](https://pypi.org/project/lido-csm-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/lido-csm-mcp)](https://pypi.org/project/lido-csm-mcp/)
[![License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Check deposit delays, bond health and rewards for Lido Community Staking Module (CSM) operators from the command line or an MCP client. Supports `0x01` and `0x02` on Ethereum Mainnet and Hoodi.

[Quick start](#quick-start) · [Operator FAQ](docs/operator-faq.md) · [MCP setup](docs/mcp-clients.md) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md)

## Quick start

**Waiting for a deposit?** Use [uv](https://docs.astral.sh/uv/) to check the Mainnet `0x02` module. You can run this on a separate computer without connecting a wallet, validator client or AI service.

```bash
uvx lido-csm-mcp@0.5.1 --mode read-only --cli queue-diag --module 0x02
```

Check `chain_id` and `block_number` first. The default RPC pool connects to Mainnet. If you set `ETH_RPC_URL`, the command uses that network. RPC providers can see the queries.

To include your bond and keys, replace `0` with your [CSM operator ID](docs/operator-faq.md#how-do-i-find-my-operator-id) in the selected module.

```bash
uvx lido-csm-mcp@0.5.1 --mode read-only --cli queue-diag 0 --module 0x02
```

### Read the result

Start with `diagnosis.constraints` and `diagnosis.next_steps`. This excerpt comes from a separate [Hoodi](docs/operator-faq.md#how-do-i-check-hoodi) check of operator 0 at block 4231113.

```json
{
  "constraints": {
    "protocol": [],
    "module": ["NO_DEPOSITABLE_KEYS_IN_MODULE"],
    "operator": ["OPERATOR_NO_DEPOSITABLE_KEYS"]
  },
  "operator_assessment": "REVIEW_REQUIRED",
  "top_up_queue_status": "AVAILABLE"
}
```

The module had room for validator top-ups, but this operator had no keys eligible for an initial deposit. The next check was to compare added, vetted and already deposited keys. The snapshot cannot show a validator’s queue position or predict activation time.

## Installation

For repeated use, install the CLI with Python 3.10 or later.

```bash
python -m pip install --upgrade lido-csm-mcp
lido-csm-mcp --version
```

Upgrading from 0.4.1? Review the [integration changes](CHANGELOG.md#042---2026-12-17) before using transaction builders.

## Common tasks

The examples use Mainnet `0x02` and public sample operator 0. Replace the ID and module together.

| Task | Command |
| --- | --- |
| Aggregate health, bond, locks & rewards across `0x01`/`0x02` | `lido-csm-mcp --cli portfolio PUBLIC_ADDRESS --format markdown` |
| Check bond, curve ID, locks, debt and account roles | `lido-csm-mcp --cli operator 0 --module 0x02` |
| Estimate the bond for three more keys | `lido-csm-mcp --cli bond 0 3 --module 0x02` |
| Compare claimable bond, rewards and fee splits | `lido-csm-mcp --cli rewards 0 --module 0x02` |
| Review module totals and queues | `lido-csm-mcp --cli summary --module 0x02` |

These checks run on demand as point-in-time read-only snapshots. For 24/7 exit monitoring and alerts (such as `lidofinance/sm-sentinel` or `RoundBeat`), see the [operator FAQ](docs/operator-faq.md#will-i-be-notified-about-exit-requests).

## MCP clients

Start the stdio server with `lido-csm-mcp --mode read-only`. This registers eight inspection tools (`11` tools total in `--mode full`). Supply the module for single-operator requests or configure `LIDO_CSM_ADDRESS`.

See [client configuration](docs/mcp-clients.md) for Codex, Cursor and Claude Desktop, or use the [CLI and MCP reference](docs/reference.md) to compare commands and parameters.

## Unsigned transactions

Transaction preparation requires `--mode full`. The server never signs or broadcasts. A simulation can use an operator role when no wallet is configured. Set `LIDO_CSM_SENDER` to the public account or Safe that would send the transaction to check that specific caller.

> [!IMPORTANT]
> A claim without an amount returns a preview. An explicit `--claim-all` can withdraw excess bond as well as rewards. Verify the recipient and amount before signing.

Read the [signing workflow](docs/signing-workflow.md) and [claim review checklist](docs/reference.md#verify-an-unsigned-claim) before preparing a transaction.

## Tested scenarios

The zero-mock test suite contains 302 tests (266 deterministic/loopback tests and 36 tests marked `live`), verified locally on Python 3.13 for 0.5.1 (prior [0.5.0 Release CI](https://github.com/kannon007/lido-csm-mcp/actions/runs/50742665933) verified Python 3.10–3.13).

| Area | Coverage |
| --- | --- |
| Network reads | Mainnet and Hoodi module data, operator health, deposit queues and IPFS reward proofs |
| Hoodi simulations | ETH bond top-up, stETH and wstETH claims, unstETH withdrawal request, custom rewards claimer |
| Safeguards | Missing intent, insufficient permissions, operator scope, amount limits and reverted calls |
| Local integration | CLI exits, MCP stdio, RPC failover, malformed trees and HTTP redirects |

The [0.4.2 verification report](docs/verification-0.4.2.md) records build identifiers, sample blocks and limitations. No live signing, hardware display verification, validator operation or withdrawal settlement was tested.

## Contributing

See the [architecture](docs/architecture.md) and [contributor guide](AGENTS.md). To run the local tests from a checkout, use a virtual environment and run the following commands.

```bash
python -m pip install -e ".[dev]"
python -m pytest -m "not live"
```

Run `python -m pytest` for the full suite with network access. Follow the [security policy](SECURITY.md) for sensitive reports.

## License

[MIT](LICENSE)
