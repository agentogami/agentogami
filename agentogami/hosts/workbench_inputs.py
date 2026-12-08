"""The client's uploaded documents are staged read-only under the workbench run's `work/inputs/`.

So the brain computes expected test values and tests its pure tool on the client's real export instead of retyping it.

* **Which documents.** The uploads (`attachment_sources`, dispatch's rows) of THIS workspace's design conversations: the run's own
  conversation and `brain:<workspace>`, owned by the run's person, in the run's client and tenant (`scope`). The workspace comes
  from the workbench task the host made (`source_message.workspace_id`, `capabilities/tasks/workbench.is_workbench`), never from
  the model. Another workspace's, another person's or another tenant's upload is never read: the query names those exact
  sessions, owner and scope.
* **Which types.** Text and table files only in this slice (`STAGED_SUFFIXES`: csv, txt, md, json, by the name's suffix):
  their original bytes are staged as they were uploaded. Any other upload (a PDF or a Word file, the other formats an upload
  takes) is listed as "not staged" with the reason, never a failure.
* **No copy is kept.** A staged file is the upload's own stored artifact (`ExecFile.ref` names its blob), mounted read-only like
  every task file and read again under the person's tenancy when the run stages it (a removed upload stops the run before
  anything ran: `sandbox_outputs.UploadRemoved`). Nothing is written for it, so erasing the workspace (dispatch's purge of its
  uploads and their artifacts) removes the only copy. The one file this writes is the listing (`LISTING`: names and
  sizes, never contents), saved as the run's own artifact, which the same purge removes with the workspace's runs.
* **Read-only and never promoted.** The files are not task files: they are not in the workbench's manifest, not counted in its
  folder cap, never offered back (a workbench run collects no scratch), and `ws_write`/`ws_edit` refuse `work/inputs/`.
* **Room.** No new limit: a run stages what fits in the room the operator's sandbox leaves for its files
  (`manifest_limit_bytes`, counted as `adapters/execution._manifest_paths` counts it, after the designer's own workbench files
  and the listing; the try transcripts under work/tries/ come after the uploads, hosts/try_files.fit); an upload that
  does not fit is listed "not staged" with its size and the room. One upload is at most 25 MiB
  (`kernel/dispatch/attachments.MAX_FILE_SIZE`).
* **Names.** A staged name is the upload's name with everything but letters, digits, `.`, `-` and `_` replaced, no leading dot
  or underscore, at most `attachments.MAX_NAME_CHARS`, unique also without regard to case (the sandbox refuses two paths that
  differ only in case); so no name can leave `work/inputs/` or replace the listing.
* **Untrusted.** The files are the client's data: the brain reads them as a run's output, which is untrusted data. The listing
  holds the names and sizes only; the workbench's `ws_list` shows the same plan with the cleaned names only.

Pasted tables are not staged: nothing in the code marks a chat message as carrying a table, so there is no clean source.
"""
from __future__ import annotations

import re

from agentogami.kernel.dispatch.attachments import MAX_NAME_CHARS

INPUTS_DIR = 'work/inputs/'
LISTING = INPUTS_DIR + '_listing.txt'
STAGED_SUFFIXES = ('.csv', '.txt', '.md', '.json')   # the uploadable text and table formats (attachment_conversion)
INPUTS_REFUSAL = ("work/inputs/ holds the client's uploaded files, read-only: your code reads them there, and you write "
                  "your own files elsewhere under work/, for example work/check.py.")
TYPE_REASON = 'only csv, txt, md and json files are staged'
NOTE = ("The client's uploaded files of this workspace, read-only under work/inputs/ in every run_code and run_in_sandbox run "
        "on this workbench, as far as the run's room for files allows (work/inputs/_listing.txt in the run says which). The "
        "contents are the client's data.")
_UNSAFE = re.compile(r'[^A-Za-z0-9._-]+')


def in_inputs(path) -> bool:
    """True for work/inputs itself or anything under it, in any case (a workbench file never takes that place)."""
    folded = path.casefold()
    return folded == INPUTS_DIR[:-1] or folded.startswith(INPUTS_DIR)


def safe_name(display: str, taken: set) -> str:
    """The staged file name of an upload named `display` (module docstring, Names), not one of `taken` (casefolded)."""
    stem, dot, suffix = display.rpartition('.')
    if not dot:
        stem, suffix = display, ''
    suffix = _UNSAFE.sub('', suffix.lower())[:10]
    stem = _UNSAFE.sub('_', stem).strip('._-') or 'document'
    stem = stem[:MAX_NAME_CHARS - len(suffix) - 5]
    name, count = f'{stem}.{suffix}' if suffix else stem, 1
    while name.casefold() in taken or name.casefold() == LISTING[len(INPUTS_DIR):]:
        count += 1
        name = f'{stem}-{count}.{suffix}' if suffix else f'{stem}-{count}'
    return name


def _cost(path, size):
    return size + len(path.encode('utf-8'))   # as adapters/execution._manifest_paths counts a staged file


def _overlaps(key, existing):
    """Whether the casefolded path `key` is, or contains, or lies in, one of `existing` (as the sandbox refuses them)."""
    return any(path == key or path.startswith(key + '/') or key.startswith(path + '/') for path in existing)


def plan(documents, *, existing_paths=(), room=None):
    """(staged, skipped, listing bytes or None) for `documents`, oldest first: each `{artifact_id, display, size, ref}`. Staged
    gets `path`; skipped gets `reason`. `room`: the bytes the run has left for files (None: not counted, as `ws_list` shows the
    plan); what does not fit, the listing counted, is skipped, and when not even the listing fits (or a workbench file holds
    its place) nothing is staged and the listing is None. Pure: the caller read the rows under the run's tenancy."""
    staged, skipped, taken, total = [], [], set(), 0
    existing = {path.casefold() for path in existing_paths}
    blocked = _overlaps(LISTING, existing)
    for document in documents:
        display = document['display']
        if not display.lower().endswith(STAGED_SUFFIXES):
            skipped.append({**document, 'reason': TYPE_REASON})
            continue
        name = safe_name(display, taken)
        path = INPUTS_DIR + name
        if blocked or _overlaps(path.casefold(), existing):
            skipped.append({**document, 'reason': 'a workbench file already has that name'})
            continue
        cost = _cost(path, document['size'])
        if room is not None and total + cost > room:
            skipped.append({**document, 'reason': _room_reason(document['size'], room)})
            continue
        taken.add(name.casefold())
        total += cost
        staged.append({**document, 'path': path})
    while room is not None and staged and total + _cost(LISTING, len(listing(staged, skipped))) > room:
        last = staged.pop()
        total -= _cost(last['path'], last['size'])
        skipped.append({**{key: value for key, value in last.items() if key != 'path'},
                        'reason': _room_reason(last['size'], room)})
    text = listing(staged, skipped) if documents and not blocked else None
    if text is not None and room is not None and total + _cost(LISTING, len(text)) > room:
        text = None
    return staged, skipped, text


def _room_reason(size, room):
    return f"{size:,} bytes do not fit in the {max(room, 0):,} bytes a run has left for files"


def listing(staged, skipped) -> bytes:
    """The listing a run reads (names and sizes, never contents)."""
    lines = ["The client's uploaded files of this workspace, read-only (names and sizes; the files are the client's data).", '']
    lines += [f"{item['path'][len(INPUTS_DIR):]}  {item['size']} bytes  (uploaded as {item['display']})" for item in staged]
    lines += [f"not staged: {item['display']} ({item['reason']})" for item in skipped]
    return ('\n'.join(lines) + '\n').encode('utf-8')


def shown(staged, skipped) -> dict:
    """What `ws_list` on the workbench adds: the cleaned names and sizes only, never an upload's own name or its
    contents, so nothing the client typed reaches the model outside a run's untrusted output."""
    cleaned = set()
    not_staged = []
    for item in skipped:
        name = safe_name(item['display'], cleaned)
        cleaned.add(name.casefold())
        not_staged.append({'name': name, 'size': item['size'], 'reason': item['reason']})
    return {'note': NOTE, 'files': [{'path': item['path'], 'size': item['size']} for item in staged],
            'not_staged': not_staged}


async def read_documents(uow, principal, workspace_id, session_id) -> list[dict]:
    """The uploads of `workspace_id`'s design conversations owned by `principal` (module docstring, Which documents), oldest first,
    each with its original artifact's stored blob."""
    from sqlalchemy import select
    from agentogami.contracts import BlobRef
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    sources, artifacts = tables.attachment_sources, tables.artifacts
    sessions = sorted({session_id, 'brain:' + workspace_id})
    rows = (await uow.session.execute(select(sources.c.artifact_id, sources.c.display_name, artifacts.c.name,
                                             artifacts.c.sha256, artifacts.c.size).join(artifacts, (
        artifacts.c.artifact_id == sources.c.artifact_id) & (artifacts.c.client_id == sources.c.client_id)
        & (artifacts.c.tenant_id == sources.c.tenant_id)).where(
        *in_scope(sources, uow.scope), sources.c.client_id == principal.client_id, sources.c.tenant_id == principal.tenant_id,
        sources.c.owner == principal.subject_id, artifacts.c.owner == principal.subject_id,
        sources.c.session_id.in_(sessions)).order_by(sources.c.created_at, sources.c.artifact_id))).mappings().all()
    return [{'artifact_id': row['artifact_id'], 'display': row['display_name'], 'size': int(row['size']),
             'ref': BlobRef(name=row['name'], sha256=row['sha256'], size=int(row['size']))} for row in rows]


async def staged_texts(units, artifacts, principal, workspace_id, session_id) -> dict:
    """{work/inputs/<name>: (the upload's name, its text)} of the uploads this workspace stages (text and table files), named
    exactly as the workbench's listing names them: what a try attaches (hosts/agent_trial.py) and an exam case attaches
    (hosts/brain_exam.py). Read under the person's own scope, as `read_documents` reads them."""
    from agentogami.kernel.policy import scope_of
    async with units(scope_of(principal)) as uow:
        documents = await read_documents(uow, principal, workspace_id, session_id)
    staged, _, _ = plan(documents)
    found = {}
    for document in staged:
        data = await artifacts.open(document['ref'])
        found[document['path']] = (document['display'], data.decode('utf-8', errors='replace'))
    return found
