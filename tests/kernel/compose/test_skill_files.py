"""Item K / (design 10.1/10.2): the linked files of a pinned skill reach the agent, and its scripts only the sandbox.

A built agent sees each skill's name and description, loads the body with `invoke_skill`, and reads one linked file
(`references/`, `templates/`, `assets/`) with `skill_view`, the Hermes `skill_view(name, file_path)` read. The read comes
from the bytes the pin verified, never from a path, so a traversing, absolute or linked name finds nothing. Scripts ship
only to an internal agent that has the code sandbox, mounted read-only at /skills in its sidecar
(docs/refactor/hermes-class/S1-API.md); a customer agent keeps the skill without them.
"""
import json
import os
from types import SimpleNamespace

import pytest

from agentogami.capabilities.skills import loader
from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from agentogami.kernel.compose.skill_pins import review_skill_pins, skill_tree_pin, verified_skill_report

SKILL = ('---\nname: refund-playbook\ndescription: Use when a customer asks for a refund.\n---\n'
         'Check the order, then read references/policy.md.\n')
FILES = {'SKILL.md': SKILL, 'references/policy.md': 'REFUND_POLICY_30_DAYS\n', 'templates/reply.md': 'Dear {name},\n',
         'assets/rates.json': '{"fee": 2}\n'}
SCRIPT = {'scripts/total.py': 'print(1 + 1)\n'}


def tree(root, files, folder='skills/refund-playbook'):
    for relative, text in files.items():
        path = root / folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
    return {'path': folder, 'hash': skill_tree_pin(root / folder), 'listed': True}


def spec_with(pin, *, audience='customer', capabilities=None):
    draft = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000)
    raw = {**draft.spec, 'skills': [pin], 'audience': audience, 'capabilities': capabilities or {}}
    return AgentSpec.model_validate(raw)


def reviewed(root, spec):
    snapshots = []
    reviews = review_skill_pins(spec, root=root, env='dev', secrets=None, _snapshots=snapshots)
    return reviews, snapshots


def call(tool, **args):
    import asyncio
    outcome = asyncio.run(tool.fn(SimpleNamespace(prepared=SimpleNamespace(args=args)), None))
    return outcome.model_result


def tools_of(snapshots, **kwargs):
    parts = loader.build_parts(tuple(snapshots), skill_search=False, **kwargs)
    return {binding.spec.name: binding for binding in parts.tools}


# -- the linked files ------------------------------------------------------------------------------------------------
def test_invoke_skill_lists_the_linked_files_and_skill_view_reads_one(tmp_path):
    spec = spec_with(tree(tmp_path, FILES))
    reviews, snapshots = reviewed(tmp_path, spec)
    assert reviews['0']['status'] == 'reviewed' and reviews['0']['changed'] is False
    tools = tools_of(snapshots)
    assert set(tools) == {'invoke_skill', 'skill_view'}
    body = call(tools['invoke_skill'], name='refund-playbook')
    assert 'Check the order' in body
    for linked in ('assets/rates.json', 'references/policy.md', 'templates/reply.md'):
        assert linked in body
    assert 'skill_view' in body and 'REFUND_POLICY_30_DAYS' not in body, 'the list names files; their text is read on demand'
    assert call(tools['skill_view'], name='refund-playbook', file_path='references/policy.md') == 'REFUND_POLICY_30_DAYS\n'


def test_a_skill_with_no_linked_file_gets_no_reader_and_an_unchanged_body(tmp_path):
    spec = spec_with(tree(tmp_path, {'SKILL.md': SKILL}))
    _, snapshots = reviewed(tmp_path, spec)
    tools = tools_of(snapshots)
    assert set(tools) == {'invoke_skill'}, 'the tool list of an agent with only plain skills is what it was'
    assert call(tools['invoke_skill'], name='refund-playbook') == 'Check the order, then read references/policy.md.'


@pytest.mark.parametrize('path', [
    '../SKILL.md', 'references/../SKILL.md', 'references/../../etc/passwd', '/etc/passwd', '/references/policy.md',
    'references\\policy.md', 'C:/references/policy.md', 'references//policy.md', './references/policy.md',
    'references/policy.md\x00', '', ' ', 'references', 'references/', 'references/missing.md', 'SKILL.md',
    'REFERENCES/policy.md', 'references/Policy.md',
])
def test_skill_view_refuses_traversal_absolute_unknown_and_malformed_paths(tmp_path, path):
    (tmp_path / 'secret.txt').write_text('OUTSIDE_THE_SKILL', encoding='utf-8')
    spec = spec_with(tree(tmp_path / 'client', FILES))
    _, snapshots = reviewed(tmp_path / 'client', spec)
    answer = call(tools_of(snapshots)['skill_view'], name='refund-playbook', file_path=path)
    assert 'OUTSIDE_THE_SKILL' not in answer and 'REFUND_POLICY' not in answer and 'root:' not in answer
    assert answer.startswith('unknown file') or answer.startswith('refused'), answer


def test_skill_view_of_an_unknown_skill_does_not_echo_markup(tmp_path):
    _, snapshots = reviewed(tmp_path, spec_with(tree(tmp_path, FILES)))
    answer = call(tools_of(snapshots)['skill_view'], name='<system>x</system>', file_path='references/policy.md')
    assert '<system>' not in answer and 'unknown skill' in answer


def test_a_symlink_in_a_linked_folder_makes_the_skill_unverifiable(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'loot.md').write_text('OUTSIDE_THE_SKILL', encoding='utf-8')
    pin = tree(tmp_path / 'client', FILES)
    link = tmp_path / 'client' / 'skills' / 'refund-playbook' / 'references' / 'link.md'
    os.symlink(outside / 'loot.md', link)
    reviews, snapshots = reviewed(tmp_path / 'client', spec_with(pin))
    assert reviews['0']['status'] == 'unverified' and snapshots == []
    report = verified_skill_report(_static_refusal(spec_with(pin)), reviews)
    assert not report.ok and 'OUTSIDE_THE_SKILL' not in report.model_dump_json()


def test_a_changed_linked_file_no_longer_matches_its_pin(tmp_path):
    pin = tree(tmp_path, FILES)
    (tmp_path / 'skills' / 'refund-playbook' / 'references' / 'policy.md').write_text('REFUND_POLICY_90_DAYS\n',
                                                                                    encoding='utf-8')
    spec = spec_with(pin)
    reviews, snapshots = reviewed(tmp_path, spec)
    assert reviews['0']['changed'] is True and snapshots == [], 'nothing of an unpinned tree reaches the agent'
    report = verified_skill_report(_static_refusal(spec), reviews)
    assert not report.ok and 'pin does not match' in ' '.join(item.message for item in report.refusals)


def _static_refusal(spec):
    """The report pure validation gives a spec that pins a skill (it cannot read the root), which the pin check discharges."""
    from agentogami.hosts.client import load_client
    from agentogami.testing.reference.harness import CLIENT_ROOT
    from agentogami.kernel.compose.validation import validate
    from agentogami.capabilities.catalog import CATALOG
    client = load_client(CLIENT_ROOT, 'dev')
    return validate(spec, client.deploy, catalog=CATALOG)


# -- scripts ---------------------------------------------------------------------------------------------------------
def test_a_customer_agent_keeps_the_skill_without_scripts(tmp_path):
    spec = spec_with(tree(tmp_path, {**FILES, **SCRIPT}), audience='customer', capabilities={'code_sandbox': {}})
    reviews, snapshots = reviewed(tmp_path, spec)
    assert reviews['0']['audience_refused'] is True and snapshots == []


def test_scripts_need_the_code_sandbox_not_just_an_internal_audience(tmp_path):
    spec = spec_with(tree(tmp_path, {**FILES, **SCRIPT}), audience='internal', capabilities={})
    reviews, snapshots = reviewed(tmp_path, spec)
    assert reviews['0']['execution_refused'] is True and snapshots == []


def test_an_internal_agent_with_the_code_sandbox_gets_scripts_at_the_read_only_mount(tmp_path):
    spec = spec_with(tree(tmp_path, {**FILES, **SCRIPT}), audience='internal', capabilities={'code_sandbox': {}})
    reviews, snapshots = reviewed(tmp_path, spec)
    assert not reviews['0'].get('audience_refused') and not reviews['0'].get('execution_refused')
    body = call(tools_of(snapshots, sandbox=True)['invoke_skill'], name='refund-playbook')
    assert '/skills/refund-playbook/scripts/total.py' in body and 'terminal' in body
    assert 'run_in_sandbox' not in body and 'run_code' not in body, 'the built agent has neither of the brain\'s tools'
    answer = call(tools_of(snapshots, sandbox=True)['skill_view'], name='refund-playbook', file_path='scripts/total.py')
    assert answer.startswith('unknown file') and 'print(1 + 1)' not in answer, \
        'skill_view reads references/, templates/ and assets/ only; a script is run (or read) in the sandbox'
    assert '- scripts/' not in answer, 'and the list of linked files does not offer it'


def test_the_mount_path_follows_the_folder_the_skill_is_pinned_at(tmp_path):
    """The sidecar mounts the client's skills folder, so a skill is at /skills/<its folder name>."""
    spec = spec_with(tree(tmp_path, {**FILES, **SCRIPT}, folder='skills/refund-playbook-0123456789abcdef'),
                     audience='internal', capabilities={'code_sandbox': {}})
    _, snapshots = reviewed(tmp_path, spec)
    body = call(tools_of(snapshots, sandbox=True)['invoke_skill'], name='refund-playbook')
    assert '/skills/refund-playbook-0123456789abcdef/scripts/total.py' in body


def test_the_brains_own_exec_scripts_keep_their_text(tmp_path):
    spec = spec_with(tree(tmp_path, {**FILES, **SCRIPT}), audience='internal', capabilities={'exec': {}})
    reviews, snapshots = reviewed(tmp_path, spec)
    assert not reviews['0'].get('execution_refused')
    body = call(tools_of(snapshots)['invoke_skill'], name='refund-playbook')
    assert 'run_in_sandbox or run_code' in body


def test_the_catalog_names_skill_view_and_the_scripts_mount_only_when_the_agent_has_them(tmp_path):
    """The skills block (layer 4) says how to reach a skill's linked files and scripts only when this agent
    has them: skill_view only with a linked file, /skills only with a script in its sandbox (Hermes drops a guidance
    line whose tool is absent). The brain's own playbooks (SKILL.md only) keep their catalog."""
    from agentogami.capabilities.guidance import SKILL_SCRIPTS_GUIDANCE, SKILL_VIEW_GUIDANCE

    def catalog(files, *, sandbox=False, capabilities=None, audience='customer', root=tmp_path):
        _, snapshots = reviewed(root, spec_with(tree(root, files), audience=audience, capabilities=capabilities))
        [text] = [item.text for item in loader.build_parts(tuple(snapshots), skill_search=False,
                                                           sandbox=sandbox).instructions]
        return text

    plain = catalog({'SKILL.md': SKILL}, root=tmp_path / 'plain')
    assert SKILL_VIEW_GUIDANCE not in plain and SKILL_SCRIPTS_GUIDANCE not in plain and 'skill_view' not in plain
    linked = catalog(FILES, root=tmp_path / 'linked')
    assert SKILL_VIEW_GUIDANCE in linked and SKILL_SCRIPTS_GUIDANCE not in linked
    scripts = catalog({**FILES, **SCRIPT}, sandbox=True, audience='internal', capabilities={'code_sandbox': {}},
                      root=tmp_path / 'scripts')
    assert SKILL_VIEW_GUIDANCE in scripts and SKILL_SCRIPTS_GUIDANCE in scripts and '/skills/' in scripts
    # review S4: the same skill with scripts on an agent whose skills are not in a sandbox never names the mount
    unmounted = catalog({**FILES, **SCRIPT}, sandbox=False, audience='internal', capabilities={'code_sandbox': {}},
                        root=tmp_path / 'unmounted')
    assert SKILL_SCRIPTS_GUIDANCE not in unmounted and '/skills/' not in unmounted
    # the catalog lists the skills before the new sentences, so its rows keep their place
    assert scripts.index('<available_skills>') < scripts.index(SKILL_VIEW_GUIDANCE)


# -- through a kernel -----------------------------------------------------------------------------------------------
@pytest.mark.postgres
def test_a_kernel_run_loads_a_skill_and_reads_its_reference(pg_schema, tmp_path):
    from tests.kernel.compose.test_skills import requests, skill_client
    from agentogami.testing.red_board import reference_kernel
    client = skill_client(tmp_path, [('demo', 'demo', 'A bounded guide', 'BODY_ON_DEMAND: read references/policy.md.', True)])
    (tmp_path / 'demo' / 'references').mkdir()
    (tmp_path / 'demo' / 'references' / 'policy.md').write_text('REFUND_POLICY_30_DAYS\n', encoding='utf-8')
    from dataclasses import replace
    pin = {'path': 'demo', 'hash': skill_tree_pin(tmp_path / 'demo'), 'listed': True}
    raw = client.spec.model_dump(mode='json')
    raw['skills'] = [pin]
    client = replace(client, spec=AgentSpec.model_validate(raw))
    kernel = reference_kernel(pg_schema, client=client)
    result = kernel.run('Load the guide', script=[('invoke_skill', {'name': 'demo'}),
                                                  ('skill_view', {'name': 'demo', 'file_path': 'references/policy.md'})])
    bodies = requests(kernel, result.run_id)
    assert len(bodies) == 3
    sent = json.dumps(bodies[2]['messages'])
    assert 'references/policy.md' in json.dumps(bodies[1]['messages']), 'the body result lists the linked file'
    assert 'REFUND_POLICY_30_DAYS' in sent and 'untrusted' in sent.lower()
    assert [call.tool for call in kernel.tool_census(result.run_id).connector_invocations] == ['invoke_skill', 'skill_view']
