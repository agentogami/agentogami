"""Whether the fixed text of a GraphQL request only reads: the one proof by which the platform takes a POST for a read.

A GraphQL API answers every request, a question or a change, at one address and by POST, so the method says nothing. What the request
does stands in its text. That text is fixed in a reviewed file or a generated module, no argument ever becomes part of it
(`adapters/http/recipe._sent_body` puts the arguments in `variables`), and a real GraphQL parser reads it here:

- `operation(text)` refuses a text that is not exactly one query or mutation with its fragments, or that the parser cannot read. A
  comment and a character outside plain ASCII are refused too: another parser might end a line where this one does not;
- `only_reads(text)` is true for one operation of type `query` without a directive (a server gives a directive its own meaning) and
  without the words `mutation` and `subscription` as a name anywhere, in any case: a fragment `on Mutation` names the root of the
  changes, and that a server refuses it there is not for us to assume. Everything else is a write, which asks first.

The rest is the standard's word, as a GET is safe by HTTP's: "the resolution of fields other than top-level mutation fields must always
be side effect-free and idempotent" (GraphQL specification, October 2021, section 6.3.1). This module is data handling only: it knows no vendor and sends nothing."""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

__all__ = ["MAX_GRAPHQL_CHARS", "Operation", "only_reads", "operation"]

MAX_GRAPHQL_CHARS = 4_000   # NET-NEW: a reviewed query is well under it; it also bounds the parser's work
_PLAIN = re.compile(r"[\n\x20-\x7e]+")
_CHANGES = frozenset({"mutation", "subscription"})


@dataclass(frozen=True)
class Operation:
    kind: str                   # 'query' or 'mutation'
    variables: frozenset[str]   # what the operation declares, without the `$`
    required: frozenset[str]    # of these, the ones a request must give
    reads: bool


@lru_cache(maxsize=512)
def _operation(text: str) -> Operation:
    from graphql import GraphQLError, parse
    from graphql.language import (DirectiveNode, FragmentDefinitionNode, NonNullTypeNode, OperationDefinitionNode, TokenKind, Visitor,
                                  visit)
    try:
        document = parse(text)
        directives = []

        class Directives(Visitor):
            def enter_directive(self, node: DirectiveNode, *_: Any) -> None:
                directives.append(node)
        visit(document, Directives())
    except (GraphQLError, RecursionError):
        raise ValueError("the GraphQL text cannot be read") from None
    names, token = set(), document.loc.start_token
    while token is not None:
        if token.kind is TokenKind.COMMENT:
            raise ValueError("the GraphQL text holds a comment; write it beside the text, in the file")
        if token.kind is TokenKind.NAME:
            names.add(token.value.lower())
        token = token.next
    operations = [node for node in document.definitions if isinstance(node, OperationDefinitionNode)]
    others = [node for node in document.definitions if not isinstance(node, (OperationDefinitionNode, FragmentDefinitionNode))]
    if len(operations) != 1 or others or operations[0].operation.value not in ("query", "mutation"):
        raise ValueError("the GraphQL text is exactly one query or one mutation, with its fragments")
    (found,) = operations
    declared = found.variable_definitions or ()
    return Operation(found.operation.value, frozenset(item.variable.name.value for item in declared),
                     frozenset(item.variable.name.value for item in declared
                               if isinstance(item.type, NonNullTypeNode) and item.default_value is None),
                     found.operation.value == "query" and not directives and not names & _CHANGES)


def operation(text: Any) -> Operation:
    """What the GraphQL request `text` is; ValueError in plain words for one the platform does not send."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_GRAPHQL_CHARS:
        raise ValueError(f"the GraphQL text is one text of at most {MAX_GRAPHQL_CHARS} characters")
    if not _PLAIN.fullmatch(text):
        raise ValueError("the GraphQL text holds a character outside plain ASCII; give such a value as a variable")
    return _operation(text)


def only_reads(text: Any) -> bool:
    """Whether `text` is proven to read and change nothing. False for everything that is not."""
    try:
        return operation(text).reads
    except ValueError:
        return False
