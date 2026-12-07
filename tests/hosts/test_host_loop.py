"""T02.40, the loop half: one event loop per process, the Windows Selector loop and the stall watchdog
(work item 02.40; rules 1 and 5; runtime-hosts.md section 2 row and section 6 T02.40).

- `test_windows_uses_selector_loop` and its two Windows-only cases are ported from Hermes
  (hermes-agent@0a374d167 tests/hermes_cli/test_serve_windows_loop_factory.py). Hermes's file has two
  tests, `test_proactor_factory_is_overridden_to_selector` and `test_selector_factory_passes_through`;
  each calls `web_server._run_serve` with a fake config and a monkeypatched `uvicorn._compat.asyncio_run`
  and reads the `loop_factory` it was given. The uvicorn-specific half is not ported: our `run_host` takes
  no uvicorn config, and `serve` drives uvicorn's `Server` on the host's loop (02.42), so uvicorn never picks
  a loop. What is ported is what
  they prove: a Proactor config gets the selector factory, a selector config passes through
  (`_windows_serve_loop_factory`, called directly), and the loop the code really runs on is a selector
  loop. Both Hermes cases are Windows-only there as here (`pytest.mark.platforms("windows")`): the
  Proactor loop exists only on Windows.
- `test_loop_stall_watchdog_warns` ports no Hermes test (it has none for `_loop_heartbeat`); it follows
  the brief: a blocking call on the loop logs one WARNING, a healthy loop logs none.
- The stop-signal tests are ours: Hermes lets uvicorn's `capture_signals` do it (web_server.py L1504-1506),
  and our `serve` never calls it (the host's `stop_on_signals` handles the signals, 02.42).
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
import time

import pytest

from agentogami.hosts.loop import (
    _windows_serve_loop_factory,
    run_host,
    start_loop_heartbeat,
    stop_on_signals,
    wait_for_stop,
)

LOOP_LOGGER = "agentogami.hosts.loop"

WINDOWS_ONLY = pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows only, as in Hermes (platforms('windows')): asyncio.ProactorEventLoop exists only there",
)


class _ProactorConfig:
    def get_loop_factory(self):
        return asyncio.ProactorEventLoop


class _SelectorConfig:
    def get_loop_factory(self):
        return asyncio.SelectorEventLoop


class _NoFactoryConfig:
    def get_loop_factory(self):
        return None


def test_windows_uses_selector_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """rule 5: the host's loop is a selector loop (async psycopg refuses the Proactor loop), and
    `run_host` gets it without setting a process-wide policy. On Linux the default loop already is one."""

    def no_policy(policy: object) -> None:
        raise AssertionError("run_host must not set a process-wide event loop policy (rule 5)")

    monkeypatch.setattr(asyncio, "set_event_loop_policy", no_policy)
    monkeypatch.setattr(asyncio.events, "set_event_loop_policy", no_policy)

    async def running_loop() -> asyncio.AbstractEventLoop:
        return asyncio.get_running_loop()

    loop = run_host(running_loop())
    assert isinstance(loop, asyncio.SelectorEventLoop), f"the host must not run on {type(loop).__name__}"
    assert loop.is_closed()


@WINDOWS_ONLY
def test_proactor_config_gets_the_selector_loop_factory() -> None:
    """Hermes `test_proactor_factory_is_overridden_to_selector`, on the factory function itself."""
    for config in (_ProactorConfig(), _NoFactoryConfig()):
        factory = _windows_serve_loop_factory(config)
        loop = factory()
        try:
            assert isinstance(loop, asyncio.SelectorEventLoop), f"serve must not run on {type(loop).__name__}"
        finally:
            loop.close()


@WINDOWS_ONLY
def test_selector_config_factory_passes_through() -> None:
    """Hermes `test_selector_factory_passes_through`."""
    assert _windows_serve_loop_factory(_SelectorConfig()) is asyncio.SelectorEventLoop


def test_run_host_returns_cleanly_on_ctrl_c() -> None:
    """Hermes `_run_serve`: "Ctrl+C -> clean return" (web_server.py L1512-1513)."""

    async def interrupted() -> None:
        raise KeyboardInterrupt

    assert run_host(interrupted()) is None


def test_run_host_returns_what_the_coroutine_returns() -> None:
    async def answer() -> int:
        return 42

    assert run_host(answer()) == 42


def _stall_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOOP_LOGGER and r.levelno == logging.WARNING]


def test_loop_stall_watchdog_warns(caplog: pytest.LogCaptureFixture) -> None:
    """A healthy loop logs nothing; a blocking `time.sleep` on the loop for longer than the threshold logs
    exactly one WARNING (the timer runs late once, then the watchdog is back on time)."""

    async def scenario() -> tuple[int, int]:
        stop = start_loop_heartbeat(0.3, interval_s=0.02)
        try:
            await asyncio.sleep(0.3)  # healthy: the ticks keep their time
            healthy = len(_stall_warnings(caplog))
            time.sleep(0.8)  # a blocking call on the loop, longer than the 0.3 s threshold
            await asyncio.sleep(0.3)  # let the late tick fire, then a few on time
            return healthy, len(_stall_warnings(caplog))
        finally:
            stop()

    with caplog.at_level(logging.WARNING, logger=LOOP_LOGGER):
        healthy, stalled = run_host(scenario())
    assert healthy == 0, "a healthy loop must log no stall warning"
    assert stalled == 1, "one stall must log one WARNING"
    assert "stalled" in _stall_warnings(caplog)[0].getMessage()


def test_loop_stall_watchdog_stops_when_cancelled(caplog: pytest.LogCaptureFixture) -> None:
    """The watchdog is released with the host: after `stop()`, a stall warns nobody and no timer is left."""

    async def scenario() -> int:
        stop = start_loop_heartbeat(0.1, interval_s=0.02)
        await asyncio.sleep(0.1)
        stop()
        time.sleep(0.4)
        await asyncio.sleep(0.1)
        return len(_stall_warnings(caplog))

    with caplog.at_level(logging.WARNING, logger=LOOP_LOGGER):
        assert run_host(scenario()) == 0


STOP_SIGNALS = [name for name in ("SIGINT", "SIGTERM", "SIGBREAK") if hasattr(signal, name)]


@pytest.mark.parametrize("name", STOP_SIGNALS)
def test_a_stop_signal_sets_the_stop_event_and_the_handlers_come_back(name: str) -> None:
    """SIGINT and SIGTERM (and SIGBREAK, Windows' terminate signal that `CTRL_BREAK_EVENT` sends) ask the host
    to stop; leaving the block puts the previous handlers back (Hermes `host_rendezvous.cleanup_on_exit`
    saves the previous handler of each; here they are restored too)."""
    signums = [getattr(signal, n) for n in STOP_SIGNALS]

    async def scenario() -> None:
        stop = asyncio.Event()
        before = {n: signal.getsignal(n) for n in signums}
        with stop_on_signals(stop):
            assert all(signal.getsignal(n) is not before[n] for n in signums), "every stop signal is handled"
            assert not stop.is_set()
            signal.raise_signal(getattr(signal, name))
            await asyncio.wait_for(wait_for_stop(stop), 5)
        assert stop.is_set()
        assert {n: signal.getsignal(n) for n in signums} == before, "the previous handlers are put back"

    run_host(scenario())
