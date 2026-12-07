"""Item K / the skills of a design are on the build card in plain words, from the spec the client approves.

No new client card: the same card and the same statement the brain reads back, with one more line only when the
agent has skills. A design without skills reads exactly as before.
"""
from agentogami.hosts.buildspec_destination import build_card, design_summary

PIN = 'sha256:' + 'a' * 64
BASE = {'build_profile': {'profile': 'act', 'revision': 1, 'actor': None},
        'build_audience': {'audience': 'customer', 'revision': 1, 'actor': None}, 'purpose': None, 'self_test_cap': None}


def manifest(*folders):
    return {**BASE, 'spec': {'profile': 'act', 'audience': 'customer', 'skills': [
        {'path': folder, 'hash': PIN, 'listed': True} for folder in folders]}}


def test_the_statement_and_the_card_name_the_skills_in_plain_words():
    done = manifest('skills/weekly-report-0123456789abcdef', 'skills/refund_playbook-fedcba9876543210')
    summary = design_summary(done)
    assert summary['skills'] == ['refund playbook', 'weekly report']
    assert summary['statement'] == 'Data sources: none. Connections: none. Skills: refund playbook, weekly report.'
    assert build_card(done)['skills'] == {'names': ['refund playbook', 'weekly report'],
                                          'words': 'Skills: refund playbook, weekly report'}


def test_a_design_without_skills_reads_exactly_as_before():
    summary = design_summary(manifest())
    assert summary['statement'] == 'Data sources: none. Connections: none.' and 'skills' not in summary
    assert 'skills' not in build_card(manifest())


def test_a_pinned_skill_that_is_not_the_designers_shows_the_name_of_its_folder():
    summary = design_summary(manifest('skills/demo'))
    assert summary['skills'] == ['demo']
