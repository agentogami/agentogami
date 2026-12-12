"""The names of the two tools that start a helper (a child run): `delegate` and `deep_search`.

Both are declared as reconcilable writes (`kernel/dispatch/children.py` declares them with these names), so the runtime's reads
of the operations table meet them as writes. Starting a helper changes nothing anywhere by itself: what the helper did is its
own operations. The names live here, below dispatch and runtime, because runtime may not import dispatch (the layers contract).
"""
from __future__ import annotations

__all__ = ["DEEP_SEARCH", "DELEGATE", "HELPER_START_TOOLS"]

DELEGATE = "delegate"
DEEP_SEARCH = "deep_search"
HELPER_START_TOOLS = frozenset({DELEGATE, DEEP_SEARCH})
