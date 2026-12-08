"""The event loop async psycopg accepts (rule 5), for every sync entry point that drives the
async state core: the migration CLI (`migrations/env.py`), a host's or CLI's one-shot job, and the
tests (`agentogami.testing.db` re-exports `run_async`). Server code never calls it: a host runs on its
own loop, which it starts with the same selector factory on Windows (02.40).

Moved here from `agentogami/testing/db.py` (work item 00.7) by work item 02.10, so the kernel does not
import the test fixture to get it.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Coroutine
from typing import Any, TypeVar

T = TypeVar("T")


# Ported from hermes-agent@0a374d167 hermes_cli/web_server.py:_windows_serve_loop_factory and
# _run_serve (L1461-1500), with changes. Hermes swaps the ProactorEventLoop for
# asyncio.SelectorEventLoop on win32 so uvicorn's sockets work; async psycopg needs the same, since
# it refuses the ProactorEventLoop with an InterfaceError (psycopg 3.3.6
# connection_async.py:AsyncConnection.connect L101-111). We pass the loop factory per call and never
# set a process-wide policy, as Hermes's fallback does: on Windows the legacy sandbox starts asyncio
# subprocesses, which need the ProactorEventLoop (rules 3 and 5).
def run_async(coro: Coroutine[Any, Any, T]) -> T:
    """``asyncio.run(coro)`` on a loop that async psycopg accepts: a fresh selector loop on Windows.

    Sync code drives async state code with this instead of ``asyncio.run``, which on Windows gives
    async psycopg the ProactorEventLoop it refuses. Each call gets a new loop, so engines made for it
    use no pool (rule 4; `make_engine(url, pooled=False)`).
    """
    if sys.platform != "win32":
        return asyncio.run(coro)
    if sys.version_info >= (3, 11):
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(coro)
    return _run_on_new_loop(asyncio.SelectorEventLoop(), coro)  # Python 3.10 has no asyncio.Runner


def _run_on_new_loop(loop: asyncio.AbstractEventLoop, coro: Coroutine[Any, Any, T]) -> T:
    """Run ``coro`` on ``loop`` and close it, ending as ``asyncio.run`` does (Python 3.10's branch).

    The tasks still pending are cancelled and awaited, so a ``finally`` that closes a connection
    runs instead of being dropped with "Task was destroyed but it is pending!"; then the async
    generators and the default executor are shut down, and the loop is closed.
    """
    try:
        return loop.run_until_complete(coro)
    finally:
        try:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            loop.close()
