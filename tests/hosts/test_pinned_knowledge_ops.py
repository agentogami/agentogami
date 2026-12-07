"""`add_knowledge` can pin a short document of the agent's own sources, by code, within the limits, bound to its content hash.

The pure rules and the host half of the designer, with no database: what the host read about each source is `Defaults.knowledge_facts`
(its content hash and the size of its pinned block, `SourceFacts.sha256` and `pin_tokens`, read for the sources a batch pins). Attacks:
a document over the limit, all of them over the total, a document the agent does not read, and another workspace's document (it is
not one of this workspace's sources, so it can be neither read nor pinned). Regression: a batch with no pin writes exactly what it
wrote before (no `pinned` key).
"""
import pytest

from agentogami.capabilities.retrieval.pinned import PINNED_DOCUMENT_TOKENS, PINNED_TOTAL_TOKENS
from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from brain import designer_ops as ops
from brain.knowledge_size import SourceFacts

INDEX = 'client-knowledge'
RULES, PRICES, CATALOGUE = (f'{n:02x}' * 32 for n in range(3))
FOREIGN = 'ff' * 32


def base():
    return AgentSpec.model_validate(engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000).spec)


def facts(tokens, sha):
    return SourceFacts(kind='document', chars=4 * tokens, chunks=3, sha256=sha, pin_tokens=tokens)


def world(**tokens):
    """This workspace's three documents, sized as the host measured their pinned blocks."""
    rows = ((INDEX, RULES, 'Campaign rules.md'), (INDEX, PRICES, 'Price list.csv'), (INDEX, CATALOGUE, 'Catalogue.pdf'))
    sizes = {RULES: tokens.get('rules', 900), PRICES: tokens.get('prices', 1_200), CATALOGUE: tokens.get('catalogue', 60_000)}
    return ops.Defaults(embedding_model='m:embed', knowledge_sources=rows,
                        knowledge_facts={source: facts(size, source[0] * 64) for source, size in sizes.items()})


def design(defaults, *, sources=('Campaign rules.md', 'Price list.csv', 'Catalogue.pdf'), pinned=None):
    op = {'op': 'add_knowledge', 'index': INDEX, 'sources': list(sources), 'evidence': {'kind': 'page', 'text': sources[0]}}
    if pinned is not None:
        op['pinned'] = list(pinned)
    return engine.apply_ops(base(), ops.OpsRequest.model_validate({'ops': [op]}), defaults=defaults)


def refusal(defaults, **kw):
    with pytest.raises(ops.OpsRefused) as refused:
        design(defaults, **kw)
    [finding] = refused.value.findings
    return finding


def test_a_short_document_is_pinned_by_its_id_and_content_hash_and_stays_among_the_searched_sources():
    applied = design(world(), pinned=('Campaign rules.md', PRICES))
    retrieval = applied.spec.model_dump(mode='json')['capabilities']['retrieval']
    assert retrieval['pinned'] == [{'source': RULES, 'sha256': RULES[0] * 64}, {'source': PRICES, 'sha256': PRICES[0] * 64}]
    assert set(retrieval['sources']) == {RULES, PRICES, CATALOGUE}     # pinning removes nothing from what the agent reads


def test_a_batch_without_pins_writes_no_pinned_key():
    assert 'pinned' not in design(world()).spec.capabilities['retrieval']


def test_a_document_over_the_limit_is_refused_with_its_code_and_stays_searchable():
    finding = refusal(world(), pinned=('Catalogue.pdf',))
    assert finding['rule'] == 'pinned-too-large' and finding['where'] == 'pinned'
    assert 'Catalogue.pdf' in finding['message'] and f'{PINNED_DOCUMENT_TOKENS:,}' in finding['message']
    assert 'searchable' in finding['message'] and finding['message'].count('.') <= 3, finding['message']


def test_documents_over_the_total_are_refused_with_their_code():
    half = PINNED_TOTAL_TOKENS // 2
    assert half == PINNED_DOCUMENT_TOKENS
    finding = refusal(world(rules=half, prices=half, catalogue=1), pinned=('Campaign rules.md', 'Price list.csv', 'Catalogue.pdf'))
    assert finding['rule'] == 'pinned-total-too-large' and f'{PINNED_TOTAL_TOKENS:,}' in finding['message']
    assert 'searchable' in finding['message']
    # exactly at both limits is allowed
    design(world(rules=half, prices=half), pinned=('Campaign rules.md', 'Price list.csv'))


def test_a_document_the_agent_does_not_read_cannot_be_pinned():
    finding = refusal(world(), sources=('Price list.csv',), pinned=('Campaign rules.md',))
    assert finding['rule'] == 'pinned-not-read' and 'Campaign rules.md' in finding['message']


def test_another_workspaces_document_can_never_be_pinned():
    """It is not a source of this workspace (`Defaults.knowledge_sources` is the host's scoped read), by id or by name."""
    for name in (FOREIGN, 'Other workspace rules.md'):
        finding = refusal(world(), pinned=(name,))
        assert finding['rule'] == 'pinned-not-read', finding
    with pytest.raises(ops.OpsRefused):
        design(world(), sources=('Campaign rules.md', FOREIGN), pinned=(FOREIGN,))


def test_a_document_the_host_could_not_measure_is_refused_not_guessed():
    defaults = world()
    unmeasured = ops.Defaults(embedding_model='m:embed', knowledge_sources=defaults.knowledge_sources, knowledge_facts={
        **defaults.knowledge_facts, RULES: SourceFacts(kind='document', chars=3_000, chunks=3)})
    finding = refusal(unmeasured, pinned=('Campaign rules.md',))
    assert finding['rule'] == 'pinned-unmeasured' and 'searchable' in finding['message']
