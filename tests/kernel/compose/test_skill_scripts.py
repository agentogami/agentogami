"""04.24: retaining script bytes requires the declared execution capability."""

import pytest

from compose_harness import composer, tools_on_path
from test_skill_pins import skill_client

from agentogami.contracts import AgentSpec
from agentogami.kernel.compose import load_agent_spec
from agentogami.kernel.compose.skill_pins import skill_tree_pin


@pytest.mark.parametrize('directory', ['scripts', 'Scripts'])
def test_skill_script_runs_only_in_sandbox(tmp_path, directory):
    root = skill_client(tmp_path / 'client')
    path = root / 'skills/demo' / directory
    path.mkdir()
    (path / 'report.py').write_bytes(b"print('sandbox report')\n")
    raw = load_agent_spec(root / 'agent.yaml').model_dump(mode='json')
    raw.update(audience='internal')
    raw['skills'][0]['hash'] = skill_tree_pin(root / 'skills/demo')
    made = composer(None, client_root=root)
    with tools_on_path(root, 'tools'):
        refused = made.validate(AgentSpec.model_validate(raw))
    assert not refused.ok, 'internal scripted skill assembled without the execution capability'
    assert any(row.where == 'skills.0' and 'execution capability' in row.message
               for row in refused.refusals)
