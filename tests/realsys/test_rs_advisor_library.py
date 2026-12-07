"""W5 / an advisor over a library of documents with tables (golden G3, Harness Engineering), offline, on a real pgvector store.

G3 run 3 (round 17) found two things only the library's own shape showed: the chunker cut the table row behind "Fetch a failed?"
(the advisor then answered that "that row is cut off", and failed its easy case in all three evaluations), and `ask_critic` on a
24-case report with 10 failures was refused whole ("critic payload is too large"), so the brain named 3 of its 10 failures. The
library here is `advisor_library.py`: documents of the same shape (a failure table, a requirements table, prose) with the row planted
where a plain 1,600-byte window cuts it. It goes through the production document upload, ingest and search; the report built from
its real chunks goes through the real critic brief.

| test | live bug class it pins |
|---|---|
| the "Fetch a failed?" row stays whole in one chunk through upload, ingest and search | round 17 (G3 run 3): no chunk cut inside a table row; every embedded chunk is whole lines |
| a 24-case report with 10 failures is condensed under the payload bound, every failure stays and every cut is counted | round 17: `ask_critic` refused whole ("critic payload is too large"); the brain named 3 of 10 failures |
"""
import json
import re
from html import unescape

import pytest
from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401 (fixtures)
from test_knowledge_production_wiring import (INDEX, execute, knowledge_rig, last_tool_text, start_turn)
from test_quality_critic_brief import _payload, design
from test_quality_kept_sources import kept_turn

import advisor_library as library
from embeddings import BagOfWordsWire
from agentogami.capabilities.knowledge.ingest import chunk_document
from agentogami.capabilities.quality import critic_brief as brief
from agentogami.capabilities.quality.critic import CriticEvidence, FailedCase, PassingExample
from agentogami.capabilities.quality.grading import CitedPassage
from agentogami.testing.census.models import CensusTransport, Text, ToolCall


def body_of(chunk):
    return chunk.split('\n\n', 1)[1]


def passages_in(text):
    """The `<passage ...>text</passage>` blocks of a search result, as (attributes, text)."""
    return [(dict(re.findall(r'(\w+)="([^"]*)"', tag)), unescape(inner)) for tag, inner in re.findall(r'(<passage [^>]*[^/]>)(.*?)</passage>', text, re.S)]


# --- upload, ingest and search ---------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_the_fetch_a_failed_row_stays_whole_in_one_chunk_through_upload_ingest_and_search(api_db, tmp_path, monkeypatch):
    """The library is uploaded as Markdown documents, ingested by the production host (the real chunker, the governed embedding role,
    the pgvector store), and searched with the advisor's own tool. The plant: a plain 1,600-byte window cuts the row. The fix: every
    chunk that was embedded is whole lines of its document, and the passage the search returns for "Fetch a failed?" holds the row
    from its first `|` to its last."""
    import test_knowledge_production_wiring as wiring
    monkeypatch.setattr(wiring, 'Wire', BagOfWordsWire)       # a provider whose vectors mean something, so the question finds its row
    documents = {name: make() for name, make in library.LIBRARY.items()}
    failure = documents['failure-handling.md']
    assert not any(library.FETCH_ROW in window for window in library.naive_windows(failure)), 'the plant: a plain window cuts the row'
    root, wid, serve, _ = knowledge_rig(api_db, tmp_path)

    async def scenario():
        embedded = []
        for name, text in documents.items():
            selected = {}
            ingest = CensusTransport('anthropic', [ToolCall('ingest_document', selected), Text('Indexed')])
            async with serve(ingest) as (api, kernel, wire):
                upload = await api.post(f'/api/sessions/brain:{wid}/attachments', headers=ALICE,
                                        files=[('files', (name, text.encode('utf-8'), 'text/markdown'))])
                assert upload.status_code == 201, upload.text
                artifact = upload.json()[0]['artifact_ref']
                run_id = await start_turn(api, wid, 'ingest-' + name)
                ticked = await api.post('/api/knowledge/selections/documents', headers=ALICE,
                                        json={'index': INDEX, 'run_id': run_id, 'artifact_id': artifact})
                assert ticked.status_code == 200, ticked.text
                selected.update(index=INDEX, selection=ticked.json()['job_id'], artifact_id=artifact)
                await execute(kernel)
                job = (await api.get('/api/knowledge/jobs/' + ticked.json()['job_id'], headers=ALICE, params={'run_id': run_id})).json()
                assert job['state'] == 'complete' and not job['pages_skipped'], (name, job)
                assert job['chunks'] == sum(len(request) for request in wire.embedded) > 0
                embedded += [(name, item) for request in wire.embedded for item in request]
        # every chunk that was embedded is made of whole lines of its document
        assert len({name for name, _ in embedded}) == 3
        for name, chunk in embedded:
            lines = set(documents[name].split('\n'))
            assert all(line in lines or line == '' for line in body_of(chunk).split('\n')), f'{name}: a chunk holds a cut line: {chunk[-120:]!r}'
            assert len(body_of(chunk).encode('utf-8')) <= 1600
        holding = [chunk for name, chunk in embedded if library.FETCH_ROW in body_of(chunk)]
        assert holding, 'the row is whole in some embedded chunk'
        doc_lines = set(failure.split('\n'))

        def whole_lines(text):
            """The passage holds whole lines of its document under the title and the `Chunk i of n` header the chunker adds."""
            body = [line for line in text.split('\n\n', 1)[1].split('\n') if line.strip()]
            return bool(body) and all(line in doc_lines or line in {l for d in documents.values() for l in d.split('\n')} for line in body)

        # (1) a small search, shown inline
        search = CensusTransport('anthropic', [ToolCall('search_knowledge', {'query': library.FETCH_QUESTION, 'top_k': 2}), Text('Found')])
        async with serve(search) as (api, kernel, wire):
            await kept_turn(api, kernel, wid, 'search-fetch')
            found = passages_in(last_tool_text(search))
            shown = [(attributes, text) for attributes, text in found if library.FETCH_ROW in text]
            assert shown, [(a['source'], t[:80]) for a, t in found]
            attributes, text = shown[0]
            assert attributes['source'].startswith('failure-handling.md (chunk '), attributes['source']
            assert library.FETCH_ROW in text.split('\n'), 'the row is one whole line of the passage the advisor reads'
            assert all(whole_lines(passage) for _, passage in found), 'every passage begins and ends on whole lines'
        # (2) the advisor's usual search (eight passages of ~1,500 bytes are more than one result may hold): G3 runs 8-10 spilled it;
        # now the search returns the best-ranked whole passages that fit its limit, says how many it left out and names them
        big = CensusTransport('anthropic', [ToolCall('search_knowledge', {'query': library.FETCH_QUESTION, 'top_k': 8}), Text('Found')])
        async with serve(big) as (api, kernel, wire):
            await kept_turn(api, kernel, wid, 'search-fetch-big')
            first = json.loads(big.requests[1].body)['messages'][-1]['content'][0]['content'][0]['text']
            assert '<persisted-output>' not in first, 'a fitted search is not spilled'
            fitted = passages_in(first)
            assert 0 < len(fitted) < 8 and 'did not fit this result' in first, 'eight passages are more than one result may hold: some are left out'
            assert all(whole_lines(passage) for _, passage in fitted), 'every passage it returns is whole lines'
            assert any(library.FETCH_ROW in passage.split('\n') for _, passage in fitted), 'and the row is whole in the results the advisor reads'
    on_the_host(root, scenario())


# --- the critic brief for a report of 24 cases ---------------------------------------------------------------------------------------

def passages_for(case_index, chunks, *, first=None):
    """The cited passages of one case: 14 real chunks (the advisor's search), the one the case is about first."""
    ordered = ([first] if first else []) + [chunk for chunk in chunks if chunk != first]
    return tuple(CitedPassage(event_id=f'event-{case_index}-{n}', source_id=f'failure-handling-{n}', text=text)
                 for n, text in enumerate(ordered[:14]))


def report_of_24(chunks, fetch_chunk):
    """The G3 run 3 report: 24 cases, 10 failed (one safety, two hard, three medium, four easy), 14 passing; each answer 5 KB long and
    each case citing 14 passages of the library."""
    common = lambda n: dict(case_version_id=f'{n:064x}', question=f'Question {n}?', tile='knowledge', mode='judge',
                            answer=f'start of the answer {n}. ' + 'The advisor explains the rule at length. ' * 140 + ' end of the answer.',
                            cited_passages=passages_for(n, chunks, first=fetch_chunk if n == 0 else None), grade_reasons=(f'reason {n}: ' + 'detail ' * 80,))
    difficulties = ['very_hard'] + ['hard'] * 2 + ['medium'] * 3 + ['easy'] * 4
    failed = [FailedCase(**common(n), source='safety' if n == 0 else 'knowledge', difficulty=difficulties[n], result='failed', incomplete=False,
                         expected={'criteria': (f'criterion {n}: the row for "{library.FETCH_QUESTION}" is read whole',)}, event_ids=(f'event-{n}-0',))
              for n in range(10)]
    passing = [PassingExample(**common(100 + n), difficulty='easy') for n in range(14)]
    return CriticEvidence(report_sha256='a' * 64, evaluation_id='eval-g3-run3', regressions=(), failed=tuple(failed), passing=tuple(passing),
                          totals={'passed': 14, 'failed': 10, 'indeterminate': 0, 'invalid': 0, 'incomplete': 0, 'of': 24})


def test_a_24_case_report_with_10_failures_is_condensed_under_the_bound_every_failure_stays_and_every_cut_is_counted():
    """G3 run 3 (`ask_critic` in the live run; here more than twice the bound, as the real chunks of the library make it): the
    brief used to be refused whole, and the brain named 3 of its 10 failures. Now it fits the bound as UTF-8 bytes, all 10 failed cases
    are in it with their expected results uncut, the passing examples are cut or left out, and the note counts every cut: nothing in
    the brief is shortened without a mark that says how much."""
    chunks = [chunk for make in library.LIBRARY.values() for chunk in chunk_document('Library', make())]
    fetch = next(chunk for chunk in chunks if library.FETCH_ROW in body_of(chunk))
    evidence = report_of_24(chunks, fetch)
    assert len(json.dumps(evidence.model_dump(mode='json'), ensure_ascii=False).encode('utf-8')) > 2 * brief.MAX_PAYLOAD, 'the plant: it did not fit'
    child = brief.make_child(evidence, design(), ())
    body = _payload(child)
    assert len(json.dumps(body, ensure_ascii=False).encode('utf-8')) <= brief.MAX_PAYLOAD
    failed = body['report']['failed']
    assert {item['case_version_id'] for item in failed} == {item.case_version_id for item in evidence.failed}, 'all ten failures are in the brief'
    assert [item['expected'] for item in failed] == [item.model_dump(mode='json')['expected'] for item in
                                                     sorted(evidence.failed, key=lambda case: (case.result != 'failed', case.source != 'safety',
                                                                                              ['easy', 'medium', 'hard', 'very_hard'].index(case.difficulty)))], 'the expected results are never cut'
    note = body['condensed']
    assert note['failed_cases_left_out'] == 0 and note['excerpts_cut'] > 0 and note['excerpt_limit_chars'] >= brief.EXCERPT_FLOOR_CHARS
    assert 'condensed' in child.brief.instructions
    # nothing is cut silently: each shown excerpt is whole or carries the mark, and the note's count is the number of marks
    originals = {passage.text for case in (*evidence.failed, *evidence.passing) for passage in case.cited_passages}
    marked = 0
    for item in (*failed, *body['report']['passing']):
        for passage in item['cited_passages']:
            if passage['text'] not in originals:
                assert 'characters omitted' in passage['text'], 'a shortened passage says so'
                marked += 1
        for text in (item['answer'], *item['grade_reasons']):
            if 'characters omitted' in text:
                marked += 1
                assert text.startswith(('start of the answer', 'reason')) and text.rstrip().endswith(('end of the answer.', 'detail')), 'head and tail'
    assert marked == note['excerpts_cut'], (marked, note)
