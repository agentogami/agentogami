"""Bakery run 1 (D8): the built agent got USD 5.00 a conversation for a client who said "a few cents". An agent that only
answers from documents, where no spend limit was set, is built with a small one; a limit the designer set from the client's
words stays; an agent with tools keeps the draft's start; the build card shows the figure in plain words. No live model."""
from types import SimpleNamespace

import pytest

from agentogami.contracts import AgentSpec
from agentogami.hosts import buildspec_destination as module
from agentogami.hosts.buildspec_destination import build_card, compile_typed_draft
from brain.designer_ops import EvidenceEntry

DEPLOYMENT = AgentSpec.model_validate({
    'spec_version': 1, 'name': 'deploy', 'version': '1', 'profile': 'assist',
    'models': {'main': {'model': 'anthropic:claude-sonnet-4-6', 'max_output_tokens': 1000}},
    'instructions': 'The deployment.', 'budget': {'mode': 'brake', 'currency': 'USD', 'per_run': '5'},
    'limits': {'per_run': {'model_requests': 50, 'tool_calls': 80, 'active_time_s': 300.0}}})


class _Store:
    def build_profile(self, wid):
        return {'profile': 'assist', 'revision': 0, 'actor': None}

    def build_audience(self, wid):
        return {'audience': 'customer', 'revision': 0, 'actor': None}


def _draft(*, capabilities=None, modules=(), evidence=(), per_run=5.0):
    spec = {'spec_version': 1, 'name': 'ws', 'version': 'draft-1', 'profile': 'assist',
            'models': {'main': {'model': 'anthropic:claude-sonnet-4-6', 'max_output_tokens': 1000}},
            'instructions': 'Answer from the bakery page.', 'budget': {'currency': 'USD', 'per_run': per_run},
            'capabilities': capabilities or {}, 'tools': {'modules': list(modules)}}
    return SimpleNamespace(spec=spec, spec_hash='a' * 64, evidence=tuple(evidence))


def _built(draft):
    return compile_typed_draft(_Store(), 'ws', draft, DEPLOYMENT)[0]


def test_an_answer_only_design_with_no_stated_limit_is_built_with_a_small_one():
    spec = _built(_draft())
    assert str(spec.budget.per_run) in ('0.1', '0.80', '0.800000'), spec.budget.per_run
    assert spec.budget.per_run < 1


def test_a_limit_the_designer_set_from_the_clients_words_is_kept():
    said = EvidenceEntry(setting='budget_per_run', value='0.25', kind='client_words',
                         evidence='a few cents per conversation', tile='guardrails')
    spec = _built(_draft(per_run=0.25, evidence=[said]))
    assert float(spec.budget.per_run) == 0.25


def test_an_agent_with_a_tool_keeps_the_drafts_start_and_is_still_bounded_by_the_ceiling():
    spec = _built(_draft(modules=['tools']))
    assert float(spec.budget.per_run) == 5.0


def test_a_rollback_recompile_has_no_evidence_and_keeps_the_stored_figure():
    stored = SimpleNamespace(spec=_draft(per_run=0.4).spec, spec_hash='b' * 64)
    assert float(compile_typed_draft(_Store(), 'ws', stored, DEPLOYMENT)[0].budget.per_run) == 0.4


def test_the_card_states_what_one_answer_may_spend_as_money(monkeypatch):
    """bakery review: `budget.per_run` is the root run's limit and every customer message starts its own run, so the figure is
    per answer; the card heading (translated) says so, the display is the money alone, like the self-test cap."""
    monkeypatch.setattr(module, 'design_summary', lambda manifest: {'knowledge_sources': [], 'connections': []})
    base = {'build_profile': {'profile': 'assist', 'revision': 0, 'actor': None},
            'build_audience': {'audience': 'customer', 'revision': 0, 'actor': None}, 'purpose': None, 'self_test_cap': None}
    card = build_card({**base, 'spec': {'budget': {'currency': 'USD', 'per_run': '0.800000'}}})
    assert card['per_run_budget'] == {'amount': '0.80', 'currency': 'USD',
                                      'display': 'USD 0.80'}
    assert build_card({**base, 'spec': {'budget': {'currency': 'USD', 'per_run': '5.000000'}}})['per_run_budget']['amount'] == '5.00'
    assert build_card({**base, 'spec': {'budget': {'currency': 'USD', 'per_run': '0.025'}}})['per_run_budget']['amount'] == '0.025'
    assert build_card({**base, 'spec': {}})['per_run_budget'] is None
