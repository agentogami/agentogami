"""The lost-response fixture declaration of `send_email` (design section 10.3, 03.14): the exact registered callback and
the host it sends through. Only data: the harness that runs it is the test kit's (agentogami/testing/email_lost_response.py),
so a served agent never imports the test kit (module review F4)."""

from __future__ import annotations

from dataclasses import dataclass

from agentogami.kernel.dispatch.fixtures import LostResponseDeclaration

__all__ = ["EmailLostResponseFixture"]


@dataclass(frozen=True)
class EmailLostResponseFixture(LostResponseDeclaration):
    spec: object
    callback: object
    host: object
