"""agentflow-mcp: stdio MCP bridge to a running HHCortex server."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys

from ..mcpserver import serve_remote_stdio


def main() -> int:
    if os.environ.get("AGENTFLOW_API_URL", "") == "":
        print(
            "agentflow-mcp: set AGENTFLOW_API_URL to the running HHCortex server",
            file=sys.stderr,
        )
    try:
        asyncio.run(serve_remote_stdio())
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0
    except Exception as err:
        print(str(err), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(main())