"""04.39 / dispatch owns once-published conversation attachments.

Design 8.1, 10.1: original/text/index bytes precede their atomic metadata commit.
A retry after commit reuses that conversion; a crash before commit may repeat CPU
work and leave sweepable unpublished blobs. No model call or runtime lease here.

item 10 S4a: with the host's owned write port (`writes`) an upload follows the S3/S4b
three steps and holds no unit across conversion or bytes. (0) A short probe unit answers a
dedup hit. (1) One unit checks the conversation owner, stages the verified workspace origin's
final lifecycle guard and commits THREE pending `artifact_write_intents` rows (original, text,
index) before the first byte. (2) The port writes exactly those plans, one blob at a time, with
no unit open. (3) The unit that commits the attachment metadata (dedup lock, owner recheck,
the same origin guard) publishes the SAME three intents beside the `artifacts` and
`attachment_sources` rows. A failure after (1) leaves the intents pending (census keeps both
names of each). An upload has no run: the origin is the session's verified workspace
attribution (the host's `owned_workspace`) or none. Without a port (a custom store) the
bytes-first path above is unchanged and unattributed.
"""

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass

from sqlalchemy import insert, select

from agentogami.contracts import ArtifactStore, BlobRef, GuardViolation, NotFound, Principal, Run
from agentogami.kernel.dispatch.artifacts import insert_artifact
from agentogami.kernel.dispatch.attachment_conversion import CONVERTER_VERSION, attachment_format, convert_attachment
from agentogami.kernel.dispatch.bm25 import BM25Document, build_bm25_index, chunk_text
from agentogami.kernel.dispatch.write_intents import OwnedWritePort, insert_intent, new_intent, publish_intent
from agentogami.kernel.events.estimate import normalize_result_text, result_text_bound
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.conversation import bounded_transaction_lock, check_conversation_owner
from agentogami.kernel.policy.workspace_publication import stage_publication
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.repositories import ArtifactRepository
from agentogami.kernel.state.session_digest import session_digest

MAX_FILE_SIZE = 25 * 1024 * 1024  # reference uploads.py:MAX_FILE_SIZE
# The Brain's conversation, or one of the try-out's (`agent:<workspace>`, `agent:<workspace>:<conversation>` after "Reset chat")
_WORKSPACE_SESSION = re.compile(r"brain:(ws_[0-9a-f]{12})|agent:(ws_[0-9a-f]{12})(?::[0-9a-f]{32})?")
_BOUND_SESSION = re.compile(r"session_[0-9a-f]{32}")  # the server-generated id of a fresh session (fresh.py)
_TEXT, _INDEX = "text/plain; charset=utf-8", "application/vnd.agentogami.bm25+json"


MAX_NAME_CHARS = 120


def display_name(filename: str) -> str:
    """The name an attachment is shown and stored under: the last path segment, whitespace collapsed, at most 120 characters. A longer name is
    shortened in its STEM and keeps its file suffix: later readers (`extract_document`, the ingest) take the format from the suffix, and a long
    Persian name cut at 120 characters used to lose `.pdf` and be refused as an unsupported format."""
    clean = " ".join(normalize_result_text(filename.replace("\\", "/").rsplit("/", 1)[-1]).replace("\x00", "").split())
    if len(clean) <= MAX_NAME_CHARS:
        return clean
    stem, dot, suffix = clean.rpartition(".")
    if dot and 0 < len(suffix) <= 10 and stem:
        return stem[:MAX_NAME_CHARS - len(suffix) - 1].rstrip() + "." + suffix
    return clean[:MAX_NAME_CHARS]


@dataclass(frozen=True)
class Attachment:
    artifact_ref: str
    name: str
    tokens: int  # conservative normalized UTF8 bound, not a tokenizer count
    converter_version: str = "1"


def _catalog(row):
    return Attachment(row["artifact_id"], row["display_name"], row["tokens"], row["converter_version"])


def text_index(text):
    return build_bm25_index(BM25Document(str(start), chunk, {"start_char": start})
                            for start, chunk in chunk_text(text))


def _verified_origin(principal: Principal, session_id: str, workspace):
    """The upload's origin: the session's verified workspace attribution, or None when the session is not one.

    The host derives it from the authenticated owner of the session (`owned_workspace`); it is never a request
    field. Dispatch still refuses an attribution that is not the uploader's own human workspace, or that names
    another workspace than a `brain:`/`agent:` session spells. A `brain:`/`agent:` session never goes without its
    workspace, and only a `brain:`/`agent:` session or a bound `session_<hex>` takes one."""
    named = _WORKSPACE_SESSION.fullmatch(session_id)
    if workspace is None:
        if named is not None:
            raise GuardViolation("a workspace session's attachment has its workspace origin")
        return None
    if not isinstance(workspace, WorkspaceAttribution):
        raise GuardViolation("an attachment origin is verified workspace attribution")
    workspace = WorkspaceAttribution.model_validate(workspace.model_dump())
    if ((workspace.client_id, workspace.tenant_id, workspace.subject_id)
            != (principal.client_id, principal.tenant_id, principal.subject_id)
            or workspace.kind != "user" or principal.kind.value != "user"):
        raise GuardViolation("an attachment origin is its uploader's own workspace")
    if named is not None and (named.group(1) or named.group(2)) != workspace.workspace_id:
        raise GuardViolation("an attachment origin is the workspace of its session")
    if named is None and _BOUND_SESSION.fullmatch(session_id) is None:
        raise GuardViolation("only a workspace or a bound session has a workspace origin")
    return workspace


class AttachmentService:
    def __init__(self, *, units: SqlUnitOfWorkFactory, store: ArtifactStore, writes: OwnedWritePort | None = None) -> None:
        # `writes`: the trusted host's owned write port (hosts.task_artifacts.OwnedArtifactWrites), or None for
        # a custom store, whose bytes-first path stays unattributed.
        self.units, self.store, self.writes = units, store, writes

    
    # materialize_from_bytes (L188-219), with changes: three durable blobs before
    # one owner-UOW publication; separate dedup and short conversation locks.
    async def ingest(self, principal: Principal, session_id: str, data: bytes, filename: str,
                     *, workspace: WorkspaceAttribution | None = None, timeout_s: float | None = None) -> Attachment:
        """Publish one upload of `principal` into `session_id`. `timeout_s` only shortens the conversion's timeout (a live agent's
        visitor, hosts/widget_uploads.py); everything else is the same for every caller."""
        if not isinstance(data, bytes) or len(data) > MAX_FILE_SIZE:
            raise ValueError("an attachment must contain at most 25 MiB")
        if not isinstance(session_id, str) or not session_id.strip() or "\x00" in session_id:
            raise ValueError("a conversation id is required")
        format = attachment_format(filename)
        name = display_name(filename)
        if not name:
            raise ValueError("an attachment name is required")
        source_key = hashlib.sha256(json.dumps([
            hashlib.sha256(data).hexdigest(), name, format, CONVERTER_VERSION,
        ], ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
        scope = scope_of(principal)
        source = tables.attachment_sources
        if self.writes is not None:
            origin = _verified_origin(principal, session_id, workspace)
            return await self._ingest_owned(principal, session_id, data, filename, name, source_key, scope, origin, timeout_s)
        async with self.units(scope) as uow:
            await bounded_transaction_lock(uow, "attachment-dedup-v1", session_id, principal.subject_id, source_key)
            existing = await _existing(uow, scope, principal, session_id, source_key)
            if existing is not None:
                await check_conversation_owner(uow, principal, session_id)
                return _catalog(existing)
            converted = await convert_attachment(data, filename, **_shorter(timeout_s))
            body = normalize_result_text(converted.text)
            index = await asyncio.to_thread(lambda: text_index(body).dumps())
            blobs = []
            for value, media in ((data, converted.media_type), (body.encode("utf-8"), _TEXT), (index, _INDEX)):
                blobs.append((await self.store.put(scope, value, media), media))
            await check_conversation_owner(uow, principal, session_id)
            artifacts = []
            for blob, media in blobs:
                artifacts.append(await insert_artifact(uow, blob, media_type=media, data_class="attachment",
                    owner=principal.subject_id, run_id=None, tool_call_id=None))
            values = _source_values(scope, principal, session_id, artifacts, name, source_key, converted, body)
            await uow.session.execute(insert(source).values(**values))
        return _catalog(values)

    async def _ingest_owned(self, principal, session_id, data, filename, name, source_key, scope, origin, timeout_s=None):
        """Steps 0-3 of the module doc. No unit is open across conversion, planning or the byte writes, so the
        service completes on a pool of one connection."""
        async with self.units(scope) as uow:  # (0) a dedup hit never converts or writes
            existing = await _existing(uow, scope, principal, session_id, source_key)
            if existing is not None:
                await check_conversation_owner(uow, principal, session_id)
                return _catalog(existing)
        converted = await convert_attachment(data, filename, **_shorter(timeout_s))
        body = normalize_result_text(converted.text)
        index = await asyncio.to_thread(lambda: text_index(body).dumps())
        payloads = ((data, converted.media_type), (body.encode("utf-8"), _TEXT), (index, _INDEX))
        plans = [new_intent(await self.writes.plan(scope, value)) for value, _ in payloads]  # allocation only
        digest = session_digest(scope, session_id)
        async with self.units(scope) as uow:  # (1) all three intents in one unit, before any byte
            await check_conversation_owner(uow, principal, session_id)
            if origin is not None:
                stage_publication(uow, [origin])  # the final lifecycle guard runs at this COMMIT
            for intent in plans:
                await insert_intent(uow, intent, owner_subject_id=principal.subject_id, workspace=origin,
                                    run_id=None, session_digest=digest)
        blobs = []
        for intent, (value, media) in zip(plans, payloads):  # (2) committed: only now may a byte exist
            ref = await self.writes.write(scope, origin, intent, value)
            if ref != intent.ref:
                raise GuardViolation("the owned write returned another blob than its intent planned")
            blobs.append((ref, media))
        source = tables.attachment_sources
        async with self.units(scope) as uow:  # (3) metadata and the same three publications
            await bounded_transaction_lock(uow, "attachment-dedup-v1", session_id, principal.subject_id, source_key)
            existing = await _existing(uow, scope, principal, session_id, source_key)
            await check_conversation_owner(uow, principal, session_id)
            if origin is not None:
                stage_publication(uow, [origin])
            for intent in plans:
                # A concurrent twin may have published first: these exact bytes are written and held, so they
                # are published too (never left pending with their bytes present); no second source row.
                await publish_intent(uow, intent, workspace=origin, run_id=None)
            if existing is not None:
                return _catalog(existing)
            artifacts = []
            for blob, media in blobs:
                artifacts.append(await insert_artifact(uow, blob, media_type=media, data_class="attachment",
                    owner=principal.subject_id, run_id=None, tool_call_id=None))
            values = _source_values(scope, principal, session_id, artifacts, name, source_key, converted, body)
            await uow.session.execute(insert(source).values(**values))
        return _catalog(values)


def _shorter(timeout_s: float | None) -> dict:
    """The converter's keyword for a shorter timeout, or nothing: a caller without one calls the converter exactly as before."""
    return {} if timeout_s is None else {"timeout_s": timeout_s}


async def _existing(uow: SqlUnitOfWork, scope, principal: Principal, session_id: str, source_key: str):
    source = tables.attachment_sources
    return (await uow.session.execute(select(source).where(
        source.c.client_id == scope.client_id, source.c.tenant_id == scope.tenant_id,
        source.c.session_id == session_id, source.c.owner == principal.subject_id,
        source.c.source_key == source_key,
    ))).mappings().first()


def _source_values(scope, principal, session_id, artifacts, name, source_key, converted, body):
    return dict(client_id=scope.client_id, tenant_id=scope.tenant_id, session_id=session_id,
        owner=principal.subject_id, artifact_id=artifacts[0].artifact_id,
        text_artifact_id=artifacts[1].artifact_id, index_artifact_id=artifacts[2].artifact_id,
        display_name=name, source_key=source_key, converter_version=converted.converter_version,
        tokens=result_text_bound(body))


async def attachment_source(uow: SqlUnitOfWork, principal: Principal, session_id: str, ref: str):
    """reference get_owned (L530-557): owner AND actual conversation, within tenant."""
    source = tables.attachment_sources
    return (await uow.session.execute(select(source).where(
        source.c.client_id == principal.client_id, source.c.tenant_id == principal.tenant_id,
        source.c.owner == principal.subject_id, source.c.session_id == session_id, source.c.artifact_id == ref,
    ))).mappings().first()


async def stored_text(store, row):
    return normalize_result_text((await store.open(BlobRef(name=row.name, sha256=row.sha256, size=row.size))).decode("utf-8"))


async def attachment_texts(units: SqlUnitOfWorkFactory, store: ArtifactStore, run: Run, refs):
    found = []
    async with units(scope_of(run.principal)) as uow:
        for ref in refs:
            source = await attachment_source(uow, run.principal, run.session_id, ref)
            if source is None:
                raise NotFound("unknown attachment reference")
            row = await ArtifactRepository(uow.session, uow.scope).get(source["text_artifact_id"])
            if row.owner != run.principal.subject_id:
                raise NotFound("unknown attachment reference")
            found.append((_catalog(source), row))
    return [(catalog, await stored_text(store, row)) for catalog, row in found]
