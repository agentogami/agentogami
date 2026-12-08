"""What dispatch tells an observer (work item 02.70; spec 02 dispatch-policy §6 A2, the tool census;
spec 01 App. A.2 G11 for a refused response).

Production leaves the observer unset. The tool census (`agentogami/testing/census/`) implements it,
so it can match each connector invocation to a token and a dispatch record; dispatch imports
nothing from `agentogami.testing`. The census records a callable's run itself, at the connector
boundary: dispatch cannot see it, and a record dispatch made would check dispatch against itself.

Each method is called on the event loop, inside a hook or a guard, and must not block.
"""

from __future__ import annotations

from typing import Protocol


class DispatchObserver(Protocol):
    def minted(self, run_id: str | None, tool_call_id: str | None, tool_name: str, token: str, digest: str) -> None:
        """The kernel tool capability minted `token` for the call, before its handler runs, bound to
        `digest`, the prepared action's (02.71)."""

    def denied(self, run_id: str | None, tool_call_id: str | None, tool_name: str, reason: str) -> None:
        """The capability denied the call with no token: `reason` is the result the model gets."""

    def redeemed(self, run_id: str | None, tool_call_id: str | None, tool_name: str, token: str) -> None:
        """A guard redeemed the call's token and hands the call on."""

    def refused(self, run_id: str | None, tool_call_id: str | None, tool_name: str, reason: str) -> None:
        """A guard refused the call (`GuardViolation`), or the capability refused its result."""

    def refused_response(self, run_id: str | None, reason: str) -> None:
        """The capability refused a model response other than the one the run's model returned
        (`GovernanceBypass`, G11)."""
