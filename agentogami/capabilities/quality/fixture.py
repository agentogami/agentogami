"""The lost-response fixture declarations of this capability's write tools (design §10.3, 03.14): the exact
registered callback and the objects the offline checker rebinds. Only data: the harness that runs a declaration
is the test kit's (`agentogami/testing/*_fixture.py`, `setup`), so a served agent never imports the test kit (module
review F4)."""

from __future__ import annotations

from dataclasses import dataclass

from agentogami.kernel.dispatch.fixtures import LostResponseDeclaration

__all__ = ["EvaluationLostResponseFixture", "QualityLostResponseFixture"]


@dataclass(frozen=True)
class QualityLostResponseFixture(LostResponseDeclaration):
    spec: object
    callback: object
    service: object


@dataclass(frozen=True)
class EvaluationLostResponseFixture(LostResponseDeclaration):
    spec: object
    callback: object
    binding: object
