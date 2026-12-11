"""A designed agent's day spending limit is a setting with a default, never a refusal.

Outside `dev` an agent needs a finite day limit (`budget.per_deployment_day`, design 9.1). A design saved without one takes the
deployment's own day limit (the server's `budget.per_deployment_day`): the saved draft carries it, the build compiles it, the build card
shows it as a setting and the live agent is capped by that same figure. A figure the person or the designer set stays. A figure above
the deployment's own is refused by name, and the build never compiles one above it. No live model."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts import buildspec_destination as module
from agentogami.hosts.buildspec_destination import build_card, compile_typed_draft
from agentogami.kernel.budget import check_spend
from brain import designer_ops as ops

DAY = Decimal('40')
DEPLOYMENT = AgentSpec.model_validate({
    'spec_version': 1, 'name': 'deploy', 'version': '1', 'profile': 'assist',
    'models': {'main': {'model': 'anthropic:claude-sonnet-4-6', 'max_output_tokens': 1000}},
    'instructions': 'The deployment.', 'budget': {'mode': 'brake', 'currency': 'USD', 'per_run': '5', 'per_deployment_day': str(DAY)},
    'limits': {'per_run': {'model_requests': 50, 'tool_calls': 80, 'active_time_s': 300.0}}})
DEFAULTS = ops.Defaults(day_budget=DAY)
WORDS = 'Answer questions about our bakery for customers'


def said(text=WORDS):
    return {'kind': 'client_words', 'text': text}


def batch(*items):
    return ops.OpsRequest.model_validate({'ops': list(items)})


def purpose():
    return {'op': 'set_purpose', 'text': 'Answer bakery questions for customers.', 'evidence': said()}


def draft_start():
    return AgentSpec.model_validate(engine.new_draft('ws_000000000000', model='anthropic:claude-sonnet-4-6', max_output_tokens=1000,
                                                     currency='USD', per_run=0.5).spec)


def production_check(spec):
    """The deployment's validation of a draft in `prod`: the spend rule refuses an agent without a day limit."""
    return [{'rule': 'spend', 'where': problem.partition(':')[0], 'message': problem} for problem in check_spend(spec.budget, 'prod')]


# --- the designer's save --------------------------------------------------------------------------------------------------------


def test_a_design_saved_without_a_day_limit_is_saved_with_the_deployments_own():
    assert production_check(draft_start()), 'without the default the production check refuses the save'
    applied = engine.apply_ops(draft_start(), batch(purpose()), defaults=DEFAULTS, validate=production_check)
    assert applied.spec.budget.per_deployment_day == DAY and applied.spec.budget.currency == 'USD'


def test_a_day_limit_the_designer_set_is_kept():
    applied = engine.apply_ops(draft_start(), batch(purpose(), {'op': 'set_guardrail', 'setting': 'budget_per_day', 'value': 12.5,
                                                                'evidence': said('at most 12.50 dollars a day')}),
                               defaults=DEFAULTS, validate=production_check)
    assert applied.spec.budget.per_deployment_day == Decimal('12.5')


@pytest.mark.parametrize('value', [40.01, 1_000_000, '999999'])
def test_a_day_limit_above_the_deployments_is_refused_naming_the_maximum(value):
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(draft_start(), batch(purpose(), {'op': 'set_guardrail', 'setting': 'budget_per_day', 'value': value,
                                                          'evidence': said('spend whatever it takes')}),
                         defaults=DEFAULTS, validate=production_check)
    message = ' '.join(item['message'] for item in refused.value.findings)
    assert 'USD 40.00' in message and 'budget_per_day' in message


def test_a_host_that_names_no_day_limit_fills_nothing():
    applied = engine.apply_ops(draft_start(), batch(purpose()), defaults=ops.Defaults())
    assert applied.spec.budget.per_deployment_day is None


def test_the_designers_defaults_carry_the_deployments_day_limit():
    from agentogami.hosts.brain_designer_tools import designer_hooks
    build = SimpleNamespace(routes=SimpleNamespace(), client=SimpleNamespace(spec=DEPLOYMENT, deploy=None))
    defaults, _, _ = designer_hooks(build)
    assert defaults.day_budget == DAY


# --- the build ------------------------------------------------------------------------------------------------------------------


class _Store:
    def build_profile(self, wid):
        return {'profile': 'assist', 'revision': 0, 'actor': None}

    def build_audience(self, wid):
        return {'audience': 'customer', 'revision': 0, 'actor': None}


def _draft(day=None):
    budget = {'currency': 'USD', 'per_run': 0.5, **({} if day is None else {'per_deployment_day': day})}
    spec = {'spec_version': 1, 'name': 'ws', 'version': 'draft-1', 'profile': 'assist',
            'models': {'main': {'model': 'anthropic:claude-sonnet-4-6', 'max_output_tokens': 1000}},
            'instructions': 'Answer bakery questions.', 'budget': budget, 'tools': {'modules': ['tools']}}
    return SimpleNamespace(spec=spec, spec_hash='a' * 64, evidence=())


def _built(draft):
    return compile_typed_draft(_Store(), 'ws', draft, DEPLOYMENT)[0]


def test_a_draft_saved_before_without_a_day_limit_is_built_with_the_deployments_own():
    assert _built(_draft()).budget.per_deployment_day == DAY


def test_the_build_keeps_a_lower_day_limit_and_never_compiles_one_above_the_deployments():
    assert _built(_draft(12.5)).budget.per_deployment_day == Decimal('12.5')
    assert _built(_draft(5000)).budget.per_deployment_day == DAY, 'a stored figure above the deployment is held to it'


def test_the_card_shows_the_day_limit_the_live_agent_is_capped_by(monkeypatch):
    monkeypatch.setattr(module, 'design_summary', lambda manifest: {'knowledge_sources': [], 'connections': []})
    spec = _built(_draft())
    manifest = {'build_profile': {'profile': 'assist', 'revision': 0, 'actor': None},
                'build_audience': {'audience': 'customer', 'revision': 0, 'actor': None}, 'purpose': None, 'self_test_cap': None,
                'spec': spec.model_dump(mode='json')}
    card = build_card(manifest)
    assert card['per_day_budget'] == {'amount': '40.00', 'currency': 'USD', 'display': 'USD 40.00'}
    # what serves is the compiled spec the card was made from: its day allowance is the card's figure
    assert Decimal(card['per_day_budget']['amount']) * 1_000_000 == spec.budget.per_deployment_day_micro
    assert build_card({**manifest, 'spec': {'budget': {'currency': 'USD', 'per_run': '0.5'}}})['per_day_budget'] is None
