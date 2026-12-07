"""/ design 8.1, 10.1: the memory files of a built agent in its own Postgres (schema `cap_memory`, migration 0045).

The same five operations the file store (`brain.ext.workspace.WorkspaceStore.memory_*`) gives `hosts.memory.MemoryHost`,
over three tables, so a served agent, an exported project, the appliance and the brain's try-out all have per-person
memory without the brain's product layer. This module is the ONLY writer of `cap_memory` (`state/writers.py`).

Ownership is derived here from the run's principal and never from an argument: the `user` folder's owner is
`principal.subject_id`, the agent-wide `tenant` folder's owner is '', and every statement filters by client, tenant,
agent, folder and owner together, so person A cannot read or replace person B's rows however the call is made.

Ported from hermes-agent@89a6e05d tools/memory_tool_store.py:MemoryStore (load_from_disk's frozen snapshot, the caps
1375 / 2200 and the strict scan on load) through our file store `WorkspaceStore.memory_*`, with changes: rows instead of
files, one transaction per publication (receipt and current pointer commit together or not at all), compare-and-set on the
version column instead of a file lock, and an async interface so the one database engine of the process is shared.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentogami.contracts import Scope
from agentogami.capabilities.memory import tables as t
from agentogami.capabilities.memory.index import INDEX_CAPS, IndexFile, SessionIndex
from agentogami.capabilities.memory.safety import _scan_memory_content

# A person has ONE short profile, MEMORY.md, and the agent one short file of notes. The caps are Hermes's own
# (INDEX_CAPS: USER 1375 characters, MEMORY 2200; OBSERVED hermes-agent@89a6e05d tools/memory_tool_store.py MemoryStore.__init__),
# and bind when the file is written, not only when a snapshot is cropped. With one file forgetting is one edit, a search is
# tiny, and there is no file-count race.
PROFILE = "MEMORY.md"
PROFILE_ONLY = "this agent keeps one short profile per person, MEMORY.md"
_FIELDS = ("path", "version", "sha256", "size", "run_id", "person", "client_id", "tenant_id", "previous")
_ROW = ("path", "version", "sha256", "size", "run_id", "person", "previous")


class MemoryStoreError(Exception):
    """A memory store refusal; the host answers every one with the one fixed refusal text."""


def check_profile(folder: str, path: str, content: str | None = None) -> None:
    """Refuse (with the plain words the model is shown) any path but MEMORY.md and any text over the folder's cap, in characters."""
    if path != PROFILE:
        raise MemoryStoreError(PROFILE_ONLY)
    cap = INDEX_CAPS.get(folder)
    if cap is None:
        raise MemoryStoreError("memory folder refused")
    if content is not None and len(content) > cap:
        raise MemoryStoreError(f"{PROFILE} would be {len(content)} characters; the limit is {cap}: shorten it and write again")


def fingerprint(folder: str, path: str, content: str, expected_version: str | None) -> str:
    return hashlib.sha256(json.dumps([folder, path, content, expected_version], ensure_ascii=False).encode("utf-8")).hexdigest()


class PgMemoryStore:
    """`units(scope)` is the process's unit-of-work factory; each call opens its own unit (one session per unit)."""

    def __init__(self, units):
        self.units = units

    @staticmethod
    def _root(principal, folder: str, agent: str):
        if folder not in ("user", "tenant"):
            raise MemoryStoreError("memory folder refused")
        parts = [principal.client_id, principal.tenant_id]
        if folder == "user":
            parts.append(principal.subject_id)
        if any(type(part) is not str or not part.strip() for part in parts) or type(agent) is not str:
            raise MemoryStoreError("memory owner refused")
        owner = principal.subject_id if folder == "user" else ""
        return {"client_id": principal.client_id, "tenant_id": principal.tenant_id, "agent": agent,
                "folder": folder, "owner": owner}

    @staticmethod
    def _where(table, root):
        return [table.c[name] == value for name, value in root.items()]

    @staticmethod
    def _scope(principal) -> Scope:
        return Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)

    @staticmethod
    def _public(row, principal):
        out = {name: row[name] for name in _ROW}
        out.update(client_id=principal.client_id, tenant_id=principal.tenant_id)
        return {name: out[name] for name in _FIELDS}

    async def _read(self, session, principal, folder, path, agent):
        root = self._root(principal, folder, agent)
        row = (await session.execute(select(t.files).where(*self._where(t.files, root),
            t.files.c.path_key == path.casefold()))).mappings().first()
        if row is None:
            return None
        if hashlib.sha256(row["content"].encode("utf-8")).hexdigest() != row["sha256"]:
            raise MemoryStoreError("memory revision differs from index")
        return {**self._public(row, principal), "content": row["content"]}

    async def memory_read(self, principal, folder: str, path: str, *, agent: str = ""):
        async with self.units(self._scope(principal)) as uow:
            return await self._read(uow.session, principal, folder, path, agent)

    async def memory_paths(self, principal, folder: str, *, agent: str = ""):
        root = self._root(principal, folder, agent)
        async with self.units(self._scope(principal)) as uow:
            rows = await uow.session.execute(select(t.files.c.path).where(*self._where(t.files, root))
                .order_by(t.files.c.path_key))
            return tuple(rows.scalars().all())

    async def _receipt(self, session, principal, folder, path, content, expected_version, key, agent):
        root = self._root(principal, folder, agent)
        saved = (await session.execute(select(t.receipts).where(*self._where(t.receipts, root),
            t.receipts.c.key == key))).mappings().first()
        if saved is None:
            return None
        if saved["fingerprint"] != fingerprint(folder, path, content, expected_version):
            raise MemoryStoreError("memory receipt binding changed")
        result = saved["result"]
        if (not isinstance(result, dict) or result.get("client_id") != principal.client_id
                or result.get("tenant_id") != principal.tenant_id or result.get("person") != principal.subject_id
                or result.get("folder") != folder or result.get("path") != path):
            raise MemoryStoreError("memory receipt binding changed")
        return result

    async def memory_receipt(self, principal, folder, path, content, *, expected_version, key, agent: str = ""):
        """Observe a prior publication; no new mutation authority is exercised."""
        async with self.units(self._scope(principal)) as uow:
            return await self._receipt(uow.session, principal, folder, path, content, expected_version, key, agent)

    async def memory_commit(self, principal, folder: str, path: str, content: str, *, expected_version, key: str,
                            run_id: str, check: Callable[[], Awaitable[None]], agent: str = ""):
        """One transaction: the current-file pointer and the receipt land together, or neither does. `check` is the
        host's fresh authority check, awaited after the first read and again just before the writes.

        A write to the person's folder also drops ALL of that person's stored conversation snapshots for this agent, the
        writing conversation's included, in the same transaction: an earlier profile text (one forgotten fact, or all of
        it) is not kept in `session_indexes`. The cost is one prompt-cache miss: the next request recaptures."""
        root = self._root(principal, folder, agent)
        check_profile(folder, path, content)
        encoded = content.encode("utf-8")
        async with self.units(self._scope(principal)) as uow:
            session = uow.session
            old_receipt = await self._receipt(session, principal, folder, path, content, expected_version, key, agent)
            if old_receipt is not None:
                return old_receipt
            await check()  # fresh host authority, through publication
            old = (await session.execute(select(t.files.c.version).where(*self._where(t.files, root),
                t.files.c.path_key == path.casefold()))).scalar_one_or_none()
            if old != expected_version:
                raise MemoryStoreError("memory revision changed; read it again")
            version = hashlib.sha256(key.encode("utf-8")).hexdigest()
            row = {"path": path, "version": version, "sha256": hashlib.sha256(encoded).hexdigest(),
                   "size": len(encoded), "run_id": run_id, "person": principal.subject_id,
                   "client_id": principal.client_id, "tenant_id": principal.tenant_id, "previous": expected_version}
            values = {**root, "path_key": path.casefold(), "path": path, "version": version, "sha256": row["sha256"],
                      "size": row["size"], "content": content, "run_id": run_id, "person": principal.subject_id,
                      "previous": expected_version}
            if old is None:
                landed = (await session.execute(pg_insert(t.files).values(**values).on_conflict_do_nothing()
                    .returning(t.files.c.path_key))).first()
            else:
                changing = {name: values[name] for name in ("path", "version", "sha256", "size", "content", "run_id",
                                                          "person", "previous")}
                changing["updated_at"] = func.now()
                landed = (await session.execute(update(t.files).where(*self._where(t.files, root),
                    t.files.c.path_key == path.casefold(), t.files.c.version == expected_version).values(**changing)
                    .returning(t.files.c.path_key))).first()
            if landed is None:
                raise MemoryStoreError("memory revision changed; read it again")  # a concurrent writer won
            result = {"folder": folder, **row}
            await session.execute(pg_insert(t.receipts).values(**root, key=key,
                fingerprint=fingerprint(folder, path, content, expected_version), result=result))
            if folder == "user":
                await session.execute(delete(t.session_indexes).where(
                    t.session_indexes.c.client_id == principal.client_id, t.session_indexes.c.tenant_id == principal.tenant_id,
                    t.session_indexes.c.agent == agent, t.session_indexes.c.owner == principal.subject_id))
            await check()
            return result

    async def session_index(self, principal, session_id: str, *, check: Callable[[], Awaitable[None]],
                            agent: str = "") -> SessionIndex:
        """04.66: derived context metadata, never an editable memory file. Captured once per session and kept; a
        corrupt or tampered record is refused, never silently recaptured."""
        scope = self._scope(principal)
        if type(session_id) is not str or not session_id:
            raise MemoryStoreError("memory session index refused")
        key = {"client_id": principal.client_id, "tenant_id": principal.tenant_id, "agent": agent,
               "owner": principal.subject_id, "session_id": session_id}
        async with self.units(scope) as uow:
            session = uow.session
            await check()
            record = (await session.execute(select(t.session_indexes).where(
                *[t.session_indexes.c[name] == value for name, value in key.items()]))).mappings().first()
            if record is None:
                files = {}
                for folder, cap in INDEX_CAPS.items():
                    row = await self._read(session, principal, folder, "MEMORY.md", agent)
                    await check()
                    content = "" if row is None else row.pop("content")
                    if _scan_memory_content(content) is not None:  # the entire byte-bounded source, before the cap
                        raise MemoryStoreError("memory session index refused")
                    files[folder] = IndexFile(revision=row, content=content[:cap], truncated=len(content) > cap)
                snapshot = SessionIndex(format=1, client_id=principal.client_id, tenant_id=principal.tenant_id,
                    subject_id=principal.subject_id, session_id=session_id, **files)
                # Cropping can create a threat pattern absent from the full source: refuse the candidate whole.
                for folder in INDEX_CAPS:
                    if _scan_memory_content(getattr(snapshot, folder).content) is not None:
                        raise MemoryStoreError("memory session index refused")
                await session.execute(pg_insert(t.session_indexes).values(**key,
                    snapshot=snapshot.model_dump(mode="json"),
                    snapshot_sha256=hashlib.sha256(snapshot.model_dump_json().encode("utf-8")).hexdigest()
                ).on_conflict_do_nothing())
                record = (await session.execute(select(t.session_indexes).where(
                    *[t.session_indexes.c[name] == value for name, value in key.items()]))).mappings().one()
            snapshot = SessionIndex.model_validate(record["snapshot"])
            if record["snapshot_sha256"] != hashlib.sha256(snapshot.model_dump_json().encode("utf-8")).hexdigest():
                raise MemoryStoreError("memory session index checksum differs")
            if (snapshot.client_id, snapshot.tenant_id, snapshot.subject_id, snapshot.session_id) != (
                    principal.client_id, principal.tenant_id, principal.subject_id, session_id):
                raise MemoryStoreError("memory session index refused")
            # A stored snapshot is still untrusted: refuse it if it now matches a threat pattern.
            for folder in INDEX_CAPS:
                if _scan_memory_content(getattr(snapshot, folder).content) is not None:
                    raise MemoryStoreError("memory session index refused")
            await check()
            return snapshot

    # --- erasure: the only deletes of cap_memory --------------------------------------------------------

    async def forget_person(self, client_id: str, tenant_id: str, subject_id: str, *, agent: str | None = None):
        """Delete one person's memory: their files, receipts and conversation snapshots (every agent of the tenant
        when `agent` is None). The agent-wide `tenant` folder is never touched here. Returns the row counts."""
        if not all(type(v) is str and v.strip() for v in (client_id, tenant_id, subject_id)):
            raise MemoryStoreError("memory owner refused")
        scope = Scope(client_id=client_id, tenant_id=tenant_id)
        async with self.units(scope) as uow:
            counts = {}
            for table in (t.files, t.receipts):
                cond = [table.c.client_id == client_id, table.c.tenant_id == tenant_id, table.c.folder == "user",
                        table.c.owner == subject_id]
                if agent is not None:
                    cond.append(table.c.agent == agent)
                counts[table.name] = (await uow.session.execute(delete(table).where(*cond))).rowcount
            cond = [t.session_indexes.c.client_id == client_id, t.session_indexes.c.tenant_id == tenant_id,
                    t.session_indexes.c.owner == subject_id]
            if agent is not None:
                cond.append(t.session_indexes.c.agent == agent)
            counts["session_indexes"] = (await uow.session.execute(delete(t.session_indexes).where(*cond))).rowcount
            return counts

    async def erase_workspace(self, client_id: str, tenant_id: str, workspace_id: str):
        """Delete everything the designed agent of one workspace remembered (its try-out's people and agent-wide notes)."""
        scope = Scope(client_id=client_id, tenant_id=tenant_id)
        async with self.units(scope) as uow:
            return await erase_workspace_rows(uow.session, client_id, tenant_id, workspace_id)

    async def census_workspace(self, client_id: str, tenant_id: str, workspace_id: str):
        scope = Scope(client_id=client_id, tenant_id=tenant_id)
        async with self.units(scope) as uow:
            return await count_workspace_rows(uow.session, client_id, tenant_id, workspace_id)


# A test world's memory. A self-test case (or any world kernel) keeps its notes under `world:<its session>`, so each case
# starts empty and never meets the served agent's rows ('') or a try-out's (`<workspace id>`); `hosts/memory.MemoryHost` derives
# it only in a world kernel and refuses it everywhere else, and the world's drop erases it (`erase_world_rows`).
WORLD_PREFIX = "world:"


def world_namespace(session_id: str) -> str:
    if type(session_id) is not str or not session_id.strip():
        raise MemoryStoreError("memory owner refused")
    return WORLD_PREFIX + session_id


async def erase_world_rows(session, client_id: str, tenant_id: str, session_id: str) -> dict:
    """Everything one test world's session remembered, in the world drop's own unit (`TestWorldHost._drop_pending`)."""
    return await erase_workspace_rows(session, client_id, tenant_id, world_namespace(session_id))


def _workspace_key(client_id, tenant_id, workspace_id):
    if not all(type(v) is str and v.strip() for v in (client_id, tenant_id, workspace_id)):
        raise MemoryStoreError("memory owner refused")  # a blank workspace names no agent: never "all agents"


async def erase_workspace_rows(session, client_id: str, tenant_id: str, workspace_id: str) -> dict:
    """The workspace retirement's purge (`hosts/memory_erasure.py`), in the coordinator's own unit. Returns row counts."""
    _workspace_key(client_id, tenant_id, workspace_id)
    counts = {}
    for table in (t.files, t.receipts, t.session_indexes):
        counts[table.name] = (await session.execute(delete(table).where(
            table.c.client_id == client_id, table.c.tenant_id == tenant_id, table.c.agent == workspace_id))).rowcount
    return counts


async def count_workspace_rows(session, client_id: str, tenant_id: str, workspace_id: str) -> dict:
    _workspace_key(client_id, tenant_id, workspace_id)
    counts = {}
    for table in (t.files, t.receipts, t.session_indexes):
        counts[table.name] = (await session.execute(select(func.count()).select_from(table).where(
            table.c.client_id == client_id, table.c.tenant_id == tenant_id, table.c.agent == workspace_id))).scalar_one()
    return counts
