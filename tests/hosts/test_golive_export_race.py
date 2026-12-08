"""B3-08 (review 2026-10-26, challenged to S1 by C2; BUILD-BRIEF W5): Go live serves only the build the person clicked.

`GoLive._reconcile` read the committed build before it took the per-workspace lock, and `ClientExport.export` packaged whatever
was committed when ITS capture began. A build that landed in between (the person's own build card, or a session grant) was
packaged and written under the older click's request and receipt: it went public without a review approval, a self-test of its
own or a Go live click. Two routes opened the window: a build committed between the read and the export (P2), and a Live-panel
poll that read the old build before the lock and exported the new one after the click's own export had refused (C2, a whole
export wide, the poll comes every 3 s).

The export now takes the SpecRef the request names and refuses when the committed build differs (design 12.3: an export is of one
committed build; the request names what it holds). The deployer also compares the export's own `export-report.json`.

Real host, kernel, GoLive and ClientExport; the only plant is the interleaving. Postgres tests (the `api_db` fixture).
"""
import asyncio
import hashlib
import io
import json
import zipfile

import pytest
from starlette.exceptions import HTTPException
from test_api import ALICE, api_client, api_db, no_network, on_the_host, serving  # noqa: F401  (fixtures)
from wiring_harness import settings_for

from agentogami.contracts import AuthorizedAction, OutcomeKind, RunIdentity, Scope, SpecRef
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.hosts.client_export import ClientExport, ExportRefused
from agentogami.hosts.golive import EXPORT_CLIENT, GoLive, _channels
from agentogami.hosts.golive_spool import request_id_for
from agentogami.hosts.product import ProductServices
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, record_spec_decision
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from brain.build import build_agent
from tests.hosts.test_quality_named_risk import Authority

pytestmark = pytest.mark.postgres


async def build_in(api, products, run, wid, text, key):
    """Commit one build in workspace `wid` through the real brain.build_agent -> _KernelBuildDestination path."""
    store = products.owned(run.principal, wid)
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': text})
    store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid, client=api.kernel.client)
    identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
                           root_run_id=run.root_run_id, parent_run_id=None, segment_id=key, generation=run.generation,
                           policy_revision=run.policy_revision)
    prepared = await prepare_write(identity, build_agent.spec, tool_call_id=key,
                                   args={'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()},
                                   context=ClientToolContext(destination))
    outcome = await destination.execute_async(AuthorizedAction(prepared=prepared, approval_id='approved-' + key,
                                                               reservation_id=None, generation=run.generation,
                                                               idempotency_key=key))
    assert outcome.kind is OutcomeKind.SUCCESS, outcome
    return SpecRef.model_validate(products.owned(run.principal, wid).status(wid)['spec_ref'])


async def first_workspace(api, key):
    response = await api.client.post(f'/api/sessions/{key}/runs', headers=ALICE, json={'input': 'design', 'request_key': key})
    async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
        run = await uow.runs.get(response.json()['run_id'])
    products = ProductServices(api.kernel.client.root / 'workspaces')
    return products, run, products.create(run.principal)


def written(spool, wid, event_id):
    """(request, export-report.json) the app wrote for the click's record, or (None, None) when it wrote nothing."""
    rid = request_id_for(wid, event_id)
    pending = spool / 'requests' / f'{rid}.json'
    if not pending.exists():
        return None, None
    archive = zipfile.ZipFile(io.BytesIO((spool / 'requests' / f'{rid}.zip').read_bytes()))
    return json.loads(pending.read_text()), json.loads(archive.read('export-report.json'))


def ref_dump(ref):
    return ref.model_dump(mode='json')


def run_on_host(api_db, tmp_path_factory, name, scenario):
    path = tmp_path_factory.mktemp(name)
    root = api_client(path)
    out = {}

    async def go():
        async with serving(settings_for(api_db, path, root), root) as api:
            out.update(await scenario(api, path))

    on_the_host(root, go())
    return out


async def clicked_on_a(api, path, key):
    products, run, wid = await first_workspace(api, key)
    principal = run.principal
    ref_a = await build_in(api, products, run, wid, 'BUILD A: the version the person clicked', 'build-a')
    store = products.owned(principal, wid)
    golive = GoLive(api.kernel, products, Authority(principal), path / 'spool')      # real ClientExport, real _committed
    click = record_spec_decision(store, wid, principal, ref_a, decision='confirm', request_id='d1', subject=DELIVER_SUBJECT)
    return products, run, wid, principal, store, golive, ref_a, click


def test_control_without_a_concurrent_build_the_export_is_the_clicked_build(api_db, tmp_path_factory):
    """CONTROL: no second build. The request and the packaged export both name A, so the tests below fail only for the race."""
    async def scenario(api, path):
        _, _, wid, principal, store, golive, ref_a, click = await clicked_on_a(api, path, 'b3-08-control')
        await golive.after_deliver(principal, wid)
        request, report = written(path / 'spool', wid, click['event_id'])
        return dict(ref_a=ref_a, request=request, report=report)

    out = run_on_host(api_db, tmp_path_factory, 'b3-08-control', scenario)
    assert out['request'] is not None, 'the click wrote its request'
    assert out['request']['spec_ref'] == out['report']['spec_ref'] == ref_dump(out['ref_a'])


def test_a_build_committed_between_the_read_and_the_export_is_not_packaged_under_the_click(api_db, tmp_path_factory):
    """P2: build B is committed after `_reconcile` read A (here at `_note`, which runs between that read and the export). The
    export must refuse, so no request names A with B's archive. The refusal is the 'retry' one (a 409), and a new read decides."""
    async def scenario(api, path):
        products, run, wid, principal, store, golive, ref_a, click = await clicked_on_a(api, path, 'b3-08-race')
        loop = asyncio.get_running_loop()
        seen = {}
        original = GoLive._note

        def note_then_commit_b(store_, wid_, event_id):
            result = original(store_, wid_, event_id)
            if 'ref_b' not in seen:      # a concurrent brain build lands right here
                seen['ref_b'] = asyncio.run_coroutine_threadsafe(
                    build_in(api, products, run, wid, 'BUILD B: committed after the click was read', 'build-b'), loop).result(120)
            return result

        GoLive._note = staticmethod(note_then_commit_b)
        try:
            with pytest.raises(HTTPException) as refused:
                await golive.view(principal, wid)
        finally:
            GoLive._note = staticmethod(original)
        request, report = written(path / 'spool', wid, click['event_id'])
        committed_now = SpecRef.model_validate(store.status(wid)['spec_ref'])
        # the exporter itself, asked for A while B is committed, refuses; asked for B it packages B
        exporter = ClientExport(api.kernel, products)
        channels = _channels('customer')
        with pytest.raises(ExportRefused) as stale:
            await exporter.export(principal, wid, client=EXPORT_CLIENT, audience='customer', channels=channels, expected=ref_a)
        current = await exporter.export(principal, wid, client=EXPORT_CLIENT, audience='customer', channels=channels,
                                        expected=seen['ref_b'])
        packaged = json.loads(zipfile.ZipFile(io.BytesIO(current)).read('export-report.json'))['spec_ref']
        return dict(ref_a=ref_a, ref_b=seen['ref_b'], status=refused.value.status_code, request=request, report=report,
                    committed_now=committed_now, stale=str(stale.value), packaged=packaged)

    out = run_on_host(api_db, tmp_path_factory, 'b3-08-race', scenario)
    assert out['ref_a'] != out['ref_b'] and out['committed_now'] == out['ref_b'], 'the probe really committed another build'
    assert out['request'] is None, 'DEFECT: build B was packaged and written under the request of the click on A'
    assert out['status'] == 409
    assert 'retry' in out['stale']
    assert out['packaged'] == ref_dump(out['ref_b'])


def test_a_poll_that_read_the_old_build_before_the_lock_does_not_export_the_new_one(api_db, tmp_path_factory):
    """C2: the window is a whole concurrent export. The click's export sees B land and refuses 409 (no request). A Live-panel
    poll (GET /live, which writes) that read `_committed` = A before it waited on the per-workspace lock then exports; it must
    refuse as well, not package B under A's request."""
    async def scenario(api, path):
        products, run, wid, principal, store, golive, ref_a, click = await clicked_on_a(api, path, 'b3-08-poll')
        loop = asyncio.get_running_loop()
        reads = {'n': 0}
        second_read = asyncio.Event()
        original_committed = GoLive._committed

        def counted_committed(self, actor, wid_):
            result = original_committed(self, actor, wid_)
            reads['n'] += 1
            if reads['n'] == 2:
                loop.call_soon_threadsafe(second_read.set)
            return result

        original_knowledge = ClientExport._knowledge
        calls = {'n': 0, 'second': None, 'ref_b': None}

        async def knowledge_then_race(self, principal_, wid_, spec, audience):
            calls['n'] += 1
            if calls['n'] == 1:      # the panel's poll arrives while the click's export runs, reads A, and waits for the lock
                calls['second'] = asyncio.create_task(golive.view(principal, wid))
                await asyncio.wait_for(second_read.wait(), 60)
                calls['ref_b'] = await build_in(api, products, run, wid, 'BUILD B: committed during the first export', 'build-b')
            return await original_knowledge(self, principal_, wid_, spec, audience)

        GoLive._committed = counted_committed
        ClientExport._knowledge = knowledge_then_race
        try:
            try:
                await golive.view(principal, wid)
                first = 'ok'
            except HTTPException as error:
                first = error.status_code
            try:
                await calls['second']
                second = 'ok'
            except HTTPException as error:
                second = error.status_code
        finally:
            GoLive._committed = original_committed
            ClientExport._knowledge = original_knowledge
        request, report = written(path / 'spool', wid, click['event_id'])
        return dict(first=first, second=second, ref_b=calls['ref_b'], request=request, report=report)

    out = run_on_host(api_db, tmp_path_factory, 'b3-08-poll', scenario)
    assert out['ref_b'] is not None
    assert out['first'] == 409, 'the click export saw the change and refused'
    assert out['request'] is None, 'DEFECT: the poll packaged build B under the request of the click on A'
    assert out['second'] == 409
