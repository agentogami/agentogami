"""Pure reader-page fitting (04.37; (5), design section 10.1).

The reader and the step fitter share one renderer. Raw text is retained; request labels are measured only.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from agentogami.contracts import LimitReached
from agentogami.kernel.events.estimate import normalize_result_text, result_text_bound
from agentogami.kernel.events.untrusted import maybe_wrap_untrusted

MAX_PAGE_TOKENS = 10_000  
_SNAP_CHARS = 500  # reference stored_content_service.py:_SNAP_CHARS
_PAGE = re.compile(
    r"\A\[chars (\d+)-(\d+) of (\d+)\]\n(.*)\n"
    r"(?:\[Use offset=\d+ to continue\.\]|\[End of artifact: no more text\.\])\Z", re.DOTALL
)



# stored_content_service.py:cap_range (L182-189), and hermes-agent@0a374d167
# tools/file_tools.py:_truncate_to_char_budget (L65-92). Reused from 0fcdf81 read_artifact.py:artifact_page.
def _page(
    text: str, offset: int, max_tokens: int, *, wrap: Callable[[str], str] | None,
    origin: int = 0, total: int | None = None, strict: bool = False,
) -> str:
    text = normalize_result_text(text)
    total = len(text) if total is None else total
    start = min(max(0, offset), len(text))
    budget = min(max(1, max_tokens), MAX_PAGE_TOKENS)

    def render(end: int) -> str:
        after = origin + end
        footer = f"[Use offset={after} to continue.]" if after < total else "[End of artifact: no more text.]"
        return f"[chars {origin + start}-{after} of {total}]\n{text[start:end]}\n{footer}"

    def fits(end: int) -> bool:
        page = render(end)
        return result_text_bound(page if wrap is None else wrap(page)) <= budget

    if start == len(text):
        if strict and (max_tokens < 1 or not fits(start)):
            raise LimitReached("context")
        return render(start)
    low, high = start + 1, min(len(text), start + budget)
    best = start  # strict aggregate fitting cannot exceed even a tiny framing allowance
    while low <= high:
        middle = (low + high) // 2
        if fits(middle):
            best, low = middle, middle + 1
        else:
            high = middle - 1
    if best == start:
        if strict:
            raise LimitReached("context")
        best = start + 1  # requested per-page floor; hard outer budget still applies
    end = best
    if origin + end < total:
        cut = text.rfind("\n", max(start + 1, end - _SNAP_CHARS), end)
        if cut != -1:
            end = cut + 1
    return render(end)


def artifact_page(
    text: str, offset: int, max_tokens: int, *, wrap: Callable[[str], str] | None = None
) -> str:
    """Render normalized text within the bound; impossible framing refuses."""
    return _page(text, offset, max_tokens, wrap=wrap, strict=True)


def fit_artifact_page(page: str, max_tokens: int) -> str:
    """Bound an existing raw page without rereading bytes or losing its source character coordinates."""
    found = _PAGE.fullmatch(page)
    if found is None:  # an error answer has no continuation; it must fit intact
        if result_text_bound(maybe_wrap_untrusted("read_artifact", page)) > max_tokens:
            raise LimitReached("context")
        return page
    start, end, total, body = found.groups()
    if int(end) - int(start) != len(body):
        raise LimitReached("context")
    return _page(body, 0, max_tokens, wrap=lambda text: maybe_wrap_untrusted("read_artifact", text),
                 origin=int(start), total=int(total), strict=True)


def fit_search_result(result: str, max_tokens: int) -> str:
    """Bound a search excerpt including its actual untrusted request label.

    Kept beside page fitting so the dispatch capability's client-facing imports
    remain pure; storage and authorization belong to the search tool.
    """
    budget = min(5000, max_tokens)
    result = normalize_result_text(result)

    def fits(value: str) -> bool:
        return result_text_bound(maybe_wrap_untrusted("search_artifact", value)) <= budget

    if fits(result):
        return result
    footer = "\n[Search excerpt shortened; use read_artifact at the source offsets above.]"
    low, high, best = 0, min(len(result), budget), None
    while low <= high:
        middle = (low + high) // 2
        candidate = result[:middle] + footer
        if fits(candidate):
            best, low = candidate, middle + 1
        else:
            high = middle - 1
    if best is None:
        raise LimitReached("context")
    return best
