"""The offline checker's one way to set up a lost-response fixture declaration (design §10.3; 03.14; module review F4).

A write tool's declaration is data that lives with its owner (`agentogami/capabilities/<name>/fixture.py`,
`hosts/delegation.py`, `kernel/dispatch/fixtures.py`), so a served agent never imports the test kit. The harness
that rebinds a declaration's objects to a case's runtime ports stays here, in each owner's `*_fixture.py` module;
`fixture_setup(declaration, **ports)` finds it by the declaration's type. A native fixture carries its own `setup`.
"""
from __future__ import annotations

from typing import Any

__all__ = ["fixture_setup", "harnessed_types"]


def fixture_setup(fixture: object, **ports: Any):
    """The context manager that prepares `fixture` for one offline case."""
    from agentogami.kernel.dispatch.fixtures import NativeToolLostResponseFixture

    if type(fixture) is NativeToolLostResponseFixture:
        return fixture.setup(**ports)
    harness = _harnesses().get(type(fixture))
    if harness is None:
        raise TypeError(f"no offline harness for a {type(fixture).__name__}")
    return harness(fixture, **ports)


def harnessed_types() -> frozenset[type]:
    """The declaration types this module has a harness for (besides the native fixture, which carries its own)."""
    return frozenset(_harnesses())


def _harnesses() -> dict[type, Any]:
    from agentogami.testing import (delegate_fixture, email_fixture, knowledge_fixture, pr_fixture, quality_evaluation_fixture,
                                  quality_fixture, schedule_fixture, skill_fixture, task_fixture, verification_fixture,
                                  woocommerce_fixture)

    modules = (delegate_fixture, email_fixture, knowledge_fixture, pr_fixture, quality_evaluation_fixture, quality_fixture,
               schedule_fixture, skill_fixture, task_fixture, verification_fixture, woocommerce_fixture)
    return {getattr(module, name): module.setup for module in modules for name in module.__all__ if name != "setup"}
