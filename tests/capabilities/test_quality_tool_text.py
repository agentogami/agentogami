"""P4 (live d-faq 20261017T233810Z, "rules in tool descriptions"): each quality tool says what it does and what it
needs. The run's brain staged two drafts with propose_cases, never published them and told the client for 25 turns to
approve "test cards" that did not exist: the four stage/approve tools shared one docstring ("Store a draft, or publish
this exact draft only after authenticated human approval"), and nothing said that a draft is not a set, which call opens
the client's card, or what eval_run needs. Pure: the declarations only, no database."""
import inspect

from agentogami.capabilities.quality.evaluation import make_evaluation_tools
from agentogami.capabilities.quality.generation_tools import make_generation_tool
from agentogami.capabilities.quality.tools import make_tools


def _docs():
    service = object()
    bindings = (*make_tools(service, idempotency_window_s=600.0),
                make_generation_tool(service, idempotency_window_s=600.0), *make_evaluation_tools(service))
    return {binding.spec.name: inspect.getdoc(binding.fn) for binding in bindings}


def test_each_quality_tool_has_its_own_description():
    docs = _docs()
    names = ('stage_quality_set', 'approve_quality_set', 'stage_quality_fixture', 'approve_quality_fixture',
             'propose_cases', 'eval_run', 'run_agent_test', 'transition_quality_case', 'publish_quality_change')
    assert set(names) <= set(docs)
    assert len({docs[name] for name in names}) == len(names), docs


def test_a_draft_is_not_a_set_and_the_publishing_call_says_what_it_needs_and_returns():
    docs = _docs()
    for kind, field in (('set', 'set'), ('fixture', 'fixture')):
        stage, approve = docs[f'stage_quality_{kind}'], docs[f'approve_quality_{kind}']
        assert 'draft' in stage and f'approve_quality_{kind} publishes it' in stage, stage
        assert 'expected_revision is null for a new draft_id' in stage
        for need in ('draft_id', 'expected_revision', "exactly the draft's stored content"):
            assert need in approve, (kind, need)
        assert 'workspace_id' not in approve, 'the host fills the workspace; the text no longer asks for it'
        # The client's build approval is the authority; no card of its own
        assert "Needs a committed build" in approve and 'no card opens' in approve and 'version_id and sha256' in approve
        assert f'eval_run\'s {field}_version and {field}_sha256' in approve
    assert 'get_sample_world returns a complete made-up one' in docs['stage_quality_fixture']
    # gate a-acme 2317fb94: the designer guessed difficulty "routine", privacy "synthetic" and a source object
    for allowed in ('difficulty (easy, medium, hard or very_hard)', 'privacy (normal or sensitive)',
                    'source (client, knowledge, real_data, scenario, safety, feedback or synthetic)', 'criteria: a list of texts'):
        assert allowed in docs['stage_quality_set'], allowed
    propose = docs['propose_cases']
    assert 'draft' in propose and "revision and sha256, not its cases" in propose
    assert "quality_source, passed unchanged" in propose and 'its own tile' in propose


def test_eval_run_names_everything_it_needs():
    docs = _docs()
    for name in ('eval_run', 'run_agent_test'):
        text = docs[name]
        for need in ('set_version, set_sha256', 'fixture_version, fixture_sha256', "the build's spec_ref",
                     'an existing task whose spend limit covers total_limits.spend', 'micro-units',
                     'runs no cases', 'Needs a committed build', 'no card opens',   
                     'may be left out',   # P17: the built agent's own limits
                     'Building again closes a self-test that is still running.'):   # live gate 8: a fact
            assert need in text, (name, need)
    assert 'eval_run' in docs['run_agent_test']
