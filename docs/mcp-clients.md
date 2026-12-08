# MCP Client Configuration Guide

`lido-csm-mcp` speaks standard **Model Context Protocol (MCP) over `stdio`** and works with Claude Desktop, Cursor, OpenAI Codex, and the MCP Inspector.

## Choosing a Mode

- **`--mode read-only` (Recommended for Monitoring & Alerting)**: Registers only the 6 Part 1 inspection tools. Part 2 unsigned transaction builders are completely disabled at startup.
- **`--mode full` (Ops Preparation)**: Registers all 6 Part 1 tools plus the 3 Part 2 non-custodial unsigned transaction builders. Still zero-private-key and never broadcasts transactions.

## Environment Variables

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `ETH_RPC_URL` | No | Public Mainnet fallback pool | Preferred Ethereum execution RPC URL (recommended: your own node or dedicated provider). |
| `LIDO_CSM_MODE` | No | `full` | Server/CLI mode (`read-only` or `full`). Overridden by `--mode`. |
| `LIDO_CSM_ADDRESS` | No | `0x01` | Default module alias (`0x01`, `0x02`) or custom `CSModule` address. Overridden by `--module` / `module` tool arg. |
| `IPFS_GATEWAY_URL` | No | Pinata / w3s.link / ipfs.io | Optional primary IPFS gateway (`https://...` or loopback `http://127.0.0.1:...`). |

---

## Claude Desktop

Edit `claude_desktop_config.json`:

### Read-Only Monitoring (Recommended)

Using the installed console script (`lido-csm-mcp`):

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

### Full Ops Preparation (via `uvx` or `python -m`)

Using `uvx` (zero manual virtualenv setup):

```json
{
  "mcpServers": {
    "lido-csm": {
      "command": "uvx",
      "args": ["lido-csm-mcp", "--mode", "full"],
      "env": {
        "ETH_RPC_URL": "https://ethereum-rpc.publicnode.com"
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
      "args": ["-m", "lido_csm_mcp", "--mode", "full"],
      "env": {
        "ETH_RPC_URL": "https://ethereum-rpc.publicnode.com"
      }
    }
  }
}
```

---

## Cursor

Add to `.cursor/mcp.json` (project-level) or `~/.cursor/mcp.json` (user-level):

```json
{
  "mcpServers": {
    "lido-csm-readonly": {
      "command": "lido-csm-mcp",
      "args": ["--mode", "read-only"],
      "env": {
        "ETH_RPC_URL": "https://ethereum-rpc.publicnode.com"
      }
    },
    "lido-csm-ops": {
      "command": "python",
      "args": ["-m", "lido_csm_mcp", "--mode", "full"],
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

To enable Part 2 unsigned transaction preparation, change `args = ["--mode", "full"]` or use `command = "uvx"` with `args = ["lido-csm-mcp", "--mode", "full"]`.

---

## MCP Inspector (Interactive Local Testing)

Inspect registered tools, schemas, and live tool outputs in the browser:

```bash
# Read-only mode (6 Part 1 tools)
npx @modelcontextprotocol/inspector lido-csm-mcp --mode read-only

# Full mode (6 Part 1 + 3 Part 2 tools)
npx @modelcontextprotocol/inspector python -m lido_csm_mcp --mode full
```

---

## Example Prompts

### Part 1 — Diagnostics (`read-only` or `full`)

- *"Give me a side-by-side summary of Lido `0x01` and `0x02` CSM v3 modules."*
- *"Check the health of Node Operator #42 on `0x01` CSM. Are there any bond deficits, unbonded keys, stuck validators, or locked bonds?"*
- *"Find all Node Operator IDs controlled by `0xYourAddressHere` on `0x02` CSM."*
- *"How much additional bond do I need to upload 3 new validator keys for Node Operator #42?"*
- *"Scan the first 200 operators on `0x01` CSM and list any flagged `ACTION_REQUIRED`."*
- *"Fetch and verify the IPFS Merkle proof for Node Operator #42 and tell me the exact net claimable stETH."*

### Part 2 — Non-Custodial Ops Preparation (`full` only)

- *"Prepare a bond top-up transaction for Node Operator #34 to cover its exact deficit, and give me the Safe Transaction Builder JSON."*
- *"Prepare a rebase-safe full rewards claim in `wsteth` for Node Operator #42 and output the `cast send --ledger` command."*
- *"Prepare a `confirm` handover transaction for the pending manager address on Node Operator #42."*
