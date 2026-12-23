"""A note a person writes when they answer a card of their own run reaches the model as their message, and counts as their words.

Only that person's own decision does this. The attacks: a note by another reviewer, a self-test's decision, and a reader of another
conversation or tenant. None of them gives the model a message of the person's or adds to what the host takes for their words.
"""
from types import SimpleNamespace

import httpx
import pytest
import runtime_probe_tools
from pydantic_ai.messages import ToolReturnPart, UserPromptPart

from execute_harness import LOOK, Call, Rig, Turn
from test_approval_lifecycle import scan
from test_dispatch_admission import Authority
from agentogami.contracts import AgentSpec
from agentogami.hosts.brain_designer_tools import client_texts
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.policy.decisions import ApprovalDecisions, decide_for_self_test
from agentogami.kernel.state import SqlUnitOfWorkFactory
from execute_harness import spec

pytestmark = pytest.mark.postgres

NOTE = "Use the corrected key."


class Reviewers(Authority):
    """The run's own person may review too."""

    async def current(self, client_id, tenant_id, subject_id):
        found = await super().current(client_id, tenant_id, subject_id)
        return None if found is None else CurrentIdentity(found.principal, self.roles)


def _rig(db):
    raw = spec(profile="act").model_dump(mode="json")
    raw["policy"]["approvals"] = {LOOK: {"reviewers": {"role": "supervisor"}, "expires_after": "1h"}}
    return Rig(db, [Turn(calls=(Call(LOOK, {"key": "original"}),)), Turn(calls=(Call(LOOK, {"key": "corrected"}),)),
                    Turn(text="done")], agent=AgentSpec.model_validate(raw))


def _decide(rig, run_id, decision, *, by="u1", note=NOTE):
    [pending] = rig.db.rows("approvals", "run_id=:r AND status='pending'", {"r": run_id})

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            units = SqlUnitOfWorkFactory(engine)
            if by == "self-test":
                async def anything(*_):
                    return True
                assert await decide_for_self_test(
                    units, scope_of(rig.principal()), pending["approval_id"], build_approval_id="b1", eligible=anything,
                    clock=rig.clock, approvals_decided=runtime.approvals_decided, answer="reject") is not None
                return
            service = ApprovalDecisions(units, Reviewers(rig), tools=[runtime_probe_tools.look.spec], clock=rig.clock,
                                        approvals_decided=runtime.approvals_decided)
            await service.decide(pending["approval_id"], rig.principal().model_copy(update={"subject_id": by}), decision, 0, note)
    rig.db.run(go)
    scan(rig, run_id, execute=True)


def _typed(rig, run_id):
    """The user texts the run stored after its opening message."""
    return [part.content for message in rig.stored(run_id)[1:] for part in message.parts if isinstance(part, UserPromptPart)]


def _own(rig, session_id, **principal):
    """What the host takes for the person's words in this conversation, for a reader with these identity fields."""
    reader = SimpleNamespace(principal=rig.principal().model_copy(update=principal), session_id=session_id)
    found = []

    async def go(engine):
        found.append(await client_texts(SqlUnitOfWorkFactory(engine), reader)())
    rig.db.run(go)
    return found[0]


@pytest.mark.parametrize("decision", ["request_changes", "deny"])
def test_the_persons_own_note_is_their_next_message_once(runtime_db, decision):
    rig = _rig(runtime_db)
    run_id = rig.execute().lease.run_id
    session = runtime_db.run_row(run_id)["session_id"]
    assert NOTE not in _own(rig, session)
    _decide(rig, run_id, decision)
    assert _typed(rig, run_id) == [NOTE]
    [answered] = [message for message in rig.stored(run_id) if any(isinstance(part, ToolReturnPart) for part in message.parts)]
    assert [type(part) for part in answered.parts] == [ToolReturnPart, UserPromptPart], "beside the refused call's own result"
    assert answered.parts[0].outcome == "denied" and rig.probe.looked == []
    assert NOTE in _own(rig, session)
    _decide(rig, run_id, "approve", note=None)   # the run waits again and resumes: the words are not said a second time
    assert rig.result(run_id).status.value == "completed" and _typed(rig, run_id) == [NOTE]


@pytest.mark.parametrize("by,note", [("reviewer", NOTE), ("self-test", None), ("u1", None), ("u1", "  ")],
                         ids=["another reviewer", "a self-test", "no words", "blank words"])
def test_attack_no_other_decision_speaks_for_the_person(runtime_db, by, note):
    rig = _rig(runtime_db)
    run_id = rig.execute().lease.run_id
    session = runtime_db.run_row(run_id)["session_id"]
    before = _own(rig, session)
    _decide(rig, run_id, "request_changes", by=by, note=note)
    assert _typed(rig, run_id) == [] and _own(rig, session) == before
    [decided] = runtime_db.rows("approvals", "run_id=:r AND status<>'pending'", {"r": run_id})
    assert decided["decided_by"] == {"self-test": "self-test:build-approval:b1"}.get(by, by), "who decided stays on the record"


def test_attack_a_note_counts_in_its_own_conversation_and_tenant_only(runtime_db):
    rig = _rig(runtime_db)
    run_id = rig.execute().lease.run_id
    session = runtime_db.run_row(run_id)["session_id"]
    _decide(rig, run_id, "request_changes")
    assert NOTE in _own(rig, session)
    assert _own(rig, "another-session") == frozenset()
    assert _own(rig, session, tenant_id="t2") == frozenset()
    assert _own(rig, session, client_id="another-client") == frozenset()
