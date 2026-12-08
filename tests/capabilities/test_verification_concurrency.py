"""04.90 review: native multi-task readers must share a global task lock order."""
import asyncio
import hashlib
from uuid import uuid4

import pytest

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import VerificationStatus
from agentogami.testing import tasks
from agentogami.testing.reference.harness import ReferenceKernel
from test_verification_native import client, report_task


@pytest.mark.postgres
@pytest.mark.parametrize('broken',[False,True])
def test_verification_opposite_native_task_orders_have_no_reader_deadlock(pg_schema,monkeypatch,broken):
    harness = ReferenceKernel(pg_schema,client=client(),catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
    async def scenario(kernel):
        session,a = await report_task(harness,kernel)
        second_session,b = await report_task(harness,kernel)
        assert a!=b
        if broken:
            changed = await tasks.admit(harness,kernel,(
                ('ws_read',{'task':b,'path':'report.txt'}),
                ('ws_write',{'task':b,'path':'report.txt','content':'broken\n',
                    'base_hash':hashlib.sha256(b'report\n').hexdigest()})),session=second_session,key=uuid4().hex)
            await tasks.execute(harness,kernel,changed)
        expected = VerificationStatus.FAILED if broken else VerificationStatus.PASSED
        runs = []
        for order in ((a,b),(b,a)):
            run = await tasks.admit(harness,kernel,tuple(('verify_task',{'task':task}) for task in order),
                session=session+'-'+uuid4().hex,key=uuid4().hex)
            await tasks.execute(harness,kernel,run)
            assert (await kernel.runtime.result(run,harness.principal)).verification_status is expected
            runs.append(run)
        service = kernel.composer._verification
        original = service.snapshot
        names = ('verification-reader-a','verification-reader-b')
        started = {name:asyncio.Event() for name in names}
        acquired = {name:asyncio.Event() for name in names}
        targets,seen = {},{name:[] for name in names}
        async def coordinated(uow,run,task_id,*,locked=False):
            name = asyncio.current_task().get_name()
            if not locked or name not in seen:
                return await original(uow,run,task_id,locked=locked)
            seen[name].append(task_id)
            first = len(seen[name])==1
            if first:
                targets[name] = task_id
                started[name].set()
                await asyncio.gather(*(event.wait() for event in started.values()))
            snapshot = await original(uow,run,task_id,locked=True)
            # When readers choose different first locks, retain each first lock
            # until BOTH are held: the old implementation then deadlocks on the
            # opposite second lock. A shared first target serializes naturally.
            if first and len(set(targets.values()))>1:
                acquired[name].set()
                await asyncio.gather(*(event.wait() for event in acquired.values()))
            return snapshot
        monkeypatch.setattr(service,'snapshot',coordinated)
        readers = [asyncio.create_task(service.status(run,harness.principal),name=name)
                   for name,run in zip(names,runs)]
        observed = await asyncio.wait_for(asyncio.gather(*readers,return_exceptions=True),15)
        assert observed==[expected,expected], observed
        assert all(order==sorted((a,b)) for order in seen.values()), seen
    harness._drive(scenario)
