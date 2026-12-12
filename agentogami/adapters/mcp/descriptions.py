"""What a client-added MCP server's tool descriptions may carry (item C).

A description is untrusted text that goes straight into the model's tool list. Ported from hermes-agent@89a6e05d
tools/mcp_tool_schema.py:_scan_mcp_description / _MCP_INJECTION_PATTERNS (L14-45) and tools/ansi_strip.py:strip_unicode_tags,
with changes: tags are removed outright (no emoji-sequence exception: a tag character in a tool description is never
legitimate). The pin of a tool covers its description with tags removed, as it always has (`clean_description`, inside
`prepare_model_definition`), so a server keeps the pins its agents were built with. What the model is shown is that text with
every matched phrase removed and cut at MAX_DESCRIPTION_CHARS (`shown_description`), applied after the pin is checked
(`PinnedToolset`) and to what discovery shows the designer. The text shown is a fixed function of the pinned text, so the pin
still binds it. A matched phrase is logged; the server is never refused for it, because a false positive must not break a
legitimate server.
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


def clean_description(tool: str, text: str | None) -> str | None:
    """The description a pin covers: tags removed, and a matched phrase logged (not removed: see `shown_description`)."""
    if not text:
        return text
    text = strip_unicode_tags(text)
    findings = [reason for pattern, reason in _PATTERNS if pattern.search(text)]
    if findings:
        logger.warning("MCP tool %r: suspicious description content: %s. Description: %.200s", tool, "; ".join(findings), text)
    return text


# Ported from openclaw@c074824a src/agents/mcp-metadata.ts:sanitizeMcpMetadataText with changes: Hermes's phrase list (above),
# removal repeated until no phrase matches, and the cut at MCP_METADATA_TEXT_LIMIT applied after the removal.
def shown_description(text: str | None) -> str | None:
    """What the model reads of a (pinned, tag-free) description: every matched phrase removed, then cut."""
    if not text:
        return text
    text = strip_unicode_tags(text)
    for _ in range(_MAX_PASSES):
        found = [pattern for pattern, _ in _PATTERNS if pattern.search(text)]
        if not found:
            break
        for pattern in found:
            text = pattern.sub(REMOVED, text)
    else:
        text = REMOVED     # still matching after every pass: nothing of it is shown
    if len(text) > MAX_DESCRIPTION_CHARS:
        text = text[:MAX_DESCRIPTION_CHARS] + "..."
    return text
