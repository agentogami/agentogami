"""A designed agent's day spending limit is a setting with a default, never a refusal.

Outside `dev` an agent needs a finite day limit (`budget.per_deployment_day`, design 9.1). A design saved without one takes the default
for designed agents (`DESIGNED_DAY_LIMIT`, or the operator's `AGENTOGAMI_DESIGNED_AGENT_DAY_LIMIT`), never the deployment's own day cap,
which is shared by every client: the saved draft carries it, the build compiles it, the build card shows it as a setting and the live
agent is capped by that same figure. The deployment's own day limit is the most a person or the designer may set: a figure up to it
stays, one above it is refused by name, and the build never compiles one above it. No live model."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts import buildspec_destination as module
from agentogami.hosts.buildspec_destination import build_card, compile_typed_draft
from agentogami.kernel.budget import check_spend
from brain import designer_ops as ops

DAY = Decimal('40')          # the deployment's own day limit: the maximum
DEFAULT = Decimal('5')       # the default for a designed agent (DESIGNED_DAY_LIMIT)
VARIABLE = 'AGENTOGAMI_DESIGNED_AGENT_DAY_LIMIT'
DEPLOYMENT = AgentSpec.model_validate({
    'spec_version': 1, 'name': 'deploy', 'version': '1', 'profile': 'assist',
    'models': {'main': {'model': 'anthropic:claude-sonnet-4-6', 'max_output_tokens': 1000}},
    'instructions': 'The deployment.', 'budget': {'mode': 'brake', 'currency': 'USD', 'per_run': '5', 'per_deployment_day': str(DAY)},
    'limits': {'per_run': {'model_requests': 50, 'tool_calls': 80, 'active_time_s': 300.0}}})
DEFAULTS = ops.Defaults(day_budget=DAY, day_budget_default=DEFAULT)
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


@pytest.fixture(autouse=True)
def no_operator_setting(monkeypatch):
    monkeypatch.delenv(VARIABLE, raising=False)


def test_a_design_saved_without_a_day_limit_is_saved_with_the_designed_agent_default_not_the_deployments_cap():
    assert production_check(draft_start()), 'without the default the production check refuses the save'
    applied = engine.apply_ops(draft_start(), batch(purpose()), defaults=DEFAULTS, validate=production_check)
    assert applied.spec.budget.per_deployment_day == DEFAULT and applied.spec.budget.currency == 'USD'


@pytest.mark.parametrize('value', [12.5, 40])
def test_a_day_limit_the_designer_set_up_to_the_maximum_is_kept(value):
    applied = engine.apply_ops(draft_start(), batch(purpose(), {'op': 'set_guardrail', 'setting': 'budget_per_day', 'value': value,
                                                                'evidence': said(f'at most {value} dollars a day')}),
                               defaults=DEFAULTS, validate=production_check)
    assert applied.spec.budget.per_deployment_day == Decimal(str(value))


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


def _hooks():
    from agentogami.hosts.brain_designer_tools import designer_hooks
    return designer_hooks(SimpleNamespace(routes=SimpleNamespace(), client=SimpleNamespace(spec=DEPLOYMENT, deploy=None)))[0]


def test_the_designers_defaults_carry_the_maximum_and_the_designed_agent_default():
    defaults = _hooks()
    assert (defaults.day_budget, defaults.day_budget_default) == (DAY, DEFAULT)


def test_the_operators_configured_default_is_used_and_held_to_the_maximum(monkeypatch):
    monkeypatch.setenv(VARIABLE, '20.00')
    assert _hooks().day_budget_default == Decimal('20')
    assert _built(_draft()).budget.per_deployment_day == Decimal('20')
    monkeypatch.setenv(VARIABLE, '500')
    assert _hooks().day_budget_default == DAY, 'a configured default above the deployment\'s own is held to it'
    assert _built(_draft()).budget.per_deployment_day == DAY


@pytest.mark.parametrize('text', ['0', '-1', 'twenty', 'nan', 'inf', '5 USD'])
def test_an_unusable_operator_setting_is_refused_with_a_clear_error_naming_it(monkeypatch, text):
    from agentogami.hosts.built_agent_base import designed_day_setting
    monkeypatch.setenv(VARIABLE, text)
    with pytest.raises(ValueError, match=VARIABLE):
        designed_day_setting()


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


def test_a_draft_saved_before_without_a_day_limit_is_built_with_the_designed_agent_default():
    assert _built(_draft()).budget.per_deployment_day == DEFAULT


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
    assert card['per_day_budget'] == {'amount': '5.00', 'currency': 'USD', 'display': 'USD 5.00'}
    # what serves is the compiled spec the card was made from: its day allowance is the card's figure
    assert Decimal(card['per_day_budget']['amount']) * 1_000_000 == spec.budget.per_deployment_day_micro
    assert build_card({**manifest, 'spec': {'budget': {'currency': 'USD', 'per_run': '0.5'}}})['per_day_budget'] is None


def test_the_designer_host_refuses_to_start_with_an_unusable_operator_setting(monkeypatch):
    from agentogami.hosts.brain import check_client
    from agentogami.hosts.settings import SettingsError
    monkeypatch.setenv(VARIABLE, 'twenty')
    with pytest.raises(SettingsError) as refused:
        check_client(object(), object())     # refused before the client is read
    assert refused.value.variable == VARIABLE and str(refused.value).startswith(f'{VARIABLE} must be a positive amount')
    assert 'twenty' not in str(refused.value)    # a setting's refusal never repeats its value