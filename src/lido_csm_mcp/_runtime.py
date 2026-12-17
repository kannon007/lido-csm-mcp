"""CLI and server startup configuration without Web3 or MCP imports."""

import logging
import os
import sys

VALID_MODES: tuple[str, ...] = ("read-only", "full")
DEFAULT_MODE = "read-only"


def configure_stderr_logging() -> logging.Logger:
    """Configure the ``lido_csm_mcp`` logger to emit exclusively to ``sys.stderr``.

    Idempotent: calling multiple times will not attach duplicate handlers and never
    writes to ``sys.stdout`` (preserving JSON-RPC stdio framing).
    """
    log = logging.getLogger("lido_csm_mcp")
    log.propagate = False
    if log.level == logging.NOTSET:
        log.setLevel(logging.INFO)

    has_stderr_handler = any(
        isinstance(handler, logging.StreamHandler)
        and getattr(handler, "stream", None) is sys.stderr
        for handler in log.handlers
    )
    if not has_stderr_handler:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        log.addHandler(handler)

    return log


def resolve_mode(mode: str | None = None) -> str:
    """Resolve and validate the server/CLI mode (fail-closed default: ``'read-only'``)."""
    if mode is not None:
        if not isinstance(mode, str):
            raise ValueError(f"Invalid mode {mode!r}. Expected one of: {', '.join(VALID_MODES)}.")
        effective = mode.strip().lower()
    else:
        env_raw = os.environ.get("LIDO_CSM_MODE")
        effective = env_raw.strip().lower() if (env_raw and env_raw.strip()) else DEFAULT_MODE

    if effective not in VALID_MODES:
        raise ValueError(f"Invalid mode {effective!r}. Expected one of: {', '.join(VALID_MODES)}.")
    return effective
