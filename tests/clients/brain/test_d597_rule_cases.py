"""The self-test's cases follow the client's own rules, not only the tiles.

uc22 build v3 (the uc22 self-test gap study): cases were chosen per tile, so the approval
rule, "a reply stops the sequence", A/B results and send time had no case, and the agent that counted a 6-row list right
miscounted the 100-row export. The test-an-agent playbook now asks for one case per numbered rule and per "never"/"must" line of the
client's own rules, asked as the team would ask it (the request that breaks it too), filed under the guardrails tile (runs
those 3 times), and one case at realistic size with counts computed by code. Paid for by the "Trying it on sample data" section,
which repeated prompt.py's _SAMPLE_P10. Offline: reads the playbook text."""
from pathlib import Path

from agentogami.capabilities.quality.evaluation import REPEATS
from agentogami.capabilities.quality.trials import RULE_TILE
from brain import prompt

SKILL = Path(__file__).resolve().parents[3] / 'clients' / 'brain' / 'skills' / 'test-an-agent' / 'SKILL.md'


def _flat(text):
    return ' '.join(text.split())


def test_choosing_cases_asks_for_one_case_per_client_rule_asked_as_the_team_would_and_one_at_realistic_size():
    body = _flat(SKILL.read_text('utf-8'))
    choosing = body.split('## Choosing cases', 1)[1].split('## ', 1)[0]
    for needed in ('one case per numbered rule and per "never" or "must" line of the client\'s own rules',
                   'asked the way their team would ask it', 'the request that would break it',
                   f'File each under the {RULE_TILE} tile', f'runs a {RULE_TILE} case {REPEATS} times and passes it only when '
                   'every run passes',
                   'When the agent counts, filters or batches a list', 'a full export at the size the client works with',
                   # Computed from the client's own files staged on the workbench, never by reading
                   "Compute every expected count or total with run_code from the client's files in work/inputs/, never by "
                   'reading'):
        assert needed in choosing, needed


def test_the_sample_data_section_that_repeated_the_prompt_is_gone_and_the_prompt_still_says_it():
    body = SKILL.read_text('utf-8')
    assert '## Trying it on sample data' not in body
    assert 'get_sample_world' in body, 'the made-up world stays named where cases are written from it'
    assert 'When the client asks to try the agent on sample data, use the made-up world' in _flat(prompt._SAMPLE_P10)
