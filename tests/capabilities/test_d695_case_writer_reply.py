"""The client-request writer keeps a valid reply in a code fence, and asks for cases the agent can answer.

Live ra2-uc22b (2026-11-24): run 2's writer gave two valid replies of 4 cases each inside a ```json fence; `read_reply` called
`json.loads` on the whole text and recorded both as "the case writer gave no usable answer", so that build had no case from the
client's own words and the `client_requests` gate was met by default. Run 1's only client-request case asked the agent to split
"our HubSpot export of 120 leads" without a row of it, so no answer could pass it. Pure tests: no model, no database.
"""
import json

from agentogami.capabilities.quality import client_requests as writer
from agentogami.kernel.events.estimate import estimate_tokens_rough

OPENING = ("Hi, I'm Dee Hollin, head of marketing at Hollin & Reeve. We make Tallyfold, invoicing software for small businesses. "
           "I want an assistant that helps us: splits our lead list into those groups, writes a personal first email for each "
           "person, sorts the replies into interested, objection and unsubscribe, and keeps the unsubscribes out of everything we "
           "send afterwards. I approve every batch before anything goes out.")
QUOTES = ('writes a personal first email for each person', 'sorts the replies into interested, objection and unsubscribe',
          'keeps the unsubscribes out of everything we send afterwards', 'splits our lead list into those groups')


def _cases(start=0):
    return [{'for': 'assistant', 'quote': QUOTES[n % 4], 'question': f'Request {start + n}: please do this for lead {start + n}.',
             'request': f'Does what the client asked: "{QUOTES[n % 4]}"',   
             'criteria': ['Does what was asked.']} for n in range(4)]


def _fenced(cases, tag='json'):
    return '```' + tag + '\n' + json.dumps({'cases': cases}, indent=2) + '\n```'


def test_a_reply_in_one_code_fence_is_read_as_its_json_so_the_two_fenced_replies_of_the_run_give_8_cases():
    kept = []
    for raw in (_fenced(_cases()), '\n  ' + _fenced(_cases(4), tag='') + '\n'):
        cases, dropped = writer.read_reply(raw, (OPENING,), ())   # each reply was a build of its own (one request per build)
        assert dropped == [] and len(cases) == 4, (raw[:20], dropped)
        kept += cases
    assert len(kept) == 8
    assert [case['input'] for case in kept] == [f'Request {n}: please do this for lead {n}.' for n in range(8)]
    # plain JSON with whitespace around it is still read
    assert len(writer.read_reply('\n ' + json.dumps({'cases': _cases()}) + ' \n', (OPENING,), ())[0]) == 4


def test_prose_around_the_json_two_blocks_or_another_shape_are_still_refused_in_fixed_words():
    body = json.dumps({'cases': _cases()})
    for raw in ('Here are the cases:\n' + _fenced(_cases()), _fenced(_cases()) + '\nI hope these help.',
                'Here are the cases: ' + body, body + ' Thanks.', _fenced(_cases()) + '\n' + _fenced(_cases(4)),
                _fenced([]).replace('"cases"', '"tests"'), '```json\n["a", "b"]\n```', "I can't help with that.", '``````'):
        cases, dropped = writer.read_reply(raw, (OPENING,), ())
        assert cases == [] and dropped == [writer.UNUSABLE], (raw, dropped)


def test_the_brief_asks_for_questions_that_carry_their_own_material_within_about_40_tokens():
    """Run 1's case 251b asked to split "our export of 120 leads" with no row in it: undecided in all 3 self-tests. Code cannot
    tell a question that leans on material it does not hold without guessing at its words, so the rule is the writer's brief."""
    assert writer.MATERIAL_RULE in writer.WRITER_INSTRUCTIONS
    assert 'never' in writer.MATERIAL_RULE and 'not in the question' in writer.MATERIAL_RULE
    assert estimate_tokens_rough(writer.MATERIAL_RULE) <= 40
