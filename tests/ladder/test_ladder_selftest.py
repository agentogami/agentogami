"""e: a designed FAQ bot is self-tested end to end with only the client's build card.

The ladder's scripted design session (ladder_design.Session: real kernel, tools, hosts and 04.98 evaluation driver; only
the designer's and the target agent's models are scripted), without the Compose boot: the client approves the build card,
and then the quality set, the host's test world (made-up rows plus the built agent's own documents) and the self-test go
through with no further card; every approved case passes. Not a ladder rung (no Docker), so it runs with the Postgres jobs.
"""
from dataclasses import replace

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401  (fixture)

import ladder_design
from agentogami.testing.db import run_async
from rungs import RUNG1, RUNG2

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize('rung', [RUNG1, replace(RUNG2, attempts=())], ids=['faq', 'knowledge'])
def test_the_self_test_needs_only_the_build_card(rung, brain_api_db, brain_client, tmp_path):
    outcome = run_async(ladder_design.Session(rung, brain_api_db, brain_client, tmp_path).run())
    assert outcome.notes['approval_tools'] == ['brain.build_agent'], outcome.notes['approval_tools']
    # The platform's client-request writer asked once, at the build's first staging, and added no card or click
    assert outcome.notes['writer_requests'] == 1
    client_cases = [case for case in outcome.report['cases'] if case['source'] != 'safety']
    assert outcome.report['phase'] == 'completed', outcome.report
    assert [case['result'] for case in client_cases] == ['passed'] * len(rung.cases), client_cases
    # the test world pins exactly the built agent's own documents (agent_knowledge_refs), minted by the host
    assert outcome.notes['world_knowledge_refs'] == outcome.notes['expected_knowledge_refs']
    assert bool(outcome.notes['world_knowledge_refs']) == bool(rung.pages or rung.document)
    # g: the build card's approval is the exact-spec approval; the client's only other action is Deliver
    assert outcome.notes['approved_by_build'] and outcome.notes['review_clicks'] == 0
    assert outcome.card['deliver']['clicked'], outcome.card.get('blockers')
