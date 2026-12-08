"""05.17 / 04.68 trusted notes on the existing host and layer-7 ports.

Mode, actor, current authority and lease come from scoped persisted runtime
state, never model arguments. No default packaged brain activation here.

reference run 9, the rule both ways: a thread holding the workspace writer never waits for a DB lock without
a bound; a unit holding a DB lock never waits for the writer without a bound. The note write holds the writer while
`check()` runs `allowed()` on the loop, so that unit bounds every lock wait (`bound_lock_waits`) and the thread waits
for it at most `_CHECK_S`; a refusal either way is the retryable `WorkspaceBusy`, before any intent is written.
"""
import asyncio
import concurrent.futures
import logging
from dataclasses import dataclass

from agentogami.contracts import GuardViolation, PrincipalKind, RunFence, RunStatus
from brain.build_destination import BrainBuildDestination
from brain.note_destination import BrainNoteDestination, _BoundNotes
from brain.ext.workspace import WorkspaceBusy, WorkspaceError
from agentogami.hosts.services import HostBoundServices
from agentogami.kernel.dispatch.tool_context import _ClientDepsBinding, bind_client_deps
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.state.advisory import BUSY_WAIT_S, bound_lock_waits, busy

logger = logging.getLogger(__name__)

# How long a writer-holding thread waits for `allowed()`: its unit's two bounded lock waits (the run fence FOR UPDATE
# and the policy lock, each at most BUSY_WAIT_S) plus one more bound for its own statements.
_CHECK_S = 3 * BUSY_WAIT_S


def _refuse(identity):
    raise WorkspaceError("brain notes require a trusted host/run binding")


@dataclass(frozen=True)
class _NoteServices(_ClientDepsBinding, HostBoundServices):
    source: object = None

    def bind_host(self, units, *, authority, fence, clock, recovered_fence=None):
        source = self.source
        if isinstance(source, _ClientDepsBinding) and source._for_host is not None:
            source = source._for_host(units)

        async def allowed(identity, *, write=False, held=False):
            """`held`: the caller is a thread holding the workspace writer, so every lock wait of the unit is bounded
            (the module docstring)."""
            principal = identity.principal
            current = await authority.current(principal.client_id, principal.tenant_id, principal.subject_id)
            if (current is None or current.principal.kind is not PrincipalKind.USER
                    or any(getattr(current.principal, key) != getattr(principal, key)
                        for key in ("client_id", "tenant_id", "subject_id", "kind"))):
                raise GuardViolation("workspace notes require current owner authority")
            has_scope = "workspace.notes" in (principal.scopes & current.principal.scopes)
            if write and not has_scope:
                raise GuardViolation("workspace notes require current owner authority")
            async with units(scope_of(identity.principal)) as uow:
                if held:
                    await bound_lock_waits(uow.session)
                saved = await uow.runs.get(identity.run_id)
                check_fence = fence
                if write and saved.status in {RunStatus.INTERRUPTED, RunStatus.CANCELLED, RunStatus.NEEDS_RECONCILIATION}:
                    if recovered_fence is None:
                        raise GuardViolation("workspace notes need the recovered generation fence")
                    check_fence = recovered_fence
                run = await check_fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
                if (run.principal != principal or run.generation != identity.generation
                        or (run.session_id, run.root_run_id, run.parent_run_id) != (
                            identity.session_id, identity.root_run_id, identity.parent_run_id)
                        or run.cancel_requested or run.parent_run_id is not None
                        or (write and run.mode != "work")):
                    raise WorkspaceError("brain document writes require the current Work run")
                now = clock()
                active = run.active_time_s + (0 if run.active_since is None else (now - run.active_since).total_seconds())
                if now >= run.deadline or active >= run.scope.limits.active_time_s:
                    raise GuardViolation("workspace notes run expired")
                if write:
                    revision = await current_revision(uow)
                    if revision is None or revision.revision != run.policy_revision or run.policy_revision != identity.policy_revision:
                        raise GuardViolation("workspace notes policy changed")
            return has_scope and "workspace.notes" in run.principal.scopes

        async def destination(identity):
            target = await bind_client_deps(source, identity)
            if isinstance(target, BrainBuildDestination):
                target = BrainNoteDestination(target)
            if not isinstance(target, BrainNoteDestination):
                raise WorkspaceError("brain note destination is not bound by the authenticated host")
            owner = target.bound._principal_binding
            if (owner is None or target.bound.tenant_id != identity.principal.tenant_id
                    or owner != {key: getattr(identity.principal, key)
                        for key in ("client_id", "tenant_id", "subject_id")}):
                raise WorkspaceError("brain note destination belongs to another run actor")
            return target

        async def bind(identity):
            # Preserve 05.17's preparation/recovery binding. Dispatch owns
            # admission policy and the worker/recovered lease at that boundary.
            # The new lesson publication check re-enters the proper fence.
            async with units(scope_of(identity.principal)) as uow:
                run = await uow.runs.get(identity.run_id)
                if (run.generation != identity.generation
                        or (run.session_id, run.root_run_id, run.parent_run_id) != (
                            identity.session_id, identity.root_run_id, identity.parent_run_id)
                        or run.principal != identity.principal):
                    raise WorkspaceError("brain documents require the current run")
            target = await destination(identity)
            from agentogami.hosts.brain import _workspace_records
            target._snapshot = await _workspace_records(units, identity, target.bound)
            loop = asyncio.get_running_loop()

            def check(action=None):
                if action is not None and (action.prepared.call_key[0], action.generation) != (identity.run_id, identity.generation):
                    raise WorkspaceError("brain note run binding changed")
                _held_check(allowed(identity, write=True, held=True), loop)
                target.bound._status(target.workspace_id)

            from brain import tool_text
            if tool_text.PROMPT not in tool_text.P12_SURFACE:
                return _BoundNotes(target, identity.run_id, identity.generation, check)
            # WS-C (docs/use-cases/CLAUDE-CODE-STUDY.md section 3.3, rules 5 and 10), p12 only: a tried line's evidence is the host's
            # own lookup in this workspace's records, and the first change after a reset names the record stamp it read
            from functools import partial
            from agentogami.hosts.brain_resume import catch_up_check
            from agentogami.hosts.client_export_knowledge import holds_secret_literal
            from agentogami.hosts.project_record import tried_evidence
            from agentogami.hosts.trial_receipts import find_receipt
            wid = target.workspace_id
            return _BoundNotes(target, identity.run_id, identity.generation, check,
                               # A receipt id is looked up in this workspace's own receipts only
                               evidence=partial(tried_evidence, units, identity.principal, wid,
                                                receipts=partial(find_receipt, target.store, wid)),
                               catch_up=catch_up_check(units, identity, lambda: target.bound, wid),
                               holds_secret=holds_secret_literal)

        async def context(identity, messages):
            from brain.lessons import lessons_nudge
            from agentogami.hosts.brain_lessons import knowledge_map_context, session_lessons
            previous = None if not isinstance(source, _ClientDepsBinding) or source._volatile is None else await source._volatile(identity, messages)
            if not await allowed(identity):
                return previous
            try:
                target = await destination(identity)
            except WorkspaceError:
                # No owned source exists for this binding. Omit private data;
                # preparation still records any attempted foreign note write.
                return previous
            loop = asyncio.get_running_loop()

            def check():
                if not _held_check(allowed(identity, held=True), loop):
                    raise GuardViolation("workspace notes authority changed during capture")

            try:
                snapshot = await asyncio.to_thread(session_lessons, target,
                    identity.principal, identity.session_id, check=check)
                # 05.59 (d): the knowledge map is read afresh on every request (lessons are frozen for the session).
                material = await asyncio.to_thread(knowledge_map_context, target, identity.principal, check=check)
            except WorkspaceBusy:
                # Re-look I-2 of reference run 9's hang fix: the capture's bounded wait ran out (the writer, or the
                # held check). Busy is no authority change: this one request goes without the private notes (the same
                # answer as no owned source) and the run goes on; the next request captures them again.
                logger.warning("brain notes busy for run %s: private notes left out of this request", identity.run_id)
                return previous
            if not await allowed(identity):
                raise GuardViolation("workspace notes authority changed during capture")
            if previous is not None and not isinstance(previous, str):
                raise TypeError("layer-7 host state must be text or None")
            return "\n\n".join(value for value in (previous, snapshot, material, lessons_nudge(messages)) if value) or None

        return _ClientDepsBinding(_refuse, _bind_async=bind, _volatile=context)


def _held_check(coroutine, loop):
    """Run the read-only host check `coroutine` on `loop` from a thread that may hold the workspace writer, waiting at
    most `_CHECK_S`. A bounded lock wait that ran out, or the timeout (the check is cancelled: it writes nothing), is
    the retryable `WorkspaceBusy`; the note destination answers it before any intent."""
    future = asyncio.run_coroutine_threadsafe(coroutine, loop)
    try:
        return future.result(timeout=_CHECK_S)
    except concurrent.futures.TimeoutError:
        future.cancel()
        raise WorkspaceBusy("retryable: workspace notes busy") from None
    except Exception as error:
        if busy(error):
            raise WorkspaceBusy("retryable: workspace notes busy") from error
        raise


def note_client_deps(source):
    """Opt in the existing trusted destination; host supplies its own authority."""
    return _NoteServices(_refuse, source=source)
