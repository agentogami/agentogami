"""Shared shortening artifact signal (04.75; brain-growth section 4.5).

Driver-free leaf shared by context's projection and dispatch. Rendered numeric
counts identify an artifact even if copied incompletely; the bare prefix remains
editable as ordinary source/documentation, as in Hermes's guard.
"""

import re
from typing import Any

from agentogami.contracts import EffectClass

# Ported from hermes-agent@0a374d167 agent/compression_marker.py:
# _COMPRESSION_MARKER_PREFIX / _COMPRESSION_MARKER_ARTIFACT_RE (19-43), with
# changes: name our renderer; the short marker accompanies a one-line summary
# and a reference, never a rewritten call argument.
COMPRESSION_PREFIX = "⟪AGENTOGAMI-CONTEXT-COMPRESSION:"
COMPRESSION_ARTIFACT = re.compile(re.escape(COMPRESSION_PREFIX) + r"\s+\d[\d,]*")


def compression_marker(total: int) -> str:
    return f"{COMPRESSION_PREFIX} {total:,}⟫"


# Ported from hermes-agent@0a374d167 agent/tool_dispatch_helpers.py:
# _context_pruned_argument_paths (72-103), with changes: declared effect rather
# than tool-name heuristics; JSON keys are content too when a payload is written.
def context_pruned_argument_paths(effect: EffectClass, args: Any) -> list[str]:
    if effect is EffectClass.READ:
        return []
    found: list[str] = []

    def _walk(value: Any, path: str) -> None:
        if isinstance(value, str):
            if COMPRESSION_ARTIFACT.search(value):
                found.append(path)
            return
        if isinstance(value, dict):
            for key, child in value.items():
                key_text = str(key)
                child_path = f"{path}.{key_text}" if key_text.isidentifier() else f"{path}[{key_text!r}]"
                if COMPRESSION_ARTIFACT.search(key_text):
                    found.append(child_path)
                _walk(child, child_path)
            return
        if isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                _walk(child, f"{path}[{index}]")

    _walk(args, "$")
    return found
