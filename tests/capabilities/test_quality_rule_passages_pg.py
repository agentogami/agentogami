"""Which of the client's document passages the judge is given (`hosts/quality_rule_passages.rule_passages`).

The case's test world pins the agent's documents (`knowledge_refs`: index, source id, content hash). For a judged answer the host
reads, with the keyword channel alone (BM25, no embedding call, no spend), the passages of exactly those sources whose stored content
is still the pinned content, for the question and the answer, best first, at most RULE_PASSAGES and RULE_PASSAGE_TOKENS in all.
Another workspace's or an unpinned source is never read; a changed document gives nothing; a passage the run already cited is not
sent twice. Real Postgres, synthetic embeddings, no model."""
import pytest

from agentogami.contracts import TenantScope
from agentogami.hosts.quality_rule_passages import RULE_PASSAGE_TOKENS, RULE_PASSAGES, rule_passages
from agentogami.kernel.events.estimate import estimate_tokens_rough as rough
from tests.capabilities.test_knowledge_lexical_pg import OWN, fresh, knowledge_schema, put, run  # noqa: F401

pytestmark = pytest.mark.postgres

RULES = ('2. Emails go out Tuesday to Thursday, 09:00 to 11:00 UK time, never at weekends. 3. The sequence stops at once for a lead '
         'who replies or unsubscribes. A reply is any answer from the lead, an auto-reply too.')
TONE = 'Product and tone: Pro costs GBP 15 a user a month with a 30-day free trial. Write plainly, no exclamation marks.'
WS = 'ws_rules'


def ref(source_id, sha='1' * 64):
    return {'index_name': 'manuals', 'source_id': source_id, 'content_sha256': sha, 'chunk_count': 1, 'byte_count': 10}


def test_the_rules_passage_for_the_answer_is_found_without_the_agent_searching(knowledge_schema):
    async def scenario(engine):
        store = await fresh(engine)
        await put(store, 'rules', [('r1', RULES)], workspace=WS)
        await put(store, 'tone', [('t1', TONE)], workspace=WS)
        await put(store, 'other', [('o1', 'Emails go out Tuesday to Thursday for another client entirely.')], workspace='ws_other')
        found = await rule_passages(engine, scope=OWN, workspace_id=WS, refs=(ref('rules'), ref('tone'), ref('other')),
                                    texts=('Send batch 1 now please.', 'Emails go out Tuesday to Thursday, 09:00 to 11:00.'))
        assert [item.text for item in found][0] == RULES
        assert all('another client' not in item.text for item in found), 'another workspace is never read'
        assert found[0].source_id == 'rules.pdf'
        # a passage the run already cited is not sent twice
        again = await rule_passages(engine, scope=OWN, workspace_id=WS, refs=(ref('rules'),),
                                    texts=('Tuesday to Thursday',), exclude=frozenset({RULES}))
        assert again == ()
        # a document changed since the world pinned it gives nothing (the judge is never shown other text than the agent read)
        changed = await rule_passages(engine, scope=OWN, workspace_id=WS, refs=(ref('rules', sha='2' * 64),),
                                      texts=('Tuesday to Thursday',))
        assert changed == ()
        assert await rule_passages(engine, scope=OWN, workspace_id=WS, refs=(), texts=('Tuesday',)) == ()
        assert await rule_passages(engine, scope=TenantScope(client_id='client', tenant_id='foreign'), workspace_id=WS,
                                   refs=(ref('rules'),), texts=('Tuesday',)) == ()
    run(knowledge_schema, scenario)


def test_the_passages_are_bounded_in_count_and_tokens(knowledge_schema):
    async def scenario(engine):
        store = await fresh(engine)
        await put(store, 'big', [(f'b{index}', f'Rule {index}: emails go out Tuesday. ' + 'word ' * 400) for index in range(20)],
                  workspace=WS)
        found = await rule_passages(engine, scope=OWN, workspace_id=WS, refs=(ref('big'),), texts=('emails go out Tuesday',))
        assert 1 <= len(found) <= RULE_PASSAGES
        assert sum(rough(item.text) for item in found) <= RULE_PASSAGE_TOKENS
    run(knowledge_schema, scenario)
