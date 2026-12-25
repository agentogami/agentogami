"""The scanner (work item 02.41; runtime-hosts.md section 4 "Transitions" and "Process model", section 5 row
02.41; design section 7.1 L580-582, section 8.5 L866-877; I9).

A `Scanner` passes over the runs of one deployment every `every_s` seconds, on the host's one event loop. Each
pass, in this order (design section 8.5: `recover`, then `dispatch.reconcile_admitted`, then the result):

1. **Recover.** For each run whose lease ran out (`Runtime.expired_leases`), `Runtime.recover`: the run ends
   `interrupted`, or `cancelled` when a cancel was asked for, at generation + 1, so its old worker is fenced. Two
   scanners are safe: `recover` is a compare-and-set, and the second finds nothing to do (02.35).
2. **Reconcile.** Recoveries and durably rediscovered stopped runs with pending operations use dispatch's
   `OperationRecovery.reconcile_admitted` (03.17). Runtime fences cancelled pending generations and finalizes
   the exact recovered generation from durable outcomes; cancellation and successor ownership are preserved.
3. **Deadlines.** `Runtime.sweep_deadlines`: interrupted and waiting-approval runs past their deadline end
   `limit_reached`, preserving an earlier durable stop, only once no operation remains unresolved.
4. **Approvals.** Expire pending approvals and rediscover resolved waiting batches, including a batch whose
   expiry committed before its process died. Deadline closure precedes this wake-up pass.
5. **Task, schedule and evaluation starts.** The task starter's durable rediscovery, then (W11b, H2-09) the tick of
   the trigger scheduler a `trg` deployment's host built (`TriggerScheduler.tick`, 04.81: idempotent per occurrence,
   so two hosts or a repeated pass start one run per occurrence), then (98-W) the evaluation hook of a quality-enabled
   internal kernel, which launches one driver per admitted evaluation job. A stopping scanner starts none of them.

A pass that fails (the store went away) is one WARNING, and the scanner tries again at its next pass; a run that
fails to recover is one WARNING, and the pass goes on with the next. A run whose reconciliation is refused
`IncompatibleContract` (rows written by a release whose stored contract this one cannot read) is given up for the
process instead: one WARNING with the reason, kept in `given_up`, and no later pass tries it again, since nothing this
process does changes its rows or this release. Nothing of it is written; a compatible release reconciles it. The first pass runs at `start`, and `stop`
runs one last pass, after the worker's stop has given back its leases (the host stops the worker first), so a
graceful stop leaves its runs `interrupted` before the process exits.

The scanner writes nothing itself: the writes are runtime's (the single writer of `runs`, design section 8.1).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass

from agentogami.contracts import IncompatibleContract, RunStatus
from agentogami.hosts.settings import HostSettings
from agentogami.kernel.runtime import Runtime

logger = logging.getLogger(__name__)

# An operation of unknown outcome stays so until a person resolves it, and every pass finds it again (the full-stack run:
# one WARNING every 5.5 s for hours). It is a fact to tell once, and again when it changes or as a reminder.
UNKNOWN_REMINDER_S = 3600.0

Reconcile = Callable[[str], Awaitable[tuple[str, ...]]]
"""dispatch's `OperationReconciler.reconcile_admitted(run_id)`: the run's operations still `unknown` afterwards."""


async def no_operations(run_id: str) -> tuple[str, ...]:
    """No-operation harness default; production always injects OperationRecovery."""
    return ()


@dataclass(frozen=True)
class ScanPass:
    """What one pass did: the leases it recovered, with their immediate recovery status, and the runs the deadline
    sweep ended."""

    recovered: tuple[tuple[str, RunStatus], ...]
    limited: tuple[str, ...]


# Pattern from hermes-agent@0a374d167 hermes_cli/kanban_db_dispatch.py:_run_reclaim_phase (L2183-2206: each tick
# first releases the stale claims, `release_stale_claims`, then reconciles the orphans, then enforces the runtime
# limits, `enforce_max_runtime`) and :run_daemon (L2979-3030: the tick in its own `try`, "Don't let any single tick
# kill the daemon", then `stop_event.wait(timeout=interval)`), with changes: an asyncio task on the host's loop; the
# claims are released by `Runtime.recover`, the orphans are dispatch's admitted operations (the `reconcile` port),
# and the limit is the run's deadline, swept for `interrupted` runs only (a running run's is its worker's).
class Scanner:
    """Recovers `runtime`'s runs whose lease ran out, reconciles them, and ends the interrupted ones past their
    deadline, every `every_s` seconds (`HostSettings.scan_every_s`); see the module docstring."""

    def __init__(
        self, runtime: Runtime, *, every_s: float = HostSettings.scan_every_s, reconcile: Reconcile = no_operations
    ) -> None:
        self._runtime = runtime
        self._every_s = every_s
        self._reconcile = reconcile
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._unknown_told: dict[str, tuple[tuple[str, ...], float]] = {}  # run -> (the operations told, when)
        self._given_up: dict[str, str] = {}  # run -> why this process does not reconcile it (told once)

    def start(self) -> None:
        """Start passing on the running loop; the first pass is now."""
        if self._task is not None:
            raise RuntimeError("the scanner was already started")
        self._task = asyncio.get_running_loop().create_task(self._loop())
        logger.info("scanner started: a pass every %ss", self._every_s)

    @property
    def alive(self) -> bool:
        """True while the pass loop is running (started, not ended): the host's health check reads it."""
        return self._task is not None and not self._task.done()

    @property
    def given_up(self) -> dict[str, str]:
        """The runs this process no longer tries to reconcile, each with its reason (a copy)."""
        return dict(self._given_up)

    async def stop(self) -> None:
        """Stop passing, then run one last pass: it recovers the runs whose leases the worker just gave back."""
        self._stopping.set()
        if self._task is not None:
            await self._task
        await self._pass()

    async def scan_once(self) -> ScanPass:
        """One pass: recover, reconcile, then the deadline sweep. Raises what `expired_leases` or
        `sweep_deadlines` raise; a run that fails to recover or reconcile is logged and skipped."""
        recovered: list[tuple[str, RunStatus]] = []
        for run_id in await self._runtime.expired_leases():
            try:
                status = await self._runtime.recover(run_id)
            except Exception as error:  # noqa: BLE001 - one run's failure does not stop the pass
                logger.warning("scanner: run %s was not recovered: %s", run_id, type(error).__name__)
                continue
            if status is None:  # another scanner recovered it first
                continue
            recovered.append((run_id, status))
            logger.info("scanner: run %s recovered as %s", run_id, status.value)
        # RF-18b (review round 1, I1): the brain host's abandoned trials of unbuilt drafts are ended here (spec-free, nothing composed)
        # and their worlds closed, before reconciliation, so a try_draft operation's lookup then finds its trial ended.
        trials = getattr(self._runtime, "_trial_sweep", None)
        if trials is not None:
            try:
                await trials.sweep()
            except Exception as error:  # noqa: BLE001 - a failed sweep does not stop the pass
                logger.warning("scanner: trials not swept: %s", type(error).__name__)
        # Durable rediscovery includes a prior pass that died after recover or
        # outcome COMMIT. Keep newly recovered L1 runs too (no operation rows).
        candidates = dict.fromkeys([run_id for run_id, _ in recovered])
        candidates.update(dict.fromkeys(await self._runtime.reconciliation_candidates()))
        still_unknown: set[str] = set()
        for run_id in candidates:
            if run_id in self._given_up:
                continue
            try:
                fence = await self._runtime.prepare_reconciliation(run_id)
                if fence is None:
                    continue
                unknown = await self._reconcile(run_id)
                await self._runtime.finish_reconciliation(fence)
            except IncompatibleContract:
                # The stored rows and this release stay as they are for the life of the process, so no later pass can do
                # better: told once and left as it is (the stored data is never quoted)
                self._given_up[run_id] = "it was written by a release whose stored contract this release cannot read"
                logger.warning("scanner: run %s is left as it is and not reconciled: %s; a compatible release reconciles it",
                               run_id, self._given_up[run_id])
                continue
            except Exception as error:  # noqa: BLE001 - as above
                logger.warning("scanner: run %s was not reconciled: %s", run_id, type(error).__name__)
                continue
            if unknown:
                still_unknown.add(run_id)
                self._tell_unknown(run_id, tuple(unknown))
        for run_id in set(self._unknown_told) - still_unknown:
            del self._unknown_told[run_id]   # resolved, or no longer a candidate: a later one is news again
        for run_id in set(self._given_up) - set(candidates):
            del self._given_up[run_id]   # no longer a candidate (resolved by a person): should it come back, it is tried once more
        limited = await self._runtime.sweep_deadlines()
        await self._runtime.sweep_approvals()
        await self._runtime._sweep_child_trees()
        await self._runtime._sweep_child_allocations()
        starter = getattr(self._runtime, "_task_starts", None)
        if starter is not None and not self._stopping.is_set():
            await starter.scan()
        triggers = getattr(self._runtime, "_trigger_starts", None)
        if triggers is not None and not self._stopping.is_set():
            try:
                # Each schedule's failure is isolated inside; this guards its listing query. A stop ends it between schedules.
                await triggers.tick(stopping=self._stopping.is_set)
            except Exception as error:  # noqa: BLE001 - a failed tick does not stop the pass
                logger.warning("scanner: scheduled occurrences not started: %s", type(error).__name__)
        # 98-W: a quality-enabled internal source kernel's evaluation hook (quality_scan.py); it only
        # launches drives of admitted evaluation jobs and writes nothing itself.
        evaluations = getattr(self._runtime, "_evaluation_scan", None)
        if evaluations is not None and not self._stopping.is_set():
            await evaluations.scan()
            try:
                # RF-21: the autopilot window's wakes (each finished window self-test wakes its designer once)
                await evaluations.wake_designers()
            except Exception as error:  # noqa: BLE001 - a failed wake pass does not stop the pass; the marks stay
                logger.warning("scanner: autopilot wakes not started: %s", type(error).__name__)
            try:
                # The designer goes on testing and improving a version once it is built (one platform turn per build)
                await evaluations.continue_designers()
            except Exception as error:  # noqa: BLE001 - a failed pass does not stop the pass; the next one decides again
                logger.warning("scanner: designer continuations not started: %s", type(error).__name__)
            try:
                # The self-test a build card promised, when the turn that built ended without starting it
                await evaluations.start_promised_tests()
            except Exception as error:  # noqa: BLE001 - a failed pass does not stop the pass; the next one decides again
                logger.warning("scanner: promised self-tests not started: %s", type(error).__name__)
            try:
                # A live agent's new raised or flagged answers wake its designer (at most once a day per agent)
                await evaluations.wake_on_feedback()
            except Exception as error:  # noqa: BLE001 - a failed pass does not stop the pass; the next one decides again
                logger.warning("scanner: designer wakes on feedback not started: %s", type(error).__name__)
            try:
                # The weekly checks the clients switched on (each due week starts once, its refusals recorded in words)
                await evaluations.weekly_checks()
            except Exception as error:  # noqa: BLE001 - a failed weekly pass does not stop the pass
                logger.warning("scanner: weekly checks not started: %s", type(error).__name__)
        for run_id in limited:
            logger.info("scanner: run %s passed its deadline: limit_reached", run_id)
        return ScanPass(recovered=tuple(recovered), limited=tuple(limited))

    def _tell_unknown(self, run_id: str, unknown: tuple[str, ...]) -> None:
        """One WARNING when a run first has operations of unknown outcome, when the operations change, and every
        `UNKNOWN_REMINDER_S` while they stay; the passes in between say nothing above DEBUG."""
        now = time.monotonic()
        told = self._unknown_told.get(run_id)
        if told is None or told[0] != unknown or now - told[1] >= UNKNOWN_REMINDER_S:
            self._unknown_told[run_id] = (unknown, now)
            logger.warning("scanner: run %s has %d operation(s) of unknown outcome", run_id, len(unknown))
        else:
            logger.debug("scanner: run %s still has %d operation(s) of unknown outcome", run_id, len(unknown))

    async def _pass(self) -> None:
        try:
            await self.scan_once()
        except Exception as error:  # noqa: BLE001 - don't let any single pass kill the scanner
            logger.warning("scanner: scan failed: %s", type(error).__name__)

    async def _loop(self) -> None:
        while not self._stopping.is_set():
            await self._pass()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=self._every_s)
