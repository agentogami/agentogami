"""Private host resume port; dispatch and runtime remain independent siblings.

The worker binds this and runtime's child-join port to the SAME slot owner.
No scheduling state, public tool context, or policy authority lives here.
"""
from contextlib import contextmanager
from contextvars import ContextVar

_resume = ContextVar("private_execution_slot_resume", default=None)


@contextmanager
def execution_slot(resume):
    token = _resume.set(resume)
    try:
        yield
    finally:
        _resume.reset(token)


async def resume_execution(deps):
    resume = _resume.get()
    if resume is not None:
        await resume(deps)
