"""agentflow-gate-mcp: stdio JSON-RPC gate tool for sandbox nodes."""

from __future__ import annotations

import sys

from ..gatemcp import run_cli


def main() -> int:
    return run_cli()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())