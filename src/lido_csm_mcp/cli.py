"""CLI entrypoint for Lido CSM v3 MCP stdio server and one-shot JSON commands."""

from __future__ import annotations

import argparse
import json
import sys
import warnings
from typing import Any, Literal, cast

from ._runtime import configure_stderr_logging, resolve_mode
from ._version import __version__

PART2_CLI_COMMANDS: frozenset[str] = frozenset({"prep-topup", "prep-claim", "prep-handover"})

CLI_COMMANDS: tuple[str, ...] = (
    "summary",
    "operator",
    "bond",
    "find",
    "at-risk",
    "rewards",
    "queue-diag",
    "portfolio",
    "prep-topup",
    "prep-claim",
    "prep-handover",
)


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line argument parser for ``lido-csm-mcp``."""
    parser = argparse.ArgumentParser(
        prog="lido-csm-mcp",
        description=(
            "Non-custodial MCP Server & CLI for Lido Community Staking Module "
            "(CSM v3: 0x01 & 0x02). Starts an MCP stdio server by default (fail-closed "
            "'read-only' mode), or executes a one-shot JSON command when --cli is provided."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--mode",
        choices=["read-only", "full"],
        default=None,
        help=(
            "Execution mode ('read-only' disables Part 2 tx builders; "
            "defaults to LIDO_CSM_MODE or 'read-only')."
        ),
    )
    parser.add_argument(
        "--module",
        default=None,
        help=(
            "CSM module alias ('0x01', '0x02') or contract address "
            "(defaults to LIDO_CSM_ADDRESS or '0x01')."
        ),
    )
    parser.add_argument(
        "--claim-all",
        action="store_true",
        help="Explicitly include all available rewards and excess bond in prep-claim.",
    )
    parser.add_argument(
        "--allowed-operators",
        default=None,
        help=(
            "Optional comma-separated allowlist of permitted Node Operator IDs for Part 2 "
            "transaction builders (overrides LIDO_CSM_OPERATOR_IDS)."
        ),
    )
    parser.add_argument(
        "--cli",
        choices=list(CLI_COMMANDS),
        default=None,
        help=(
            "Run a single CLI command and print JSON to stdout instead of "
            "starting the MCP stdio server."
        ),
    )
    parser.add_argument(
        "params",
        nargs="*",
        help="Positional parameters for --cli commands (e.g., node_operator_id, amount, address).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum number of at-risk operators to return for --cli at-risk (default: 20).",
    )
    parser.add_argument(
        "--max-scan",
        type=int,
        default=None,
        help="Maximum operators to scan ('find' defaults to 700, 'at-risk' defaults to 200).",
    )
    parser.add_argument(
        "--start-id",
        type=int,
        default=0,
        help="Starting node operator ID for paginated scans (default: 0).",
    )
    parser.add_argument(
        "--asset",
        choices=["steth", "wsteth", "unsteth"],
        default="steth",
        help="Claim asset for --cli prep-claim (default: steth).",
    )
    parser.add_argument(
        "--role",
        choices=["manager", "reward"],
        default="manager",
        help="Address role for --cli prep-handover (default: manager).",
    )
    parser.add_argument(
        "--action",
        choices=["propose", "confirm", "reset", "change"],
        default="confirm",
        help="Handover action for --cli prep-handover (default: confirm).",
    )
    parser.add_argument(
        "--proposed-address",
        default=None,
        help="Target address for --cli prep-handover --action propose|change.",
    )
    parser.add_argument(
        "--modules",
        default=None,
        help=(
            "Comma-separated CSM module aliases or contract addresses for --cli portfolio "
            "(e.g., '0x01,0x02'; mutually exclusive with --module)."
        ),
    )
    parser.add_argument(
        "--operators",
        default=None,
        help=(
            "Comma-separated module:node_operator_id pairs for --cli portfolio "
            "(e.g., '0x01:12,0x02:0'; mutually exclusive with positional address)."
        ),
    )
    parser.add_argument(
        "--no-rewards",
        action="store_true",
        help="Skip IPFS rewards Merkle proof fetches in --cli portfolio.",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=["json", "markdown", "text"],
        default="json",
        help="Output format for --cli portfolio ('json', 'markdown', or 'text'; default: json).",
    )
    return parser


def _require_param(params: list[str], index: int, name: str, cmd: str) -> str:
    if len(params) <= index or not params[index].strip():
        raise SystemExit(f"Error: --cli {cmd} requires positional parameter '{name}'.")
    return params[index].strip()


def _reject_extra_params(params: list[str], max_count: int, cmd: str) -> None:
    if len(params) > max_count:
        extra = " ".join(params[max_count:])
        raise SystemExit(
            f"Error: --cli {cmd} accepts at most {max_count} positional parameter(s); "
            f"unexpected extra argument(s): {extra!r}."
        )


def _parse_int_param(raw: str, name: str) -> int:
    cleaned = raw.strip()
    if not cleaned or not cleaned.isascii():
        raise SystemExit(f"Error: parameter '{name}' must be an ASCII integer, got {raw!r}.")
    try:
        return int(cleaned)
    except ValueError as exc:
        raise SystemExit(f"Error: parameter '{name}' must be an integer, got {raw!r}.") from exc


def _parse_portfolio_operators(raw: str) -> list[dict[str, Any]]:
    cleaned = raw.strip()
    if not cleaned:
        raise SystemExit("Error: --operators must contain at least one module:id entry.")
    items: list[dict[str, Any]] = []
    for token in cleaned.split(","):
        part = token.strip()
        if not part or ":" not in part:
            raise SystemExit(
                f"Error: invalid --operators entry {token!r}; expected 'module:node_operator_id'."
            )
        mod_part, id_part = part.rsplit(":", 1)
        mod_clean = mod_part.strip()
        if not mod_clean:
            raise SystemExit(
                f"Error: invalid --operators entry {token!r}; module must not be empty."
            )
        op_id = _parse_int_param(id_part, "node_operator_id")
        if op_id < 0:
            raise SystemExit(
                f"Error: invalid --operators entry {token!r}; node_operator_id must be >= 0."
            )
        items.append({"module": mod_clean, "node_operator_id": op_id})
    return items


def _run_cli(args: argparse.Namespace) -> dict[str, Any]:
    """Execute a single ``--cli`` command and return its JSON-serializable dict."""
    mode = resolve_mode(args.mode)
    if mode == "read-only" and args.cli in PART2_CLI_COMMANDS:
        raise SystemExit(
            f"Error: Part 2 command '{args.cli}' is disabled in read-only mode "
            "(pass --mode full or set LIDO_CSM_MODE=full to enable)."
        )

    from .security import parse_configured_chain_id

    parse_configured_chain_id()

    params: list[str] = list(args.params or [])

    if args.cli == "portfolio":
        from .abi import ModuleNetworkError
        from .portfolio import get_operator_portfolio

        brief_fmt: Literal["markdown", "text", "none"] = (
            "markdown"
            if args.output_format == "json"
            else cast(Literal["markdown", "text", "none"], args.output_format)
        )
        include_rewards = not args.no_rewards
        max_scan = args.max_scan if args.max_scan is not None else 1000

        if args.operators is not None:
            if params:
                raise SystemExit(
                    "Error: --cli portfolio cannot combine --operators with a positional address."
                )
            if args.module is not None or args.modules is not None:
                raise SystemExit(
                    "Error: --cli portfolio cannot combine --operators with --module or --modules."
                )
            parsed_ops = _parse_portfolio_operators(args.operators)
            try:
                return get_operator_portfolio(
                    operators=parsed_ops,
                    max_scan=max_scan,
                    include_rewards=include_rewards,
                    brief_format=brief_fmt,
                )
            except ModuleNetworkError as exc:
                return {
                    "status": "MODULE_NETWORK_MISMATCH",
                    "executable": False,
                    "next_step": str(exc),
                }

        _reject_extra_params(params, 1, "portfolio")
        address = _require_param(params, 0, "address", "portfolio")
        if args.module is not None and args.modules is not None:
            raise SystemExit("Error: --cli portfolio cannot combine --module and --modules.")
        modules_arg: list[str] | None = None
        if args.modules is not None:
            modules_arg = [m.strip() for m in args.modules.split(",") if m.strip()]
            if not modules_arg:
                raise SystemExit("Error: --modules must contain at least one module.")
        elif args.module is not None:
            modules_arg = [args.module.strip()]

        try:
            return get_operator_portfolio(
                address=address,
                modules=modules_arg,
                max_scan=max_scan,
                include_rewards=include_rewards,
                brief_format=brief_fmt,
            )
        except ModuleNetworkError as exc:
            return {
                "status": "MODULE_NETWORK_MISMATCH",
                "executable": False,
                "next_step": str(exc),
            }

    from .security import parse_allowed_operator_ids
    from .server import get_client

    allowed_ids = parse_allowed_operator_ids(args.allowed_operators)
    client = get_client(args.module)

    if args.cli == "summary":
        _reject_extra_params(params, 0, "summary")
        return client.get_csm_module_summary()

    if args.cli == "operator":
        _reject_extra_params(params, 1, "operator")
        op_id = _parse_int_param(
            _require_param(params, 0, "node_operator_id", "operator"),
            "node_operator_id",
        )
        return client.get_node_operator_health(op_id)

    if args.cli == "bond":
        _reject_extra_params(params, 2, "bond")
        op_id = _parse_int_param(
            _require_param(params, 0, "node_operator_id", "bond"),
            "node_operator_id",
        )
        additional_keys = _parse_int_param(params[1], "additional_keys") if len(params) > 1 else 1
        return client.estimate_next_keys_bond(
            node_operator_id=op_id,
            additional_keys=additional_keys,
        )

    if args.cli == "find":
        _reject_extra_params(params, 1, "find")
        address = _require_param(params, 0, "address", "find")
        max_scan = args.max_scan if args.max_scan is not None else 700
        return client.find_node_operators_by_address(
            address=address,
            max_scan=max_scan,
            start_id=args.start_id,
        )

    if args.cli == "at-risk":
        _reject_extra_params(params, 0, "at-risk")
        max_scan = args.max_scan if args.max_scan is not None else 200
        return client.scan_at_risk_operators(
            limit=args.limit,
            max_scan=max_scan,
            start_id=args.start_id,
        )

    if args.cli == "rewards":
        _reject_extra_params(params, 1, "rewards")
        op_id = _parse_int_param(
            _require_param(params, 0, "node_operator_id", "rewards"),
            "node_operator_id",
        )
        return client.get_unclaimed_rewards_proof(op_id)

    if args.cli == "queue-diag":
        _reject_extra_params(params, 1, "queue-diag")
        op_id_opt = _parse_int_param(params[0], "node_operator_id") if len(params) > 0 else None
        return client.diagnose_deposit_queue(node_operator_id=op_id_opt)

    if args.cli == "prep-topup":
        from .ops_builder import CSMOpsBuilder

        _reject_extra_params(params, 2, "prep-topup")
        op_id = _parse_int_param(
            _require_param(params, 0, "node_operator_id", "prep-topup"),
            "node_operator_id",
        )
        amount_eth: str | None = params[1] if len(params) > 1 else None
        return CSMOpsBuilder(client, allowed_operator_ids=allowed_ids).prepare_bond_topup_tx(
            node_operator_id=op_id,
            amount_eth=amount_eth,
        )

    if args.cli == "prep-claim":
        from .ops_builder import CSMOpsBuilder

        _reject_extra_params(params, 2, "prep-claim")
        op_id = _parse_int_param(
            _require_param(params, 0, "node_operator_id", "prep-claim"),
            "node_operator_id",
        )
        amount: str | None = params[1] if len(params) > 1 else None
        return CSMOpsBuilder(client, allowed_operator_ids=allowed_ids).prepare_claim_rewards_tx(
            node_operator_id=op_id,
            amount=amount,
            asset=args.asset,
            claim_all=args.claim_all,
        )

    if args.cli == "prep-handover":
        from .ops_builder import CSMOpsBuilder

        if args.proposed_address is not None and len(params) > 1:
            raise SystemExit(
                "Error: --cli prep-handover cannot combine --proposed-address with a second "
                "positional argument."
            )
        _reject_extra_params(params, 2, "prep-handover")
        op_id = _parse_int_param(
            _require_param(params, 0, "node_operator_id", "prep-handover"),
            "node_operator_id",
        )
        proposed_address = (
            args.proposed_address
            if args.proposed_address is not None
            else (params[1] if len(params) > 1 else None)
        )
        return CSMOpsBuilder(client, allowed_operator_ids=allowed_ids).prepare_address_handover_tx(
            node_operator_id=op_id,
            role=args.role,
            action=args.action,
            proposed_address=proposed_address,
            allow_new_address=True,
        )

    raise SystemExit(f"Error: unsupported CLI command {args.cli!r}.")


def _stderr_showwarning(
    message: Warning | str,
    category: type[Warning],
    filename: str,
    lineno: int,
    file: Any = None,
    line: str | None = None,
) -> None:
    """Route Python warnings to ``sys.stderr`` so MCP stdio framing stays clean."""
    sys.stderr.write(warnings.formatwarning(message, category, filename, lineno, line=line))


def main(argv: list[str] | None = None) -> None:
    """Main entrypoint for ``lido-csm-mcp`` CLI and MCP stdio server."""
    configure_stderr_logging()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.claim_all and args.cli != "prep-claim":
        parser.error("--claim-all applies only to --cli prep-claim")
    if (
        args.modules is not None
        or args.operators is not None
        or args.no_rewards
        or args.output_format != "json"
    ) and args.cli != "portfolio":
        parser.error(
            "--modules, --operators, --no-rewards, and --format apply only to --cli portfolio"
        )
    if args.cli:
        from .security import TransactionRequestError

        try:
            result = _run_cli(args)
        except TransactionRequestError as exc:
            if args.cli in PART2_CLI_COMMANDS:
                from .ops_builder import withheld

                print(
                    json.dumps(
                        withheld(exc.status, str(exc)),
                        indent=2,
                        ensure_ascii=False,
                    )
                )
            sys.stderr.write(f"Error: {exc.status}: {exc}\n")
            raise SystemExit(1) from None
        if args.cli == "portfolio" and args.output_format in ("markdown", "text"):
            brief = result.get("health_brief")
            if isinstance(brief, str):
                print(brief)
                return
            sys.stderr.write(
                f"Error: {result.get('status', 'PORTFOLIO_ERROR')}: "
                f"{result.get('next_step', 'Unable to render health brief.')}\n"
            )
            raise SystemExit(1)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if args.cli in PART2_CLI_COMMANDS and result.get("executable") is False:
            raise SystemExit(1)
        return

    from .security import TransactionRequestError, parse_allowed_operator_ids
    from .server import create_mcp_server

    try:
        allowed_ids = parse_allowed_operator_ids(args.allowed_operators)
        warnings.showwarning = _stderr_showwarning
        server = create_mcp_server(args.mode, allowed_operator_ids=allowed_ids)
    except TransactionRequestError as exc:
        sys.stderr.write(f"Error: {exc.status}: {exc}\n")
        raise SystemExit(1) from None
    server.run(transport="stdio")
