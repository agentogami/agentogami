"""Lost-response fixture declarations (design §10.3; work items 03.14, 03.25): what a write tool hands the offline
checker, the exact registered callback and the objects to rebind. Only data, no host import and no I/O at import time.

`LostResponseDeclaration` is the base every owner's declaration extends (`agentogami/capabilities/<name>/fixture.py`,
`hosts/delegation.py`), so compose's validation can tell a declaration from any other object without importing the test
kit, whose harnesses run them (`agentogami/testing/fixture_harness.py`). `NativeToolLostResponseFixture` carries its own
`setup`; the public API exports it (`agentogami.api`, 05.48). All of them lived in the test kit until the module review's
finding F4: a served agent imported `agentogami.testing` to build its tool list."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agentogami.contracts import ToolSpec

__all__ = ["LostResponseDeclaration", "NativeToolLostResponseFixture"]


@dataclass(frozen=True)
class LostResponseDeclaration:
    """The base of a write tool's lost-response fixture declaration: data its owner builds beside the tool."""


@dataclass(frozen=True)
class NativeToolLostResponseFixture(LostResponseDeclaration):
    """Prepare a real destination per case; retain the exact registered callback.

    setup yields ToolLostResponseFixture with its native_destination. Only the
    checker runs setup, never compose's static tool-module import.
    """
    spec: ToolSpec
    callback: Callable[..., Any]
    setup: Callable[..., Any]
