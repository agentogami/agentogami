"""05.36 / bounded HTTP transport for dispatch-owned attachments.

No run or model is started here. 04.39 owns conversion, deduplication and the
durable pre-run conversation association (design 4.4, 8.1, 10.1; I11).
"""
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException, MultiPartParser

from agentogami.contracts import GuardViolation, Principal, Scope
from agentogami.hosts.workspace_sessions import owned_workspace
from agentogami.kernel.dispatch.attachment_conversion import attachment_format, AttachmentConversionError
from agentogami.kernel.dispatch.attachments import AttachmentService, MAX_FILE_SIZE
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.conversation import (
    MAX_ATTACHMENTS, MAX_ATTACHMENTS_ELEVATED, check_conversation_owner)

# Files per message and per upload batch. 4 is 's value (the owner's, the existing one); 8 is the owner's decision of 2026-11-03 for an
# admin or a paid account (NET-NEW, docs/REFERENCE-PARAMETERS.md "Attachments"). `MAX_FILES` stays the default so an old import means
# what it did; the caller's own number comes from `attachment_limit`.
MAX_FILES = MAX_ATTACHMENTS
MAX_FILES_ELEVATED = MAX_ATTACHMENTS_ELEVATED

# Uploads in flight (NET-NEW, REFERENCE-PARAMETERS "Attachments"). Each upload's files are held in memory while it is parsed (up to 25 MiB
# a file, `spool_max_size`; a request carries at most about 110 MiB, `upload_body_cap`), so two uploads in flight hold about 220 MiB at most. That
# is meant to sit well inside the app container's memory limit (production's is `mem_limit: 1536m`, Devops-engineer
# `deploy/agentogami/compose.yaml:45`, an observed deployment value). One per person so a single person (or a script) cannot take both
# slots. A refused upload is 429 with Retry-After (Hermes `_concurrency_limited_response`: 429 with `Retry-After: 1`); Studio waits and asks again.
MAX_CONCURRENT_UPLOADS = 2
MAX_UPLOADS_PER_PRINCIPAL = 1
UPLOAD_RETRY_AFTER_S = 3
BUSY_SENTENCES = {'person': 'Another upload is in progress. Try again in a moment.',
                  'process': 'The host is busy with other uploads. Try again in a moment.'}


def upload_body_cap(max_body_bytes: int) -> int:
    """The body cap of the upload route alone, from the instance's own JSON cap (`HostSettings.max_body_bytes`): that cap for framing plus
    's four files at their per-file limit. NET-NEW (REFERENCE-PARAMETERS "Attachments"): the same bytes 's four 25 MiB files always
    needed, so a request of the most the host ever took before still passes, and nothing larger does. The packaged nginx gets the same
    number (`hosts/package.py`), so neither is stricter than the other. Studio sends one file a request, far under this."""
    return max_body_bytes + MAX_FILES * MAX_FILE_SIZE


class UploadSlots:
    """The uploads in flight in this process: at most `MAX_CONCURRENT_UPLOADS` in all and `MAX_UPLOADS_PER_PRINCIPAL` of one person. `enter`
    never waits (a waiting upload would hold its connection and its body): it takes a slot or says no. One event loop, so no lock."""

    def __init__(self, slots: int = MAX_CONCURRENT_UPLOADS, per_principal: int = MAX_UPLOADS_PER_PRINCIPAL) -> None:
        self.slots, self.per_principal = slots, per_principal
        self.running = 0
        self.by_principal: dict[tuple[str, str, str], int] = {}

    def busy(self, principal: Principal) -> str | None:
        """Why `principal` may not start an upload now: `person` (one of their own is running), `process` (every slot is taken), or None."""
        key = (principal.client_id, principal.tenant_id, principal.subject_id)
        if self.by_principal.get(key, 0) >= self.per_principal:
            return 'person'
        return 'process' if self.running >= self.slots else None

    def enter(self, principal: Principal) -> bool:
        if self.busy(principal) is not None:
            return False
        key = (principal.client_id, principal.tenant_id, principal.subject_id)
        self.running += 1
        self.by_principal[key] = self.by_principal.get(key, 0) + 1
        return True

    def leave(self, principal: Principal) -> None:
        key = (principal.client_id, principal.tenant_id, principal.subject_id)
        self.running -= 1
        left = self.by_principal.get(key, 1) - 1
        if left > 0:
            self.by_principal[key] = left
        else:
            self.by_principal.pop(key, None)


class AttachmentLimits(BaseModel):
    """The caller's own attachment limits, read by Studio so its hint and its checks show the real numbers (the server enforces them)."""

    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)

    max_files: int
    max_file_bytes: int


def _admin_person(registry, principal: Principal) -> bool:
    """Whether `principal` IS a person the registry marks admin: the same client, account AND user (subject) as that person's own
    identity. The account alone is not enough: another person on an admin's account is not an admin."""
    key = (principal.client_id, principal.tenant_id, principal.subject_id)
    for member in registry.people():
        if member.admin:
            mine = member.allowed.identity.principal
            if (mine.client_id, mine.tenant_id, mine.subject_id) == key:
                return True
    return False


async def attachment_limit(kernel, principal: Principal) -> int:
    """How many attachments `principal` may put on a message: 8 for an admin or a paid account, else 4.

    Elevated when any of these holds (each read live, so a change takes effect on the next request):
    - the caller holds the operator scope (a token's operator);
    - the caller IS an admin person of the identity registry (admin by Gmail: matched on client, account and user; the admin's
      ordinary session carries no operator scope, so the registry is what recognises it);
    - the caller's account is paid by the same rule the day caps use (`effective_allowances`: hand-marked comped accounts and accounts with
      an active subscription, written by `set_subscribed`); a paid plan belongs to the account, as billing does. With billing off only
      the hand-marked list exists, so a host without billing gives 8 to its admins and its hand-marked accounts only.
    A host with no registry and no budget (an appliance, a test) has neither admins nor paid accounts, so its answer is the default 4.
    """
    from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE
    if OPERATOR_SCOPE in principal.scopes:
        return MAX_FILES_ELEVATED
    registry = getattr(kernel, 'identity', None)
    if registry is not None and _admin_person(registry, principal):
        return MAX_FILES_ELEVATED
    files = getattr(getattr(kernel, 'budget', None), 'allowances', None)
    if files is None:
        return MAX_FILES
    from agentogami.kernel.budget.caps import effective_allowances, read_caps
    async with kernel.host.units(Scope.system(principal.client_id)) as uow:
        saved = await read_caps(uow, principal.client_id)
    return MAX_FILES_ELEVATED if principal.tenant_id in effective_allowances(files, saved).principal_day_by_tenant else MAX_FILES


class AttachmentCatalog(BaseModel):
    """05.12: the public display catalog returned by the upload route."""

    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)

    artifact_ref: str
    name: str
    tokens: int


def is_attachment_upload(scope):
    parts = scope.get('path', '').split('/')
    return (scope.get('method') == 'POST' and len(parts) == 5 and
            parts[1:3] == ['api', 'sessions'] and bool(parts[3]) and parts[4] == 'attachments')


async def refuse_too_many_attachments(kernel, principal: Principal, refs, request_key: str | None = None) -> None:
    """422 when a run start names more attachments than the caller may send (the server's own check; Studio's is a courtesy).
    Up to the default (4) nothing is read: only a longer list asks `attachment_limit`. A retry of a start that was ALREADY admitted (the
    same request key) is let through to the runtime's own replay: a person whose plan ended between the first send and the retry must
    still get the answer to the message they sent, not a refusal of it."""
    if len(refs) <= MAX_FILES:
        return
    limit = await attachment_limit(kernel, principal)
    if len(refs) <= limit:
        return
    if request_key is not None:
        from sqlalchemy import text
        from agentogami.kernel.state.request_keys import request_key_digest
        async with kernel.host.units(scope_of(principal)) as uow:
            admitted = (await uow.session.execute(
                text("SELECT 1 FROM run_requests WHERE client_id = :c AND tenant_id = :t AND subject_id = :s AND request_key = :k"),
                {"c": principal.client_id, "t": principal.tenant_id, "s": principal.subject_id,
                 "k": request_key_digest(request_key)})).first() is not None
        if admitted:
            return
    raise HTTPException(422, f'Attach at most {limit} files per message.')


class _BoundedFiles(MultiPartParser):
    """Use the installed parser; add file byte limits before spooling writes.

    Starlette 1.7 closes every partial spool on BaseException, cancellation
    included. It caps ordinary fields but its max_part_size does not cap files.
    """
    # D272: no upload bytes reach an unattributed OS spool. The existing hard
    # cap below runs BEFORE each write; Starlette rolls only above this size.
    # The most files one request may carry (8, an admin's or a paid account's) are bounded at 25 MiB each.
    # Do not change MultiPartParser globally or its ordinary-field limit.
    spool_max_size = MAX_FILE_SIZE
    complete = False

    def on_part_begin(self):
        self.file_bytes = 0
        super().on_part_begin()

    def on_part_data(self, data, start, end):
        if self._current_part.file is not None:
            self.file_bytes += end - start
            if self.file_bytes > MAX_FILE_SIZE:
                raise HTTPException(413, 'Each file must contain at most 25 MiB.')
        super().on_part_data(data, start, end)

    def on_headers_finished(self):
        try:
            super().on_headers_finished()
        except MultiPartException:
            if self._current_files > self.max_files:
                # The (limit + 1)th file part: refused before its first byte is spooled, with the caller's own number.
                raise HTTPException(422, f'Attach at most {self.max_files} files per message.') from None
            raise

    def on_end(self):
        self.complete = True
        super().on_end()

    async def parse(self):
        form = await super().parse()
        if not self.complete:
            # A truncated final boundary must not masquerade as a complete batch.
            await form.close()
            for spool in self._files_to_close_on_error:
                spool.close()
            raise MultiPartException('Incomplete multipart upload.')
        return form


def attachments_router(kernel, products, authenticator):
    from agentogami.hosts.api import SessionId, bearer

    router = APIRouter(prefix='/api')
    slots = UploadSlots()
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    from agentogami.hosts.task_artifacts import owned_artifact_writes
    # S4a: the one native store's owned write port (None for a custom store: bytes-first, unattributed).
    service = AttachmentService(units=kernel.host.units, store=kernel.host.artifacts,
                                writes=owned_artifact_writes(kernel.host.artifacts, products))

    @router.get('/attachments/limits', response_model=AttachmentLimits)
    async def limits(principal: actor):
        return AttachmentLimits(max_files=await attachment_limit(kernel, principal), max_file_bytes=MAX_FILE_SIZE)

    @router.post('/sessions/{session_id}/attachments', response_model=list[AttachmentCatalog], status_code=201)
    async def upload(session_id: SessionId, request: Request, principal: actor):
        from agentogami.hosts.home_conversation import refuse_reserved_session
        refuse_reserved_session(session_id)   # BF.1: never into a host-owned `home:`/`report:` or public-channel conversation by name
        # The session's verified owner attribution is the upload's origin (an upload has no run).
        workspace = await owned_workspace(products, kernel.host.units, principal, session_id)
        async with kernel.host.units(scope_of(principal)) as uow:
            await check_conversation_owner(uow, principal, session_id)
        if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'multipart/form-data':
            raise HTTPException(422, 'Choose files using a multipart upload.')
        if workspace is not None and service.writes is not None:
            # First native use registers the lifecycle row exactly as a run start does (idempotent; a retiring or
            # erased workspace is refused). Only the registration holds the binding lock: it is released before
            # conversion and bytes, and the intent/publication commits recheck the lifecycle.
            from agentogami.hosts.workspace_binding import binding_guard
            from agentogami.hosts.workspace_sessions import register_owned_workspace
            try:
                async with binding_guard(kernel.host.units, principal, workspace.workspace_id) as binding_uow:
                    workspace = await register_owned_workspace(products, kernel.host.units, principal,
                        workspace.workspace_id, binding_uow=binding_uow)
            except GuardViolation:
                raise HTTPException(403, 'Upload refused.') from None
        limit = await attachment_limit(kernel, principal)   # /owner 2026-11-03: 8 for an admin or a paid account, else 4
        why = slots.busy(principal)
        if why is not None:
            # Before one byte of the body is read: a busy host or a person already uploading is told to come back, not queued.
            raise HTTPException(429, BUSY_SENTENCES[why], headers={'Retry-After': str(UPLOAD_RETRY_AFTER_S)})
        slots.enter(principal)
        parser = _BoundedFiles(request.headers, request.stream(), max_files=limit, max_fields=0)
        form = None
        try:
            form = await parser.parse()
            files = form.multi_items()
            if not files or any(key != 'files' or not isinstance(file, UploadFile) for key, file in files):
                raise HTTPException(422, f'Choose one to {limit} files.')
            # Validate the entire transport batch before the first publication.
            for _, file in files:
                attachment_format(file.filename or '')
                if file.size is None or file.size > MAX_FILE_SIZE:
                    raise HTTPException(413, 'Each file must contain at most 25 MiB.')
            catalogs = []
            for _, file in files:
                # Already bounded while streaming; materialize just one file.
                item = await service.ingest(principal, session_id, await file.read(), file.filename,
                    workspace=workspace)
                catalogs.append(AttachmentCatalog(artifact_ref=item.artifact_ref, name=item.name, tokens=item.tokens))
            return catalogs
        except AttachmentConversionError as refused:
            # Converter diagnostics are fixed messages, never document/parser
            # text. Preserve 's explicit scanned-PDF explanation.
            raise HTTPException(422, f'{refused}. Check the files and retry the whole selection.') from None
        except GuardViolation:
            # A retired/preparing workspace or foreign attribution refuses without detail; nothing is published.
            raise HTTPException(403, 'Upload refused.') from None
        except (MultiPartException, ValueError):
            # Never echo filenames, document contents, parser internals or a
            # partial catalog as if every file had been accepted. Retry dedupes.
            raise HTTPException(422, 'Upload incomplete. Check the files and retry the whole selection. '
                'Use txt, md, csv, json, PDF or DOCX with readable text.') from None
        finally:
            slots.leave(principal)
            if form is not None:
                await form.close()

    router.upload_slots = slots
    router.owned_writes = service.writes  # S10: the deletion route proves this very port (None: custom store)
    return router
