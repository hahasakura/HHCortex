"""Command line entry points for the HHCortex platform executables."""

from __future__ import annotations

import sys

from ..gatemcp import run_cli as gate_mcp_run_cli


def main() -> int:
    return gate_mcp_run_cli()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())