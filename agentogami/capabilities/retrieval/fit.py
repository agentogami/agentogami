"""R5 / STUDY-2026-11 5, 12 ("one generic byte-fit helper rather than SEARCH-bound fit_passages"): cut a tool result between whole
items so that it fits the limit as dispatch measures it.

Dispatch redacts a result (`kernel/dispatch/redaction.redacted`) and then measures its labelled rendering with `spill.result_tokens`
(one unit per UTF-8 byte, so about 4,500 Persian characters or 9,000 Latin ones for the 10,000 of ); a result over
`ToolSpec.max_result_tokens` is spilled to an artifact and the agent reads only its start and end. `fits` and `fit_items` measure the
same way, so a result that fits here is not spilled. The tool's own `render(count)` writes the footer that names the next call.

Pattern from opencode@aec0b9a packages/opencode/src/tool/grep.ts (a limit, then a notice that says how to narrow), with changes: the
limit is the spill limit in bytes, the cut falls between whole items, and the notice is the exact next call.
"""
from __future__ import annotations

from collections.abc import Callable

from agentogami.contracts import ToolSpec


def fits(text: str, spec: ToolSpec, tool_call_id: str) -> bool:
    """Whether dispatch would keep `text` as the result of `spec`'s call (not spill it)."""
    from pydantic_ai.messages import ToolReturnPart
    from agentogami.kernel.dispatch.redaction import redacted
    from agentogami.kernel.dispatch.spill import result_tokens

    # dispatch redacts a result before it measures it (`_present`), so measure the redacted text
    part = ToolReturnPart(tool_name=spec.name, content=redacted(text), tool_call_id=tool_call_id or "")
    return result_tokens(part, untrusted=spec.untrusted) <= spec.max_result_tokens


def fit_items(total: int, render: Callable[[int], str], spec: ToolSpec, tool_call_id: str, *, keep: int = 1) -> tuple[int, str]:
    """`(count, text)`: the largest `count` of `total` items (never fewer than `keep`, or `total` when that is fewer) whose
    `render(count)` fits `spec`'s result limit. At least `keep` items stay: one that alone is over the limit is dispatch's to spill.

    A binary search finds the cut in a few renders (a Persian page of 100 mentions would otherwise be measured 100 times); a
    footer that is longer for a smaller count can break the order by a hair, so the search ends with a step down while it does not fit."""
    keep = min(keep, total)
    if fits(whole := render(total), spec, tool_call_id):
        return total, whole
    low, high = keep, total - 1      # `total` does not fit; find the largest count in [keep, total - 1] that does
    while low < high:
        middle = (low + high + 1) // 2
        if fits(render(middle), spec, tool_call_id):
            low = middle
        else:
            high = middle - 1
    count = low
    text = render(count)
    while count > keep and not fits(text, spec, tool_call_id):
        count -= 1
        text = render(count)
    return count, text
