"""04.39 / ordered user-turn attachment blocks, one 30% window cap."""

from agentogami.contracts import LimitReached
from agentogami.kernel.dispatch.attachment_conversion import _PDF_COVERAGE_PREFIX
from agentogami.kernel.events.estimate import normalize_result_text, result_text_bound
from agentogami.kernel.events.untrusted import maybe_wrap_untrusted
from agentogami.kernel.policy.conversation import MAX_ATTACHMENTS_ELEVATED


# Ported from hermes-agent@0a374d167 agent/context_references.py:preprocess_context_references_async
# (L212-244), with changes: one 30% cap, conservative UTF8 bounds including every
# frame, full <=10K or head/tail/reference; no rewriting the user's own input.
# Binary search follows reference stored_read_tools.py:read_stored L930-940.
def render_attachment_blocks(items, window: int) -> str:
    if not items:
        return ""
    if len(items) > MAX_ATTACHMENTS_ELEVATED or not isinstance(window, int) or window <= 0:
        raise ValueError(f"attachments require at most {MAX_ATTACHMENTS_ELEVATED} files and an actual model window")
    remaining = window * 3 // 10 - 2 * (len(items) - 1)
    rendered = []
    for index, (catalog, original) in enumerate(items):
        coverage = ""
        # Only v2 converted artifacts reserve this prefix. Older artifacts and
        # matching document text remain ordinary content. Inspect before NUL
        # removal so document normalization cannot expose a forged prefix.
        if getattr(catalog, "converter_version", None) == "2" and original.startswith(_PDF_COVERAGE_PREFIX):
            coverage, _, original = original.partition("\n")
            coverage += "\n"
        text = normalize_result_text(original).replace("\x00", "")
        allowance = remaining // (len(items) - index)
        header = (f"Attachment: {catalog.name}\n"
                  f"Size: {catalog.tokens} conservative UTF-8 token-bound units\n"
                  f"Full output saved to: artifact {catalog.artifact_ref}\n" + coverage)
        footer = "\nUse read_artifact to page through this file or search_artifact to find passages."

        def frame(body):
            return maybe_wrap_untrusted("attachment", header + body + footer)

        full = frame(text)
        if result_text_bound(text) <= 10000 and result_text_bound(full) <= allowance:
            chosen = full
        else:
            def preview(count):
                head = (count + 1) // 2
                tail = count // 2
                return frame(text[:head] + "\n[... excerpt; omitted text remains in the artifact ...]\n" +
                             (text[-tail:] if tail else ""))
            chosen = preview(0)
            if result_text_bound(chosen) > allowance:
                raise LimitReached("context")
            low, high = 1, min(len(text), allowance)
            while low <= high:
                middle = (low + high) // 2
                candidate = preview(middle)
                if result_text_bound(candidate) <= allowance:
                    chosen, low = candidate, middle + 1
                else:
                    high = middle - 1
        remaining -= result_text_bound(chosen)
        rendered.append(chosen)
    return "\n\n".join(rendered)
