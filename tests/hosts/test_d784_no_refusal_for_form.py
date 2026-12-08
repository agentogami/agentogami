"""Three checks on the designer's tool paths refused
what was only the form of a proposal, and each cost the designer a re-proposal (15 to 60 s) on builds of every kind of agent
(log study of the older brain's uc22 and uc09 builds, 2026-11-27):

1. a designed tool's manifest whose `reads`/`writes` held descriptive text ("lead list text passed as argument") was refused
   (`custom_tools.declaration_of`, and called not pure by `pure_tools.impurity`), though the code opened no file;
2. a tool's tests were refused unless a test's NAME or docstring signalled a refusal (`test_rejects_*`);
3. an internal audience (and thorough testing) was refused unless the client's words quoted were a whole sentence or six words.

Each is relaxed where it was form, and each protection that matters is held by its attack: code that opens a file still cannot
become a delivered agent's tool nor count as pure, a tests file is still held to the tool's import rules, and words the client
did not write themselves (invented, or only in the needs file the brain wrote) still set no internal audience."""
import pytest

from agentogami import custom_tools
from agentogami.hosts.pure_tools import impurity
from brain import designer_ops as ops
from brain.designer_destination import BrainDesignerDestination
from brain.ext.scaffold import ScaffoldError, ScaffoldManifest, StaticCheckError, check_test_composition, static_check
from tests.hosts.test_brain_designer_ops import batch

SOURCE_HASH = 'sha256:' + 'b' * 64
DESCRIBED = {'name': 'split_leads', 'version': 1, 'purpose': 'Split a lead list into rows', 'side_effects': False,
             'secret_refs': [], 'egress': [], 'dependencies': [],
             # what the designer wrote in the uc22 build: descriptions, not workspace folders
             'reads': ['lead list text passed as argument'], 'writes': ['nothing; returns rows'], 'traces_to': []}
CODE = ('import csv\nimport io\n\n\n'
        'def split_leads(leads: str) -> list:\n'
        '    return [row for row in csv.DictReader(io.StringIO(leads))]\n')
TESTS = ('def test_two_rows():\n    assert len(split_leads("name,email\\na,a@x\\nb,b@x")) == 2\n\n\n'
         'def test_empty_list():\n    assert split_leads("name,email") == []\n')


# 1. reads/writes text ------------------------------------------------------------------------------------------------------
def test_descriptive_reads_and_writes_text_no_longer_refuses_a_tool_that_opens_no_file():
    declaration = custom_tools.declaration_of(DESCRIBED, CODE, SOURCE_HASH)
    assert declaration['effect'] == 'read' and 'reads' not in declaration and 'writes' not in declaration
    assert impurity(DESCRIBED, CODE, TESTS) is None, 'the description is no claim on a file: the tool is pure'


@pytest.mark.parametrize('opens', [
    '    return open("data/leads.csv").read().splitlines()\n',
    '    reader = open\n    return reader("data/leads.csv").read().splitlines()\n'])
def test_code_that_opens_a_file_is_still_refused_even_under_a_declared_folder(opens):
    """The attack: the scaffold's static check lets open() through for a literal path under a declared reads folder, and a
    delivered agent has no workspace files; the platform refuses the tool by what its code does, whatever the manifest says."""
    manifest = {**DESCRIBED, 'reads': ['data']}
    code = 'def split_leads(leads: str) -> list:\n' + opens
    static_check(code, ScaffoldManifest.from_dict(manifest))          # the scaffold's own check passes it (declared folder)
    with pytest.raises(ValueError, match=r'opens a file'):
        custom_tools.declaration_of(manifest, code, SOURCE_HASH)
    with pytest.raises(ValueError, match=r'opens a file'):
        custom_tools.declaration_of({**DESCRIBED, 'reads': [], 'writes': ['out']}, code, SOURCE_HASH)
    # with neither declared, the scaffold's own static check refuses open() before any declaration is made
    with pytest.raises(StaticCheckError, match='declared'):
        static_check(code, ScaffoldManifest.from_dict({**DESCRIBED, 'reads': [], 'writes': []}))
    assert 'open' in (impurity(manifest, code, TESTS) or ''), 'and it is never pure'


# 2. the refusal test's name ------------------------------------------------------------------------------------------------
def test_tests_need_no_name_or_docstring_that_signals_a_refusal():
    check_test_composition(TESTS, ScaffoldManifest.from_dict(DESCRIBED), CODE)


def test_a_tests_file_is_still_held_to_the_tool_codes_rules_whatever_its_names_say():
    hostile = ('import subprocess\n\n'
               'def test_happy():\n    subprocess.run(["true"])\n\n'
               'def test_rejects_bad_input():\n    assert True\n')
    with pytest.raises(StaticCheckError):
        check_test_composition(hostile, ScaffoldManifest.from_dict(DESCRIBED), CODE)
    with pytest.raises(ScaffoldError, match='two tests'):
        check_test_composition('def test_only():\n    assert True\n', ScaffoldManifest.from_dict(DESCRIBED), CODE)


# 3. the client's words for an internal audience ----------------------------------------------------------------------------
TEAM = 'Hi! The weekly report is for my team, they read it on Mondays.'


def _audience(words, kind='client_words'):
    return {'op': 'set_audience', 'audience': 'internal', 'evidence': {'kind': kind, 'text': words}}


def _rigour(words):
    return {'op': 'record_setting', 'setting': ops.RIGOUR_SETTING, 'value': 'thorough',
            'evidence': {'kind': 'client_words', 'text': words}}


@pytest.mark.parametrize('quote', ['for my team', 'my team', '"For my team."'])
def test_a_few_verbatim_words_of_the_clients_own_message_set_an_internal_audience(quote):
    assert BrainDesignerDestination._evidence_findings(batch(_audience(quote)), '', (TEAM,)) == []


def test_a_few_verbatim_words_of_the_clients_own_message_ask_for_thorough_testing():
    asked = 'Test it really well please'
    assert BrainDesignerDestination._evidence_findings(batch(_rigour('really well')), '', (asked,)) == []


@pytest.mark.parametrize('operation,words', [(_audience, 'An internal audience'), (_rigour, 'Thorough testing')])
def test_words_the_client_did_not_write_themselves_are_still_refused(operation, words):
    """The attack (invariant 1): the quote is the evidence that the client said it. Invented words, words only in the needs file
    the brain wrote, and an empty quote set nothing."""
    for quote, needs, messages in (('for my staff only', '', (TEAM,)),            # invented
                                   ('for my staff only', 'for my staff only', (TEAM,)),   # only in the needs file
                                   ('  "." ', '', (TEAM,)),                         # nothing of theirs
                                   ('for my team', '', ())):                         # no message of theirs at all
        [finding] = BrainDesignerDestination._evidence_findings(batch(operation(quote)), needs, messages)
        assert (finding['rule'], finding['where']) in (('evidence', 'evidence.text'), ('rigour', 'evidence.text'))
        assert finding['message'].startswith(words), finding
