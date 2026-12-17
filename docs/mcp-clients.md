# MCP Client Configuration Guide

`lido-csm-mcp` speaks standard **Model Context Protocol (MCP) over `stdio`** and works with Claude Desktop, Cursor, OpenAI Codex, and the MCP Inspector.

## Choosing a Mode

- **`--mode read-only` (Default for on-demand checks)**: Registers only the **7 Part 1 inspection tools**. Part 2 unsigned transaction builders are completely disabled at startup.
- **`--mode full` (Opt-In Ops Preparation)**: Registers all 7 Part 1 tools plus the 3 Part 2 non-custodial unsigned transaction builders (annotated `readOnlyHint=False, destructiveHint=True`). Every prepared target is verified against the hard-pinned `LidoLocator`, and introducing new handover addresses (`propose`/`change`) remains **CLI-only** to prevent indirect prompt injection.

## Environment Variables

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `ETH_RPC_URL` | No | Public Mainnet fallback pool | Explicit Ethereum execution RPC URL (when set, Mainnet public RPCs are never silently appended; API keys are redacted from tool outputs and logs). |
| `LIDO_CSM_MODE` | No | `read-only` | Server/CLI mode (`read-only` or `full`). Overridden by `--mode`. |
| `LIDO_CSM_ADDRESS` | No | unset | Explicitly configured module. In 0.4.2, requests with an operator ID require this setting or a module argument. Module-wide calls and the CLI retain the 0x01 fallback. |
| `LIDO_CSM_OPERATOR_IDS` | No | *(unrestricted)* | Optional comma-separated allowlist of permitted Node Operator IDs for Part 2 transaction builders (e.g. `0,1`). Overridden by `--allowed-operators`. |
| `LIDO_CSM_SENDER` | No | unset | Public sending account or Safe address. Set this in the server environment. Without it, simulations use a role address and cannot verify your wallet. |
| `LIDO_CSM_OPERATOR_SCOPES` | No | unset | Restrict transactions to a comma-separated list such as `1:0x02:0,560048:0x01:34`. Each entry binds chain, module alias or full address, and ID. Both numeric and scoped allowlists must permit a request when set. |
| `LIDO_LOCATOR_ADDRESS` | No | Hard-pinned on Mainnet/Hoodi | Explicit `LidoLocator` override ONLY for custom/local devnets (Mainnet `1` and Hoodi `560048` always use official hard-pinned addresses). |
| `IPFS_GATEWAY_URL` | No | Pinata / w3s.link / ipfs.io | Optional primary IPFS gateway (`https://...` or loopback `http://127.0.0.1:...`). |

---

## Choosing a module in 0.4.2

Confirm the network, module and operator ID together. The configured RPC selects the network. Aliases select a module on that network. An ID alone is ambiguous. If the tool returns `MODULE_REQUIRED`, ask for the missing context before retrying. For `MODULE_NETWORK_MISMATCH`, check the RPC and full address. Never retry on a different chain without the user's direction.

MCP results identify the module source as `EXPLICIT`, `CONFIGURED` or `DEFAULT`. This describes the request, not account ownership. A configured module can be overridden by an explicit module. An ID allowlist alone cannot distinguish two modules with the same operator ID.

## Claude Desktop

Edit `claude_desktop_config.json`:

### Read-only checks (default)

```json
{
  "mcpServers": {
    "lido-csm": {
      "command": "lido-csm-mcp",
      "args": ["--mode", "read-only"],
      "env": {
        "ETH_RPC_URL": "https://ethereum-rpc.publicnode.com"
      }
    }
  }
}
```

### Scoped Full Ops Preparation (via `uvx` or `python -m`)

For these opt-in examples, replace `YOUR_OPERATOR_ID` with your numeric operator ID. An allowlist limits the IDs a builder will accept. It does not prove ownership. The `uvx` example runs the published package. For development features use the Python environment where you installed this checkout.

```json
{
  "mcpServers": {
    "lido-csm": {
      "command": "uvx",
      "args": ["lido-csm-mcp", "--mode", "full"],
      "env": {
        "ETH_RPC_URL": "https://ethereum-rpc.publicnode.com",
        "LIDO_CSM_OPERATOR_IDS": "YOUR_OPERATOR_ID"
      }
    }
  }
}
```

Using `python -m lido_csm_mcp`:

```json
{
  "mcpServers": {
    "lido-csm": {
      "command": "python",
      "args": ["-m", "lido_csm_mcp", "--mode", "full", "--allowed-operators", "YOUR_OPERATOR_ID"],
      "env": {
        "ETH_RPC_URL": "https://ethereum-rpc.publicnode.com"
      }
    }
  }
}
```

---

## Cursor

Add this read-only server to `.cursor/mcp.json` or `~/.cursor/mcp.json`. To enable transaction preparation instead, use one of the scoped full-mode examples above.

```json
{
  "mcpServers": {
    "lido-csm-readonly": {
      "command": "lido-csm-mcp",
      "args": ["--mode", "read-only"],
      "env": {
        "ETH_RPC_URL": "https://ethereum-rpc.publicnode.com"
      }
    }
  }
}
```

---

## OpenAI Codex CLI

Add to `~/.codex/config.toml`:

```toml
[mcp_servers.lido_csm]
command = "lido-csm-mcp"
args = ["--mode", "read-only"]

[mcp_servers.lido_csm.env]
ETH_RPC_URL = "https://ethereum-rpc.publicnode.com"
```

To enable Part 2 unsigned transaction preparation, switch to `args = ["--mode", "full"]` and set `LIDO_CSM_OPERATOR_IDS = "<your-id>"`.

In 0.4.2, specify the intended network and module. All three builders require `expected_chain_id`. For claims, a missing amount returns an intent preview unless `claim_all=true` explicitly includes excess bond. Ask the operator before choosing a full claim. Top-ups require an exact ETH amount. The MCP server never exports shell commands.

Stop on `OPERATOR_SCOPE_DENIED` or `CHAIN_MISMATCH`. Never try a substitute ID or module. On `CLAIM_INTENT_CONFLICT` or `AMOUNT_EXCEEDS_AVAILABLE`, ask the user to review their request.

Full mode exposes unsigned builders. Codex also applies its own approval policy. Use an interactive session to review the requested tool, module and operator. Non-interactive sessions with approvals disabled may block the call. A blocked request produces no transaction. A read-only balance query cannot replace that payload. See the [Codex CLI reference](https://developers.openai.com/codex/cli/reference/) for review modes.

---

## MCP Inspector (Interactive Local Testing)

Inspect registered tools, schemas, and live tool outputs in the browser:

```bash
# Default fail-closed read-only mode (7 Part 1 tools)
npx @modelcontextprotocol/inspector lido-csm-mcp

# Full mode (7 Part 1 + 3 Part 2 tools)
npx @modelcontextprotocol/inspector python -m lido_csm_mcp --mode full
```

---

## Example prompts

### Read-only checks

Use the public Node Operator ID for the selected module. The examples use `0` on Mainnet. For [Hoodi](operator-faq.md#how-do-i-check-hoodi), set the Hoodi RPC and supply the full module address or, in 0.4.2, the appropriate alias. The new explanations require 0.4.2 or later. Restart the server after changing its environment.

- “Why is 0x02 waiting? Show the chain ID and block. Separate protocol and module limits. Say what you cannot infer about my operator or the timing.”
- “Check operator 0 in 0x02. Does my bond or key status explain the wait? Show the evidence and the next check.”
- “For operator 0 in 0x01, compare current, required and claimable bond. Show locks, expiry and debt separately.”
- “Who owns operator 0 in 0x01? Show the current manager and rewards addresses, permission mode and any pending changes. Which address should I check against my ICS application?”
- “Estimate the additional bond for three more keys for operator 0 in 0x01.”
- “Verify rewards for operator 0 in 0x01. Explain the net claimable amount, fee splits and any warnings.”

### Unsigned transaction preparation (full mode only)

Replace `YOUR_OPERATOR_ID` with the same ID as the allowlist above and specify the intended module.

- “On Mainnet 0x01, prepare an unsigned 0.1 ETH top-up for operator YOUR_OPERATOR_ID. Show the exact value, target and Safe JSON.”
- “On Mainnet 0x01, prepare a full wstETH claim including all available excess bond for operator YOUR_OPERATOR_ID. Show the network, chain ID, target and Merkle block numbers, proof length and simulation result.”
- “If operator YOUR_OPERATOR_ID in 0x01 has a pending manager address, prepare a confirmation and show the expected caller.”

Introducing a new address requires the CLI. See the [operator FAQ](operator-faq.md) and [signing workflow](signing-workflow.md).
