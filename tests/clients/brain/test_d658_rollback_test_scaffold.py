"""The p12 and p11 rollbacks keep the brain policy's explicit test_scaffold rule (so their
workbench refuses test_scaffold by name and the approved-task path stays), and at those prompts the brain is never told the
workbench runs a pure tool's tests: the host hands the purity check to the designer only at p13. Run in a process started with
each prompt, from the default suite, so a change to the prompt switch is caught without the p12 marker run."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
_PROBE = '''
import json
from brain.kernel import brain_agentspec
from agentogami.hosts.brain_designer_tools import designer_parts
spec = brain_agentspec()
print(json.dumps({"rule": "test_scaffold" in spec.policy.approvals, "purity": designer_parts()["purity"] is not None}))
'''


@pytest.mark.parametrize('prompt,expected', [('p13', {'rule': False, 'purity': True}), ('p12', {'rule': True, 'purity': False}),
                                             ('p11', {'rule': True, 'purity': False})])
def test_only_p13_drops_the_test_scaffold_rule_and_hands_the_designer_the_purity_check(prompt, expected):
    env = {**os.environ, 'AGENTOGAMI_BRAIN_PROMPT': prompt,
           'PYTHONPATH': os.pathsep.join([str(REPO / 'clients' / 'brain' / 'src'), str(REPO), os.environ.get('PYTHONPATH', '')])}
    done = subprocess.run([sys.executable, '-c', _PROBE], capture_output=True, text=True, env=env, cwd=str(REPO), timeout=180)
    assert done.returncode == 0, done.stderr[-2000:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == expected
