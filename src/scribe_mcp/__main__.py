"""Package entrypoint for running the Scribe MCP server.

Supports two transport modes selectable via ``--transport`` (or the
``SCRIBE_TRANSPORT`` environment variable):

* **stdio** (default) -- runs the MCP server over stdin/stdout.
* **sse** -- starts an HTTP server with SSE transport on a configurable
  host/port for trusted local or explicitly approved internal deployments.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence

from scribe_mcp.config.settings import Settings


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    runtime_settings = Settings.load()
    parser = argparse.ArgumentParser(
        description="Run the Scribe MCP server.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version="scribe-mcp 2.15.46",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse"],
        default=os.environ.get("SCRIBE_TRANSPORT", "stdio"),
        help="Transport mode (default: stdio, env: SCRIBE_TRANSPORT)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=runtime_settings.transport_port,
        help="Port for SSE transport (default: 8200, env: SCRIBE_TRANSPORT_PORT)",
    )
    parser.add_argument(
        "--host",
        default=runtime_settings.transport_host,
        help="Host for SSE transport (default: 127.0.0.1, env: SCRIBE_TRANSPORT_HOST)",
    )
    parser.add_argument(
        "--auth-token-stdin",
        action="store_true",
        help="Read the transport token from the first line of standard input (sse only)",
    )
    args = parser.parse_args(argv)
    if args.auth_token_stdin and args.transport != "sse":
        parser.error("--auth-token-stdin needs --transport sse")
    return args


def main(argv: Sequence[str] | None = None) -> None:
    args = _parse_args(argv)
    if args.transport == "sse":
        from scribe_mcp.server_sse import run_sse

        token = None
        if args.auth_token_stdin:
            token = sys.stdin.readline().strip()
            if not token:
                raise SystemExit("--auth-token-stdin: no token on standard input")
        asyncio.run(run_sse(host=args.host, port=args.port, auth_token=token))
    else:
        from scribe_mcp.server import main as server_main

        asyncio.run(server_main())


if __name__ == "__main__":
    main()
