"""Hold a client's policy lock EXCLUSIVE from a connection of its own while a tool's unit asks for it.

A publisher (`PolicyPublication.publish_revision`, `lock_exclusive` in a session end, a PR or a skill publication)
holding the lock makes every bounded reader (`kernel.state.advisory.bounded_xact_lock`) wait 's 2 s and then
refuse with the typed `LockBusy`. `contended(real, client_id)` wraps a lock-taking function (`current_revision`,
`lock_exclusive`) so that its first call meets a held lock; later calls run as they are.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from sqlalchemy import text

from agentogami.kernel.policy.revisions import lock_name
from agentogami.kernel.state.advisory import advisory_key

__all__ = ["contended", "policy_lock_free", "policy_lock_held"]


@asynccontextmanager
async def policy_lock_held(engine, client_id: str):
    """The client's policy lock, held EXCLUSIVE in an open transaction for the length of the `async with`."""
    async with engine.connect() as conn:
        await conn.begin()
        await conn.execute(text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"),
                           {"key": advisory_key(lock_name(client_id))})
        try:
            yield
        finally:
            await conn.rollback()


def contended(real, client_id: str, *, engine=None, after: int = 0, times: int = 1, seen: list | None = None):
    """`real` whose calls, after the first `after`, run `times` times while another connection holds the policy lock
    EXCLUSIVE. `engine` is the
    engine, a callable returning it, or None for the engine of the unit `real` gets first (`uow.session.bind`).
    Each contended call's exception (or None) goes to `seen`."""
    skip, left = [after], [times]

    async def wrapper(*args, **kwargs):
        if skip[0] > 0:
            skip[0] -= 1
            return await real(*args, **kwargs)
        if left[0] <= 0:
            return await real(*args, **kwargs)
        left[0] -= 1
        bound = args[0].session.bind if engine is None else engine() if callable(engine) else engine
        async with policy_lock_held(bound, client_id):
            try:
                result = await real(*args, **kwargs)
            except BaseException as error:
                if seen is not None:
                    seen.append(error)
                raise
            if seen is not None:
                seen.append(None)
            return result

    return wrapper


async def policy_lock_free(engine, client_id: str) -> bool:
    """Whether a publisher could take the client's policy lock EXCLUSIVE at once: no unit holds it, SHARED or EXCLUSIVE.
    A try-lock in a transaction of its own, rolled back at once; it never waits."""
    async with engine.connect() as conn:
        await conn.begin()
        free = (await conn.execute(text("SELECT pg_try_advisory_xact_lock(CAST(:key AS bigint))"),
                                   {"key": advisory_key(lock_name(client_id))})).scalar_one()
        await conn.rollback()
    return bool(free)
