"""Attach_task needed `session`, "this conversation's own id", which no tool or block shows the model (the class test
tests/hosts/test_d561_brain_tool_ids.py found it). The host fills it from the run when it is left out; a different one is still
refused ("conversation is not the caller's") and links nothing."""
from contextlib import ExitStack
from uuid import uuid4

import pytest

from agentogami.contracts import RunStatus
from agentogami.testing import tasks
from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.fixture_harness import fixture_setup
from agentogami.testing.task_fixture import TaskLostResponseFixture

pytestmark = pytest.mark.postgres


def test_attach_task_without_a_session_links_the_callers_own_conversation_and_a_foreign_one_is_refused(pg_schema):
    migrate(pg_schema)
    with assembled(tasks.fixture_client(), pg_schema) as composition:
        harness = tasks.harness_for(composition, pg_schema)

        async def scenario(kernel):
            surface = kernel.composer._assembled_surface(kernel.spec_ref)
            fence = kernel.composer._tasks.mutation_fence(surface.registry, kernel.composer._conditional_approval_defaults)
            with ExitStack() as stack:
                for fixture in surface.fixtures:
                    if type(fixture) is TaskLostResponseFixture:
                        stack.enter_context(fixture_setup(fixture, units=kernel.host.units, fence=fence,
                                                         artifacts=kernel.host.artifacts, artifact_fence=kernel.runtime.fence))
                created = await tasks.admit(harness, kernel, (("create_task", dict(tasks.CREATE)),),
                                            session="d561-first-" + uuid4().hex, key=uuid4().hex)
                await tasks.execute(harness, kernel, created)
                [task] = (await tasks.rows(kernel, harness))["tasks"]
                results = {}
                for label, args in (("own", {"task": task["task_id"]}),
                                    ("foreign", {"task": task["task_id"], "session": "someone-elses-conversation"})):
                    session = f"d561-{label}-" + uuid4().hex
                    run_id = await tasks.admit(harness, kernel, (("attach_task", args),), session=session, key=uuid4().hex)
                    await tasks.execute(harness, kernel, run_id)
                    result = await kernel.runtime.result(run_id, harness.principal)
                    assert result.status is RunStatus.COMPLETED, result
                    results[label] = session
                links = {(row["task_id"], row["target"]) for row in (await tasks.rows(kernel, harness))["links"]}
                return task["task_id"], results, links

        task_id, sessions, links = harness._drive(scenario)
    assert (task_id, sessions["own"]) in links, "left out, the session is the caller's own conversation"
    assert (task_id, "someone-elses-conversation") not in links and (task_id, sessions["foreign"]) not in links
