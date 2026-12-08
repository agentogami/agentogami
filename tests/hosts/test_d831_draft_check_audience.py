"""The designer's draft check judges a draft for the audience the build will compile it for.

Live (uc22, old brain, batch 58230): the facts said "audience internal (chosen by the client, revision 1)", and the draft check
refused the batch with "code_sandbox requires an explicitly internal audience". The check read the draft's own audience (the
default, customer), while the build (`compile_typed_draft`) compiles the person's recorded choice. Now both resolve it with one
function, `buildspec_destination.built_audience`: a choice the person made always stands; on an untouched default, the audience the
designer set from the client's own words; and an untouched default the design needs as internal is checked as the build prepares it
(P9: the card shows it as needed by the design, and the build waits for the client's own choice there).

Real composer with the code sandbox bound (as production and Stack 1 have it), through the designer destination of both packs (p13's
operation batch, p14's folder). The attack: a draft cannot claim internal when the client chose customer; the refusal is recorded.
"""
from types import SimpleNamespace

import pytest

from agentogami.hosts.buildspec_destination import compile_typed_draft
from tests.hosts.test_lean_load_agent import GOAL, STAFF, UC08, Rig
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401  (fixtures)

NEEDS_INTERNAL = 'code_sandbox requires an explicitly internal audience'


def _composer_with_the_code_sandbox():
    """A real Composer on the example's dev deploy whose host binds the code sandbox (tests/kernel/compose/test_design_build_check)."""
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / 'tests' / 'kernel' / 'compose'))
    sys.path.insert(0, str(root / 'tests' / 'kernel' / 'budget'))
    from compose_harness import EXAMPLE, composer
    from test_design_build_check import _task_sandbox_only
    from agentogami.adapters.code_sandbox import client as wire_client
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.hosts.code_sandbox import CodeSandboxHost
    made = composer(None, catalog=dict(CATALOG), client_root=EXAMPLE)
    made._execution = CodeSandboxHost(connector=wire_client.UnixSocket('/run/agentogami/code-sandbox.sock')).bind(
        _task_sandbox_only(), 'dev')
    return made


def _rig(owned, chosen=None):
    from agentogami.hosts.brain_designer_tools import designer_hooks
    from agentogami.hosts.client import load_client
    from tests.hosts.test_code_sandbox_build import ROOT
    routes = SimpleNamespace(bounded=lambda spec, **_: None, composer=_composer_with_the_code_sandbox())
    _defaults, validate, _base = designer_hooks(SimpleNamespace(routes=routes, client=load_client(ROOT / 'clients' / 'brain', 'dev')))
    products, store, wid, alice = owned
    if chosen is not None:   # the client's own choice, as the host's audience route records it
        store.set_build_audience(wid, expected_revision=0, audience=chosen,
                                 principal={'client_id': alice.client_id, 'tenant_id': alice.tenant_id, 'subject_id': alice.subject_id})
    rig = Rig(products, store, wid, alice, validate=validate)
    rig.destination.base_model = ('anthropic:claude-sonnet-4-6', 1000, 'USD', 0.5)   # the example deployment's own
    return rig


def _folder(audience=None):
    head = 'name: Weekly figures\ncapabilities: [code_sandbox]\n'
    if audience is not None:
        head += f'audience: {audience}\nquotes:\n  audience: "{STAFF}"\n'
    return {'agent.yaml': head, 'instructions.md': UC08['instructions.md']}


SANDBOX = {'op': 'add_capability', 'capability': 'code_sandbox', 'config': {}, 'evidence': {'kind': 'client_words', 'text': GOAL}}
INTERNAL = {'op': 'set_audience', 'audience': 'internal', 'evidence': {'kind': 'client_words', 'text': STAFF}}


def _refused_for_customers(result):
    return any(NEEDS_INTERNAL in str(item) for item in result.get('findings') or result.get('refusals') or ())


def test_p14_a_code_sandbox_folder_loads_when_the_client_chose_internal_and_the_draft_says_nothing(owned):
    rig = _rig(owned, chosen='internal')
    loaded = rig.load('k1', _folder(), said=(GOAL,))
    assert loaded['ok'] is True, loaded
    assert 'code_sandbox' in rig.draft().spec['capabilities']


def test_p13_a_code_sandbox_batch_lands_when_the_client_chose_internal_and_the_draft_says_nothing(owned):
    rig = _rig(owned, chosen='internal')
    landed = rig.batch('b1', SANDBOX, said=(GOAL,))
    assert landed['ok'] is True, landed


@pytest.mark.parametrize('pack', ['p13', 'p14'])
def test_a_draft_cannot_claim_internal_when_the_client_chose_customer(owned, pack):
    """The attack: the draft's audience stands on the client's words (they are in what the client wrote), but the client's own
    choice on the card is customer. The build compiles customer, so the check refuses the code sandbox now, and records it."""
    rig = _rig(owned, chosen='customer')
    if pack == 'p14':
        result = rig.load('k1', _folder('internal'), said=(GOAL, STAFF))
    else:
        result = rig.batch('b1', INTERNAL, SANDBOX, said=(GOAL, STAFF))
    assert result['ok'] is False and _refused_for_customers(result), result
    assert rig.draft().failed_cycles == 1 and 'code_sandbox' not in rig.draft().spec.get('capabilities', {})


def test_on_an_untouched_default_a_design_that_needs_internal_is_checked_as_the_build_prepares_it(owned):
    """P9: nobody chose the audience. The build prepares the card with internal, shown as needed by the design, and builds only once
    the client chose it there (buildspec_destination `needs_client_choice`); so the check does not refuse it now."""
    rig = _rig(owned)
    loaded = rig.load('k1', _folder(), said=(GOAL,))
    assert loaded['ok'] is True, loaded


@pytest.mark.parametrize('record,from_words,override,expected', [
    ({'audience': 'internal', 'revision': 1, 'actor': {'subject_id': 'u1'}}, None, None, 'internal'),        # the client chose
    ({'audience': 'customer', 'revision': 2, 'actor': {'subject_id': 'u1'}}, 'internal', None, 'customer'),  # the choice stands
    ({'audience': 'customer', 'revision': 0, 'actor': None}, 'internal', None, 'internal'),                   # Their words
    ({'audience': 'customer', 'revision': 0, 'actor': None}, None, None, 'customer'),
    ({'audience': 'customer', 'revision': 0, 'actor': None}, 'customer', {'audience': 'internal'}, 'internal')])   # P9 / rollback
def test_one_function_resolves_the_audience_for_the_build_and_the_check(record, from_words, override, expected):
    from agentogami.hosts.buildspec_destination import built_audience
    assert built_audience(record, override=override, from_words=from_words) == expected


def test_the_build_compiles_the_audience_through_the_same_function(monkeypatch):
    from agentogami.hosts import buildspec_destination
    from tests.hosts.test_code_sandbox_build import _deployment, _draft
    asked = []
    original = buildspec_destination.built_audience
    monkeypatch.setattr(buildspec_destination, 'built_audience', lambda *a, **kw: asked.append((a, kw)) or original(*a, **kw))
    store = SimpleNamespace(build_profile=lambda wid: {'profile': 'act', 'revision': 0, 'actor': None},
                            build_audience=lambda wid: {'audience': 'internal', 'revision': 1, 'actor': {'subject_id': 'u1'}})
    compiled, *_ = compile_typed_draft(store, 'ws_' + 'a' * 12, _draft({'code_sandbox': {}}), _deployment())
    assert compiled.audience == 'internal' and len(asked) == 1
