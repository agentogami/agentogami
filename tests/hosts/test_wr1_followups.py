"""WR2 Part A: the two small fixes the WR1 review left.

A1. The actor `self-test:build-approval:<id>` is the self-test's own record of a decision (`consume.self_test_actor`).
A person whose subject id starts that way would have every card accepted when decided and refused when the call runs,
with no reason shown. The token table refuses such a user where tokens load, and the decision service refuses such an
actor in plain words (the other sources of identity: the owner's sessions, the widget's visitors).

A2. The designer's re-check after an act or reviewer refusal judges the draft as it will be built. It switches an untouched
`assist` profile to `act` only (a profile the client chose stays, so the brain hears the refusal now, not at the build),
and it keeps the first verdict's other refusals.
"""
from __future__ import annotations

import asyncio
import enum
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from agentogami.contracts import Principal, PrincipalKind, SecretRef
from agentogami.kernel.compose import TokenSpec
from agentogami.kernel.policy.consume import SELF_TEST_ACTOR_PREFIX, self_test_actor
from agentogami.kernel.policy.decisions import ApprovalDecisions, DecisionRefused


def _spec(user: str):
    return TokenSpec(token=SecretRef(secret='tokens/x'), account='t1', user=user, scopes=('text.read',))


class _Secrets:
    async def resolve(self, ref):
        return SimpleNamespace(reveal=lambda: 'a-long-random-token-of-sixteen-plus')


def _resolve(*tokens):
    from agentogami.hosts.auth import Authenticator
    return asyncio.run(Authenticator.resolve(tokens, secrets=_Secrets(), client_id='c1', policy=_policy()))


def _policy():
    from agentogami.contracts import PolicySpec
    return PolicySpec()


def test_a1_a_user_id_in_the_self_tests_form_is_refused_where_tokens_load_in_plain_words():
    from agentogami.hosts.auth import TokenRefused
    with pytest.raises(TokenRefused) as refused:
        _resolve(_spec(self_test_actor('apr_1')))
    assert refused.value.variable == f'identity.tokens[t1/{self_test_actor("apr_1")}].user'
    assert SELF_TEST_ACTOR_PREFIX in str(refused.value) and 'another user id' in str(refused.value)
    assert 'a-long-random-token' not in str(refused.value)
    assert repr(_resolve(_spec('alice'))) == 'Authenticator(1 tokens)'      # an ordinary id still resolves


def test_a1_the_decision_service_refuses_that_actor_before_it_reads_anything():
    service = ApprovalDecisions(None, None, tools={}, clock=None, approvals_decided=None)
    actor = Principal(client_id='c1', tenant_id='t1', subject_id=self_test_actor('apr_1'), kind=PrincipalKind.USER,
                      scopes=frozenset({'x'}))
    with pytest.raises(DecisionRefused, match='keeps for the build.s self-test'):
        asyncio.run(service.decide('apr_x', actor, 'approve', 0))


# A2 ---------------------------------------------------------------------------------------------------------------------
class _Profile(enum.Enum):
    assist = 'assist'
    act = 'act'


class _Draft(BaseModel):
    model_config = {'arbitrary_types_allowed': True}
    profile: _Profile = _Profile.assist
    policy: str = 'draft-policy'
    capabilities: dict = {}     # S1 / validate() reads it to judge a code_sandbox design as operator


class _Refusal:
    def __init__(self, rule, where='spec'):
        self.rule, self.where = rule, where

    def model_dump(self, mode='json'):
        return {'rule': self.rule, 'where': self.where, 'message': self.rule}


def _hooks(verdicts):
    """designer_hooks over a composer whose verdict depends on the profile and the policy it is shown."""
    from agentogami.hosts.brain_designer_tools import designer_hooks
    seen = []

    def validate(draft):
        seen.append((draft.profile.value, draft.policy))
        return SimpleNamespace(refusals=verdicts(draft), warnings=())   # a ValidationReport has both (reads warnings)
    client = SimpleNamespace(
        spec=SimpleNamespace(models={'main': SimpleNamespace(model='m:main', max_output_tokens=10)}, policy='deployment-policy',
                             tools=SimpleNamespace(modules=()), budget=SimpleNamespace(per_run=None, currency='USD')),
        deploy=SimpleNamespace(mcp={}))
    routes = SimpleNamespace(bounded=lambda draft, _preparing_target=False: None,
                             composer=SimpleNamespace(validate=validate, validate_build=validate))   
    _, check, _ = designer_hooks(SimpleNamespace(routes=routes, client=client))
    return check, seen


def _verdict(draft):
    found = [_Refusal('some-other-rule', 'tools.x')]
    if draft.profile is _Profile.assist:
        found.append(_Refusal('write-under-assist', 'profile'))
    return found


def test_a2_an_untouched_assist_profile_is_judged_as_the_act_it_will_be_built_as():
    check, seen = _hooks(_verdict)
    assert [item['rule'] for item in check(_Draft())] == ['some-other-rule']
    assert seen == [('assist', 'draft-policy'), ('act', 'deployment-policy')]


def test_a2_a_profile_the_client_chose_is_never_switched_and_the_brain_hears_the_refusal_now():
    check, seen = _hooks(_verdict)
    rules = [item['rule'] for item in check(_Draft(), profile_chosen=True)]
    assert rules == ['some-other-rule', 'write-under-assist']
    assert seen == [('assist', 'draft-policy'), ('assist', 'deployment-policy')]


def test_a2_the_first_verdicts_other_refusals_are_kept_even_when_the_recheck_no_longer_shows_them():
    def verdicts(draft):
        if draft.policy == 'draft-policy':
            return [_Refusal('write-under-assist', 'profile'), _Refusal('only-in-the-first', 'tools.y')]
        return [_Refusal('only-in-the-recheck', 'tools.z')]
    check, _ = _hooks(verdicts)
    assert [item['rule'] for item in check(_Draft())] == ['only-in-the-first', 'only-in-the-recheck']


def test_a2_the_designers_destination_tells_the_hook_whether_the_client_chose_the_profile():
    from brain.designer_destination import BrainDesignerDestination
    told = []

    def validate(draft, *, profile_chosen=False):
        told.append(profile_chosen)
        return []
    validate.knows_profile = True
    for revision, expected in ((0, False), (2, True)):
        destination = object.__new__(BrainDesignerDestination)
        destination.validate = validate
        destination.store = SimpleNamespace(build_profile=lambda wid, _r=revision: {'profile': 'assist', 'revision': _r})
        destination._validator('ws_1')(object())
        assert told[-1] is expected
    plain = lambda draft: []       # a hook that does not ask is handed on as it is
    destination.validate = plain
    assert destination._validator('ws_1') is plain
