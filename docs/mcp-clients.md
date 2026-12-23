# Configure an MCP client

Connect your client to `lido-csm-mcp` over standard input and output (stdio). Start in read-only mode to inspect a module without connecting a wallet.

If you only need one report, use the [operator CLI](operator-faq.md) directly.

## Before you start

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and verify that your client can run `uvx`.
2. Check the package version in a terminal.

   ```bash
   uvx lido-csm-mcp@0.5.1 --version
   ```

3. Choose your client and add its configuration. Restart the server after changing any settings.

[OpenAI Codex CLI](#openai-codex-cli) · [Claude Desktop](#claude-desktop) · [Cursor](#cursor) · [MCP Inspector](#mcp-inspector-interactive-local-testing)

The examples use Ethereum Mainnet (`1`) and module `0x02`. For another network, see [Choose a module](#choosing-a-module-in-042). If you already installed the package, use `lido-csm-mcp` as the command and remove `lido-csm-mcp@0.5.1` from the arguments.

## Choosing a mode

| Mode | Tools available |
| --- | --- |
| `read-only` (default) | Eight inspection tools (including `get_operator_portfolio`). The server omits all transaction builders. |
| `full` | The same eight tools plus three builders (11 total) for unsigned bond top-ups, claims, and address handovers. |

Neither mode signs or broadcasts transactions. Never put a private key or recovery phrase in a prompt, configuration file, or environment variable. To prepare a transaction, [limit the builder to your operator](#limit-transaction-preparation-to-one-operator) first.

## OpenAI Codex CLI

Add the following entry to [`~/.codex/config.toml`](https://developers.openai.com/codex/mcp/).

```toml
[mcp_servers.lido_csm]
command = "uvx"
args = ["lido-csm-mcp@0.5.1", "--mode", "read-only"]

[mcp_servers.lido_csm.env]
ETH_RPC_URL = "https://ethereum-rpc.publicnode.com"
LIDO_CSM_CHAIN_ID = "1"
LIDO_CSM_ADDRESS = "0x02"
```

Try a [read-only prompt](#read-only-checks). Codex applies its own [approval policy](https://developers.openai.com/codex/cli/reference/) independently of the server mode. If a client blocks a builder, review the request interactively. Do not reconstruct a transaction from a balance query.

## Claude Desktop

### Read-only checks (default)

Add the `lido-csm` entry to `claude_desktop_config.json`. If you already have an `mcpServers` object, keep your other entries.

```json
{
  "mcpServers": {
    "lido-csm": {
      "command": "uvx",
      "args": ["lido-csm-mcp@0.5.1", "--mode", "read-only"],
      "env": {
        "ETH_RPC_URL": "https://ethereum-rpc.publicnode.com",
        "LIDO_CSM_CHAIN_ID": "1",
        "LIDO_CSM_ADDRESS": "0x02"
      }
    }
  }
}
```

## Cursor

Use the [same JSON configuration](#read-only-checks-default) in `.cursor/mcp.json` for one project or `~/.cursor/mcp.json` for all projects. Keep private RPC credentials out of shared project files.

## MCP Inspector (interactive local testing)

If you have Node.js and `npx`, launch the [MCP Inspector](https://modelcontextprotocol.io/docs/tools/inspector) with the read-only server.

```bash
npx @modelcontextprotocol/inspector uvx lido-csm-mcp@0.5.1 --mode read-only
```

Connect using stdio, list the tools, and confirm that eight inspection tools are registered. Call `get_csm_module_summary` with `{"module":"0x02"}`. Check the returned `chain_id` and `block_number`.

## Choosing a module in 0.4.2

The RPC endpoint selects the network. A module alias (`0x01` or `0x02`) resolves on that network. For [Hoodi](operator-faq.md#how-do-i-check-hoodi), switch `ETH_RPC_URL` to a Hoodi execution RPC, update `LIDO_CSM_CHAIN_ID` to `"560048"` (if set), and verify that `chain_id` is `560048`. In `full` mode, also update `LIDO_CSM_OPERATOR_SCOPES` to use `560048:` entries and pass `expected_chain_id=560048`.

An operator ID is unique only within its network and module. The `module_source` field records how the server selected the module.

| Source | How the request was resolved |
| --- | --- |
| `EXPLICIT` | The tool's `module` argument takes precedence over the server configuration. |
| `CONFIGURED` | The server used `LIDO_CSM_ADDRESS`. |
| `DEFAULT` | A module-wide request used `0x01`. Operator-specific MCP requests need an explicit or configured module. |

The CLI retains its `0x01` fallback. Setting a default module does not restrict which modules a caller can request.

<a id="scoped-full-ops-preparation-via-uvx-or-python--m"></a>

## Limit transaction preparation to one operator

Use full mode only when you want to review an unsigned transaction. In the examples below, replace `YOUR_OPERATOR_ID` with your numeric operator ID and `PUBLIC_SENDER_ADDRESS` with the public address of the account or Safe that will send the transaction.

The scope `1:0x02:YOUR_OPERATOR_ID` restricts the builders to that Mainnet operator in `0x02`. A scope controls access to the builder. It cannot establish wallet ownership or contract permissions.

### Codex configuration

Replace the read-only entry with this configuration.

```toml
[mcp_servers.lido_csm]
command = "uvx"
args = ["lido-csm-mcp@0.5.1", "--mode", "full"]

[mcp_servers.lido_csm.env]
ETH_RPC_URL = "https://ethereum-rpc.publicnode.com"
LIDO_CSM_CHAIN_ID = "1"
LIDO_CSM_ADDRESS = "0x02"
LIDO_CSM_OPERATOR_SCOPES = "1:0x02:YOUR_OPERATOR_ID"
LIDO_CSM_SENDER = "PUBLIC_SENDER_ADDRESS"
```

### Claude Desktop and Cursor configuration

```json
{
  "mcpServers": {
    "lido-csm": {
      "command": "uvx",
      "args": ["lido-csm-mcp@0.5.1", "--mode", "full"],
      "env": {
        "ETH_RPC_URL": "https://ethereum-rpc.publicnode.com",
        "LIDO_CSM_CHAIN_ID": "1",
        "LIDO_CSM_ADDRESS": "0x02",
        "LIDO_CSM_OPERATOR_SCOPES": "1:0x02:YOUR_OPERATOR_ID",
        "LIDO_CSM_SENDER": "PUBLIC_SENDER_ADDRESS"
      }
    }
  }
}
```

All three MCP builders require `expected_chain_id`. Top-ups require an exact ETH amount. Omitting the amount on a claim returns a preview. Set `claim_all=true` only when the operator explicitly wants to withdraw all available funds, including excess bond.

The MCP server does not export shell commands. Proposing or changing a handover address requires the local CLI. Review the [signing workflow](signing-workflow.md) before using any exported transaction.

## Environment variables

All settings are optional. Set them in the server environment, then restart the server.

| Variable | Default | Effect |
| --- | --- | --- |
| `ETH_RPC_URL` | Public Mainnet RPC pool | Selects the execution RPC. An explicit URL disables the default pool. |
| `LIDO_CSM_CHAIN_ID` | Unset | Fail-closed network lock: strict positive ASCII decimal integer within `uint256` range (`1..2^256-1`), with no leading zeros, whitespace, signs, or hex prefixes (e.g. `1` or `560048`). Rejects malformed values at startup/entry (`INVALID_CHAIN_ID`), blocks RPC or `expected_chain_id` mismatches (`CHAIN_MISMATCH`), and intersects with `LIDO_CSM_OPERATOR_SCOPES`. Does not exempt MCP `expected_chain_id`. |
| `LIDO_CSM_MODE` | `read-only` | Selects the server or CLI mode. The `--mode` flag takes precedence. |
| `LIDO_CSM_ADDRESS` | Unset | Sets a module alias or full contract address. An explicit module takes precedence. |
| `LIDO_CSM_OPERATOR_IDS` | Unrestricted | Allows comma-separated numeric IDs, such as `0,1`, across modules. The `--allowed-operators` flag takes precedence. |
| `LIDO_CSM_OPERATOR_SCOPES` | Unrestricted | Allows comma-separated `chain:module:operator` entries. The module can be an alias or full address. If both allowlists are configured, both must permit the request. |
| `LIDO_CSM_SENDER` | Unset | Simulates from the configured public account or Safe. Without it, a role-based simulation cannot verify your wallet or funding. |
| `LIDO_LOCATOR_ADDRESS` | Pinned on Mainnet and Hoodi | Supplies a locator for custom networks. Mainnet and Hoodi always use their pinned locators. |
| `IPFS_GATEWAY_URL` | Pinata, w3s.link, ipfs.io | Sets a primary HTTPS gateway. HTTP is permitted only on loopback. |

## Troubleshooting

| Result | What to do |
| --- | --- |
| `MODULE_REQUIRED` | Confirm the operator's module and supply it explicitly. |
| `MODULE_NETWORK_MISMATCH` | Check the RPC network and full module address together. |
| `INVALID_CHAIN_ID` | Set `LIDO_CSM_CHAIN_ID` to a positive ASCII decimal integer with no whitespace or prefix (e.g. `1` or `560048`), or unset it. |
| `CHAIN_REQUIRED` or `CHAIN_MISMATCH` | Confirm the intended network and supply its chain ID; verify `ETH_RPC_URL` matches `LIDO_CSM_CHAIN_ID` and `expected_chain_id`. Never switch networks automatically. |
| `OPERATOR_SCOPE_DENIED` | Stop and review the configured allowlists. Keep the original operator ID and module. |
| `SENDER_MISMATCH` | Check the sender against [eligible callers](operator-faq.md#who-can-claim-rewards-and-who-receives-them) for a claim, or the required caller for a handover. |
| `CLAIM_INTENT_REQUIRED`, `CLAIM_INTENT_CONFLICT`, or `AMOUNT_EXCEEDS_AVAILABLE` | Review the claim preview and confirm the requested amount. Never infer consent to withdraw excess bond. |

## Example prompts

### Read-only checks

These examples use public operator ID `0`. Substitute your own ID and module together.

- “On Mainnet, check operator 0 in 0x02. Is there anything I can fix while my keys wait for a deposit? Show the block and separate operator constraints from module and protocol conditions.”
- “Check operator 0 in Mainnet 0x02. Show my current and required bond, any locks or debt, and the extra bond needed for three more keys.”
- “For Mainnet 0x02 operator 0, compare the owner, eligible reward callers, and payout recipient. Flag any pending changes or incomplete checks.”
- “Build a read-only portfolio health brief across Mainnet 0x01 and 0x02 for my public address `0x...` (or explicit operators `0x01:0` and `0x02:0`). Show non-offsetting bond shortfall, locked bond, and claimable rewards in both stETH and wstETH.”

### Unsigned transaction preparation (full mode only)

Replace `YOUR_OPERATOR_ID` with the ID in your configured scope.

- “On Mainnet, chain ID 1, prepare an unsigned 0.1 ETH bond top-up for operator YOUR_OPERATOR_ID in 0x02. Show the target, sender, and exact value.”
- “On Mainnet, chain ID 1, preview the stETH claim for operator YOUR_OPERATOR_ID in 0x02. Show the fee splits and excess bond. Do not prepare a full withdrawal.”
