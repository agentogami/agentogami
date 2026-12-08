"""Bug-class sweep 1, P67: a number the platform refuses to starve is refused wherever it can be set, naming the floor.

G6 run 1: "keep it economical" became 30 s, 4 model requests and 3 tool calls per answer and 8 of 19 cases stopped at
limit_reached. Round 10 refused such a batch in the typed designer (ANSWER_FLOORS). The BuildSpec dials compile into the same
limits and a draft may already hold low numbers, so the build and the Composition check (`checked_bounded`) refuse too.
Also: the improvement list keeps the NEWEST 64 candidates."""
import inspect
import logging
from types import SimpleNamespace

import pytest

from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts import buildspec_destination as destination
from agentogami.hosts.buildspec_destination import _SpecRefused, checked_bounded


def _spec(per_run=None, *, tools=True):
    raw = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000).spec
    if tools:
        raw['tools'] = {'modules': ['client.tools']}
    if per_run is not None:
        raw['limits'] = {'per_run': per_run}
    return AgentSpec.model_validate(raw)


ROUTES = SimpleNamespace(bounded=lambda spec, _preparing_target=False: 'bounded')


def test_the_build_refuses_a_tool_agent_whose_per_answer_limits_are_below_the_floors_and_names_each():
    with pytest.raises(_SpecRefused) as refused:
        checked_bounded(ROUTES, _spec({'model_requests': 4, 'tool_calls': 3, 'active_time_s': 30}))
    reason = refused.value.model_reason
    for name, value, floor in (('model_requests', 4, 10), ('tool_calls', 3, 8), ('active_time_s', 30, 60)):
        assert f'limits.per_run.{name}' in reason and f'{name} {value} is below {floor}' in reason
    assert 'budget_per_run' in reason, 'economy is the cost cap\'s job'
    # at the floors, or unset, or an agent with nothing to search or call: built as before
    assert checked_bounded(ROUTES, _spec({'model_requests': 10, 'tool_calls': 8, 'active_time_s': 60})) == 'bounded'
    assert checked_bounded(ROUTES, _spec()) == 'bounded'
    assert checked_bounded(ROUTES, _spec({'model_requests': 1}, tools=False)) == 'bounded'


def test_the_deployments_own_refusal_still_comes_first_and_both_build_paths_use_this_check():
    def bounded(spec, _preparing_target=False):
        raise destination.SpecRejected({'refusals': ['over the deployment ceiling']})
    with pytest.raises(_SpecRefused) as refused:
        checked_bounded(SimpleNamespace(bounded=bounded), _spec({'model_requests': 4}))
    assert 'over the deployment ceiling' in refused.value.model_reason and 'limit-floor' not in refused.value.model_reason
    # the BuildSpec path (_manifest) and the typed path (_typed_manifest) both end in it
    assert 'checked_bounded(self.routes, compiled)' in inspect.getsource(destination._KernelBuildDestination._manifest)
    assert 'checked_bounded(self.routes, compiled)' in inspect.getsource(destination._KernelBuildDestination._typed_manifest)


def test_the_improvement_list_keeps_the_newest_64_and_logs_how_many_it_left_out(caplog):
    from agentogami.hosts.brain_improvement import MAX_CANDIDATES, newest_candidates
    found = tuple(range(100))               # oldest first
    with caplog.at_level(logging.WARNING):
        kept = newest_candidates(found)
    assert kept == tuple(range(36, 100)) and len(kept) == MAX_CANDIDATES == 64
    assert 'showing the newest 64 of 100' in caplog.text
    caplog.clear()
    assert newest_candidates(range(64)) == tuple(range(64)) and caplog.text == ''
    assert newest_candidates(()) == ()
