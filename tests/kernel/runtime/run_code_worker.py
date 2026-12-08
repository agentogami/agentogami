"""04.56 abrupt native bridge checkpoints; only the parent cleans owned resources."""
import json
import os
from pathlib import Path
import sys
from dataclasses import replace
import hashlib

import pytest
from sqlalchemy.engine import make_url

import agentogami
from agentogami.capabilities.exec.rpc import CodeRequests
from agentogami.capabilities.exec.journal import ExecutionJournal
from agentogami.kernel.dispatch.admission import Admission
from agentogami.testing.db import PgSchema
from runtime_harness import RuntimeDb
from test_run_code import code_rig
from test_task_mutations import mutate

payload = json.loads(sys.stdin.readline())
root = Path(__file__).resolve().parents[3]
assert Path(agentogami.__file__).resolve().is_relative_to(root/'agentogami')
db = RuntimeDb(PgSchema(payload['schema'], make_url(payload['url'])))
patch = pytest.MonkeyPatch()
rig, _, task = code_rig(db, patch, Path(payload['staging']), priced_writes=True)
held = {}


def crash():
    records = held['records']
    print(json.dumps({'origin': agentogami.__file__, 'checkpoint': payload['checkpoint'],
        'client_id': rig.client_id, 'task_id': task['task_id'], 'run_id': records.identity.run_id,
        'parent_op_id': records.parent}), flush=True)
    os._exit(86)


begin, finish = CodeRequests.begin, CodeRequests.finish
outcome, journal_finish = Admission.outcome, ExecutionJournal.finish


async def request(self, *args):
    result = await begin(self, *args)
    held['records'] = self
    if payload['checkpoint'] == 'request':
        crash()
    return result


async def effect(self, deps, admitted, result, receipt, **kwargs):
    if payload['checkpoint'] == 'child-effect' and admitted.operation.tool == 'ws_write':
        crash()
    return await outcome(self, deps, admitted, result, receipt, **kwargs)


async def response(self, *args):
    result = await finish(self, *args)
    if payload['checkpoint'] == 'result':
        crash()
    return result


async def outer(self, *args):
    result = await journal_finish(self, *args)
    if payload['checkpoint'] == 'outer-finish':
        crash()
    return result


patch.setattr(CodeRequests, 'begin', request)
patch.setattr(CodeRequests, 'finish', response)
patch.setattr(Admission, 'outcome', effect)
patch.setattr(ExecutionJournal, 'finish', outer)
def arguments(run_id):
    # Select real model call IDs so the public scanner's op_id sort exercises
    # both orders, without replacing its query or its dispatch callbacks.
    if payload.get('order'):
        from agentogami.kernel.dispatch.prepare import op_id_for
        for index in range(100):
            call_id = 'crash-order-' + str(index)
            parent = op_id_for((run_id, call_id))
            child = op_id_for((run_id, 'rpc-' + hashlib.sha256((parent + ':1').encode()).hexdigest()))
            if (child < parent) == (payload['order'] == 'child-first'):
                turn = rig.census._turns[0]
                rig.census._turns[0] = replace(turn, calls=(replace(turn.calls[0], id=call_id),))
                break
        else:
            raise AssertionError('no scanner order found')
    return {'task': task['task_id'], 'code':
    "from agentogami_tools import call\ncall('ws_write',task=" + repr(task['task_id'])
    + ",path='report.txt',content='one acknowledged effect',base_hash=None)\nprint('finished')"}


mutate(rig, 'run_code', arguments)
raise AssertionError('worker did not reach its crash checkpoint')
