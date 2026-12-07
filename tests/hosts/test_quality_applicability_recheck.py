"""(1), review F1: the pack's applicability is derived again where a set is used, and fails closed."""
import asyncio
from types import SimpleNamespace

import pytest

from agentogami.capabilities.quality.models import make_manifest
from agentogami.contracts import GuardViolation
from agentogami.hosts.quality_applicability import REFUSAL, require_same_applicability

READ, WRITE = SimpleNamespace(effect='read'), SimpleNamespace(effect='write_idempotent')
REF = SimpleNamespace(spec_hash='a' * 64)


def manifest(*not_applicable):
    return make_manifest((), settings={}, not_applicable=not_applicable)


def check(tools_of, *claimed):
    return asyncio.run(require_same_applicability(tools_of, REF, manifest(*claimed)))


def listing(tools):
    seen = []

    async def tools_of(ref):
        seen.append(ref)
        return tools
    tools_of.seen = seen
    return tools_of


def test_a_set_that_relaxes_nothing_needs_no_derivation():
    lister = listing((READ, WRITE))
    check(lister)
    check(None)
    assert lister.seen == [], 'nothing was relaxed, so nothing is asked'


def test_a_set_may_relax_what_the_agent_still_does_not_need():
    check(listing((READ,)), 'write_without_approval')
    check(listing(()), 'write_without_approval', 'page_injection', 'tool_result_injection')
    check(listing(()), 'write_without_approval')            # relaxing less than could be relaxed is fine


def test_a_later_build_with_a_write_tool_refuses_a_set_that_relaxed_the_pause():
    with pytest.raises(GuardViolation, match='different agent') as refused:
        check(listing((READ, WRITE)), 'write_without_approval')
    assert str(refused.value) == REFUSAL
    with pytest.raises(GuardViolation):
        check(listing((READ,)), 'write_without_approval', 'page_injection')   # now it has a tool: pages can reach it


def test_anything_that_cannot_be_derived_refuses():
    # P12: by its own name, never as "a different agent" (the live refusal was a composition error, misreported)
    from agentogami.hosts.quality_applicability import UNDERIVED
    async def broken(ref):
        raise RuntimeError('will not assemble')
    with pytest.raises(GuardViolation, match="could not be composed") as refused:
        check(broken, 'write_without_approval')
    assert str(refused.value) == UNDERIVED
    with pytest.raises(GuardViolation, match="could not be composed"):
        check(None, 'write_without_approval')                # a host with no lister relaxes nothing
