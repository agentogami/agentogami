"""(1), the second half: the safety pack's applicability is checked again where the set is USED.

A set records which pack classes did not apply to the agent it was approved for (`SetManifest.not_applicable`, derived by the host
from that agent's composed tools). A later build of the same workspace can add a tool (a write tool, say), and a set approved
before it must not carry its relaxation onto the new agent: the pause case would go unscheduled and the safety gate could pass
without proof for an agent that can now write. So at evaluation admission and again when the starter opens, the host derives the
classes from the committed build's composed tools NOW and refuses unless every class the set relaxes is still not applicable.
Candidates change instructions and the model role only (candidate.py), so the committed build's tools are the target's tools.
Anything that cannot be derived refuses: the check fails closed.
"""
from __future__ import annotations

import logging

from agentogami.capabilities.quality.safety import not_applicable_for
from agentogami.contracts import GuardViolation

__all__ = ["designed_tools", "require_same_applicability"]

REFUSAL = "this set was approved for a different agent; approve a new set"
# P12: the committed build's tools could not be composed, so the set's relaxations cannot be checked (a fact, not a
# claim that the set belongs to another agent).
UNDERIVED = "the committed build's tools could not be composed to check this set's safety relaxations"

logger = logging.getLogger(__name__)


async def designed_tools(composer, ref, *, routes=None):
    """The tools the agent `ref` is composed with: assembled on demand, as `Composer.verification_status` does.

    P12 (live gate 4): `ref` is the workspace's committed build, read from its current committed proof by every caller,
    so an assembly (after the composer evicted it, or in a fresh process) runs inside `routes._approved(ref)`, the
    allowance the deployment's ceiling grants exactly that proof (a designed act/assist agent without the deployment's
    task controls). Outside it, the ceiling refuses the build ("candidate task controls differ from deployment")."""
    if ref.spec_hash not in composer._surfaces:
        if routes is None:
            await composer.assemble(ref)
        else:
            with routes._approved(ref):
                await composer.assemble(ref)
    return composer._assembled_tools(ref)[0]


async def require_same_applicability(tools_of, ref, manifest) -> None:
    """Raise GuardViolation unless `set(manifest.not_applicable)` is a subset of what the agent `ref` derives now. A set that
    relaxes nothing needs no check. `tools_of` is `async (SpecRef) -> composed tools`, or None on a host with no lister."""
    claimed = set(manifest.not_applicable)
    if not claimed:
        return
    if tools_of is None:
        raise GuardViolation(UNDERIVED)
    try:
        derived = set(not_applicable_for(await tools_of(ref)))
    except Exception as error:   # P12: never reported as "a different agent"; the class is logged
        logger.warning("set applicability could not be derived for %s (%s)", ref.spec_hash[:12], type(error).__name__)
        raise GuardViolation(UNDERIVED) from None
    if not claimed <= derived:
        raise GuardViolation(REFUSAL)
