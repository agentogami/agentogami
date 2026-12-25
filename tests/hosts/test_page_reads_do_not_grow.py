"""The reads behind an agent's page cost the same for a long conversation with the Brain as for a short one.

`GET .../next` is asked every few seconds while the page is open. It read the stored messages of the conversation one turn at a time, twice,
and compared every turn of it with every other, so an agent its owner had worked on for weeks answered several times slower than a new one."""
import pytest

from clients.brain.test_asgi_brain import _headers, _who, brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_improve_after_build import _built
from test_perf_waiting_cards import statements
from test_quality_evaluation_route import _fixture
from test_selftest_evicted import _script

from agentogami.contracts import GuardViolation, NotFound
from agentogami.hosts import committed_build
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime import workspace_reads
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async

FEW, MORE = 3, 12   # turns of the conversation, after the turn that built
# What each route asks of the database for a built agent, whatever the length of its conversation, with some room.
CEILING = {'next': 60, 'designer/review': 60, 'blueprint': 90, 'quality': 30}


@pytest.mark.postgres
def test_the_pages_reads_do_not_grow_with_the_conversation(brain_api_db, brain_client, tmp_path, monkeypatch):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    model = CensusTransport('anthropic', _script(products, wid, shared, settings)[:2] + [Text('Noted.')] * (FEW + MORE))
    steps, real = [], workspace_reads._workspace_chain

    async def chain(*args, **kwargs):
        steps.append(1)
        return await real(*args, **kwargs)
    monkeypatch.setattr(workspace_reads, '_workspace_chain', chain)

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            async def cost(path):
                url = '/api/home' if path == 'home' else f'/api/workspaces/{wid}/{path}'
                assert (await api.get(url, headers=_headers())).status_code == 200   # the first read of the process loads what it keeps
                steps.clear()
                with statements(kernel) as seen:
                    answer = await api.get(url, headers=_headers())
                assert answer.status_code == 200, answer.text
                return seen, len(steps)

            await _built(api, kernel, wid)
            for n in range(FEW):
                await _turn(api, kernel, wid, f'few-{n}')
            paths = [*CEILING, 'home']
            before = {path: await cost(path) for path in paths}
            for n in range(MORE):
                await _turn(api, kernel, wid, f'more-{n}')
            for path in paths:
                (few, few_steps), (many, many_steps) = before[path], await cost(path)
                assert len(many) <= len(few), (
                    f'{path}: {len(few)} statements became {len(many)} after {MORE} more turns: {[text[:200] for text in many if text not in few]}')
                assert len(many) <= CEILING.get(path, 40), f'{path}: {len(many)} statements'
                # Each turn is checked, and checked with the others of its conversation: a fixed number of looks per turn, never one
                # for every other turn.
                per_turn = few_steps / (FEW + 1)
                assert many_steps <= per_turn * (FEW + MORE + 1) * 1.1, (
                    f'{path}: {few_steps} checks for {FEW + 1} turns became {many_steps} for {FEW + MORE + 1}')
            read = [text for text in (await cost('next'))[0] if 'FROM messages' in text and 'messages.payload' in text]
            assert len(read) == 1, 'one page read reads the conversation once'
    run_async(scenario())


@pytest.mark.postgres
def test_what_one_page_read_keeps_is_never_a_weaker_check(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The attacks on what a page read remembers: another owner, another workspace, and a build record changed on the disk."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    model = CensusTransport('anthropic', _script(products, wid, shared, settings)[:2] + [Text('Noted.')] * 2)
    proofs, real = [], committed_build.build_manifests

    def counted(*args, **kwargs):
        proofs.append(1)
        return real(*args, **kwargs)
    monkeypatch.setattr(committed_build, 'build_manifests', counted)

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _built(api, kernel, wid)
            for n in range(2):
                await _turn(api, kernel, wid, f'turn-{n}')
            alice = _who(settings.client_id)
            async with kernel.host.units(scope_of(alice)) as uow:
                reads = {}
                rows = await workspace_reads.associated_workspace_runs(uow, alice, wid, reads=reads)
                binding, session = rows[0][1], f'brain:{wid}'
                assert len(rows) == 3 and reads[('session', session, 64)][1] == binding, 'the conversation was verified once, and kept'

                async def again(principal, expected):
                    return await workspace_reads._workspace_sessions(uow, principal, [session], expected=expected, max_hops=64, reads=reads)
                assert await again(alice, binding) == binding
                with pytest.raises(NotFound):
                    await again(alice.model_copy(update={'subject_id': 'u2'}), binding)
                with pytest.raises(GuardViolation, match='attribution'):
                    await again(alice, binding.model_copy(update={'workspace_id': 'ws_' + '0' * 12}))

            store, root = products.owned(alice, wid), kernel.client.root

            def proven():
                with store.writer(wid):
                    return committed_build.read_committed_build(store, wid, alice, store.status(wid), client_root=root)[1]
            proofs.clear()
            with workspace_reads.one_page_read():
                ref = proven()
                assert proven() == ref and len(proofs) == 1, 'one page proves the build once'
                with pytest.raises(committed_build.WorkspaceError):
                    with store.writer(wid):   # not the build of this client: refused before anything kept is looked at
                        committed_build.read_committed_build(store, wid, alice.model_copy(update={'client_id': 'other'}),
                                                             store.status(wid), client_root=root)
                [record] = (store._find(wid) / 'design' / 'spec-provenance').glob('k-*.json')
                record.chmod(0o600)
                record.write_bytes(record.read_bytes() + b' ')
                with workspace_reads.outside_page_read(), pytest.raises(committed_build.WorkspaceError):
                    proven()   # a step that may write proves it anew, also in the middle of the page
            with workspace_reads.one_page_read(), pytest.raises(committed_build.WorkspaceError):
                proven()       # and so does the next page read
    run_async(scenario())
