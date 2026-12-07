"""04.48 / brain-growth4.8,D088: bounded text pages and guarded pure edits."""
import ast
import asyncio
import json
from difflib import SequenceMatcher
from typing import Optional

from .workspace import WorkspaceRefused
from . import _file_replace as match

# Accepted spec4.8/D088, confirmed Pi truncate.ts:11-12 (50KiB).
MAX_READ_LINES = 2000
MAX_READ_BYTES = 50 * 1024
MAX_LINE_CHARS = 2000
MAX_SEARCH_RESULTS = 100
_UTF8_BOM = "\ufeff"
# Ws_read's result bound (its `max_result_tokens`; one token is one byte of the result as the model gets it) and the
# page it shows, measured as it is sent (JSON-escaped). A default page of 50 KiB of text was larger than the 10,000-token default,
# so a whole-file read of a 12 KB file was saved as an artifact (the audit, row 2). Hermes never saves its read_file result
# (tools/budget_config.py:PINNED_THRESHOLDS read_file=inf) and bounds the page itself (tools/file_tools.py:_DEFAULT_MAX_READ_CHARS);
# here the page is bounded below the tool's own result limit, so a read is never spilled and next_offset gives the rest.
READ_RESULT_TOKENS = 25_000
READ_PAGE_BYTES = READ_RESULT_TOKENS - 1_500   # room for the result's other fields and the untrusted-data label around it

FileRefused = WorkspaceRefused
EMPTY_OLD = ("Old must be the exact existing text to replace, not empty or blank. Read the file with ws_read and copy the "
             "text; to create or fully rewrite a file use ws_write. Do not send this call unchanged.")
SAME_TEXT = "Old and new are the same text, so nothing would change. Send the text you want instead."

# Ported from hermes-agent@0a374d167 tools/file_operations_common.py:_detect_line_ending (verbatim).
# tools/file_operations_common.py:226-267 (line endings and BOM helpers).
def _detect_line_ending(sample: str) -> Optional[str]:
    """Dominant line ending of ``sample`` (``\\r\\n`` if any CRLF in the first 4KB,
    else ``\\n``), or None for empty/single-line content. Preserves a file's
    endings across write_file/patch: bare-LF tool args would otherwise silently
    normalize CRLF files, and patch would produce mixed endings."""
    head = sample[:4096] if sample else ""
    if "\r\n" in head:
        return "\r\n"
    if "\n" in head:
        return "\n"
    return None


def _normalize_line_endings(text: str, target: str) -> str:
    """Convert every line ending (CRLF, lone CR, LF) in ``text`` to ``target``.
    Idempotent. Collapses to LF first — separate replacements would
    double-convert CRLF → LFLF."""
    lf_normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if target == "\n":
        return lf_normalized
    if target == "\r\n":
        return lf_normalized.replace("\n", "\r\n")
    return text


def _strip_bom(text: str) -> tuple[str, bool]:
    """Return (text-without-leading-BOM, had_bom). Only a leading BOM is
    stripped; mid-content U+FEFF is legitimate data."""
    if _has_bom(text):
        return text[len(_UTF8_BOM):], True
    return text, False


def _has_bom(text: Optional[str]) -> bool:
    """True if ``text`` begins with a UTF-8 BOM."""
    return bool(text) and text.startswith(_UTF8_BOM)


def _visualize_whitespace(line: str) -> str:
    """Render the leading whitespace run visibly (→ = tab, · = space)."""
    stripped = line.lstrip(" \t")
    prefix = line[:len(line) - len(stripped)]
    return prefix.replace("\t", "→").replace(" ", "·") + stripped


# Ported from hermes-agent@0a374d16 tools/fuzzy_match.py:find_closest_lines (L613-653), with changes: at most two
# snippets, and each line capped at 200 characters (the model has already read this file; the reason is bounded text).
def _closest_lines(old: str, content: str, context_lines: int = 2, max_results: int = 2) -> str:
    """Numbered snippets of the lines most like old's anchor line, or ''."""
    old_lines, content_lines = old.splitlines(), content.splitlines()
    anchor = next((line.strip() for line in old_lines if line.strip()), "")
    if not anchor or not content_lines:
        return ""
    scored = sorted(((SequenceMatcher(None, anchor, line.strip()).ratio(), i)
                     for i, line in enumerate(content_lines) if line.strip()), key=lambda item: -item[0])
    top = [item for item in scored if item[0] > 0.3][:max_results]
    parts, seen = [], set()
    for _, index in top:
        start, end = max(0, index - context_lines), min(len(content_lines), index + len(old_lines) + context_lines)
        if (start, end) in seen:
            continue
        seen.add((start, end))
        parts.append("\n".join(f"{start + j + 1:4d}| {content_lines[start + j][:200]}" for j in range(end - start)))
    result = "\n---\n".join(parts)
    best = content_lines[top[0][1]] if top else ""
    if best and best.strip() == anchor and best != old_lines[0]:
        result += ("\nWhitespace differs (→ = tab, · = space): the file has "
                   f"{_visualize_whitespace(best)[:200]} and you sent {_visualize_whitespace(old_lines[0])[:200]}.")
    return result


# Ported from hermes-agent@0a374d16 tools/file_operations_lint.py:_lint_python_inproc and _lint_json_inproc (L74-110: the
# in-process syntax check, ast.parse and json.loads, no subprocess), with changes: one function by extension, the
# message carries the line (and the column for Python), and any other failure of the parser is a message, never a raise
# (the write has already happened; Hermes keeps the Python lint non-blocking too).
def check_syntax(path, text):
    """The syntax error of a .py or .json file's `text` as "Kind: message (line N...)", or None when it parses or the
    path is any other kind of file (W8)."""
    name = path.rsplit("/", 1)[-1].lower()
    try:
        if name.endswith(".py"):
            ast.parse(text.encode("utf-8", "surrogateescape"))
        elif name.endswith(".json"):
            json.loads(text)
        else:
            return None
    except json.JSONDecodeError as error:
        return f"JSONDecodeError: {error.msg} (line {error.lineno}, column {error.colno})"
    except SyntaxError as error:
        where = f" (line {error.lineno}, column {error.offset})" if error.lineno else ""
        return f"SyntaxError: {error.msg}{where}"
    except (ValueError, RecursionError, MemoryError) as error:
        return f"{type(error).__name__}: the file cannot be parsed"
    return None


def apply_edits(content, edits):
    """`content` after each (old, new, replace_all) in `edits` applied in order, each to the result of the one before;
    all or nothing (a refusal names the failing edit and says nothing was saved). One edit keeps `replace_text`'s wording."""
    for number, (old, new, replace_all) in enumerate(edits, 1):
        try:
            content = replace_text(content, old, new, replace_all=replace_all)
        except FileRefused as refused:
            reason = getattr(refused, "model_reason", None)
            if len(edits) == 1 or reason is None:
                raise
            raise FileRefused(f"Edit {number} of {len(edits)} failed and nothing was saved. {reason}") from None
    return content


async def apply_edits_async(content, edits):
    """`apply_edits` off the event loop. A missed edit scores every line of the file for the closest-lines hint, pure
    Python work that took 1 s on a 1.2 MB file; a thread keeps the loop answering while it runs."""
    return await asyncio.to_thread(apply_edits, content, edits)


def replace_text(content, old, new, *, replace_all=False):
    """Hermes patch_replace/unique-match precautions over exact workspace text.

    B2-03: each refusal carries a `model_reason` that says what to change (hermes-agent@0a374d16
    tools/fuzzy_match.py:fuzzy_find_and_replace: "Could not find a match", "Found N matches ... Matches:", "Do not
    re-send this call unchanged"). A reason names line numbers and, for a miss, the closest numbered lines of the file
    the model has fully read; it never repeats the model's own old or new text."""
    if (type(content) is not str or type(old) is not str or type(new) is not str
            or type(replace_all) is not bool):
        raise FileRefused()
    if not old.strip():
        raise FileRefused(EMPTY_OLD)
    if old == new:
        raise FileRefused(SAME_TEXT)
    body, bom = _strip_bom(content)
    ending = _detect_line_ending(body) or ("\r" if "\r" in body else "\n")
    body = _normalize_line_endings(body, "\n")
    old, new = _normalize_line_endings(old, "\n"), _normalize_line_endings(new, "\n")
    strategies = (("exact", match._strategy_exact), ("line", match._strategy_line_trimmed),
                  ("whitespace", match._strategy_whitespace_normalized),
                  ("unicode", match._strategy_unicode_normalized))
    for strategy, find in strategies:
        spans = find(body, old)
        if not spans:
            continue
        if len(spans) != 1 and not replace_all:
            lines = ", ".join(str(body.count("\n", 0, start) + 1) for start, _ in spans[:10])
            raise FileRefused(f"Found {len(spans)} matches for old (lines {lines}{', ...' if len(spans) > 10 else ''}). "
                              "Add more surrounding text to old so it matches exactly one place, or set replace_all "
                              "to true to change every one.")
        changed = match._apply_replacements(body, spans, new,
            old_string=None if strategy == "exact" else old,
            unicode_plan=match._unicode_edit_plan(old, new) if strategy == "unicode" else None)
        changed = changed.replace("\n", ending)
        changed = (_UTF8_BOM if bom else "") + changed
        if changed == content:
            raise FileRefused(SAME_TEXT)
        return changed
    hint = _closest_lines(old, body)
    raise FileRefused("The old text was not found in the file. Read the file again with ws_read and copy old "
                      "exactly from its current text, with the same indentation. Do not send this call unchanged."
                      + (f"\nThe closest lines are:\n{hint}" if hint else ""))


def text_page(content, *, offset=1, limit=MAX_READ_LINES, budget=None):
    """Ported from Pi truncate.ts:truncateHead; keep complete UTF8 lines.

    Spec4.8 additionally crops long display lines. A cropped page never proves
    a full read, even if it reached EOF. Counts retain original line coordinates.
    `budget`, when given, also bounds the page's lines as they are sent (each line's JSON-escaped UTF-8 bytes).
    """
    if (type(content) is not str or type(offset) is not int or type(limit) is not int
            or offset < 1 or not 1 <= limit <= MAX_READ_LINES):
        raise FileRefused()
    lines = content.splitlines(keepends=True)
    if offset > len(lines) + 1:
        raise FileRefused()
    kept = []
    size = sent = 0
    cropped = False
    for line in lines[offset-1:offset-1+limit]:
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        shortened = len(body) > MAX_LINE_CHARS
        rendered = body[:MAX_LINE_CHARS] + ending
        addition = len(rendered.encode("utf-8"))
        escaped = 0 if budget is None else len(json.dumps(rendered, ensure_ascii=False).encode("utf-8")) - 2
        if size + addition > MAX_READ_BYTES or (budget is not None and sent + escaped > budget):
            break
        kept.append(rendered)
        cropped = cropped or shortened
        size += addition
        sent += escaped
    next_offset = offset + len(kept)
    more = next_offset <= len(lines)
    return {"content": "".join(kept), "offset": offset, "end_offset": next_offset,
            "total_lines": len(lines), "next_offset": next_offset if more else None,
            "truncated": more or cropped, "cropped": cropped}
