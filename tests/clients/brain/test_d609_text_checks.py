"""The brain is told that a limit the client states in numbers is a text check (code counts it), never a judge criterion,
and that an agent's instructions add nothing after a fixed last line (uc21: "After them, add one line starting 'Figures and quotes
used:'" pushed every newsletter past its limit) and do not make every part mandatory ("Always reply with the three versions").
Offline: reads the playbooks and the tool description."""
from pathlib import Path

from agentogami.capabilities.quality.tools import DESCRIPTIONS

SKILLS = Path(__file__).resolve().parents[3] / 'clients' / 'brain' / 'skills'


def _flat(text):
    return ' '.join(text.split())


def test_the_test_an_agent_playbook_says_a_stated_number_is_a_text_check_and_its_shape():
    body = _flat((SKILLS / 'test-an-agent' / 'SKILL.md').read_text('utf-8'))
    for needed in ('A limit the client states in numbers is a text check, never a criterion: the judge estimates, it does not count.',
                   'expected.text_checks lists {check, section, split, min, max, text}', 'chars_max (max)', 'last_line_starts',
                   'not_contains (literal text)', 'absent', "section is a part's heading label",
                   'name every labelled part, so each ends where the next begins', 'split (slash 1/, dot, paren, bullet, line)'):
        assert needed in body, needed


def test_the_stage_quality_set_description_names_text_checks():
    assert 'text_checks, see test-an-agent' in DESCRIPTIONS['stage_quality_set']


def test_the_instructions_playbook_says_nothing_after_a_fixed_last_line_and_no_mandatory_parts():
    body = _flat((SKILLS / 'designing-agent-instructions' / 'SKILL.md').read_text('utf-8'))
    assert 'Nothing goes after a fixed last line; when the client may ask for one part, do not make every part mandatory.' in body
