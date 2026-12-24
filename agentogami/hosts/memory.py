"""04.65 trusted folder/run adapter; no new authority endpoint.

The store behind it is either the brain's file store (`store`, tests and the product layer) or the agent's own
Postgres (`pg`, `capabilities/memory/pg_store.py`), which every served, exported and appliance host and the brain's
try-out have. The authority below is the same for both; only the five store calls differ (`_BoundMemory`, `_BoundPgMemory`).

Deploy IdentitySpec -> CurrentIdentity is the exact same membership truth as
authentication. The host injects that live authority, the scoped units and the
existing run fence; the model supplies neither roots, members nor principals.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import hashlib
import json
from urllib.parse import quote

from sqlalchemy import select

from agentogami.contracts import (ApprovalStatus, GuardViolation, NotFound,
    OperationStatus, PrincipalKind, RunFence, StaleGeneration, ToolOutcome)
from agentogami.capabilities.memory.pg_store import MemoryStoreError, WORLD_PREFIX, check_profile, world_namespace
try:  # the file store's error: the brain's package is absent from an exported agent
    from brain.ext.workspace import WorkspaceError
except ImportError:  # pragma: no cover - the exported agent
    WorkspaceError = MemoryStoreError
from agentogami.kernel.dispatch.tool_context import _ClientDepsBinding
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.authority import narrow_requester
from agentogami.kernel.policy.session_grants import human_session
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository, in_scope
from agentogami.capabilities.tasks.file_text import (MAX_READ_BYTES, MAX_SEARCH_RESULTS,
    replace_text, text_page)
from agentogami.capabilities.tasks.workspace import _path, _content, _credential, WorkspaceRefused
from agentogami.capabilities.memory.safety import _scan_memory_content

REFUSED = "Memory request refused; check folder access, path and current revision."
# A visitor the client's site identified (`hosts/delivery_widget.py` USER_PREFIX, minted only from the HMAC-signed
# identity) keeps a profile of their own; any `widget-` subject never writes the agent-wide folder.
_SIGNED_VISITOR = "widget-user:"
_VISITOR_PREFIXES = ("widget-user:", "widget-visitor:")
_PUBLICATION = ContextVar("memory_file_publication", default=None)


class ProfileRefused(GuardViolation):
    """A write the Postgres store would refuse (a path but MEMORY.md, text over the cap), refused in preparation: no operation
    is admitted, and dispatch shows the model this `model_reason` instead of its fixed sentence."""

    def __init__(self, reason):
        super().__init__(REFUSED)
        self.model_reason = reason


def _agent_of(session_id):
    """The designed agent whose memory a run reads. The brain's try-out session is `agent:<workspace id>`, or
    `agent:<workspace id>:<conversation>` after "Reset chat" (the host's own naming, `hosts/api.py`): one memory for both; a
    served, exported or appliance agent has one agent, named ''."""
    from agentogami.kernel.runtime.workspace_reads import try_out_session
    return try_out_session(session_id)[len("agent:"):] if session_id.startswith("agent:") else ""


def _message_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":")).encode("utf-8")).hexdigest()


async def _messages(uow, run):
    return (await uow.session.execute(select(tables.messages.c.idx, tables.messages.c.payload).where(
        *in_scope(tables.messages, uow.scope), tables.messages.c.run_id == run.run_id)
        .order_by(tables.messages.c.idx))).mappings().all()


def _full_read(rows, folder, path, row):
    """Reuse 04.48 TaskFilePreflight.full_read's persisted page-coverage proof.

    Hermes file_tools_read_tracking/_stale_overwrite_blocker, adapted to the
    memory version. Neither model-supplied hashes nor an in-process cache can
    stand in for complete accepted READ results in this actual run's history.
    """
    from agentogami.capabilities.memory.models import ReadInput
    calls, covered, sources = {}, [], {}
    total = max(1, len(row["content"].splitlines(keepends=True)))
    for stored in rows:
        payload = stored["payload"]
        for part in payload.get("parts", []):
            key = part.get("tool_call_id")
            if (payload.get("kind") == "response" and part.get("part_kind") == "tool-call"
                    and part.get("tool_name") == "memory_read"):
                try:
                    args = part["args"]
                    args = ReadInput.model_validate(json.loads(args) if isinstance(args, str) else args)
                except (ValueError, TypeError, KeyError):
                    continue
                if args.folder == folder and args.path.casefold() == path.casefold():
                    calls[key] = args, stored
            elif (payload.get("kind") == "request" and part.get("part_kind") == "tool-return"
                    and part.get("tool_name") == "memory_read" and key in calls):
                args, call = calls.pop(key)
                expected = {**{key: value for key, value in row.items() if key != "content"},
                    **text_page(row["content"], offset=args.offset, limit=args.limit)}
                if part.get("content") != expected or expected["cropped"]:
                    continue
                if expected["total_lines"] == 0:
                    covered.append((1, 1))
                elif expected["end_offset"] > expected["offset"]:
                    covered.append((expected["offset"], expected["end_offset"] - 1))
                for source in (stored, call):
                    sources[source["idx"]] = _message_hash(source["payload"])
    frontier = 1
    for start, end in sorted(covered):
        if start > frontier:
            break
        frontier = max(frontier, end + 1)
    if frontier <= total:
        raise GuardViolation("read the complete current memory file first")
    return [{"idx": idx, "hash": digest} for idx, digest in sorted(sources.items())]


class MemoryHost:
    def __init__(self, store, *, units, fence, authority, clock, pg=None, world=None):
        """`world` is the test world of a world kernel (`open_kernel(_test_world=...)`, a self-test case), never set
        anywhere else: its notes live in Postgres under `world:<the case session>` (`_namespace`), and the world's own person
        counts as a person who may write their own folder (`_world_person`)."""
        if store is None and pg is None:
            raise ValueError("memory host needs a store")
        if world is not None and pg is None:
            raise ValueError("a test world's memory needs the Postgres store")
        self.store, self.pg, self.units, self.fence, self.authority = store, pg, units, fence, authority
        self.clock = clock
        self.world = world

        async def bind(identity):
            await self._requester(identity.principal)
            async with self.units(scope_of(identity.principal)) as uow:
                run = await uow.runs.get(identity.run_id)
                self._same_run(run, identity)
                messages = await _messages(uow, run)
            if self._uses_pg(identity.session_id):
                return _BoundPgMemory(self, identity, messages, asyncio.get_running_loop())
            self._namespace(identity)   # A session that names a world's namespace is refused on the file store too
            return _BoundMemory(self, identity, messages)

        def unbound(identity):
            raise GuardViolation(REFUSED)

        self.binding = _ClientDepsBinding(unbound, _bind_async=bind, _volatile=self.index)

    def _client_binding(self, original):
        """04.65: preserve brain/client services outside trusted memory calls."""
        from agentogami.kernel.dispatch.tool_context import bind_client_deps
        async def bind(identity):
            authority, call = namespace_context()
            if authority is not None and authority.capability == "memory":
                # namespace.key is the SDK call key, not the persisted run id.
                # The immutable RunIdentity is dispatch's durable binding.
                if (not authority.active or authority.deps.identity != identity or authority.cancelled()
                        or authority.deps.stop.is_set()
                        or (call is not None and (not call.active or call.authority is not authority
                            or call.task is not asyncio.current_task()))):
                    raise GuardViolation(REFUSED)
                return await bind_client_deps(self.binding, identity)
            return await bind_client_deps(original, identity)
        def unbound(identity):
            raise GuardViolation(REFUSED)
        return _ClientDepsBinding(unbound, _bind_async=bind,
            _volatile=original._volatile if isinstance(original, _ClientDepsBinding) else None)

    async def index(self, identity, messages):
        """04.66: the actual run selects its immutable session snapshot. (M5): compose sends it as the last system part of
        each request (`context/tail.RequestTail._with_memory`), never as a stored statement (`memory_index` marks it)."""
        async def authorized():
            return await self._read_allowed(identity, "memory_read")

        if self.world is not None and identity.parent_run_id is not None:
            return None   # A helper's child run in a world holds no memory (its session is not the case's)
        if not await authorized():
            return None
        if self._uses_pg(identity.session_id):
            async def check_async():
                if not await authorized():
                    raise GuardViolation(REFUSED)

            try:
                snapshot = await self.pg.session_index(identity.principal, identity.session_id,
                    check=check_async, agent=self._namespace(identity))
            except MemoryStoreError:
                raise GuardViolation(REFUSED) from None
            if not await authorized():
                raise GuardViolation(REFUSED)
            return snapshot.render()
        loop = asyncio.get_running_loop()

        def check():
            if not asyncio.run_coroutine_threadsafe(authorized(), loop).result():
                raise GuardViolation(REFUSED)

        snapshot = await asyncio.to_thread(self.store._memory_session_index,
            identity.principal, identity.session_id, check=check)
        check_allowed = await authorized()
        if not check_allowed:
            raise GuardViolation(REFUSED)
        return snapshot.render()

    index.memory_index = True   # Compose routes this volatile to the memory system part

    def _uses_pg(self, session_id):
        """The agent's own Postgres serves every host without the product layer's file folders, and the brain's
        try-out of a designed agent (`agent:<workspace>` sessions) in a host that has them; the brain's own runs and the
        product layer's keep their file folders. a test world always uses Postgres, under its own namespace."""
        return self.pg is not None and (self.world is not None or self.store is None or session_id.startswith("agent:"))

    def _namespace(self, identity):
        """The `agent` column a run's notes live under. in a world kernel, `world:<the case session>` (a helper's child
        run there holds none); everywhere else 's (`_agent_of`), and a session that would name a world's is refused, so
        nothing outside a test world can read or write a world's notes."""
        if self.world is not None:
            if identity.parent_run_id is not None:
                raise GuardViolation(REFUSED)
            return world_namespace(identity.session_id)
        agent = _agent_of(identity.session_id)
        if agent.casefold().startswith(WORLD_PREFIX):
            raise GuardViolation(REFUSED)
        return agent

    def _world_person(self, run):
        """In a world kernel only, the world's own person (its scope's client, tenant and subject, a user) in a root run:
        the self-test stands for that signed-in person, as the served agent would serve them. Never outside a world."""
        if self.world is None:
            return False
        scope = self.world.scope
        principal = run.principal
        return (run.parent_run_id is None and principal.kind is PrincipalKind.USER
                and (principal.client_id, principal.tenant_id, principal.subject_id)
                    == (scope.client_id, scope.tenant_id, scope.subject_id))

    async def _may_write_own(self, uow, run):
        """Who may write their own `user` folder: 's person session, or 's world person."""
        return self._world_person(run) or await self._person_session(uow, run)

    def owns(self, bound):
        return isinstance(bound, _BoundMemory) and bound.host is self

    def _publish(self, action):
        publication = _PUBLICATION.get()
        if publication is None or authorized_action() != action:
            raise GuardViolation(REFUSED)
        return publication()

    async def _member(self, principal):
        current = await self.authority.current(principal.client_id, principal.tenant_id, principal.subject_id)
        if (current is None or current.principal.kind is not PrincipalKind.USER
                or current.principal != principal):
            raise GuardViolation(REFUSED)
        return current

    async def _requester(self, principal):
        """04.81: requester READ/context authority, never human write/reviewer authority."""
        if principal.kind is not PrincipalKind.TRIGGER:
            return await self._member(principal)
        current = narrow_requester(principal, await self.authority.current(
            principal.client_id, principal.tenant_id, principal.subject_id))
        if current is None:
            raise GuardViolation(REFUSED)
        return current

    async def _read_allowed(self, identity, tool):
        async with self.units(scope_of(identity.principal)) as uow:
            run = await uow.runs.get(identity.run_id)
            self._same_run(run, identity)
            requester = await self._requester(run.principal)
            # The client volatile callback and current-authority lookup can
            # consume the lease. Fence after them, before file I/O or delivery.
            run = await self.fence(uow, RunFence(run_id=run.run_id, generation=identity.generation))
            self._same_run(run, identity)
            now = self.clock()
            active = run.active_time_s + (0 if run.active_since is None else (now - run.active_since).total_seconds())
            if now >= run.deadline or active >= run.scope.limits.active_time_s:
                raise GuardViolation(REFUSED)
            return ("memory.read" in (run.principal.scopes & requester.principal.scopes)
                    and tool in run.scope.allowed_tools)

    @staticmethod
    def _same_run(run, identity):
        if (run.principal != identity.principal or run.run_id != identity.run_id
                or run.session_id != identity.session_id or run.root_run_id != identity.root_run_id
                or run.parent_run_id != identity.parent_run_id or run.generation != identity.generation):
            raise GuardViolation(REFUSED)

    async def can_write(self, identity):
        try:
            await self._member(identity.principal)
            async with self.units(scope_of(identity.principal)) as uow:
                run = await uow.runs.get(identity.run_id)
                self._same_run(run, identity)
                return "memory.write" in run.principal.scopes and await self._may_write_own(uow, run)
        except (GuardViolation, NotFound):
            return False

    @staticmethod
    async def _person_session(uow, run):
        """A person writes their own folder from a session this host authenticated (`human_session`: staff), or, as
        a root run, as a signed-in visitor the client's site identified (`widget-user:`). The widget start labels a visitor's
        input `unclassified` on purpose, so that label cannot be the test; the subject is minted only from the HMAC-signed
        identity, and the host's own authority record must still list it (`_member`). An anonymous `widget-visitor:` is
        neither: it holds no memory scope and no tool."""
        if await human_session(uow, run):
            return True
        return (run.parent_run_id is None and run.principal.kind is PrincipalKind.USER
                and run.principal.subject_id.startswith(_SIGNED_VISITOR))

    async def _write_check(self, uow, run, bound, action):
        # Re-enter the SAME run fence while the file writer is held. Clock
        # expiry during lock/I/O waits must prevent the manifest publication.
        run = await self.fence(uow, RunFence(run_id=run.run_id, generation=action.generation))
        self._same_run(run, bound.identity)
        await self._member(run.principal)
        revision = await current_revision(uow)
        now = self.clock()
        active = run.active_time_s + (0 if run.active_since is None else (now - run.active_since).total_seconds())
        if (revision is None or revision.revision != run.policy_revision
                or now >= run.deadline or active >= run.scope.limits.active_time_s
                or "memory.write" not in run.principal.scopes):
            raise GuardViolation(REFUSED)
        authority, call = namespace_context()
        if (authority is None or call is None or not authority.active or not call.active
                or authority.capability != "memory" or authority.cancelled()
                or authority.deps.stop.is_set() or authorized_action() != action
                or action.prepared.call_key[0] != run.run_id or action.generation != run.generation
                or run.cancel_requested
                or not await (human_session(uow, run) if action.prepared.args["folder"] == "tenant"
                              else self._may_write_own(uow, run))):
            raise GuardViolation(REFUSED)
        operation = await OperationRepository(uow.session, uow.scope).get(action.prepared.op_id)
        if (operation.status is not OperationStatus.ADMITTED or operation.run_id != run.run_id
                or operation.tool not in {"memory_write", "memory_edit"} or operation.tool_version != "1"
                or operation.tool != action.prepared.tool or operation.tool_call_id != action.prepared.call_key[1]
                or operation.digest != action.prepared.digest or operation.args != action.prepared.args
                or operation.preconditions != action.prepared.preconditions
                or operation.resource_key != action.prepared.resource_key
                or operation.idempotency_key != action.idempotency_key
                or operation.approval_id != action.approval_id or operation.generation != action.generation):
            raise GuardViolation(REFUSED)
        facts = action.prepared.preconditions
        sources = {entry["idx"]: entry["hash"] for entry in facts["read_sources"]}
        if facts["base_version"] is not None and not sources:
            raise GuardViolation(REFUSED)
        actual = {entry["idx"]: _message_hash(entry["payload"]) for entry in await _messages(uow, run)
                  if entry["idx"] in sources}
        if actual != sources:
            raise GuardViolation("memory read evidence changed")
        if action.prepared.args["folder"] == "tenant":
            if action.approval_id is None or action.grant_id is not None:
                raise GuardViolation(REFUSED)
            approval = await ApprovalRepository(uow.session, uow.scope).get(action.approval_id)
            reviewer = await self.authority.current(run.client_id, run.tenant_id, approval.decided_by)
            if (approval.status is not ApprovalStatus.CONSUMED or approval.op_id != operation.op_id
                    or approval.digest != operation.digest or approval.tool_version != operation.tool_version
                    or approval.policy_revision != revision.revision
                    or approval.requested_by != run.principal.subject_id or reviewer is None
                    or reviewer.principal.kind is not PrincipalKind.USER
                    or (reviewer.principal.client_id, reviewer.principal.tenant_id, reviewer.principal.subject_id)
                        != (run.client_id, run.tenant_id, approval.decided_by)
                    or not (reviewer.roles & approval.reviewers.roles)
                    or (approval.reviewers.not_requester and approval.decided_by == approval.requested_by)):
                raise GuardViolation(REFUSED)


class _BoundMemory:
    def __init__(self, host, identity, messages):
        self.host, self.identity, self.messages = host, identity, messages

    def resource(self, folder, path):
        principal = self.identity.principal
        # Operations/resource serialization is already scoped by client+tenant;
        # the owner segment distinguishes a person's folder from tenant files.
        owner = [folder]
        if folder == "user":
            owner.append(principal.subject_id)
        else:
            owner.append(principal.tenant_id)
        return "mem:" + "/".join(quote(part, safe="") for part in owner) + ":" + quote(_path(path).casefold(), safe="/")

    # The store calls: the file store's blocking ones run in a worker thread (`_BoundPgMemory` overrides them).
    def _row_sync(self, folder, path):
        return self.host.store.memory_read(self.identity.principal, folder, path)

    async def _row(self, folder, path):
        return await asyncio.to_thread(self.host.store.memory_read, self.identity.principal, folder, path)

    async def _paths(self, folder):
        return await asyncio.to_thread(self.host.store.memory_paths, self.identity.principal, folder)

    async def _known_receipt(self, facts, key):
        return await asyncio.to_thread(self.host.store.memory_receipt, self.identity.principal,
            facts["folder"], facts["path"], facts["result_content"], expected_version=facts["base_version"], key=key)

    def _profile_check(self, folder, path, content):
        """The file store keeps free files (the brain's); the Postgres store keeps one short profile (`_BoundPgMemory`)."""

    def prepare(self, args):
        self._profile_check(args.folder, args.path, None)
        if args.folder == "tenant" and self.identity.principal.subject_id.startswith(_VISITOR_PREFIXES):
            # A visitor never writes the agent's notes. Refused before an approval could be asked of staff.
            raise GuardViolation(REFUSED)
        row = self._row_sync(args.folder, _path(args.path))
        version = None if row is None else row["version"]
        sources = [] if row is None else _full_read(self.messages, args.folder, args.path, row)
        if hasattr(args, "content"):
            if args.base_version != version:
                raise GuardViolation("memory revision changed; read it again")
            content = args.content
        else:
            if row is None:
                raise GuardViolation(REFUSED)
            content = replace_text(row["content"], args.old, args.new, replace_all=args.replace_all)
        _content(content, strict=True)   # a memory note keeps the stricter guard (B2-02 is the task workspace)
        self._profile_check(args.folder, args.path, content)
        if _scan_memory_content(content) is not None:
            raise GuardViolation(REFUSED)
        return {"folder": args.folder, "path": args.path, "base_version": version, "read_sources": sources,
                "previous_content": None if row is None else row["content"], "result_content": content}

    async def read(self, args):
        from agentogami.capabilities.memory.models import ReadInput
        args = ReadInput.model_validate(dict(args)).model_dump()
        if not await self.host._read_allowed(self.identity, "memory_read"):
            raise GuardViolation(REFUSED)
        row = await self._row(args["folder"], _path(args["path"]))
        if row is None:
            return ToolOutcome.success(model_result={"kind": "missing"})
        page = text_page(row.pop("content"), offset=args["offset"], limit=args["limit"])
        return ToolOutcome.success(model_result={**row, **page})

    async def search(self, args):
        if not await self.host._read_allowed(self.identity, "memory_search"):
            raise GuardViolation(REFUSED)
        if _credential(args["query"]):
            return ToolOutcome.no_effect_failure(model_result=REFUSED)
        matches, size = [], 0
        paths = await self._paths(args["folder"])
        for path in paths:
            row = await self._row(args["folder"], path)
            for number, line in enumerate(row["content"].splitlines(), 1):
                if args["query"] not in line:
                    continue
                match = {"path": path, "line": number, "content": line[:500]}
                # P65: the real UTF-8 size; json.dumps' default \uXXXX escaping would count a Persian line three times over.
                size += len(json.dumps(match, ensure_ascii=False).encode("utf-8"))
                if len(matches) >= MAX_SEARCH_RESULTS or size > MAX_READ_BYTES:
                    return ToolOutcome.success(model_result={"matches": matches, "truncated": True})
                matches.append(match)
        return ToolOutcome.success(model_result={"matches": matches, "truncated": False})

    async def _commit(self, uow, run, action, facts):
        loop = asyncio.get_running_loop()

        def check():
            future = asyncio.run_coroutine_threadsafe(self.host._write_check(uow, run, self, action), loop)
            future.result()

        def publication():
            # Resumed legacy approvals use stored preparation; scan
            # their result too, inside the existing worker thread.
            if _scan_memory_content(facts["result_content"]) is not None:
                raise GuardViolation(REFUSED)
            return self.host.store.memory_commit(self.identity.principal,
                facts["folder"], facts["path"], facts["result_content"],
                expected_version=facts["base_version"], key=action.idempotency_key,
                run_id=self.identity.run_id, check=check)

        token = _PUBLICATION.set(publication)
        try:
            return await asyncio.to_thread(self.host._publish, action)
        finally:
            _PUBLICATION.reset(token)

    async def publish_file(self, action):
        """Publish the prepared memory file through the scoped file-store writer."""
        facts = action.prepared.preconditions

        async def known_receipt():
            return await self._known_receipt(facts, action.idempotency_key)

        try:
            if authorized_action() != action:
                raise GuardViolation(REFUSED)
            if self.resource(facts["folder"], facts["path"]) != action.prepared.resource_key:
                raise GuardViolation(REFUSED)
            async with self.host.units(scope_of(self.identity.principal)) as uow:
                run = await self.host.fence(uow, RunFence(run_id=self.identity.run_id, generation=action.generation))
                await self.host._write_check(uow, run, self, action)
                result = await self._commit(uow, run, action, facts)
            return ToolOutcome.success(receipt=result, model_result=result)
        except (GuardViolation, WorkspaceError, MemoryStoreError, WorkspaceRefused, NotFound, StaleGeneration):
            # I7: a prior same-key publication outranks a local refusal/lost
            # acknowledgement. Reading its receipt is observation, not a new
            # write after revocation/lease expiry. An unreadable journal leaves
            # uncertainty; it can never prove that no effect occurred.
            if authorized_action() == action:
                try:
                    receipt = await known_receipt()
                except (WorkspaceError, MemoryStoreError, OSError, ValueError, KeyError, TypeError):
                    return ToolOutcome.uncertain(model_result="Memory receipt is unavailable.")
                if receipt is not None:
                    return ToolOutcome.success(receipt=receipt, model_result=receipt)
            return ToolOutcome.no_effect_failure(model_result=REFUSED)


class _BoundPgMemory(_BoundMemory):
    """The same bound authority over the agent's own Postgres. Reads are awaited on the loop; `prepare` is called by
    dispatch in a worker thread, so its one read goes back to the loop; the publication awaits the store with an async check."""

    def __init__(self, host, identity, messages, loop):
        super().__init__(host, identity, messages)
        self.loop, self.agent = loop, host._namespace(identity)

    def resource(self, folder, path):
        principal = self.identity.principal
        owner = [folder]
        owner.append(principal.subject_id if folder == "user" else principal.tenant_id)
        if self.agent:  # two designed agents of one workspace owner never serialize on each other's rows
            owner.insert(1, self.agent)
        return "mem:" + "/".join(quote(part, safe="") for part in owner) + ":" + quote(_path(path).casefold(), safe="/")

    def _profile_check(self, folder, path, content):
        try:
            check_profile(folder, path, content)
        except MemoryStoreError as error:
            raise ProfileRefused(str(error)) from None

    def _row_sync(self, folder, path):
        future = asyncio.run_coroutine_threadsafe(self._row(folder, path), self.loop)
        try:
            return future.result()
        except MemoryStoreError:
            raise GuardViolation(REFUSED) from None

    async def _row(self, folder, path):
        return await self.host.pg.memory_read(self.identity.principal, folder, path, agent=self.agent)

    async def _paths(self, folder):
        return await self.host.pg.memory_paths(self.identity.principal, folder, agent=self.agent)

    async def _known_receipt(self, facts, key):
        return await self.host.pg.memory_receipt(self.identity.principal, facts["folder"], facts["path"],
            facts["result_content"], expected_version=facts["base_version"], key=key, agent=self.agent)

    async def _commit(self, uow, run, action, facts):
        if _scan_memory_content(facts["result_content"]) is not None:
            raise GuardViolation(REFUSED)
        if authorized_action() != action:
            raise GuardViolation(REFUSED)

        async def check():
            await self.host._write_check(uow, run, self, action)

        return await self.host.pg.memory_commit(self.identity.principal, facts["folder"], facts["path"],
            facts["result_content"], expected_version=facts["base_version"], key=action.idempotency_key,
            run_id=self.identity.run_id, check=check, agent=self.agent)
