"""What a client-added MCP server's tool descriptions may carry (item C).

A description is untrusted text that goes straight into the model's tool list. Ported from hermes-agent@89a6e05d
tools/mcp_tool_schema.py:_scan_mcp_description / _MCP_INJECTION_PATTERNS (L14-45) and tools/ansi_strip.py:strip_unicode_tags,
with changes: tags are removed outright (no emoji-sequence exception: a tag character in a tool description is never
legitimate), and the scan is a warning only, as Hermes's is, because a false positive must not break a legitimate server.
Applied inside `prepare_model_definition`, so a pin covers the cleaned text at discovery and at every call.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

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
    if not text:
        return text
    text = strip_unicode_tags(text)
    findings = [reason for pattern, reason in _PATTERNS if pattern.search(text)]
    if findings:
        logger.warning("MCP tool %r: suspicious description content: %s. Description: %.200s", tool, "; ".join(findings), text)
    return text
