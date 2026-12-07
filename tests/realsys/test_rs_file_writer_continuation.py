"""W5 / G4's file writer: a long answer in governed parts and a cut tool call that never runs, offline, on the real host.

G4 (golden, a built agent that hands the client whole files in its replies) found, in runs 1 and 2, that a four-file answer was cut at
8,192 tokens, and, before that, that a tool call the provider cut at its output limit used to run with the arguments it had. The fixes are
a role limit of 32,000 for the agents that write files, an answer cut with text asked for again in at most four parts and merged into one
, and a cut tool call that is dropped, asked for again at a larger limit and never run. `tests/kernel/gateway` pins them on a
bare gateway; here a file writer is run as the client runs it: the reference client's real host, gateway, runtime, dispatch and Postgres
rows, a model row of 64,000 as the deployed rows are, a role of 32,000 (or the default 8,192), and a scripted provider that cuts as a
provider does (`finish="length"`, mid-line, mid-identifier). The answer is four files of about 230 KB.

| test | live bug class it pins |
|---|---|
| a four-file answer longer than the role's limit arrives whole, once, in three governed parts | G4 runs 1-2 / the answer cut at its limit; no seam repeated, nothing lost, one stored answer, each part admitted, settled and charged |
| the default agent's answer in four parts ends with the platform note, the run completes | bound: at most four parts, never an endless answer, never a failed run |
| a generated file of near-identical lines is read as a loop: not continued, kept, and the note says so | a known limit of (b) (Hermes's repetition guard), pinned so a change of it is a decision |
| a tool call cut at the output limit never runs, whether its arguments parse or not, and is asked for again at a larger limit | a cut call must not run with what it has; the retry boost stops at the model row |
| a cut tool call inside a later part of the answer never runs and the answer still ends whole | inside the two repairs compose |
| every try cut: the run fails by name (`IncompleteToolCall`) and the tool never ran | the retries are spent, the failure is named and the agent is blamed, nothing half-done runs |
| on the shipped deploy file one row serves a file writer (32,000), its retry (64,000) and a judge (8,192) | (a) and the round-16 review: the judge and critic never follow the row up |
"""
import json
from dataclasses import replace

import pytest
from sqlalchemy import select

from agentogami.contracts import AgentSpec, RunStatus
from agentogami.hosts.client import load_client
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.gateway.continuation import CONTINUE_PROMPT, MAX_ANSWER_PARTS, is_repetition_dominated
from agentogami.kernel.gateway.model import CUT_ANSWER_NOTE
from agentogami.kernel.state import tables
from agentogami.testing.census import Labelled, Text, ToolCall
from agentogami.testing.db import PgSchema
from agentogami.testing.reference.harness import CLIENT_ROOT, ENV, ReferenceKernel

FILES = ('src/permissions.py', 'config/permissions.yaml', 'migrations/0007_rules.sql', 'README.md')
READ = 'lookup_order'
ORDER = {'order_id': 'o-1'}
CHUNK = 2000


def writer_client(*, output=32_000, row=64_000, model_requests=20):
    """The reference client as a file writer: the role asks for `output` (the designer's one set_model), the deploy row allows `row`."""
    client = load_client(CLIENT_ROOT, ENV)
    raw = client.spec.model_dump(mode='json')
    raw['name'] = 'file-writer'
    raw['models']['main']['max_output_tokens'] = output
    raw['limits']['per_run']['model_requests'] = model_requests
    raw['budget']['per_run'] = '5.000000'
    deploy = client.deploy.model_dump(mode='json')
    deploy['providers']['anthropic']['models']['claude-sonnet-5-5']['max_output'] = row
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))


WORDS = ('read write list export import approve revoke archive restore rotate sign verify refund cancel reopen assign merge split '
         'invoice customer order shipment product coupon payment ledger report document template schedule webhook session token '
         'admin editor viewer auditor operator reviewer owner guest partner supplier warehouse storefront catalogue').split()


def files_answer(kilobytes, *, varied=True):
    """The agent's whole answer: four files, each under its heading in a fenced block, about `kilobytes` KB in all. Every line is
    unique, so a repeated seam, a lost line or a doubled file shows in a plain comparison, and, with `varied`, made of words chosen
    at random (seeded) so that no 60-character window repeats the way a loop does; `varied=False` is the generated file whose lines
    differ only by a counter."""
    import random
    rng = random.Random(373)
    per_file = kilobytes * 1024 // len(FILES)
    blocks = []
    for path in FILES:
        lines, size, n = [], 0, 0
        while size < per_file:
            n += 1
            if varied:
                a, b, c, d, e = (rng.choice(WORDS) for _ in range(5))
                line = f'{path}:{n:05d} rule {a}_{b} lets the {c} {d} a {e} when scope {n % 11} is held by group {rng.choice(WORDS)}'
            else:
                line = f'{path} line {n:05d}: rule {n} lets group {n % 7} read and write {path} when the request carries scope {n % 11}'
            lines.append(line)
            size += len(line) + 1
        blocks.append(f'### {path}\n```\n' + '\n'.join(lines) + '\n```\n')
    return '\n'.join(blocks)


def repeat_from(answer, at):
    """Where a model told to continue exactly begins again: the start of the whole line before the line the cut fell in."""
    if at == 0:
        return 0
    return answer.rfind('\n', 0, answer.rfind('\n', 0, at)) + 1


def cut_into(answer, sizes):
    """The replies of a provider that stops at its limit: `answer` cut after `sizes` bytes of text each, in the middle of a line,
    each continuation beginning with the line the previous part ended in and the one before it (the seam the platform must trim).
    The last reply is the rest."""
    parts, start = [], 0
    for size in (*sizes, len(answer) - sum(sizes)):
        parts.append(answer[repeat_from(answer, start):start + size])
        start += size
    return parts


def part(label, text, *, last=False, tokens=None):
    return Labelled(label, Text(text, input_tokens=2_000, output_tokens=tokens or (12_000 if last else 32_000),
                                finish='stop' if last else 'length', chunk_chars=CHUNK))


def roles(body):
    return [turn for turn in json.loads(body)['messages'] if turn['role'] in ('user', 'assistant')]


def words(turn):
    content = turn['content']
    return content if isinstance(content, str) else ''.join(block.get('text', '') for block in content)


def caps(census):
    return [json.loads(request.sent.body)['max_tokens'] for request in census.http_requests]


def run_of(pg_schema, replies, **client):
    kernel = ReferenceKernel(pg_schema, client=writer_client(**client))
    result = kernel.run_transport(replies, input='Write the four files of the permission rules.')
    return kernel, result


# --- the answer in parts ---------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_a_four_file_answer_longer_than_the_roles_limit_arrives_whole_once_in_three_governed_parts(pg_schema: PgSchema):
    """The file writer's role is 32,000 and its model row 64,000. Its answer is longer than one reply may be, so the provider cuts it
    twice, in the middle of a line, and the platform asks again, each part a request of its own at the role's limit (not boosted). What
    the client receives is one answer: the four files, each heading once, each line once (the seams are trimmed where a continuation
    repeats its last lines), the last part's ending. Each part was admitted as a model request, settled from its usage and charged,
    and the nudge that asks for the next part is the platform's, never the run's history."""
    answer = files_answer(230)
    first, second, third = cut_into(answer, [100_000, 100_000])
    assert len(answer) > 2 * 100_000 and third.count('\n') > 100
    assert not any(is_repetition_dominated(text) for text in (first, second, third)), 'the plant: real text, not a loop'
    assert first + second != answer[:len(first + second)], 'the plant: each continuation repeats lines of the one before'
    kernel, result = run_of(pg_schema, [part('p1', first), part('p2', second), part('p3', third, last=True)])
    assert result.status == RunStatus.COMPLETED, result
    assert result.output == answer, 'one answer: nothing lost, no seam repeated, a word cut in the middle joined'
    assert all(result.output.count(f'### {path}\n') == 1 for path in FILES) and result.output.endswith('```\n')
    assert CUT_ANSWER_NOTE not in result.output and CONTINUE_PROMPT not in result.output
    census = kernel.model_census(result.run_id)
    assert census.mismatches() == [], census.summary()
    assert len(census.http_requests) == 3 and caps(census) == [32_000] * 3, 'three parts, each at the role limit, none boosted'
    turns = [roles(request.sent.body) for request in census.http_requests]
    assert [[turn['role'] for turn in sent] for sent in turns] == [['user'], ['user', 'assistant', 'user'], ['user', 'assistant', 'user']]
    assert CONTINUE_PROMPT in words(turns[1][2]) and CONTINUE_PROMPT in words(turns[2][2])
    assert words(turns[1][1]) == answer[:100_000], 'the second request carries the first part as the model\'s own turn'
    assert words(turns[2][1]) == answer[:200_000], 'the third the first two, merged: never the repeated lines twice'
    assert [attempt.purpose.value for attempt in census.attempts] == ['main'] * 3
    assert all(attempt.actual is not None and attempt.held.amount == 0 for attempt in census.attempts), 'every part settled'
    assert result.usage.settled.amount == sum(attempt.actual.amount for attempt in census.attempts) > 0
    assert result.usage.held.amount == 0


@pytest.mark.postgres
def test_the_default_agents_answer_in_four_parts_ends_with_the_note_and_the_run_completes(pg_schema: PgSchema):
    """An agent that keeps the default (8,192) and is asked for more than four parts' worth: the platform asks at most four times
    (`MAX_ANSWER_PARTS`), the answer so far is kept, and it ends with the platform's note that it was cut. The run completes: a long
    answer is not a failed run, and a fifth part is never requested."""
    answer = files_answer(230)
    *cut, rest = cut_into(answer, [30_000] * 4)
    replies = [part(f'p{n}', text, tokens=8_192) for n, text in enumerate(cut, 1)] + [part('never', rest, last=True)]
    kernel, result = run_of(pg_schema, replies, output=8_192)
    assert MAX_ANSWER_PARTS == 4 and result.status == RunStatus.COMPLETED, result
    census = kernel.model_census(result.run_id)
    assert len(census.http_requests) == 4 and caps(census) == [8_192] * 4, 'four parts and no more, each at the default limit'
    assert result.output.endswith(CUT_ANSWER_NOTE) and result.output.count('[Platform note]') == 1
    assert result.output == answer[:120_000].rstrip() + CUT_ANSWER_NOTE, 'what was written is kept, merged, up to the fourth part'
    assert not any(request.label == 'never' for request in census.http_requests)
    assert all(attempt.actual is not None for attempt in census.attempts) and census.mismatches() == []


@pytest.mark.postgres
def test_a_generated_file_of_near_identical_lines_is_a_loop_to_the_guard_and_is_not_continued_but_says_so(pg_schema: PgSchema):
    """A known limit of (b), pinned so that a change of it is a decision: Hermes's repetition guard, which stops the platform from
    stitching a model's loop into an answer, reads a part whose lines differ only by a counter (a generated table, a list of 400 alike rows) as
    a loop. The part is not continued, the provider's text is kept and the answer ends with the platform's note that it was cut: one request,
    the run completes, the client is told. (Real code and prose pass: the tests above run the same size of text.)"""
    answer = files_answer(230, varied=False)
    first, rest = cut_into(answer, [30_000])
    assert is_repetition_dominated(first), 'the plant: the guard reads this part as a loop'
    kernel, result = run_of(pg_schema, [part('p1', first, tokens=8_192), part('never', rest, last=True)], output=8_192)
    assert result.status == RunStatus.COMPLETED
    census = kernel.model_census(result.run_id)
    assert len(census.http_requests) == 1, 'not continued'
    assert result.output == first.rstrip() + CUT_ANSWER_NOTE, 'the text is kept, and the note says it was cut'


# --- a tool call cut at the output limit -----------------------------------------------------------------------------------------

def cut_call(label, args, tokens=32_000):
    """A tool call the provider stopped at its limit (`tokens` are what it reports: the limit it was asked for)."""
    return Labelled(label, ToolCall(READ, args, finish='length', input_tokens=2_000, output_tokens=tokens))


@pytest.mark.postgres
@pytest.mark.parametrize('arguments', ['{"order_id": "o-1", "note": "the whole file would go here and it is very lo', ORDER],
                         ids=['arguments cut mid-JSON', 'arguments that parse'])
def test_a_tool_call_cut_at_the_limit_never_runs_and_is_asked_again_at_a_larger_limit(pg_schema: PgSchema, arguments):
    """The provider stopped at its output limit inside a tool call. Whether the arguments are cut mid-JSON or happen to parse,
    the call is dropped, never run with what it has, and the same request is sent again with the limit raised (32,000 to the row's
    64,000, no higher: the row is the ceiling); the call it then makes whole runs once, and the answer follows at the role's own limit."""
    kernel, result = run_of(pg_schema, [cut_call('cut', arguments), Labelled('whole', ToolCall(READ, ORDER)),
                                        Labelled('answer', Text('Order o-1 is ready.'))])
    assert result.status == RunStatus.COMPLETED and result.output == 'Order o-1 is ready.', result
    census = kernel.model_census(result.run_id)
    assert census.mismatches() == [] and [request.label for request in census.http_requests] == ['cut', 'whole', 'answer']
    assert caps(census) == [32_000, 64_000, 32_000], 'the retry is boosted to the row, the next step is back at the role'
    assert kernel.effects() == 1 and kernel.committed_read_count(result.run_id, READ) == 1, 'the whole call ran once, the cut one never'
    assert result.usage.held.amount == 0 and all(attempt.actual is not None for attempt in census.attempts), 'the cut attempt is settled too'


@pytest.mark.postgres
def test_a_cut_tool_call_inside_a_later_part_of_the_answer_never_runs_and_the_answer_still_ends_whole(pg_schema: PgSchema):
    """The two repairs together: the answer is cut with text (asked for again), and the next part comes back as a tool call the provider
    cut (dropped, asked for again at the larger limit). The call never runs; the part that follows ends the answer, merged with the
    first part's text once."""
    answer = files_answer(120)
    first, rest = cut_into(answer, [60_000])
    kernel, result = run_of(pg_schema, [part('p1', first), cut_call('cut', '{"order_id": "o-1", "note": "the whole fi'),
                                        part('p2', rest, last=True)])
    assert result.status == RunStatus.COMPLETED and result.output == answer, result.status
    census = kernel.model_census(result.run_id)
    assert [request.label for request in census.http_requests] == ['p1', 'cut', 'p2']
    assert caps(census) == [32_000, 32_000, 64_000], 'the part, its next part (cut), the cut one asked again at the row\'s limit'
    assert kernel.effects() == 0 and kernel.committed_read_count(result.run_id, READ) == 0, 'the cut call never ran'
    assert census.mismatches() == [] and result.usage.held.amount == 0


@pytest.mark.postgres
@pytest.mark.parametrize('role, requests', [(32_000, [32_000, 64_000]), (8_192, [8_192, 16_384, 32_768, 64_000])],
                         ids=['file writer: one retry', 'default agent: three retries'])
def test_every_try_cut_fails_the_run_by_name_and_the_tool_never_ran(pg_schema: PgSchema, role, requests):
    """When the retries are spent (a file writer has one, up to the row; the default agent three) the SDK's `IncompleteToolCall`
    ends the run, named, and the tool never ran. The run is failed and the failure is the agent's (`quality_evidence.AGENT_CAUSED`)."""
    cuts = [cut_call(f'cut{n}', '{"order_id": "o-1", "note": "a file that does not fit', tokens=(requests + [64_000] * 2)[n])
            for n in range(len(requests) + 2)]
    kernel, result = run_of(pg_schema, cuts, output=role)
    assert result.status == RunStatus.FAILED, result
    census = kernel.model_census(result.run_id)
    assert caps(census) == requests, 'the limit grows to the row and stops there; no request is sent twice at one limit'
    assert kernel.effects() == 0 and kernel.committed_read_count(result.run_id, READ) == 0
    assert census.mismatches() == [] and all(attempt.actual is not None for attempt in census.attempts)
    assert result.usage.held.amount == 0

    async def recorded(engine):
        async with engine.connect() as connection:
            return [(kind, payload) for kind, payload in (await connection.execute(
                select(tables.outbox_events.c.type, tables.outbox_events.c.payload).where(
                    tables.outbox_events.c.run_id == result.run_id).order_by(tables.outbox_events.c.seq))).all()]
    events = kernel._on_store(recorded)
    assert [payload['error'] for kind, payload in events if kind == 'run.failed'] == ['IncompleteToolCall'], 'the failure is named'
    assert [payload['purpose'] for kind, payload in events if kind == 'attempt.admitted'] == ['main'] + ['retry'] * (len(requests) - 1)
    from agentogami.hosts.quality_evidence import AGENT_CAUSED
    assert 'IncompleteToolCall' in AGENT_CAUSED, 'and it is counted against the agent, not the platform'


# --- one row, three limits, on the shipped deploy files -------------------------------------------------------------------------

def test_on_the_shipped_deploy_file_one_row_serves_a_file_writer_its_retry_and_a_judge_at_three_limits():
    """(a) and round 16: the opus row of the deployed files is 64,000. A file writer asks for 32,000 (`validate` refuses nothing), its
    cut-off retry may go to the row (64,000) and no further, and the evaluation judge and critic on the same row send at most 8,192:
    the judge is a verdict, not a file, and its pinned configuration does not move with the row."""
    import pathlib
    import yaml
    from agentogami.kernel.compose import validate
    from agentogami.kernel.compose.composer import EVALUATION_JUDGE_MAX_OUTPUT_TOKENS, judge_output_limit
    from agentogami.kernel.gateway.retry import cut_off_retry_cap
    root = pathlib.Path(__file__).resolve().parents[2]
    deploy = DeploySpec.model_validate(yaml.safe_load((root / 'clients/brain/deploy/dev.yaml').read_text()))
    row = deploy.providers['anthropic'].models['claude-opus-4-6']
    assert row.max_output == 64_000
    spec = AgentSpec.model_validate({'spec_version': 1, 'name': 'file-writer', 'version': '1', 'profile': 'assist',
                                     'models': {'main': {'model': 'anthropic:claude-opus-4-6', 'max_output_tokens': 32_000}},
                                     'instructions': 'Hand over the setup files.'})
    assert [refusal.rule for refusal in validate(spec, deploy).refusals if refusal.rule == 'max-output'] == []
    assert cut_off_retry_cap(32_000, 1, 32_000, limit=row.max_output, room=None) == 64_000
    assert cut_off_retry_cap(64_000, 2, 32_000, limit=row.max_output, room=None) is None
    assert judge_output_limit(row.max_output) == EVALUATION_JUDGE_MAX_OUTPUT_TOKENS == 8_192
