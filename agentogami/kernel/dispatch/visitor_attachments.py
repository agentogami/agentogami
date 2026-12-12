"""The files a live agent's visitors attached: how many there are, and their deletion (hosts/widget_uploads.py).

Dispatch writes `attachment_sources`, `artifacts` and `artifact_write_intents` (writers.py), so the rows of a visitor's upload are
counted and deleted here, and the host removes the bytes after the commit (`erase_names` of the artifact store, the one physical
deletion the workspace erasure uses too). One upload is one source row, its three artifact rows (the original, the converted text
and the search index) and the three published write intents that stored their bytes. All of them go together, in one transaction;
the names of the three blobs are returned for the host to remove.

Two ways a visitor's files are found, never more:

- one conversation of one visitor: the source rows of exactly that session and owner (the visitor's "new conversation", which ends
  the conversation the files were attached to);
- the retention sweep: every source row of the visitor channel (its session names start with the channel's prefix) created before a
  cutoff, a bounded batch at a time.

A Studio person's attachment is never in either set: its session is not a visitor channel's, and its owner is not a visitor.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, func, select

from agentogami.kernel.state import SqlUnitOfWork, tables


def _in_scope(table, uow: SqlUnitOfWork):
    return (table.c.client_id == uow.scope.client_id, table.c.tenant_id == uow.scope.tenant_id)


async def conversation_files(uow: SqlUnitOfWork, session_id: str) -> int:
    """How many files the conversation `session_id` holds (every owner: a conversation has one)."""
    source = tables.attachment_sources
    return int((await uow.session.execute(select(func.count()).select_from(source).where(
        *_in_scope(source, uow), source.c.session_id == session_id))).scalar_one())


async def channel_files_since(uow: SqlUnitOfWork, prefix: str, since: datetime) -> int:
    """How many files the conversations whose names start with `prefix` took since `since` (the agent's day cap)."""
    source = tables.attachment_sources
    return int((await uow.session.execute(select(func.count()).select_from(source).where(
        *_in_scope(source, uow), source.c.session_id.startswith(prefix, autoescape=True),
        source.c.created_at >= since))).scalar_one())


async def erase_visitor_files(uow: SqlUnitOfWork, *, prefix: str, owner: str | None = None, session_id: str | None = None,
                              before: datetime | None = None, limit: int = 500) -> list[str]:
    """Delete the rows of a visitor channel's uploads and return the blob names they held. Either `owner` and `session_id` (one
    visitor's conversation) or `before` (the retention cutoff); the session must start with `prefix` in both cases. At most `limit`
    uploads per call. Nothing else is touched: another conversation's, another uploader's or a Studio upload's rows stay."""
    if not prefix or (before is None) == (session_id is None) or (session_id is not None and (
            owner is None or not session_id.startswith(prefix))):
        raise ValueError("one visitor's conversation, or a retention cutoff, of the visitor channel")
    source, artifacts, intents = tables.attachment_sources, tables.artifacts, tables.artifact_write_intents
    where = [*_in_scope(source, uow), source.c.session_id.startswith(prefix, autoescape=True)]
    if session_id is not None:
        where += [source.c.session_id == session_id, source.c.owner == owner]
    else:
        where.append(source.c.created_at < before)
    rows = (await uow.session.execute(select(source.c.artifact_id, source.c.text_artifact_id, source.c.index_artifact_id)
                                      .where(*where).order_by(source.c.created_at).limit(limit))).all()
    if not rows:
        return []
    sources = [row.artifact_id for row in rows]
    ids = [artifact for row in rows for artifact in row]
    names = list((await uow.session.execute(select(artifacts.c.name).where(
        *_in_scope(artifacts, uow), artifacts.c.artifact_id.in_(ids)))).scalars())
    await uow.session.execute(delete(tables.attachment_sources).where(*_in_scope(source, uow), source.c.artifact_id.in_(sources)))
    await uow.session.execute(delete(tables.artifacts).where(*_in_scope(artifacts, uow), artifacts.c.artifact_id.in_(ids)))
    if names:
        await uow.session.execute(delete(tables.artifact_write_intents).where(
            *_in_scope(intents, uow), intents.c.blob_name.in_(names)))
    return names
