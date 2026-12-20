"""A live agent runs on the model its owner chose (Models & Providers), from its next Go live or Refresh.

The export puts the main role on the chosen deploy row exactly as a Studio run assembles it (`composer.with_main_model`, the same rule
as `Composer._chosen_roles`); an agent without a choice is exported and requested exactly as before; a model this deployment does not
serve refuses the Go live by name before anything is packaged, and the live version keeps serving; a change made while the agent is
live is shown as applying at the next Refresh. Offline: the deployer is the real one with Docker and HTTP stand-ins.
"""
import json
from pathlib import Path

import pytest

from agentogami.contracts import AgentSpec, SpecRejected
from agentogami.hosts.golive import StartBody
from agentogami.hosts.golive_spool import ServeRequest, request_id_for
from agentogami.kernel.compose import load_deploy
from agentogami.kernel.compose.composer import unserved_refusal, with_main_model
from tests.hosts.test_golive import Exporter, _live_agent, _state_bytes, click, golive_of, owned, requests_of, run  # noqa: F401
from tests.hosts.test_golive_deployer import deployer_of

DEV = load_deploy(Path(__file__).resolve().parents[2] / 'deploy' / 'dev.yaml')


def _spec(fallback=('anthropic:claude-sonnet-4-6', 'openai:gpt-5.4')) -> AgentSpec:
    return AgentSpec.model_validate({
        'spec_version': 1, 'name': 'ws_0123456789ab', 'version': '1.0', 'profile': 'assist',
        'models': {'main': {'model': 'anthropic:claude-opus-4-6', 'max_output_tokens': 50_000, 'fallback': list(fallback)}},
        'instructions': 'Answer.', 'budget': {'mode': 'brake', 'currency': 'USD', 'per_run': 0.5, 'per_deployment_day': 50.0}})


def test_the_chosen_row_takes_the_main_role_with_the_specs_fallbacks_minus_itself_and_its_own_output_limit():
    moved = with_main_model(_spec(), DEV, 'managed:claude-sonnet-4-6')
    main = moved.models['main']
    assert (main.model, main.fallback) == ('anthropic:claude-sonnet-4-6', ('openai:gpt-5.4',))
    assert main.max_output_tokens == 32_000, "the spec's limit, at most the chosen row's (the row prices and limits it)"
    assert moved.model_copy(update={'models': _spec().models}) == _spec(), 'nothing else of the spec changes'


def test_the_chosen_row_takes_the_chain_the_deployment_names_for_it_less_itself():
    """Go live exports the chain the deployment names for the chosen model (hosts/built_agent_base.model_chains), as a Studio run
    assembles it; a model with no chain of its own keeps the spec's."""
    chains = {'anthropic:claude-sonnet-4-6': ('anthropic:claude-sonnet-4-6', 'openai:gpt-5.4-mini', 'openai:gpt-5.4')}
    moved = with_main_model(_spec(), DEV, 'managed:claude-sonnet-4-6', chains)
    assert (moved.models['main'].model, moved.models['main'].fallback) == (
        'anthropic:claude-sonnet-4-6', ('openai:gpt-5.4-mini', 'openai:gpt-5.4'))
    other = with_main_model(_spec(), DEV, 'openai:gpt-5.4-mini', chains)
    assert other.models['main'].fallback == ('anthropic:claude-sonnet-4-6', 'openai:gpt-5.4')


def test_no_change_when_the_choice_is_the_builds_own_row():
    spec = _spec()
    assert with_main_model(spec, DEV, 'anthropic:claude-opus-4-6') is spec
    assert with_main_model(spec, DEV, 'managed:claude-opus-4-6') is spec


def test_attack_a_model_the_deployment_does_not_serve_is_refused_by_name():
    with pytest.raises(SpecRejected, match='Models & Providers'):
        with_main_model(_spec(), DEV, 'managed:claude-unknown-9')


class ChoosingExporter(Exporter):
    """The test rig's exporter, recording the managed model the Go live asked for (`main_model`; absent when none was chosen)."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.models = []

    async def export(self, principal_, wid, *, main_model='(absent)', **kwargs):
        self.models.append(main_model)
        return await super().export(principal_, wid, **kwargs)


def _choosing(golive, choice):
    async def main_model(wid, ref):
        if isinstance(choice, Exception):
            raise choice
        return choice
    golive._main_model = main_model
    return golive


def test_go_live_exports_and_requests_the_chosen_managed_model(tmp_path, owned):
    products, store, wid, alice = owned
    golive = _choosing(golive_of(tmp_path, products, alice, exporter=ChoosingExporter()), 'anthropic:claude-sonnet-4-6')
    event = click(store, wid, alice)['event_id']
    run(golive.after_deliver(alice, wid))
    assert golive.exporter.models == ['anthropic:claude-sonnet-4-6']
    sent = json.loads((tmp_path / 'spool' / 'requests' / f'{request_id_for(wid, event)}.json').read_text())
    assert ServeRequest.model_validate(sent).main_model == 'anthropic:claude-sonnet-4-6'


def test_without_a_choice_the_export_call_and_the_request_are_as_before(tmp_path, owned):
    """Pin: an agent on its built model is exported by the very same call (no `main_model`) and its request file has no new key."""
    products, store, wid, alice = owned
    golive = _choosing(golive_of(tmp_path, products, alice, exporter=ChoosingExporter()), None)
    event = click(store, wid, alice)['event_id']
    run(golive.after_deliver(alice, wid))
    assert golive.exporter.models == ['(absent)']
    sent = json.loads((tmp_path / 'spool' / 'requests' / f'{request_id_for(wid, event)}.json').read_text())
    assert 'main_model' not in sent and 'byok' not in sent


def test_attack_an_unserved_choice_refuses_the_refresh_by_name_and_the_live_version_keeps_serving(tmp_path, owned):
    products, store, wid, alice = owned
    golive = _live_agent(tmp_path, owned)
    before, served = _state_bytes(tmp_path, wid), requests_of(tmp_path, 'done')
    _choosing(golive, unserved_refusal('managed:claude-unknown-9'))
    golive.exporter.calls.clear()
    run(golive.start(alice, wid, StartBody(request_id='r1', origins=[], refresh=True)))
    assert golive.exporter.calls == [], 'refused before anything was packaged'
    deployer_of(tmp_path).tick()
    assert _state_bytes(tmp_path, wid) == before and requests_of(tmp_path, 'done') == served, 'the deployer was asked nothing'
    view = run(golive.view(alice, wid))
    assert view.status == 'live' and "serves no model 'managed:claude-unknown-9'" in view.reason
    assert view.reason.endswith('The previous version keeps serving.')
    assert view.refusal_cause == 'model', 'Studio says it in plain words by this code; the reason stays the detail'


def test_a_choice_made_while_live_is_shown_as_applying_at_the_next_refresh(tmp_path, owned):
    products, store, wid, alice = owned
    golive = _live_agent(tmp_path, owned)
    assert run(golive.view(alice, wid)).model_change_pending is False, 'the live version runs what is chosen (its built model)'
    _choosing(golive, 'anthropic:claude-sonnet-4-6')
    assert run(golive.view(alice, wid)).model_change_pending is True
    _choosing(golive, None)
    assert run(golive.view(alice, wid)).model_change_pending is False
