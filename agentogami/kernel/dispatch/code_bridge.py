"""04.56 / design7.3,I3,I7: private live run_code/child dispatch attestation.

The run admission lock stays held by the outer completion. Only one exact child
borrows it, until its retained completion ends. No caller-provided run context,
model history, approval flag or token is accepted from the sandbox.
"""
import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from agentogami.contracts import GuardViolation

_OUTER = ContextVar('run_code_outer', default=None)
# The tools whose script may call tools back through dispatch: the brain's run_code (04.56) and a built agent's
# execute_code (S1 / hosts/code_sandbox.py: READ children only). and the brain's run_exam (p14), whose host
# (hosts/brain_exam.py) calls today's self-test tools as its children, each one planned from the brain's exam file. and the
# brain's load_agent (p14), whose host (hosts/folder_tests.py) runs test_scaffold as its child for each folder tool still waiting
# for a passing test, so the engine records the result from what ran, as for the brain's own test_scaffold call.
CODE_PARENTS = frozenset({'run_code', 'execute_code', 'run_exam', 'load_agent'})
_CHILD = ContextVar('run_code_child', default=None)


@dataclass
class _Execution:
    kernel: object
    ctx: object
    action: object
    active: bool = True
    child: object = None
    poll_task: object = None
    completions: set = field(default_factory=set)

    async def close(self):
        self.active = False
        await self.wait_children()

    async def wait_children(self):
        # A cancelled SDK waiter does not release the parent's admission lock
        # beneath a retained child's effect/outcome transaction.
        for task in tuple(self.completions):
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()


@contextmanager
def execution_call(kernel, ctx, action):
    outer = _Execution(kernel, ctx, action) if action.prepared.tool in CODE_PARENTS else None
    reset = _OUTER.set(outer)
    try:
        yield outer
    finally:
        _OUTER.reset(reset)


def current_execution():
    outer = _OUTER.get()
    if outer is None or not outer.active:
        raise GuardViolation('run_code lacks its live dispatch invocation')
    return outer


@dataclass
class _Child:
    outer: _Execution
    call_id: str
    tool: str
    verify: object
    decide: object
    allowed: bool
    reads: object = None
    entered: bool = False
    active: bool = True


@contextmanager
def child_call(outer, call_id, tool, verify, decide, *, allowed, reads=None):
    if (current_execution() is not outer or outer.child is not None
            or outer.poll_task is not asyncio.current_task()):
        raise GuardViolation('run_code child ownership changed')
    child = _Child(outer, call_id, tool, verify, decide, allowed, reads)
    outer.child = child
    reset = _CHILD.set(child)
    try:
        yield child
    finally:
        child.active = False
        outer.child = None
        _CHILD.reset(reset)


def child_for(run_id, call_id, tool=None):
    child = _CHILD.get()
    if (child is None or not child.active or child.outer.child is not child
            or child.outer.ctx.deps.identity.run_id != run_id or child.call_id != call_id
            or tool is not None and child.tool != tool):
        return None
    return child


def enter_child(ctx, call):
    child = child_for(ctx.deps.identity.run_id, call.tool_call_id, call.tool_name)
    if child is not None:
        if child.entered or not child.outer.active:
            raise GuardViolation('run_code child dispatch may enter only once')
        child.entered = True
    return child


def namespace_child(key):
    child = _CHILD.get()
    return (child is not None and child.active and child.entered
        and child.outer.child is child and key == (child.outer.ctx.run_id, child.call_id))


@asynccontextmanager
async def admission_lock(admission, deps, prepared):
    child = child_for(*prepared.call_key, prepared.tool)
    lock = admission.lock(deps.identity.run_id)
    if child is None:
        async with lock:
            yield
    else:
        if not child.entered or child.outer.kernel.admission is not admission or not lock.locked():
            raise GuardViolation('run_code child cannot borrow this admission lock')
        yield


def retain_child(ctx, call, task):
    child = child_for(ctx.deps.identity.run_id, call.tool_call_id, call.tool_name)
    if child is not None:
        child.outer.completions.add(task)


async def child_frontier(uow, principal, prepared, tool):
    child = child_for(*prepared.call_key, tool.name)
    if child is None:
        return None
    if not child.entered:
        raise GuardViolation('run_code child has not entered dispatch')
    await child.verify(uow, principal, prepared, tool)
    return child.outer.action.prepared.op_id


def child_parent(prepared):
    child = child_for(*prepared.call_key, prepared.tool)
    if child is None:
        return None
    if not child.entered or not child.outer.active:
        raise GuardViolation('run_code child has no live parent')
    return child.outer.action.prepared.op_id


async def workspace_reads(uow, run, task, path, row, content):
    child = _CHILD.get()
    if child is None:
        return None
    if (child_for(run.run_id, child.call_id, child.tool) is not child or not child.entered
            or not child.outer.active or child.reads is None
            or run.principal != child.outer.ctx.deps.identity.principal):
        raise GuardViolation('workspace RPC read lacks its live parent')
    return await child.reads(uow, run, task, path, row, content)
