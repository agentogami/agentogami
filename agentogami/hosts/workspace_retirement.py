"""item 10 S8/S9: the workspace retirement coordinator (plan `PLAN-item10-workspace-deletion-2026-10-16.md`).

One trusted host object turns the owner's order "delete this workspace" into the irreversible decision and then
into the post-COMMIT purges. It owns no custody of its own: every row and file belongs to a custodian
(`kernel/*/erasure.py`, `hosts/*_erasure.py`) that has a census, a manifest check and a purge. This class only
orders them and refuses what it cannot prove. No model, tool or request value reaches it; the owner's DELETE route (S10) is its only caller.

**Decision (`retire`).** The order of the plan, each step with the reason it is there:

1. *Authority and ports.* The caller is the workspace's human owner, current for the deployment (`authority`), and
   the composition proves its owned write ports (`prove_ports`): a custom artifact store or a writer that bypasses the
   owned port would leave unattributed bytes, so the retirement is refused rather than reported complete.
2. *Relay lock.* The client's outbox relay lock is TAKEN (try-lock, never waited for) and held through COMMIT, so no
   export of the workspace's events is in flight when it retires (`kernel/events/relay.py:servable` fences the rest).
3. *Binding transaction.* `binding_guard` serialises with admission, restore and every other owner action on this
   workspace; the decision is published in THAT transaction. The workspace is registered if it never was.
4. *Policy lock.* `current_revision` takes the client's policy lock SHARED (publication of a policy waits), then
5. `lock_retirement` takes the lifecycle row exclusively. From here only plain custody reads (no run, task,
   credential or budget lock).
6. *Quiescence* (`require_quiescent`) and every custodian's *census*: any unfinished or uncertain work refuses
   (no automatic cancel). Shared rows are kept and listed, legacy rows listed as residue.
7. *Preparation.* The filesystem is prepared (writers drained, the reversible `preparing` marker): reversible until the
   permanent marker. A row written between the census and here is caught by step 9.
8. `publish_retirement` freezes the manifest (members and every physical blob name); the runtime receipts are
   written in the same transaction.
9. Every custodian's *check* recomputes its census and must equal what was frozen: an incomplete manifest never commits.
10. COMMIT. A known failure before it rolls back and the preparation is cleared only after the canonical lock proves the
    workspace still `active` (`settle`). An UNKNOWN outcome (a failed COMMIT, a cancellation) keeps the preparation:
    the workspace stays fenced and `RetirementUnknown` is raised; `retire` again (or `settle`) resolves it from the SQL
    decision, never from the file.
11. *Promote.* After a known COMMIT the permanent filesystem marker replaces the preparation.

**After COMMIT (`_purge_rows`).** The developer keys of the workspace's public address (`kernel/policy/developer_keys.py`) are
revoked and the address retired FIRST (its slug is never reused; the next request with a key is the gateway's one 401); the step has
its own receipt, `developer_keys`, and no manifest member (the rows are fully determined by the workspace id). Next the
workspace's webhook triggers, with their sealed signing secrets, and their deliveries are deleted (`hosts/webhook_rows.py`,
receipt `webhooks`): the old address is then an unknown trigger. Then quality first (every scratch world is dropped by `TestWorldHost.recover()`, then the
quality store erases its payloads: `begin_deletion`, `purge_payloads`; `build_tasks` markers and feedback are quality's),
then the composer's in-memory runtimes are evicted, then the database custodians in order: policy, tasks,
triggers and exec (both found through the workspace's operations), knowledge, credentials, vault, context, budget,
events, any extra custodian, dispatch LAST among the operation-keyed ones, runtime. Each purge is its own transaction
and replay-safe; a failure raises `RetirementIncomplete(step)` and `retire` called again resumes at the same step.

**Physical purge, receipts, erased (S9).** After the last database purge the coordinator removes the EXACT frozen blob
names from the artifact store (`erase_names`: a name some kept row still names is kept and listed, never removed; every
name is verified absent) and then empties the workspace folder but for its `.writer.lock` (`_purge_retired_payloads`:
only under the permanent marker, this owner, no link followed). Each step records its own receipt in the lifecycle row
(`record_purge_receipt`), in its own transaction; a retry skips the steps that have one. Only when the decision report,
every manifest custodian and `physical` have receipts does `mark_erased` set `state='erased'` and `erased_at`; the
owner is told "erased" never before (`RetirementReceipt.state`). `retire` of an erased workspace answers from the
stored receipts and opens nothing. `run_requests` rows are never deleted (a replayed request key meets a receipted
run, not a new run). The usage ledger carries amounts only and is kept as accounting.

`allow_retiring=True` of `ProductServices.owned` is passed here and nowhere else (a test pins it).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from dataclasses import dataclass, field
from functools import partial
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select
from starlette.exceptions import HTTPException

from agentogami.contracts import GuardViolation, NotFound, PrincipalKind, Scope, StateUnavailable
from agentogami.hosts import (
    composer_erasure, credential_erasure, exec_erasure, knowledge_erasure, task_erasure, trigger_erasure, vault_erasure,
)
from agentogami.hosts.product import principal_binding
from agentogami.hosts.workspace_binding import binding_guard, finish_thread, require_quiescent
from agentogami.kernel.budget import erasure as budget_erasure
from agentogami.kernel.context import erasure as context_erasure
from agentogami.kernel.dispatch import erasure as dispatch_erasure
from agentogami.kernel.events import erasure as events_erasure
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.events.relay import lock_name as relay_lock_name
from agentogami.kernel.policy import erasure as policy_erasure
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.erasure import CustodyRefused
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.runtime import run_erasure
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.advisory import advisory_lock
from agentogami.kernel.state.repositories import in_scope

#: The DB purges after COMMIT, in order. Runtime is last: it deletes the runs the others resolve through (they
#: also resolve through the receipts, so the order is a rule, not a dependency, and a test pins it). `webhooks`, beside
#: the developer keys (rows fully determined by the workspace id). `golive`, right after the public address is
#: retired, takes the workspace's served agent down with its own database and removes its files on this server
#: (`hosts/golive_erasure.py`). `live_mail`, after it: the platform's email relay ledger and staff-notice files of the workspace
#:. What every step removes is registered in `hosts/erasure_registry.py`.
PURGE_ORDER = ("developer_keys", "webhooks", "golive", "live_mail", "quality", "composer", "policy", "tasks", "triggers", "exec", "knowledge", "credentials", "vault", "context", "budget",
               "events", "extra", "dispatch", "runtime")


class RetirementRefused(GuardViolation):
    """The workspace cannot be retired now; nothing was decided. `stage` names the step, `cause` the custodian's own
    refusal (a `CustodyRefused` lists the rows) when there is one."""

    def __init__(self, stage: str, message: str, *, cause: BaseException | None = None) -> None:
        super().__init__(f"workspace retirement refused at {stage}: {message}")
        self.stage, self.cause = stage, cause


class RetirementUnknown(GuardViolation):
    """The COMMIT's outcome is unknown. The filesystem preparation is retained, the workspace stays fenced; call
    `retire` again or `settle` once the database answers."""


class RetirementIncomplete(GuardViolation):
    """The retirement is decided (COMMIT done) but a purge step failed; `retire` again resumes at `step`."""

    def __init__(self, step: str, cause: BaseException) -> None:
        super().__init__(f"workspace retirement decided but the {step} purge did not finish")
        self.step, self.cause = step, cause


class RetirementBusy(GuardViolation):
    """Another call is deleting this workspace right now. Nothing was done by this one; try again in a moment."""


@dataclass(frozen=True)
class RetirementReceipt:
    """What the owner is told. `complete` is true only when every custodian erased everything: nothing kept for a
    shared reference, no legacy residue, no custodian unbuilt."""

    workspace_id: str
    retirement_id: str
    state: str
    complete: bool
    kept: dict = field(default_factory=dict)  # custodian -> tuple of listed row ids (shared and residue)


@dataclass
class QualityDeletion:
    """The quality store's deletion, authorised by the COMMITTED retirement itself.

    `store` is a `QualityHostStore` whose `authorize` this port supplies (`authorizer`): the lifecycle row of the
    scope's workspace must be `retiring` or `erased` with the same owner, read on the store's own connection. Worlds
    are dropped first: `worlds(scope, ref)` returns a `TestWorldHost`-like object (`recover()`) or None. The quality
    store's two-step deletion is replay-safe (see `erase`)."""

    engine: object
    worlds: object = None
    trial_worlds: object = None   # RF-18b (C1): async (scope) -> how many of the workspace's trial worlds it closed

    def store(self):
        from agentogami.capabilities.quality.store import QualityHostStore
        return QualityHostStore(self.engine, authorize=self.authorizer)

    @staticmethod
    async def authorizer(conn, scope) -> None:
        table = tables.workspace_lifecycle
        row = (await conn.execute(select(table.c.state, table.c.owner_subject_id).where(
            table.c.client_id == scope.client_id, table.c.tenant_id == scope.tenant_id,
            table.c.workspace_id == scope.workspace_id))).first()
        if row is None or row.owner_subject_id != scope.subject_id or row.state not in ("retiring", "erased"):
            raise GuardViolation("quality deletion requires the committed workspace retirement")

    async def exists(self, scope) -> bool:
        from sqlalchemy.exc import NoResultFound
        try:
            await self.store().workspace_revision(scope)
        except (GuardViolation, NoResultFound):
            return False  # no quality root of this owner and workspace: nothing to erase
        return True

    async def erase(self, scope, refs=()) -> int:
        """Drop every scratch world, then erase the quality payloads; returns the worlds closed."""
        closed = 0
        if self.worlds is not None:
            for ref in refs:
                host = await self.worlds(scope, ref)
                if host is not None:
                    closed += await host.recover()
        if self.trial_worlds is not None:
            # RF-18b (review round 1, C1): the made-up worlds of the workspace's finished trials (a `trial-` target the workspace's
            # build refs never name); the run census refused the deletion while a trial was live
            closed += await self.trial_worlds(scope)
        store = self.store()
        revision = await store.workspace_revision(scope)
        began = await store.begin_deletion(scope, expected_revision=revision)
        # A replay finds the root already `deleting` (begin answers None) or already purged (revision + 1).
        for expected in ([began] if began is not None else [revision, revision - 1]):
            if await store.purge_payloads(scope, expected_revision=expected) is not None:
                return closed
        raise GuardViolation("quality payloads were not erased")


ERASED_NOTICE = ("erased from agentogami; copies already exported or sent, and backups, are not. "
                 "Usage records (amounts only, no content) are kept for billing.")  # wording + 
_LISTED = 200  # ids a view lists per custodian and kind; the counts say how many there are


def _ids(values) -> list[str]:
    return [str(value)[:200] for value in sorted(values)[:_LISTED]]


def refusal_view(custodian: str, error: BaseException) -> dict:
    """One refusal as the owner reads it: who refused, why, and the ids of the rows that block (`busy`), cannot be proved
    (`residue`) or are kept (`shared`). Ids name the owner's own rows (runs, schedules, credential refs, budget keys);
    never content."""
    cause = getattr(error, "cause", None) or error
    reason = getattr(cause, "reason", None) or str(cause)
    return {"custodian": getattr(cause, "custodian", None) or getattr(error, "stage", None) or custodian,
            "reason": str(reason)[:300], "busy": _ids(getattr(cause, "busy", ())),
            "residue": _ids(getattr(cause, "residue", ())), "shared": _ids(getattr(cause, "shared", ()))}


def receipt_view(receipt: "RetirementReceipt") -> dict:
    return {"workspace_id": receipt.workspace_id, "state": receipt.state, "complete": receipt.complete,
            "kept": {name: _ids(ids) for name, ids in receipt.kept.items()},
            "kept_counts": {name: len(ids) for name, ids in receipt.kept.items()}, "notice": ERASED_NOTICE}


class _FeedbackView:
    """A feedback census with the one thing `erasure_complete` asks of a census: feedback has no kept rows (a row custody
    cannot prove refuses, `CustodyRefused`), so a census that was returned is complete."""

    complete = True
    shared = residue = ()

    def __init__(self, inner) -> None:
        self.inner = inner

    @property
    def members(self):
        return self.inner.members

    @property
    def counts(self):
        return self.inner.counts


class QualityFeedback:
    """05.55 (`hosts/feedback_custody.py`) as an `extra` custodian of the coordinator.

    Its members are `custodian: "quality", kind: "feedback"` (the manifest's own names), so `quality` is a manifest custodian
    and its receipt is the quality step's. Phase `quality`: the rows are purged INSIDE that step and BEFORE the quality
    payloads, because the quality store refuses its own purge while any feedback row of the workspace remains."""

    name = "quality"
    phase = "quality"
    label = "feedback"

    async def census(self, uow, workspace):
        from agentogami.hosts import feedback_custody
        return _FeedbackView(await feedback_custody.feedback_census(uow, workspace))

    async def check(self, uow, census) -> None:
        from agentogami.hosts import feedback_custody
        await feedback_custody.check_feedback_manifest(uow, census.inner)

    async def purge(self, uow, workspace):
        from agentogami.hosts import feedback_custody
        return await feedback_custody.purge_feedback_rows(uow, workspace)


class PersonMemory:
    """(`hosts/memory_erasure.py`) as an `extra` custodian of the coordinator: the memory a designed agent's try-out
    kept about people, and its agent-wide notes. Always carried (the coordinator adds it), because `memory` is a required
    custodian: an erasure that skipped it could not be reported complete."""

    name = "memory"
    label = "memory"

    async def census(self, uow, workspace):
        from agentogami.hosts import memory_erasure
        return await memory_erasure.memory_census(uow, workspace)

    async def check(self, uow, census) -> None:
        from agentogami.hosts import memory_erasure
        await memory_erasure.check_memory_manifest(uow, census)

    async def purge(self, uow, workspace):
        from agentogami.hosts import memory_erasure
        return await memory_erasure.purge_memory_rows(uow, workspace)


def prove_ports(kernel, products, *, attachment_writes=(), sandbox_writes=(), staging_root=None, probe=None) -> None:
    """Refuse unless the composition's owned write ports are the ones this coordinator's guarantees assume.

    Carries S3/S4a/S4b/S4c/S6.3 F6: a write path that bypasses the owned port leaves bytes no custodian can attribute,
    so a retirement over it could not honestly be called complete. Checked by IDENTITY, on the live objects:

    - the host's artifact store is the native `FilesystemArtifactStore` (a custom store has no owned port);
    - the kernel's spill writes through an `OwnedArtifactWrites` on that very store and on `products` (the composition's
      one port: `open_kernel` hands the same object to the spill, the task guard and the sandbox route);
    - the task artifact guard writes through that same port, and the tasks preflight hands blobs off to that same guard
      (a guard with a port but no `blobs=` hand-off would publish a different intent than it wrote);
    - the skills host uses the same store;
    - every `attachment_writes` and `sandbox_writes` object (the attachments router's service, the sandbox route) is an
      owned port on that store and `products` (the identity of the composer's port itself is not required: the router
      builds its own, but on the same store);
    - the exec probe reads the adapter's staging root: `probe` is a `DockerExecProbe` whose root IS `staging_root`.

    The legacy `ext/server.py` handler shares no store with the hosted app: it must never be mounted with it (it
    publishes workspace events and files with no lifecycle fence). Nothing here can detect a mount; it is stated.
    """
    from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
    from agentogami.hosts.task_artifacts import GuardedTaskArtifacts, OwnedArtifactWrites

    def refuse(message):
        raise RetirementRefused("ports", message)

    if kernel is None or products is None:
        refuse("the composition is not available to prove its owned write ports")
    host, composer = getattr(kernel, "host", None), getattr(kernel, "composer", None)
    artifacts = getattr(host, "artifacts", None)
    if type(artifacts) is not FilesystemArtifactStore:
        refuse("the artifact store is not the native filesystem store (no owned write port)")
    # The composition's ONE owned port is the kernel's spill writes (`wiring.open_kernel` hands the same object to the
    # composer's spill, the task artifact guard and the sandbox route).
    owned = getattr(getattr(kernel, "spill", None), "writes", None)

    def is_owned(writes) -> bool:
        return type(writes) is OwnedArtifactWrites and writes._artifacts is artifacts and writes._products is products

    if not is_owned(owned):
        refuse("the kernel's owned write port (its artifact spill) is missing or is not on the host store and the "
               "product services")
    guard = getattr(composer, "_task_artifacts", None)
    if type(guard) is not GuardedTaskArtifacts or guard._writes is not owned:
        refuse("the task artifact guard does not write through the composer's owned port")
    tasks = getattr(composer, "_tasks", None)
    if getattr(tasks, "blobs", None) is not guard:
        refuse("the tasks preflight does not hand its written blobs to the task artifact guard")
    skills = getattr(composer, "_skills", None)
    if skills is not None and getattr(skills, "artifacts", None) is not artifacts:
        refuse("the skills host does not use the host artifact store")
    for writes in (*attachment_writes, *sandbox_writes):
        if not is_owned(writes):
            refuse("an upload or sandbox output route does not write through an owned port on the host store")
    if type(probe) is exec_erasure.NoExecProbe:
        if staging_root is not None or sandbox_writes:
            refuse("a deployment with an execution sandbox needs the Docker probe on its staging root")
        return
    if probe is None or staging_root is None:
        refuse("the exec resource probe and the adapter staging root are not supplied")
    root = getattr(probe, "_root", None)
    if type(probe) is not exec_erasure.DockerExecProbe or root is None or root.resolve() != type(root)(staging_root).resolve():
        refuse("the exec probe does not read the adapter's staging root")


class WorkspaceRetirement:
    """See the module docstring. Constructed once by the host composition; every collaborator is trusted host code."""

    def __init__(self, *, units, products, authority, kernel=None, probe=None, staging_root=None, vault=None,
                 spec_routes=None, quality: QualityDeletion | None = None, extra=(), attachment_writes=(),
                 sandbox_writes=(), code_sandbox=None, on_decided=(), live_agents=None) -> None:
        if getattr(units, "_binding_units", None) is None:
            raise RetirementRefused("ports", "the binding lock pool is unavailable")
        self.units, self.products, self.authority = units, products, authority
        self.kernel, self.probe, self.staging_root = kernel, probe, staging_root
        self.vault = vault if vault is not None else getattr(products, "vault", None)
        extra = tuple(extra)
        if not any(getattr(custodian, "name", None) == "memory" for custodian in extra):
            extra += (PersonMemory(),)  # a required custodian, never left to a caller to remember
        self.spec_routes, self.quality, self.extra = spec_routes, quality, extra
        self.attachment_writes, self.sandbox_writes = tuple(attachment_writes), tuple(sandbox_writes)
        self.on_decided = tuple(on_decided)   # `(uow, workspace)` callables run in the decide transaction (open copy offers close with the workspace they name)
        self.code_sandbox = code_sandbox   # S3-3: the host's code sandbox, whose folders for this workspace's conversations go
        self.live_agents = live_agents     # A `golive_erasure.LiveAgentErasure`, or None on a server that serves no agents

    # ------------------------------------------------------------------ public

    async def retire(self, principal, workspace_id: str) -> RetirementReceipt:
        """Decide (or resume) the retirement of one workspace and run its purges. See the module docstring.

        One deletion of a workspace runs at a time: a session try-lock named for it (never waited for) is held for the
        whole call, so a second DELETE answers `RetirementBusy` instead of racing the first one's promotion."""
        await self._authorized(principal, workspace_id)
        return await self._retire(principal, workspace_id)

    async def erase_copied_workspace(self, target, workspace_id: str) -> RetirementReceipt:
        """Issue #111 / (spec copy-agent section 4): the erasure of a copied agent under a legal order, with the human-owner check replaced by the operator's own
        gate. `target` is the owner this workspace is bound to, read from the `agent_copies` row; the only caller is `hosts/agent_copy.erase_copy`, which proves the row
        (an AST scan test pins that). Everything after the check is the ordinary coordinator: quiescence, custody, the receipts and the purge."""
        return await self._retire(target, workspace_id)

    async def _retire(self, principal, workspace_id: str) -> RetirementReceipt:
        row = await self._lifecycle(principal, workspace_id)
        if row is not None and row["state"] == "erased" and row["owner_subject_id"] == principal.subject_id:
            return self._receipt(row)  # done: nothing of the workspace is left to open
        name = f"agentogami:workspace-retirement:{principal.client_id}:{principal.tenant_id}:{workspace_id}"
        async with advisory_lock(self.units, name) as held:
            if not held:
                raise RetirementBusy("a deletion of this workspace is already running")
            return await self._retire_locked(principal, workspace_id)

    async def _retire_locked(self, principal, workspace_id: str) -> RetirementReceipt:
        row = await self._lifecycle(principal, workspace_id)
        if row is not None and row["state"] == "erased" and row["owner_subject_id"] == principal.subject_id:
            return self._receipt(row)  # the call that held the lock before us finished it
        store = self._resume_store(principal, workspace_id, row)
        try:
            self._prove(store)
            prep = await asyncio.to_thread(store.retirement_preparation, workspace_id)
            if prep is not None:
                await self.settle(principal, workspace_id, prep["retirement_id"])
                row = await self._lifecycle(principal, workspace_id)
        except RetirementRefused as refused:
            if row is not None and row["state"] in ("retiring", "erased"):
                raise RetirementIncomplete(refused.stage, refused) from refused  # decided: it is not "nothing was decided"
            raise
        if row is not None and row["state"] in ("retiring", "erased"):
            return await self._finish_decided(principal, workspace_id, row, store)
        return await self._decide_and_finish(principal, workspace_id, store)

    async def _finish_decided(self, principal, workspace_id: str, row: dict, store) -> RetirementReceipt:
        """`_finish` after the COMMIT: a refusal now is not "nothing was decided" (the workspace is `retiring`), so it
        is reported as an unfinished deletion that the next call resumes."""
        try:
            return await self._finish(principal, workspace_id, row, store)
        except RetirementRefused as refused:
            raise RetirementIncomplete(refused.stage, refused) from refused

    async def preview(self, principal, workspace_id: str) -> dict:
        """What deleting this workspace would do, with nothing written: the owner's confirmation screen.

        `erase` counts what each custodian will erase, `kept` lists shared rows kept, `residue` lists legacy rows
        custody cannot prove, `refusals` every reason the deletion cannot start now (busy work with its ids).
        A decided retirement answers its state and what was kept. `can_delete` is true only when nothing refuses."""
        await self._authorized(principal, workspace_id)
        row = await self._lifecycle(principal, workspace_id)
        if row is not None and row["state"] in ("retiring", "erased") and row["owner_subject_id"] == principal.subject_id:
            return {**receipt_view(self._receipt(row)), "can_delete": row["state"] != "erased", "erase": {},
                    "residue": {}, "refusals": [], "resumable": row["state"] == "retiring"}
        store = self._owned(principal, workspace_id)
        workspace = WorkspaceAttribution(workspace_id=workspace_id, client_id=principal.client_id,
            tenant_id=principal.tenant_id, subject_id=principal.subject_id, kind="user")
        refusals: list = []
        try:
            self._prove(store)
        except RetirementRefused as refused:
            refusals.append(("ports", refused))
        try:
            await require_quiescent(self.units, principal, workspace_id)
        except HTTPException as busy:
            refusals.append(("quiescence", RetirementRefused("quiescence", str(busy.detail))))
        async with self.units(scope_of(principal)) as uow:
            censuses = await self._censuses(uow, workspace, store, refusals)
        every = {**{name: census for name, census in censuses.items() if name not in ("extra", "quality")},
                 **{custodian.name: census for custodian, census in censuses.get("extra", ())}}
        erase = {name: {"members": len(getattr(census, "members", ())),
                        **{key: value for key, value in (getattr(census, "counts", None) or {}).items()
                           if type(value) is int}} for name, census in every.items()}
        kept, residue = {}, {}
        for name, census in every.items():
            shared = tuple(getattr(census, "shared", ()))
            legacy = (*getattr(census, "residue", ()), *getattr(census, "unattributed_runs", ()),
                      *getattr(census, "unattributed", ()))
            if shared:
                kept[name] = _ids(shared)
            if legacy:
                residue[name] = _ids(legacy)
        return {"workspace_id": workspace_id, "state": "active", "can_delete": not refusals, "erase": erase,
                "kept": kept, "residue": residue, "resumable": False,
                "refusals": [refusal_view(name, error) for name, error in refusals], "notice": ERASED_NOTICE}

    async def settle(self, principal, workspace_id: str, retirement_id: str) -> str:
        """Resolve a preparation from the SQL decision under the canonical lock: promote it when the retirement
        committed, clear it when the workspace is still active. Returns `"retiring"` or `"active"`. An unavailable
        database raises `RetirementUnknown` and the preparation stays."""
        store = self._owned(principal, workspace_id)
        try:
            async with binding_guard(self.units, principal, workspace_id) as guard:
                table = tables.workspace_lifecycle
                row = (await guard.session.execute(select(table).where(
                    table.c.client_id == principal.client_id, table.c.tenant_id == principal.tenant_id,
                    table.c.workspace_id == workspace_id))).mappings().first()
                binding = principal_binding(principal)
                if row is not None and row["state"] in ("retiring", "erased") and row["retirement_id"] == retirement_id:
                    await finish_thread(partial(store._promote_retirement_preparation, workspace_id,
                                        principal=binding, retirement_id=retirement_id))
                    return "retiring"
                if row is None or row["state"] == "active":
                    await finish_thread(partial(store._clear_retirement_preparation, workspace_id,
                                        principal=binding, retirement_id=retirement_id))
                    return "active"
                raise RetirementRefused("settle", "the workspace is retiring under another decision")
        except StateUnavailable as error:
            raise RetirementUnknown("the database cannot resolve the retirement; the workspace stays fenced") from error

    # ------------------------------------------------------------------ decision

    def _prove(self, store) -> None:
        prove_ports(self.kernel, self.products, attachment_writes=self.attachment_writes,
                    sandbox_writes=self.sandbox_writes, staging_root=self.staging_root, probe=self.probe)

    async def _authorized(self, principal, workspace_id: str) -> None:
        if principal.kind is not PrincipalKind.USER:
            raise RetirementRefused("authority", "only the workspace's human owner may delete it")
        current = await self.authority.current(principal.client_id, principal.tenant_id, principal.subject_id)
        if (current is None or current.principal.kind is not PrincipalKind.USER
                or principal_binding(current.principal) != principal_binding(principal)):
            raise RetirementRefused("authority", "the owner's current authority could not be confirmed")

    def _owned(self, principal, workspace_id: str):
        """The ONLY caller of `ProductServices.owned(..., allow_retiring=True)`: the coordinator must be able to resolve
        its own preparation and finish a decided retirement, which every route sees as 404."""
        try:
            return self.products.owned(principal, workspace_id, allow_retiring=True)
        except HTTPException as error:
            if error.status_code == 404:
                raise NotFound("no owned workspace") from None
            raise

    def _resume_store(self, principal, workspace_id: str, row):
        """The store of a workspace being retired. Normally `_owned`; but once the folder purge removed `status.json`
        (S10 F1) `_owned` can only answer 404, and a retry must still reach `erased`. For a `retiring` row owned
        by this caller whose PERMANENT marker names this very owner, the retained store itself is enough: it is the same
        check `_purge_retired_payloads` makes before it removes anything."""
        try:
            return self._owned(principal, workspace_id)
        except NotFound:
            if row is None or row["state"] != "retiring" or row["owner_subject_id"] != principal.subject_id:
                raise
            store = self.products.store()
            if store is None or store.retirement_principal(workspace_id) != principal_binding(principal):
                raise
            return store

    async def _lifecycle(self, principal, workspace_id: str):
        table = tables.workspace_lifecycle
        async with self.units(scope_of(principal)) as uow:
            row = (await uow.session.execute(select(table).where(*in_scope(table, uow.scope),
                table.c.workspace_id == workspace_id))).mappings().first()
        return None if row is None else dict(row)

    async def _decide_and_finish(self, principal, workspace_id: str, store) -> RetirementReceipt:
        from agentogami.hosts.workspace_sessions import register_owned_workspace
        retirement_id = uuid4().hex
        binding = principal_binding(principal)
        workspace = WorkspaceAttribution(workspace_id=workspace_id, client_id=principal.client_id,
            tenant_id=principal.tenant_id, subject_id=principal.subject_id, kind="user")
        censuses: dict = {}
        prepared = False
        try:
            async with advisory_lock(self.units, relay_lock_name(principal.client_id)) as held:
                if not held:
                    raise RetirementRefused("relay", "an outbox relay pass is running; try again in a moment")
                try:
                    async with binding_guard(self.units, principal, workspace_id) as decision:
                        await register_owned_workspace(self.products, self.units, principal, workspace_id,
                                                       binding_uow=decision)
                        await current_revision(decision)  # the policy lock, SHARED, held through COMMIT
                        permit = await lifecycle.lock_retirement(decision, workspace)
                        try:
                            await require_quiescent(self.units, principal, workspace_id)
                        except HTTPException as busy:
                            raise RetirementRefused("quiescence", str(busy.detail)) from None
                        censuses = await self._censuses(decision, workspace, store)
                        manifest = self._manifest(workspace, censuses)
                        await finish_thread(partial(store._prepare_retirement, workspace_id, principal=binding,
                                                    retirement_id=retirement_id))
                        prepared = True
                        await lifecycle.publish_retirement(permit, retirement_id=retirement_id, manifest=manifest)
                        await lifecycle.record_decision_report(permit, self._report(retirement_id, censuses))
                        for hook in self.on_decided:
                            await hook(decision, workspace)
                        await run_erasure.write_run_receipts(permit, censuses["runtime"].closure)
                        await self._checks(decision, censuses, store)
                    # leaving the guard committed the retirement and released the binding lock
                except RetirementRefused:
                    raise
                except (CustodyRefused, run_erasure.RunErasureRefused, budget_erasure.BudgetCustodyRefused) as refused:
                    raise RetirementRefused(getattr(refused, "custodian", "runtime"), str(refused),
                                            cause=refused) from None
        except StateUnavailable as error:
            if error.commit_unknown and prepared:
                raise RetirementUnknown("the retirement COMMIT's outcome is unknown; the workspace stays fenced") from error
            await self._rollback(principal, workspace_id, retirement_id, prepared)
            raise
        except asyncio.CancelledError:
            raise  # a cancellation may have landed during COMMIT: never clear a preparation on a guess
        except BaseException:
            await self._rollback(principal, workspace_id, retirement_id, prepared)
            raise
        await finish_thread(partial(store._promote_retirement_preparation, workspace_id, principal=binding,
                                    retirement_id=retirement_id))
        row = await self._lifecycle(principal, workspace_id)
        return await self._finish_decided(principal, workspace_id, row, store)

    async def _rollback(self, principal, workspace_id: str, retirement_id: str, prepared: bool) -> None:
        """A KNOWN failure before COMMIT: the transaction rolled back; clear the preparation only once the canonical
        lock shows the workspace still active. If that cannot be shown the preparation stays (fail closed)."""
        if not prepared:
            return
        try:
            await self.settle(principal, workspace_id, retirement_id)
        except RetirementUnknown:
            pass

    async def _censuses(self, uow, workspace, store, refusals: list | None = None) -> dict:
        """Every custodian's plain-read census, in one pass. Raises the custodian's own refusal, unless `refusals` is a
        list (the owner's preview): then each refusal is appended and the other custodians are still read."""
        found = {}

        async def take(name, make):
            try:
                found[name] = await make()
            except (GuardViolation, RetirementRefused) as refused:
                if refusals is None:
                    raise
                refusals.append((name, refused))

        await take("runtime", lambda: run_erasure.run_census(uow, workspace))
        await take("policy", lambda: policy_erasure.policy_census(uow, workspace))
        await take("tasks", lambda: task_erasure.tasks_census(uow, workspace))
        await take("triggers", lambda: trigger_erasure.triggers_census(uow, workspace))
        await take("exec", lambda: exec_erasure.exec_census(uow, workspace, self.probe))
        await take("knowledge", lambda: knowledge_erasure.knowledge_census(uow, workspace))
        await take("credentials", lambda: credential_erasure.credentials_census(uow, workspace, store))
        await take("vault", lambda: vault_erasure.vault_census(uow, workspace, self.vault))
        await take("context", lambda: context_erasure.context_census(uow, workspace))
        await take("budget", lambda: budget_erasure.budget_census(uow, workspace))
        await take("events", lambda: events_erasure.events_census(uow, workspace))
        await take("dispatch", lambda: dispatch_erasure.dispatch_census(uow, workspace))
        found["extra"] = []
        for custodian in self.extra:
            await take(custodian.name, partial(custodian.census, uow, workspace))
            if custodian.name in found:
                found["extra"].append((custodian, found.pop(custodian.name)))
        await take("quality", lambda: self._quality_guard(workspace))
        return found

    async def _quality_guard(self, workspace) -> bool:
        """A workspace with quality payloads cannot be retired without the port that erases them."""
        from agentogami.capabilities.quality.models import QualityScope
        scope = QualityScope(client_id=workspace.client_id, tenant_id=workspace.tenant_id,
                             workspace_id=workspace.workspace_id, subject_id=workspace.subject_id)
        if self.quality is None:
            engine_rows = await self._quality_rows_exist(scope)
            if engine_rows:
                raise RetirementRefused("quality", "the workspace has quality payloads and no quality deletion port")
            return False
        return True

    async def _quality_rows_exist(self, scope) -> bool:
        from agentogami.capabilities.quality.tables import workspaces as quality_workspaces
        async with self.units(Scope(client_id=scope.client_id, tenant_id=scope.tenant_id)) as uow:
            row = (await uow.session.execute(select(quality_workspaces.c.workspace_id).where(
                quality_workspaces.c.client_id == scope.client_id, quality_workspaces.c.tenant_id == scope.tenant_id,
                quality_workspaces.c.workspace_id == scope.workspace_id).limit(1))).first()
        return row is not None

    def _manifest(self, workspace, censuses: dict):
        members = list(censuses["runtime"].members)
        blobs = []
        custodians = {"runtime"}
        for name in ("dispatch", "tasks", "exec", "triggers", "knowledge", "events", "context", "budget",
                     "credentials", "vault"):
            census = censuses[name]
            custodians.add(name)
            members.extend(lifecycle.ManifestMember(**member) for member in census.members)
            blobs.extend(lifecycle.ManifestBlob(custodian=name, name=blob) for blob in getattr(census, "blobs", ()))
        custodians.add("composer")  # no durable rows: in-memory eviction after COMMIT
        for custodian, census in censuses["extra"]:
            custodians.add(custodian.name)
            members.extend(lifecycle.ManifestMember(**member) for member in census.members)
            blobs.extend(lifecycle.ManifestBlob(custodian=custodian.name, name=blob) for blob in getattr(census, "blobs", ()))
        if not set(policy_erasure.required_custodians()) <= custodians:
            raise RetirementRefused("coverage", "the manifest does not cover every required custodian")
        return lifecycle.ErasureManifest(workspace=workspace, coverage_digest=policy_erasure.coverage_digest(),
            custodians=tuple(sorted(custodians)), members=tuple(members), blobs=tuple(blobs))

    async def _checks(self, uow, censuses: dict, store) -> None:
        await dispatch_erasure.check_dispatch_manifest(uow, censuses["dispatch"])
        await task_erasure.check_tasks_manifest(uow, censuses["tasks"])
        await exec_erasure.check_exec_manifest(uow, censuses["exec"], self.probe)
        await trigger_erasure.check_triggers_manifest(uow, censuses["triggers"])
        await knowledge_erasure.check_knowledge_manifest(uow, censuses["knowledge"])
        await credential_erasure.check_credentials_manifest(uow, censuses["credentials"], store)
        await vault_erasure.check_vault_manifest(uow, censuses["vault"], self.vault)
        await context_erasure.check_context_manifest(uow, censuses["context"])
        await budget_erasure.check_budget_manifest(uow, censuses["budget"])
        await events_erasure.check_events_manifest(uow, censuses["events"])
        for custodian, census in censuses["extra"]:
            await custodian.check(uow, census)

    # ------------------------------------------------------------------ after COMMIT

    async def _finish(self, principal, workspace_id: str, row: dict, store) -> RetirementReceipt:
        """Every purge in order, then the physical purge, then `erased`: after the promotion (done by the decision, or by
        `settle` when a resumed `retire` found its preparation). A step whose receipt is already recorded is not run
        again (its inputs, the workspace's status file among them, may be gone); the owner is told "erased" only
        when `mark_erased` found a receipt for every custodian of the frozen manifest and for the physical purge."""
        workspace = WorkspaceAttribution(workspace_id=workspace_id, client_id=principal.client_id,
            tenant_id=principal.tenant_id, subject_id=principal.subject_id, kind="user")
        done = set((row["custodian_receipts"] or {}).get("purges") or {})
        await self._purge_rows(principal, workspace, store, done)
        if "physical" not in done:
            document = await self._physical(principal, workspace, store, row)
            try:
                await self._record(principal, workspace, "physical", document)
            except Exception as error:
                raise RetirementIncomplete("physical", error) from error
        try:
            async with self.units(scope_of(principal)) as uow:
                await lifecycle.mark_erased(uow, workspace)
        except Exception as error:  # a database blip here must stay resumable: the retry skips every finished step
            raise RetirementIncomplete("erased", error) from error
        return self._receipt(await self._lifecycle(principal, workspace_id))

    @staticmethod
    def _report(retirement_id: str, censuses: dict) -> dict:
        """What the owner is told, frozen with the decision: complete or not, and every row kept and listed."""
        kept = WorkspaceRetirement._kept(censuses)
        complete = policy_erasure.erasure_complete(
            *(census for name, census in censuses.items() if name not in ("extra", "quality")),
            *(census for _, census in censuses["extra"]))
        return {"retirement_id": retirement_id, "complete": complete,
                "kept": {name: sorted(ids)[:500] for name, ids in kept.items()},
                "kept_counts": {name: len(ids) for name, ids in kept.items()}}

    @staticmethod
    def _receipt(row: dict) -> RetirementReceipt:
        receipts = row["custodian_receipts"] or {}
        decision = receipts.get("decision") or {}
        kept = {name: tuple(ids) for name, ids in (decision.get("kept") or {}).items()}
        blobs = ((receipts.get("purges") or {}).get("physical") or {}).get("blobs") or {}
        if blobs.get("kept"):
            kept["blobs"] = tuple(blobs["kept"])  # a frozen name some row still names: kept, never removed
        complete = bool(decision.get("complete")) and not kept and row["state"] == "erased"
        return RetirementReceipt(workspace_id=row["workspace_id"], retirement_id=row["retirement_id"],
                                 state=row["state"], complete=complete, kept=kept)

    @staticmethod
    def _kept(censuses) -> dict:
        kept = {}
        for name, census in (censuses or {}).items():
            if name in ("extra", "quality"):
                continue
            listed = tuple(getattr(census, "shared", ())) + tuple(getattr(census, "residue", ())) + tuple(
                getattr(census, "unattributed_runs", ())) + tuple(getattr(census, "unattributed", ()))
            if listed:
                kept[name] = listed
        for custodian, census in (censuses or {}).get("extra", ()):
            listed = tuple(getattr(census, "shared", ())) + tuple(getattr(census, "residue", ()))
            if listed:
                kept[custodian.name] = listed
        return kept

    @staticmethod
    def _document(result) -> dict:
        """A purge result as a JSON receipt: counts only (no id, no content)."""
        if result is None:
            return {}
        if dataclasses.is_dataclass(result):
            result = dataclasses.asdict(result)
        return json.loads(json.dumps(result, default=list, sort_keys=True))

    async def _record(self, principal, workspace, step: str, document) -> None:
        async with self.units(scope_of(principal)) as uow:
            await lifecycle.record_purge_receipt(uow, workspace, step, document)

    async def _physical(self, principal, workspace, store, row: dict) -> dict:
        """S9: the exact frozen names out of the artifact store (verified gone; a name some row still names is
        kept), then the workspace's own folder payloads (verified: only the writer lock inode remains)."""
        artifacts = getattr(getattr(self.kernel, "host", None), "artifacts", None)
        if artifacts is None or not callable(getattr(artifacts, "erase_names", None)):
            raise RetirementRefused("ports", "the artifact store cannot erase frozen names")
        names = [blob["name"] for blob in (row["manifest"] or {}).get("blobs", ())]
        try:
            blobs = await artifacts.erase_names(names)
            entries = await finish_thread(partial(store._purge_retired_payloads, workspace.workspace_id,
                                                  principal=principal_binding(principal)))
        except Exception as error:
            raise RetirementIncomplete("physical", error) from error
        return {"blobs": blobs, "tree_entries": entries}

    async def _purge_rows(self, principal, workspace, store, done=frozenset()) -> None:
        steps = self._steps(principal, workspace, store)
        for name in PURGE_ORDER:
            for receipt, step in steps.get(name, ()):
                if receipt in done:
                    continue
                try:
                    document = self._document(await step())
                    await self._record(principal, workspace, receipt, document)
                except RetirementRefused:
                    raise
                except Exception as error:
                    raise RetirementIncomplete(name, error) from error

    def _steps(self, principal, workspace, store) -> dict:
        """name -> [(receipt name, async callable)]. Each opens its own transaction; each is replay-safe."""
        scope = scope_of(principal)

        def in_unit(purge, *args):
            async def run():
                async with self.units(scope) as uow:
                    return await purge(uow, workspace, *args)
            return run

        async def runtime_purge():
            async with self.units(scope) as uow:
                erased = tables.erased_runs
                ids = tuple((await uow.session.execute(select(erased.c.run_id).where(
                    *in_scope(erased, uow.scope), erased.c.workspace_id == workspace.workspace_id))).scalars())
                live = tables.runs
                ids = tuple(sorted({*ids, *(await uow.session.execute(select(live.c.run_id).where(
                    *in_scope(live, uow.scope), live.c.workspace_id == workspace.workspace_id))).scalars()}))
                await run_erasure.purge_run_payloads(uow, run_erasure.RunClosure(workspace=workspace, run_ids=ids))

        early = [custodian for custodian in self.extra if getattr(custodian, "phase", None) == "quality"]
        late = [custodian for custodian in self.extra if custodian not in early]

        async def quality_erase():
            done = {custodian.label: self._document(await in_unit(custodian.purge)()) for custodian in early}
            if self.quality is None:
                return {**done, "payloads": False}
            from agentogami.capabilities.quality.models import QualityScope
            qscope = QualityScope(client_id=workspace.client_id, tenant_id=workspace.tenant_id,
                                  workspace_id=workspace.workspace_id, subject_id=workspace.subject_id)
            if not await self.quality.exists(qscope):
                return {**done, "payloads": False}
            refs = await asyncio.to_thread(composer_erasure.workspace_spec_refs, store, workspace.workspace_id)
            return {**done, "payloads": True, "worlds_closed": await self.quality.erase(qscope, refs)}

        async def composer_evict():
            return {"runtimes_evicted": await composer_erasure.evict_workspace_agents(
                self.spec_routes, store, workspace.workspace_id)}

        async def sandbox_forget():
            # S3-3 / a workspace's try-out conversations may hold uploads and results in the code sandbox. Their
            # folders are removed here, before the runs that name them are purged (`composer` precedes `runtime`). A
            # sidecar that cannot be reached is counted, not an error: it is gone with its container or its idle
            # reaper removes the folder within an hour (hosts/code_sandbox.py:forget_conversations).
            from agentogami.hosts.code_sandbox import conversation_key_of
            from agentogami.hosts.sandbox_files import workspace_conversations
            async with self.units(scope) as uow:
                found = await workspace_conversations(uow, workspace)
            return await self.code_sandbox.forget_conversations(
                [conversation_key_of(principal, session) for principal, session in found])

        async def developer_keys_retire():
            # The workspace's developer keys are revoked and its public address retired. The address row stays (the slug is
            # never reused) and a revoked key stays listed; the platform's gateway then answers a key of this workspace with its
            # one 401. Replay-safe: a second run changes nothing.
            from datetime import datetime, timezone
            from agentogami.kernel.policy.developer_keys import retire_workspace
            async with self.units(scope) as uow:
                return await retire_workspace(uow, client_id=workspace.client_id, workspace_id=workspace.workspace_id,
                                              by=principal.subject_id, now=datetime.now(timezone.utc))

        async def golive_erase():
            # The served agent (its containers, volumes and folder), the spool's requests and exports of the workspace
            # and its downloads. Raises while an eraser is not running or has not answered: the step stays without a receipt.
            if self.live_agents is None:
                return {"configured": False, "asked": False}
            return await self.live_agents.erase(workspace.workspace_id)

        async def live_mail_erase():
            # The platform's email relay ledger of the workspace and its staff-notice setting and record
            from pathlib import Path
            from agentogami.hosts.email_platform import erase_workspace_ledger
            from agentogami.hosts.live_notices import NOTICES, Notices
            root = Path(self.products.root)

            def erase():
                return {"ledger": erase_workspace_ledger(root, workspace.workspace_id),
                        "notices": Notices(root / NOTICES).erase(workspace.workspace_id)}
            return await asyncio.to_thread(erase)

        async def webhooks_erase():
            # The workspace's webhook triggers, their sealed signing secrets (in the trigger rows) and their deliveries. The
            # platform's accepting route then answers the old address as an unknown trigger (its one 401). Replay-safe.
            from agentogami.hosts.webhook_rows import purge_workspace
            async with self.units(scope) as uow:
                return await purge_workspace(uow, workspace.client_id, workspace.workspace_id)

        return {
            "developer_keys": [("developer_keys", developer_keys_retire)],
            "webhooks": [("webhooks", webhooks_erase)],
            "golive": [("golive", golive_erase)],
            "live_mail": [("live_mail", live_mail_erase)],
            "quality": [("quality", quality_erase)],
            "composer": [("composer", composer_evict), *([("code_sandbox", sandbox_forget)] if self.code_sandbox else [])],
            "policy": [("policy", in_unit(policy_erasure.purge_policy_rows))],
            "tasks": [("tasks", in_unit(task_erasure.purge_tasks_rows))],
            "triggers": [("triggers", in_unit(trigger_erasure.purge_trigger_rows))],
            "exec": [("exec", in_unit(exec_erasure.purge_exec_rows, self.probe))],
            "knowledge": [("knowledge", in_unit(knowledge_erasure.purge_knowledge_rows))],
            "credentials": [("credentials", in_unit(credential_erasure.purge_credentials, store))],
            "vault": [("vault", in_unit(vault_erasure.purge_vault_rows, self.vault))],
            "context": [("context", in_unit(context_erasure.purge_context_rows))],
            "budget": [("budget", in_unit(budget_erasure.purge_budget_rows))],
            "events": [("events", in_unit(events_erasure.purge_event_rows))],
            "extra": [(custodian.name, in_unit(custodian.purge)) for custodian in late],
            "dispatch": [("dispatch", in_unit(dispatch_erasure.purge_dispatch_rows))],
            "runtime": [("runtime", runtime_purge)],
        }

__all__ = ["PURGE_ORDER", "PersonMemory", "QualityDeletion", "RetirementBusy", "RetirementIncomplete", "RetirementReceipt", "RetirementRefused",
           "QualityFeedback", "RetirementUnknown", "WorkspaceRetirement", "prove_ports", "receipt_view", "refusal_view",
           "ERASED_NOTICE"]
