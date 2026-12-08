"""Read a platform data block (`<passages>`, `<text>`, `<mentions>`, ...) as XML in a test.

A document's text in those blocks keeps its `&` as written (`events/untrusted.inert_text`: only `<` and `>` are made inert), so the
block is not strict XML; an XML parser refuses a bare `&` although no reader takes it for a tag. `as_xml` escapes each bare `&`
(one that starts no entity) and nothing else, so a test can still check that every element of the block is the platform's own:
a `<` or `>` that a renderer let through still forges an element or breaks the parse.
"""
from __future__ import annotations

import re

_BARE_AMPERSAND = re.compile(r"&(?!(?:lt|gt|amp|quot|apos|#[0-9]+|#x[0-9a-fA-F]+);)")


def as_xml(block: str) -> str:
    """`block` with every bare `&` written `&amp;`, for `xml.etree.ElementTree.fromstring`."""
    return _BARE_AMPERSAND.sub("&amp;", block)
