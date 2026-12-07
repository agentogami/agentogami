"""P97c (round 14): the improvement history puts a change into the build that really holds it.

Root cause (P97-ROOT-CAUSE.md, RC3): v2 of the reference agent was built after a knowledge batch that no history line holds, so the old rule
(a build at exactly the change's own hash) found none and listed v2's language fix under v3. `group_by_version` now follows the draft's
hash chain, joined from the batch ledger (every landed batch) and the history's own before and after hashes, to the first build at or
after the change. The chain is the REAL one of run 6 (tests/hosts/fixtures/p97_run6/draft_chain.json: the ledger, the history and the
builds at turns 12 and 22). Benchmark: none, the draft's batch ledger and build lineage are this product's own.
"""
import inspect
import json
from pathlib import Path

from agentogami.hosts import improvement_history as history
from brain import designer_ops as ops

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'p97_run6'
CHAIN = json.loads(FIXTURES.joinpath('draft_chain.json').read_text(encoding='utf-8'))


def real_state(turn):
    data = CHAIN[turn]
    return ops.DraftState(spec={}, spec_hash=data['spec_hash'], history=tuple(ops.HistoryEntry(**item) for item in data['history']),
                          applied=tuple(ops.AppliedBatch(**item) for item in data['applied'])), data['built']


def test_p97c_the_language_fix_of_v2_is_listed_under_v2_not_under_v3():
    """Run 6, turn 12: v2 was built after a knowledge batch that no history line holds, so the old rule found no build at the
    language fix's own hash and listed it with v3's changes."""
    state, built = real_state('turn12')
    assert sorted(built.values()) == [1, 2, 3]
    old = ops.group_by_version(state.history, built)
    assert [(version, [entry.seq for entry in lines]) for version, lines in old] == [(3, [1, 2])], 'the bug, as it was'
    chain = ops.hash_chain(state)
    assert [hash_[:8] for hash_ in chain] == ['fdeb859f', '89eb32e2', '19ec7dea', '334b6bd9']
    groups = ops.group_by_version(state.history, built, chain)
    assert [(version, [entry.seq for entry in lines]) for version, lines in groups] == [(2, [1]), (3, [2])]


def test_p97c_the_chain_of_the_whole_run_puts_each_change_into_the_build_that_holds_it():
    state, built = real_state('turn22')
    chain = ops.hash_chain(state)
    assert [hash_[:8] for hash_ in chain] == ['fdeb859f', '89eb32e2', '19ec7dea', '334b6bd9', '1a900016', 'fd1f8055', 'f2a1cc33']
    groups = ops.group_by_version(state.history, built, chain)
    assert [(version, [entry.seq for entry in lines]) for version, lines in groups] == [(2, [1]), (3, [2]), (4, [3, 4, 5])]
    # the rendering joins the same lines to the same versions
    shown = history.assemble(state.history, built, {}, {}, chain)
    assert [(block.version, len(block.changes)) for block in shown.versions] == [(2, 1), (3, 1), (4, 3)]
    assert 'v2 | prompt | instructions rewritten | why: Fixes two failed cases' in history.brain_text(shown)
    # changes made after the last build are not built yet
    latest_only = {hash_: version for hash_, version in built.items() if version <= 3}
    pending = ops.group_by_version(state.history, latest_only, chain)
    assert [(version, [entry.seq for entry in lines]) for version, lines in pending] == [(2, [1]), (3, [2]), (None, [3, 4, 5])]


def test_p97c_the_history_alone_is_enough_where_the_ledger_has_forgotten():
    """The ledger keeps the newest 64 batches; the chain is rebuilt from the history's own before and after hashes."""
    state, built = real_state('turn12')
    bare = state.model_copy(update={'applied': ()})
    chain = ops.hash_chain(bare)
    assert [hash_[:8] for hash_ in chain] == ['fdeb859f', '89eb32e2', '19ec7dea', '334b6bd9']
    assert [(v, [e.seq for e in lines]) for v, lines in ops.group_by_version(bare.history, built, chain)] == [(2, [1]), (3, [2])]
    # a ledger that only reaches the newest batches is joined to the older history
    partial = state.model_copy(update={'applied': state.applied[-3:]})
    assert [(v, [e.seq for e in lines]) for v, lines in ops.group_by_version(
        partial.history, built, ops.hash_chain(partial))] == [(2, [1]), (3, [2])]
    # no chain, or a hash the chain lacks: the old rule
    assert ops.group_by_version(state.history, built, ()) == ops.group_by_version(state.history, built)
    assert ops.hash_chain(ops.DraftState(spec={}, spec_hash='h')) == ()


def test_p97c_the_read_side_passes_the_drafts_chain_to_the_rendering():
    import inspect
    source = inspect.getsource(history.read_history)
    assert 'hash_chain(draft)' in source, 'the Versions tab and the brain read the same grouping'
