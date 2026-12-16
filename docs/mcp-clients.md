# MCP Client Configuration Guide

`lido-csm-mcp` speaks standard **Model Context Protocol (MCP) over `stdio`** and works with Claude Desktop, Cursor, OpenAI Codex, and the MCP Inspector.

## Choosing a Mode

- **`--mode read-only` (Default, Fail-Closed — Recommended for Monitoring & Alerting)**: Registers only the **7 Part 1 inspection tools**. Part 2 unsigned transaction builders are completely disabled at startup.
- **`--mode full` (Opt-In Ops Preparation)**: Registers all 7 Part 1 tools plus the 3 Part 2 non-custodial unsigned transaction builders (annotated `readOnlyHint=False, destructiveHint=True`). Every prepared target is verified against the hard-pinned `LidoLocator`, and introducing new handover addresses (`propose`/`change`) remains **CLI-only** to prevent indirect prompt injection.

## Environment Variables

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `ETH_RPC_URL` | No | Public Mainnet fallback pool | Explicit Ethereum execution RPC URL (when set, Mainnet public RPCs are never silently appended; API keys are redacted from tool outputs and logs). |
| `LIDO_CSM_MODE` | No | `read-only` | Server/CLI mode (`read-only` or `full`). Overridden by `--mode`. |
| `LIDO_CSM_ADDRESS` | No | `0x01` | Default module alias (`0x01`, `0x02`) or custom `CSModule` address. Honored by all 10 MCP tools when `module` is omitted. |
| `LIDO_CSM_OPERATOR_IDS` | No | *(unrestricted)* | Optional comma-separated allowlist of permitted Node Operator IDs for Part 2 transaction builders (e.g. `0,34`). Overridden by `--allowed-operators`. |
| `LIDO_LOCATOR_ADDRESS` | No | Hard-pinned on Mainnet/Hoodi | Explicit `LidoLocator` override ONLY for custom/local devnets (Mainnet `1` and Hoodi `560048` always use official hard-pinned addresses). |
| `IPFS_GATEWAY_URL` | No | Pinata / w3s.link / ipfs.io | Optional primary IPFS gateway (`https://...` or loopback `http://127.0.0.1:...`). |

---

## Claude Desktop

Edit `claude_desktop_config.json`:

### Read-Only Monitoring (Default, Recommended)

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

Pin your own operator IDs via `LIDO_CSM_OPERATOR_IDS` so Part 2 builders refuse any other operator ID:

```json
{
  "mcpServers": {
    "lido-csm": {
      "command": "uvx",
      "args": ["lido-csm-mcp", "--mode", "full"],
      "env": {
        "ETH_RPC_URL": "https://ethereum-rpc.publicnode.com",
        "LIDO_CSM_OPERATOR_IDS": "34"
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
      "args": ["-m", "lido_csm_mcp", "--mode", "full", "--allowed-operators", "34"],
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
        "ETH_RPC_URL": "https://ethereum-rpc.publicnode.com",
        "LIDO_CSM_OPERATOR_IDS": "34"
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

## Example Prompts

### Part 1 — Diagnostics (`read-only` or `full`)

- *"Give me a side-by-side summary of Lido `0x01` and `0x02` CSM v3 modules, including Priority 5 deposit queue and 0x02 top-up queue capacity."*
- *"Diagnose why `0x02` CSM validator keys are waiting for deposits."*
- *"Check the health of Node Operator #42 on `0x01` CSM. Are there any bond deficits, unbonded keys, stuck validators, or locked bonds?"*
- *"Find all Node Operator IDs controlled by `0xYourAddressHere` on `0x02` CSM."*
- *"How much additional bond do I need to upload 3 new validator keys for Node Operator #42?"*
- *"Scan the first 200 operators on `0x01` CSM and list any flagged `ACTION_REQUIRED`."*
- *"Fetch and verify the IPFS Merkle proof for Node Operator #42 and tell me the exact net claimable stETH after FeeSplits."*

### Part 2 — Non-Custodial Ops Preparation (`full` only)

- *"Prepare a bond top-up transaction for Node Operator #34 to cover its exact deficit, and show me the `ledger_verification` grouped target address and Safe JSON."*
- *"Prepare a rebase-safe full rewards claim in `wsteth` for Node Operator #42 and output the `cast send --ledger` command."*
- *"Prepare a `confirm` handover transaction for the already-pending on-chain manager address on Node Operator #42."* *(Note: proposing or changing to a brand-new address is intentionally CLI-only.)*
