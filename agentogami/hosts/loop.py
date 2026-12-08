"""The host's event loop (work item 02.40; rules 1 and 5; runtime-hosts.md section 2 row ):
the loop the process runs on, the watchdog that warns when it stalls, and the stop signals.

One event loop per process. `run_host(main)` runs the host's main coroutine on it: a selector loop on
Windows (async psycopg refuses the Proactor loop that `asyncio.run` gives there), asyncio's default
elsewhere. It reuses `agentogami.kernel.state.event_loop.run_async`, which already holds that choice
ported from the same Hermes code, so there is one copy of it; it sets no process-wide policy (the
legacy sandbox starts asyncio subprocesses, which need the Proactor loop, and event_loop's docstring
says why the loop factory is passed per call).
"""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager, suppress
from typing import Any, TypeVar

from agentogami.kernel.state.event_loop import run_async

logger = logging.getLogger(__name__)

T = TypeVar("T")

# OBSERVED: the tick of hermes-agent@0a374d167 hermes_cli/web_server.py L1450 (`_hb_interval = 2.0`).
HEARTBEAT_INTERVAL_S = 2.0

# NET-NEW (docs/REFERENCE-PARAMETERS.md has no row for it): how often `wait_for_stop` looks up from its
# wait. Windows' selector loop sleeps inside `select()`, where Python cannot run a signal handler until
# it returns, so a Ctrl+Break would wait for the next timer, which with nothing scheduled is never. Half
# a second keeps the stop prompt and costs two idle wake-ups a second.
SIGNAL_POLL_S = 0.5

# The signals that ask a host to stop. SIGBREAK is the terminate signal of Windows (`CTRL_BREAK_EVENT`,
# the one a parent can send a child in a new process group); SIGINT is Ctrl+C. The names are looked up,
# since a platform lacks some of them (hermes-agent@0a374d167 gateway/host_rendezvous.py:cleanup_on_exit
# L603-606 does the same for "SIGTERM" and "SIGBREAK").
STOP_SIGNALS = ("SIGINT", "SIGTERM", "SIGBREAK")


# Ported from hermes-agent@0a374d167 hermes_cli/web_server.py:_windows_serve_loop_factory (L1461-1473),
# verbatim. `run_host` does not call it: it takes `run_async`'s choice, which is a selector loop whatever
# the config. `serve` (02.42) does not either: it drives uvicorn's `Server` on that loop (`hosts/__main__.py:
# _api`), so uvicorn never picks one. It stays for a caller that runs uvicorn's own runner, whose config
# would otherwise hand Windows the Proactor loop.
def _windows_serve_loop_factory(config):
    """Loop factory for serve on Windows: always a selector loop.

    uvicorn 0.41's ``asyncio_loop_factory`` returns ProactorEventLoop on
    win32, on which uvicorn's socket stack binds-but-never-accepts (READY
    prints, then WinError 10014 accept failures, exit 1, desktop
    ECONNREFUSED — #120164, regression of #50641). A factory that already
    yields selector loops (older uvicorn, explicit ``--loop``) passes through.
    """
    factory = config.get_loop_factory()
    if factory is None or factory is asyncio.ProactorEventLoop:  # type: ignore[attr-defined]
        return asyncio.SelectorEventLoop
    return factory


# Pattern from hermes-agent@0a374d167 hermes_cli/web_server.py:_run_serve (L1476-1517): run the serve
# coroutine on the loop the stack expects, and let Ctrl+C end in a clean return (L1512-1513,
# `except KeyboardInterrupt: return`), with changes: the loop comes from `run_async`, and there is no
# uvicorn runner, port-conflict handling or policy fallback.
def run_host(main: Coroutine[Any, Any, T]) -> T | None:
    """Run the host's main coroutine on its one event loop and return what it returns.

    Hosts and the CLI call this instead of ``asyncio.run``. A Ctrl+C that reaches the default handler
    (before the host installs its own, `stop_on_signals`) cancels the main coroutine, whose ``finally``
    blocks release what was built, and returns ``None``.
    """
    try:
        return run_async(main)
    except KeyboardInterrupt:
        return None


# Ported from hermes-agent@0a374d167 hermes_cli/web_server.py:_on_server_started (L1444-1458), with
# changes: a function the host calls instead of a block in Hermes's start-up; the threshold and the tick
# are arguments; the timer handle is kept so the watchdog can be cancelled (Hermes: "call_later (not a
# task) dies with the loop — nothing to cancel", but a host that stops while its loop lives on, as the
# tests' do, should leave no timer); and the message does not blame the GIL alone.
def start_loop_heartbeat(stall_warn_s: float, interval_s: float = HEARTBEAT_INTERVAL_S) -> Callable[[], None]:
    """Start the loop-stall watchdog on the running loop and return the function that cancels it.

    A ``call_later`` tick whose drift (how late it ran) equals any stall of the loop, so a dropped
    stream that a blocked loop caused is diagnosable from the log (Hermes CF-1). It logs a WARNING when
    the tick runs more than `stall_warn_s` late, then keeps ticking.
    """
    _hb_interval = interval_s
    _hb_stall_threshold = stall_warn_s
    _hb_loop = asyncio.get_running_loop()
    handle: asyncio.TimerHandle

    def _loop_heartbeat(expected: float) -> None:
        nonlocal handle
        now = _hb_loop.time()
        drift = now - expected
        if drift > _hb_stall_threshold:
            logger.warning("event loop stalled %.1fs (a blocking call or GIL pressure suspected)", drift)
        handle = _hb_loop.call_later(_hb_interval, _loop_heartbeat, now + _hb_interval)

    handle = _hb_loop.call_later(_hb_interval, _loop_heartbeat, _hb_loop.time() + _hb_interval)

    def stop() -> None:
        handle.cancel()

    return stop


# Pattern from hermes-agent@0a374d167 gateway/host_rendezvous.py:cleanup_on_exit (L598-610: the stop
# signals by name, each handler installed with `signal.signal` on the main thread only, a platform's
# refusal suppressed, the previous handler kept) and hermes_cli/web_server.py L1504-1506 (the server
# stops gracefully on a captured signal), with changes: the handler asks the loop to set an event, from
# which the host stops and releases, and the previous handlers are restored on exit.
@contextmanager
def stop_on_signals(stop: asyncio.Event) -> Iterator[None]:
    """While the block runs, SIGINT, SIGTERM and SIGBREAK (where the platform has them) set `stop`.

    Call it on the running loop, from the main thread; elsewhere no handler can be installed and the
    block just runs. Python runs a signal handler between two bytecodes of the main thread, so it only
    schedules the work on the loop (``call_soon_threadsafe``, which also wakes the loop): the logging
    and the event run there.
    """
    loop = asyncio.get_running_loop()

    def _stop(signum: int) -> None:
        logger.info("stopping: received %s", signal.Signals(signum).name)
        stop.set()

    def _handler(signum: int, frame: Any) -> None:
        loop.call_soon_threadsafe(_stop, signum)

    previous: dict[int, Any] = {}
    for name in STOP_SIGNALS:
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        with suppress(ValueError, OSError, RuntimeError):  # off the main thread, or the platform refuses
            previous[signum] = signal.signal(signum, _handler)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            with suppress(ValueError, OSError, RuntimeError):
                signal.signal(signum, handler if handler is not None else signal.SIG_DFL)


async def wait_for_stop(stop: asyncio.Event) -> None:
    """Return once `stop` is set, looking up every `SIGNAL_POLL_S` so a signal handler can run."""
    while not stop.is_set():
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), SIGNAL_POLL_S)
