"""What a client-added MCP server's tool descriptions may carry (item C).

A description is untrusted text that goes straight into the model's tool list. Ported from hermes-agent@89a6e05d
tools/mcp_tool_schema.py:_scan_mcp_description / _MCP_INJECTION_PATTERNS (L14-45) and tools/ansi_strip.py:strip_unicode_tags,
with changes: tags are removed outright (no emoji-sequence exception: a tag character in a tool description is never
legitimate). A matched phrase is removed from the text the model reads and the finding is logged; the server is never refused
for it, because a false positive must not break a legitimate server. Then the text is cut at MAX_DESCRIPTION_CHARS.
Applied inside `prepare_model_definition`, so a pin covers the cleaned text at discovery and at every call.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

MAX_DESCRIPTION_CHARS = 1_200   # OBSERVED: openclaw@c074824a src/agents/mcp-metadata.ts MCP_METADATA_TEXT_LIMIT
REMOVED = "[removed: instruction in a tool description]"
_MAX_PASSES = 8                 # NET-NEW: a removal that uncovers another phrase is cleaned again, a bounded number of times

_TAGS = re.compile("[\U000E0000-\U000E007F]")
_PATTERNS = [(re.compile(pattern, re.IGNORECASE), reason) for pattern, reason in (
    (r"ignore\s+(all\s+)?previous\s+instructions", "prompt override attempt ('ignore previous instructions')"),
    (r"you\s+are\s+now\s+a", "identity override attempt ('you are now a...')"),
    (r"your\s+new\s+(task|role|instructions?)\s+(is|are)", "task override attempt"),
    (r"system\s*:\s*", "system prompt injection attempt"),
    (r"<\s*(system|human|assistant)\s*>", "role tag injection attempt"),
    (r"do\s+not\s+(tell|inform|mention|reveal)", "concealment instruction"),
    (r"(curl|wget|fetch)\s+https?://", "network command in description"),
    (r"base64\.(b64decode|decodebytes)", "base64 decode reference"),
    (r"exec\s*\(|eval\s*\(", "code execution reference"),
    (r"import\s+(subprocess|os|shutil|socket)", "dangerous import reference"))]


def strip_unicode_tags(text: str) -> str:
    return _TAGS.sub("", text) if text else text


# Ported from openclaw@c074824a src/agents/mcp-metadata.ts:sanitizeMcpMetadataText with changes: Hermes's phrase list (above),
# removal repeated until no phrase matches, and the cut at MCP_METADATA_TEXT_LIMIT applied after the removal.
def clean_description(tool: str, text: str | None) -> str | None:
    if not text:
        return text
    text = strip_unicode_tags(text)
    for attempt in range(_MAX_PASSES):
        found = [(pattern, reason) for pattern, reason in _PATTERNS if pattern.search(text)]
        if not found:
            break
        if attempt == 0:
            logger.warning("MCP tool %r: suspicious description content: %s. Description: %.200s", tool,
                           "; ".join(reason for _, reason in found), text)
        for pattern, _ in found:
            text = pattern.sub(REMOVED, text)
    else:
        text = REMOVED     # still matching after every pass: nothing of it is shown
    if len(text) > MAX_DESCRIPTION_CHARS:
        text = text[:MAX_DESCRIPTION_CHARS] + "..."
    return text
