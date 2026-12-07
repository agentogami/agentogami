"""agentogami: the governed agent kernel and its hosts.

The package root keeps only ``__version__``. The legacy loop-layer re-exports
(``Agent``, ``ToolRegistry``, ``run_turn``, the HITL and persistence classes, ...)
were dropped in 05.73 prep with no remaining importer; clients import
``agentogami.api`` (design 4.5), and each module is imported by its own path.
"""

from __future__ import annotations

from agentogami._version import __version__

__all__ = ["__version__"]
