"""Kubernetes runtime adapter for the HHCortex sandbox runtime.

The package implements the Docker CLI subset used by ``hhcortex.runtime``
against a Kubernetes namespace (workspace Pods, browser sidecar binding,
BuildKit Jobs, scripted exec).  Entry point: ``agentflow-kubernetes``.
"""

from __future__ import annotations

__all__ = ["main"]


def main(argv: list[str] | None = None) -> int:
    from .cli import main as _main

    return _main(argv)