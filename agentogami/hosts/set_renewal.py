"""The test questions of a rebuilt agent, brought up to date before the platform starts the self-test its card promised.

The Brain stages a set where it tests a build itself, and the platform's case writer is asked there. A build whose turn ended without a
test was tested with the earlier set as it was: nothing the client said since became a question, and a question the build's card retired
left a set nobody could run. So before that start (`hosts/promised_test.py`) the writer reads the client's words, once per build and paid
from the build's own testing cap as ever, and the build gets its first set (`capabilities/quality/build_carry.renew_set`).

It never holds the test: whatever fails here is logged, and the test starts with what there is.
"""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select

from agentogami.kernel.state import tables

log = logging.getLogger(__name__)

# NET-NEW (docs/REFERENCE-PARAMETERS.md): how long a scanner's pass waits for the renewal before it goes on; the next pass starts the test
PASS_WAIT_S = 2.0


async def renewed(kernel, products, principal, wid, approval_id, running) -> bool:
    """Whether the questions of this build are ready for its self-test. The first call starts the work (`running`: {approval id: its task},
    on this process); a request to the writer outlives the pass that asked, so a later pass finds it done."""
    task = running.get(approval_id)
    if task is None:
        task = running[approval_id] = asyncio.create_task(_renew(kernel, products, principal, wid, approval_id), name='renew-set')
        await asyncio.wait({task}, timeout=PASS_WAIT_S)
    return task.done()


async def _renew(kernel, products, principal, wid, approval_id) -> None:
    try:
        writer = getattr(getattr(kernel.runtime, '_evaluation_scan', None), 'client_requests', None)
        cases = [] if writer is None else await _written(writer, principal, wid)
        await _publish(kernel, principal, wid, approval_id, cases)
    except Exception as error:   # noqa: BLE001 - the self-test starts with the questions there are
        log.warning('test questions of approval %s not renewed (%s)', approval_id, type(error).__name__)


async def _written(writer, principal, wid) -> list[dict]:
    """The writer's cases of the client's words, asked now for this build if there is anything new to read; those there are when it fails."""
    from agentogami.hosts.quality_client_requests import WRITER_TIMEOUT_S, STAGING_MARGIN_S
    try:
        await writer.ensure(principal, wid, within=WRITER_TIMEOUT_S + STAGING_MARGIN_S)
    except Exception as error:   # noqa: BLE001 - the recorded cases still count
        log.warning('client-request writer not run before a self-test (%s)', type(error).__name__)
    return (await writer.recorded(principal, wid))[0]


async def _publish(kernel, principal, wid, approval_id, cases) -> None:
    from agentogami.capabilities.quality.build_carry import renew_set
    from agentogami.hosts.autopilot import BUILD_TOOL
    from agentogami.hosts.build_retire import quality_scope
    from agentogami.hosts.build_task import current_set_pin
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state.repositories import in_scope
    scope, ops = quality_scope(principal, wid), tables.operations
    async with kernel.host.units(scope_of(principal)) as uow:
        current = await current_set_pin(uow.session, scope)
        op_id = (await uow.session.execute(select(ops.c.op_id).where(*in_scope(ops, uow.scope), ops.c.tool == BUILD_TOOL,
            ops.c.status == 'succeeded', ops.c.grant_id.is_(None), ops.c.approval_id == approval_id))).scalar_one_or_none()
        if current is None or op_id is None:
            return
        made = await renew_set(uow.session, scope, current.version_id, cases, approval_id=approval_id, op_id=op_id)
        if made is None:
            return
        pin = await current_set_pin(uow.session, scope)
        if pin is None or (pin.version_id, pin.sha256) != made:
            raise RuntimeError('the renewed set is not the current one')   # rolled back: the earlier set is carried
