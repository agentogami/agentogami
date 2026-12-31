"""The worker (work item 02.41; runtime-hosts.md section 4 "Process model" and "Worker side", section 5 row
02.41; design section 7.1 "Claim" L555 and "Lease" L561; I9).

A `Worker` runs the runs of one deployment on the host's one event loop (rule 1: runs are tasks):

- **Claims.** Every `claim_every_s` seconds its claim loop asks runtime for its free runnable slots
  only (`n` = `claim_limit` minus the occupied slot tokens: a live cap, not a per-pass batch), and starts
  one task per lease, which runs `Runtime.execute`. A claim that fails (the store went away) is one WARNING, and
  the loop tries again at its next pass.
- **Wake-up.** A run saved in this process, or asked to go on, wakes the claim loop once its commit has landed
  (`kernel/events/wake.py`), so it does not wait for the next look. That only shortens the wait: the run is still taken
  by the claim, and the next look finds what another process committed.
- **Joined children.** A private sequential delegate serializes its entire SDK mixed-tool batch and lends
  its existing slot only to the targeted child. Waiting parent leases remain tracked and renewed; retained
  chains are bounded by admitted depth and concurrency. The token returns before any following parent tool
  or model work, including timeout/retry paths. Ordinary tool-only batches retain their existing scheduling.
  This cap belongs to this worker. An already-held remote child is only observed; cross-worker recovery
  does not promise one distributed slot per family. Each worker keeps its own held leases and slot cap.
- **Leases.** Each run's task keeps its lease with a `LeaseKeeper` (renewal every `renew_every_s`). A renewal that
  fails (a lost fence: the lease ran out, or the scanner recovered the run) cancels that run's task only; the
  worker goes on. The run is then the scanner's: `recover` interrupts it once its lease has run out.
- **Stop** (`stop`): the claim loop ends; the runs in flight get `drain_s` seconds to finish; then each run still
  going is given back (`Runtime.release`: its lease runs out now) and its task is cancelled. The scanner's next
  `recover` interrupts it at once. A worker that crashes gives nothing back: its leases run out on their own and
  the scanner recovers them then. Both leave an `interrupted` run that `resume` continues (deploys
  interrupt runs; resume is explicit).

The worker writes nothing itself: the writes are runtime's (the single writer of `runs`, design section 8.1).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
from contextvars import Context

from pydantic_ai.exceptions import UnexpectedModelBehavior

from agentogami.hosts.settings import CLAIM_EVERY_S, CLAIM_LIMIT, HostSettings
from agentogami.kernel.compose.engine import OUTPUT_TOOL_NAMES
from agentogami.kernel.events import wake
from agentogami.kernel.events.redact import redact_text, sanitize_untrusted_text
from agentogami.kernel.runtime import LeaseKeeper, Runtime, RunLease
from agentogami.kernel.runtime.lease import RENEW_EVERY_S

logger = logging.getLogger(__name__)


# Owner bug 2026-11-04: the sentences of `UnexpectedModelBehavior` (and its subclasses) that are logged, each matched whole:
# the SDK's fixed sentences at the pinned pydantic-ai-slim 1.107.7 and the gateway's own (`kernel/gateway/model.py`
# `_after_a_cut_off`, `_content_filtered`). Any other sentence of the class can carry model output, tool arguments or a
# provider's validation input (`_parts_manager.py` L180/254/347, `messages.py` L2682/2687, `models/openai.py` L1078,
# `models/google.py` L1800), which redaction does not mask, so only its class is logged.
_TOKEN_TAIL = (r" Increase the `max_tokens` model setting, or simplify the prompt to result in a shorter response that will fit "
               r"within the limit\.")
_SDK_SENTENCES = re.compile("|".join((
    r"Exceeded maximum output retries \(\d{1,6}\)",                                   # _agent_graph.py L178, L1601, L1643
    r"Tool '(?P<tool>[\w.-]{1,64})' exceeded max retries count of \d{1,6}",           # tool_manager.py L181
    r"Streamed response ended without content or tool calls",                         # models/*.py
    r"Content filter triggered\.(?: (?:Finish|Block) reason: '[A-Za-z_]{1,32}')?",    # _agent_graph.py L1121-1130; gateway
    r"Output validation failed during streaming, and retries are not supported in `run_stream\(\)`",  # result.py L304
    r"Model token limit \((?:\d{1,9}|provider default)\) exceeded before any response was generated\." + _TOKEN_TAIL,
    r"Model token limit \((?:\d{1,9}|provider default)\) exceeded while generating a tool call, resulting in incomplete "
    r"arguments\." + _TOKEN_TAIL,                                                     # _agent_graph.py L158
    r"'[\w./:-]{1,128}' stopped at its output limit inside a tool call \d{1,3} times, the last at \d{1,9} tokens: none of "
    r"its calls runs",                                                                 # gateway/model.py L693
    r"'[\w./:-]{1,128}' stopped at its output limit inside a tool call at \d{1,9} tokens, which cannot grow \(the model's "
    r"max_output, or its window\): none of its calls runs",                           # gateway/model.py L698
)), re.ASCII)  # R2-2: `\w` alone matches any language's letters


def _tool_said(tool: str) -> str:
    """R2-2: a tool's name as the line gives it. The worker cannot see the run's offered tools, and the model chooses the
    name of an unknown tool (tool_manager.py `_check_max_retries` with `tool is None`), which can be any identifier-shaped
    words: only compose's own output tools (`OUTPUT_TOOL_NAMES`) are named, every other name is `<tool>`."""
    return tool if tool in OUTPUT_TOOL_NAMES else "<tool>"


def _said(error: BaseException) -> str:
    """The class always; the message too when the error is the kernel's own (a guard's fixed sentence), sanitized,
    redacted and bounded: any other error's text may hold connector or customer data (as dispatch's `_describe`).

    Owner bug 2026-11-04: an `UnexpectedModelBehavior` (or a subclass) adds its `message` only when the whole message is one
    of `_SDK_SENTENCES` ("Exceeded maximum output retries (3)", "Tool 'x' exceeded max retries count of 1", ...), never its
    `body` (the provider's response); any other message is foreign text and logs the class alone. The retry that spent the
    budget is named by its class, and its tool by `_tool_said` (compose's output tools by name, any other as `<tool>`), never
    by its content (a validation error repeats the model's arguments)."""
    name = type(error).__name__
    if isinstance(error, UnexpectedModelBehavior):
        matched = _SDK_SENTENCES.fullmatch(error.message) if isinstance(error.message, str) else None
        if matched is None:
            return name
        said = error.message
        if matched.group("tool") is not None:
            start, end = matched.span("tool")
            said = said[:start] + _tool_said(matched.group("tool")) + said[end:]
        cause = error.__cause__
        if cause is not None:
            tool = getattr(getattr(cause, "tool_retry", None), "tool_name", None)
            said += f" (after {type(cause).__name__}{f' for {_tool_said(tool)}' if isinstance(tool, str) else ''})"
        return f"{name}: {redact_text(said)}"  # a tool or model name of plain characters can still be secret-shaped
    if not type(error).__module__.startswith("agentogami."):
        return name
    return f"{name}: {redact_text(sanitize_untrusted_text(str(error)))[:300]}"


# NET-NEW (docs/REFERENCE-PARAMETERS.md): the innermost frames of one error the worker's location line names, and how many
# chained causes it follows; enough to find the raising call, bounded so one line stays readable.
WHERE_FRAMES, WHERE_CAUSES = 12, 2


def _where(error: BaseException) -> str:
    """Self-test bug 2026-12-02: where a run task's error was raised, as `<class>[: sentence] raised at <frames>`, then each
    chained cause the same way. A frame is its file (from the package down), line and function, never a local value or its
    source text. A builtin error's sentence is added only when the kernel's own code raised it with a `raise` statement (the
    innermost frame is an `agentogami.` module and its line is a `raise`: a fixed sentence there), sanitized, redacted and bounded
    as `_said` does. A builtin call's error in kernel code (`int(text)` repeats the text), a generated client module
    (`agentogami_tool_*`) or a library keeps its text out: it may hold connector or customer data."""
    import linecache
    import traceback
    parts, seen = [], 0
    current: BaseException | None = error
    while current is not None and seen <= WHERE_CAUSES:
        frames = traceback.extract_tb(current.__traceback__)[-WHERE_FRAMES:]
        said = _said(current)
        tb = current.__traceback__
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        module = '' if tb is None else str(tb.tb_frame.f_globals.get('__name__', ''))
        raised = tb is not None and linecache.getline(tb.tb_frame.f_code.co_filename, tb.tb_lineno).lstrip().startswith('raise ')
        if ':' not in said and module.startswith('agentogami.') and raised and str(current):
            said = f"{said}: {redact_text(sanitize_untrusted_text(str(current)))[:300]}"
        where = ' < '.join(f"{_short(frame.filename)}:{frame.lineno} in {frame.name}" for frame in reversed(frames))
        parts.append(f"{said} raised at {where or '<no frames>'}")
        current, seen = current.__cause__ or (None if current.__suppress_context__ else current.__context__), seen + 1
    return '; after '.join(parts)


def _short(path: str) -> str:
    """A frame's file from its package folder down (`agentogami/hosts/worker.py`, `pydantic_ai/_agent_graph.py`)."""
    for marker in ('/site-packages/', '/dist-packages/'):
        if marker in path:
            return path.rsplit(marker, 1)[1]
    at = max(path.rfind(marker) for marker in ('/agentogami/', '/clients/', '/tests/'))
    return path[at + 1:] if at >= 0 else path.rsplit('/', 1)[-1]


# OBSERVED (acme): reference-app backend/app/services/chat_service.py:_SHUTDOWN_WRAP_UP_SECONDS (L96): how long
# the runs cut short at shutdown get to end once cancelled.
WRAP_UP_S = 15.0


# Ported from hermes-agent@0a374d167 hermes_cli/kanban_db.py:_claimer_id (L1092-1099), verbatim but for the name.
def default_worker_id() -> str:
    """Return a ``host:pid`` string that identifies this claimer."""
    try:
        host = socket.gethostname() or "unknown"
    except Exception:
        host = "unknown"
    return f"{host}:{os.getpid()}"


# Pattern from hermes-agent@0a374d167 hermes_cli/kanban_db_dispatch.py:run_daemon (L2979-3030: a loop until the
# stop event is set, each tick in its own `try` ("Don't let any single tick kill the daemon"), then
# `stop_event.wait(timeout=interval)`) and :_tick_spawn_budget (L2208: "a live per-board concurrency cap (running +
# this tick's spawns), not a per-tick budget")
# (`_background_runs` L93: strong references to the run tasks, removed on completion; `drain_background_runs`
# L102-118: wait up to the grace, cancel the rest, wait `_SHUTDOWN_WRAP_UP_SECONDS`). Changes: runs are tasks on the
# host's loop, not spawned processes; the lease is renewed by a `LeaseKeeper` per run, whose loss cancels that run;
# and the stop gives back each lease it could not finish before it cancels the task, so the scanner interrupts the
# run at once (a stop and a crash share one path).
class Worker:
    """Claims and runs the runs of `runtime`'s deployment, as `worker_id` (`host:pid` by default). `start` and
    `stop` are called on the host's loop; see the module docstring."""

    def __init__(
        self,
        runtime: Runtime,
        *,
        worker_id: str | None = None,
        claim_limit: int = CLAIM_LIMIT,
        claim_every_s: float = CLAIM_EVERY_S,
        renew_every_s: float = RENEW_EVERY_S,
        drain_s: float = HostSettings.drain_s,
    ) -> None:
        if claim_limit < 1:
            raise ValueError(f"claim_limit must be at least 1, not {claim_limit}")
        if claim_every_s <= 0:  # the claim loop would spin with no wait between passes
            raise ValueError(f"claim_every_s must be above 0, not {claim_every_s}")
        self._runtime = runtime
        self.worker_id = default_worker_id() if worker_id is None else worker_id
        self._claim_limit = claim_limit
        self._claim_every_s = claim_every_s
        self._renew_every_s = renew_every_s
        self._drain_s = drain_s
        self._stopping = asyncio.Event()
        self._claiming: asyncio.Task[None] | None = None
        self._runs: dict[asyncio.Task[None], RunLease] = {}
        # A sequential delegate lends one existing runnable slot to its child.
        # Waiting leases stay in _runs and keep renewing. Only targeted children
        # borrow; an ordinary root never consumes a donated permit. Each chain
        # is bounded by the admitted depth/concurrency, without an activity tracker.
        self._slot_owners: dict[object, tuple] = {}
        self._slot_chains: dict[object, list[tuple]] = {}
        self._slots: dict[tuple, object] = {}
        self._waiting: dict[tuple, object] = {}
        self._scheduling = asyncio.Lock()
        self._slot_changed = asyncio.Event()

    @property
    def running(self) -> frozenset[str]:
        """The runs whose task is still going."""
        return frozenset(lease.run_id for lease in self._runs.values())

    @property
    def alive(self) -> bool:
        """True while the claim loop is running (started, not ended): the host's health check reads it."""
        return self._claiming is not None and not self._claiming.done()

    def start(self) -> None:
        """Start the claim loop on the running loop."""
        if self._claiming is not None:
            raise RuntimeError(f"worker {self.worker_id} was already started")
        self._claiming = asyncio.get_running_loop().create_task(self._claim_loop())
        logger.info("worker %s started: up to %s runs at once", self.worker_id, self._claim_limit)

    async def stop(self) -> None:
        """Stop claiming, let the runs in flight finish for up to `drain_s` seconds, then give back the lease of
        each run still going (`Runtime.release`) and cancel its task, waiting up to `WRAP_UP_S` for it to end.

        A lease is given back before its task is cancelled, so whatever the task would still write is refused by
        the fence (the lease has run out). A lease that cannot be given back (the store went away) is logged: it
        runs out on its own, as a crashed worker's does."""
        self._stopping.set()
        wake.notify([wake.CLAIMABLE])  # the claim loop waits for this, not for its next look
        if self._claiming is not None:
            await self._claiming
        runs = {task for task in self._runs if not task.done()}
        if not runs:
            return
        logger.info("worker %s stopping: waiting up to %ss for %d run(s)", self.worker_id, self._drain_s, len(runs))
        _done, pending = await asyncio.wait(runs, timeout=max(0.0, self._drain_s))
        if not pending:
            return
        logger.warning("worker %s stopping: interrupting %d run(s)", self.worker_id, len(pending))
        for task in pending:
            lease = self._runs.get(task)
            if lease is not None:
                await self._release(lease)
            task.cancel()
        _done, left = await asyncio.wait(pending, timeout=WRAP_UP_S)
        if left:
            logger.warning("worker %s stopped with %d run task(s) still ending", self.worker_id, len(left))

    async def _release(self, lease: RunLease) -> None:
        try:
            released = await self._runtime.release(lease)
        except Exception as error:  # noqa: BLE001 - the lease runs out on its own, as a crashed worker's
            logger.warning(
                "run %s: its lease was not given back (%s); it runs out on its own", lease.run_id,
                type(error).__name__,
            )
            return
        if not released:
            logger.info("run %s: its lease at generation %s was already lost", lease.run_id, lease.generation)

    async def _claim_loop(self) -> None:
        saved = wake.subscribe(wake.CLAIMABLE)
        try:
            while not self._stopping.is_set():
                saved.clear()  # before the look: a run committed after it wakes the wait below
                async with self._scheduling:
                    free = self._claim_limit - len(self._slot_owners)
                    if free > 0:
                        try:
                            leases = await self._runtime._claim_for_worker(self.worker_id, free)
                        except Exception as error:  # noqa: BLE001 - don't let any single claim kill the worker
                            logger.warning("worker %s: claim failed: %s", self.worker_id, type(error).__name__)
                        else:
                            for lease in leases:
                                self._launch(lease)
                await saved.wait(self._claim_every_s)
        finally:
            wake.unsubscribe(saved)

    def _launch(self, lease: RunLease, *, slot=None) -> None:
        slot = object() if slot is None else slot
        key = (lease.run_id, lease.generation, lease.segment_id)
        self._slots[key] = slot
        self._slot_chains.setdefault(slot, []).append(key)
        self._slot_owners[slot] = key
        # A child is a new governed run, not a nested call in its parent's tool
        # body. Never inherit redeemed dispatch/namespace authority (or SDK run
        # context). Explicit lease identity enters execute; _run binds host ports.
        task = Context().run(asyncio.get_running_loop().create_task, self._run(lease))
        self._runs[task] = lease
        task.add_done_callback(self._ended)

    async def _run(self, lease: RunLease) -> None:
        """The run's task: `execute`, with its lease kept; a lost lease cancels this task only."""
        task = asyncio.current_task()
        assert task is not None

        def lost(reason: str) -> None:
            task.cancel()

        keeper = LeaseKeeper(self._runtime, lease, lost, renew_every=self._renew_every_s)
        keeper.start()
        try:
            from agentogami.kernel.runtime.children import child_execution
            from agentogami.kernel.dispatch.child_execution import execution_slot
            bind = getattr(self._runtime, "_segment_binding", None)  # 05.53: a signed visitor's verified customer
            with child_execution(self._join_child), execution_slot(self._resume_slot):
                if bind is None:
                    await self._runtime.execute(lease)
                else:
                    async with bind(lease):
                        await self._runtime.execute(lease)
        finally:
            await keeper.stop()

    async def _join_child(self, deps, child_id, poll):
        """Only the private sequential delegate calls this exclusive boundary.

        The SDK serializes every sibling in a batch containing that Tool. A child
        uses normal claim/execute/keeper in a separate tracked task. Remote-held
        children are only observed. The parent owns its token again before any
        following tool, model, or frontier work can run. No DB unit spans a wait.
        """
        identity = deps.identity
        parent = (identity.run_id, identity.generation, identity.segment_id)
        if (parent not in self._slots or parent in self._waiting
                or self._slot_owners.get(self._slots.get(parent)) != parent):
            from agentogami.contracts import GuardViolation
            raise GuardViolation("child join has no exclusive worker slot")
        slot = self._slots[parent]
        marker = self._waiting[parent] = object()
        try:
            while True:
                result = await poll()
                if result is not None:
                    return result
                async with self._scheduling:
                    if not self._stopping.is_set() and self._slot_owners.get(slot) == parent:
                        child = await self._runtime._claim_child(self.worker_id, deps, child_id)
                        if child is not None:
                            if self._stopping.is_set() or parent not in self._slots:
                                await self._release(child)
                            else:
                                self._launch(child, slot=slot)
                await asyncio.sleep(.05)
        finally:
            # Includes failed/timed-out joins: no caught tool error may let the
            # parent run alongside the child. A stopped parent's task can leave
            # the chain; its still-running child retains the same occupied slot.
            await self._resume_slot(deps, marker=marker)

    async def _resume_slot(self, deps, *, marker=None):
        identity = deps.identity
        parent = (identity.run_id, identity.generation, identity.segment_id)
        marker = self._waiting.get(parent) if marker is None else marker
        if marker is None:
            return
        slot = self._slots.get(parent)
        while (parent in self._slots and self._waiting.get(parent) is marker
                and self._slot_owners.get(slot) != parent):
            self._slot_changed.clear()
            await self._slot_changed.wait()
        if self._waiting.get(parent) is marker:
            del self._waiting[parent]

    def _ended(self, task: asyncio.Task[None]) -> None:
        lease = self._runs.pop(task)
        key = (lease.run_id, lease.generation, lease.segment_id)
        slot = self._slots.pop(key)
        chain = self._slot_chains[slot]
        chain.remove(key)
        if chain:
            self._slot_owners[slot] = chain[-1]
        else:
            del self._slot_chains[slot]
            del self._slot_owners[slot]
        self._waiting.pop(key, None)
        self._slot_changed.set()
        if task.cancelled():
            logger.info("run %s: its task at generation %s was cancelled", lease.run_id, lease.generation)
            return
        error = task.exception()
        if error is not None:
            logger.warning(
                "run %s: its task at generation %s ended with %s", lease.run_id, lease.generation,
                _said(error),
            )
            logger.warning("run %s: %s", lease.run_id, _where(error))
