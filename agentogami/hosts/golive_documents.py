"""The documents a live agent carries whole, after their owner replaced one.

A build names each document its agent carries by content hash (`retrieval.pinned`, `capabilities/retrieval/pinned.py`): the text the
client approved. A replacement keeps the source's id and changes its content, so the hash of the build is the old one, and the served
agent places nothing rather than a text nobody approved. The approval of the new text is the owner's own click, on a page that names
the file or on "Refresh now", which means exactly this:

- `POST .../live/start` keeps on its serving record's note (`DOCUMENTS`) the content hash each carried document had at that click, and
  `POST .../deliver` (Go live) does the same. Only these two routes write it, for the signed-in owner; no tool, model or helper can. Every pair (source, content hash)
  so confirmed stays confirmed in this workspace (`confirmed_documents`), so a later start or a return to an earlier version uses it.
- The owner's approval of a build card confirms what that build names (`_approved_builds`): it is bound to the hash of the spec, and the
  spec holds the content hash of each document. A build without a card of theirs (a session grant) confirms nothing.
- The export for a Go live writes the confirmed hash into the package's agent.yaml (`with_confirmed`); the committed build is untouched.
  Changed content nobody confirmed refuses the start, by name (`DocumentRefused`), before anything is sent to the deployer. So does a
  document that became too long to be carried by an agent that cannot search it: it would answer without it."""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Annotated

from pydantic import AfterValidator
from starlette.exceptions import HTTPException

from agentogami.contracts import AgentSpec, GuardViolation, NotFound, SpecRef
from agentogami.hosts.client_export import ExportRefused
from agentogami.hosts.client_export_knowledge import KnowledgeExport, read_owned_index
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, SERVING_SUBJECT, spec_approval_state
from agentogami.hosts.start_refusal import DOCUMENT_CHANGED, DOCUMENT_TOO_LONG

logger = logging.getLogger(__name__)
DOCUMENTS = 'documents'     # the note's key: {source id: content hash} at the owner's click
# The replaced documents a page named beside its button (`LiveView.changed_documents`), as {source: sha256}. At most the documents one
# agent may carry (`retrieval/pinned.PINNED_DOCUMENTS`)
MAX_NAMED = 20
_SHA = re.compile(r'[0-9a-f]{64}')


def _named(value: dict[str, str]) -> dict[str, str]:
    if len(value) > MAX_NAMED or any(len(source) > 200 or not _SHA.fullmatch(sha) for source, sha in value.items()):
        raise ValueError('at most 20 documents, each with its content hash')
    return value


NamedDocuments = Annotated[dict[str, str], AfterValidator(_named)]


@dataclass(frozen=True)
class Carried:
    """One document the committed build carries whole: the content it was built with and the content it has now."""
    source: str
    name: str
    built: str
    now: str


class DocumentRefused(ExportRefused):
    """A carried document stops this start. `cause` is the view's `refusal_cause`; `names` are the documents, as the client knows them."""

    def __init__(self, cause, names):
        super().__init__({'document_changed': DOCUMENT_CHANGED, 'document_too_long': DOCUMENT_TOO_LONG}[cause])
        self.cause, self.names = cause, tuple(names)


def pins_of(spec) -> dict[str, str]:
    """{source id: content hash} of the documents `spec` (an AgentSpec or its dict) carries whole; {} without a spec."""
    capabilities = spec.get('capabilities') if isinstance(spec, dict) else getattr(spec, 'capabilities', None)
    retrieval = (capabilities or {}).get('retrieval') or {}
    return {pin['source']: pin['sha256'] for pin in retrieval.get('pinned') or ()}


async def carried_documents(kernel, products, actor, wid) -> tuple[Carried, ...]:
    """The documents the committed build of `wid` carries, with the content each has now, read as an export reads them (this owner's
    own sources of this workspace). A document that is no longer there is not named. () for an agent that carries none."""
    root = getattr(getattr(kernel, 'client', None), 'root', None)
    if root is None or products is None:
        return ()
    from agentogami.hosts.committed_build import committed_manifest

    def spec():
        store = products.owned(actor, wid)
        with store.writer(wid):
            return (committed_manifest(store, wid, client_root=root) or {}).get('spec') or {}
    built = await asyncio.to_thread(spec)
    pins = pins_of(built)
    if not pins:
        return ()
    found = await read_owned_index(kernel.host, actor, wid, built['capabilities']['retrieval']['index'], with_chunks=False,
                                   listed=tuple(pins))
    return tuple(Carried(row['source_id'], row['source'], pins[row['source_id']], row['content_sha256']) for row in found.sources)


def confirmed_documents(store, wid, actor) -> frozenset[tuple[str, str]]:
    """Every (source id, content hash) `actor`, the owner of `wid`, confirmed: with a Go live or a start that named it, or by approving
    the build card of a build that carries it. Blocking."""
    found = set()
    with store.writer(wid):
        for event in store._events(wid):
            if event.get('subject') not in (DELIVER_SUBJECT, SERVING_SUBJECT) or event.get('type') != 'user_confirmed':
                continue
            kept = store.recall_result(wid, (event.get('payload') or {}).get('request_id', '')) or {}
            note = kept.get('golive')
            documents = note.get(DOCUMENTS) if isinstance(note, dict) else None
            if isinstance(documents, dict):
                found.update((source, sha) for source, sha in documents.items())
        found |= _approved_builds(store, wid, actor)
    return frozenset(found)


def _approved_builds(store, wid, actor) -> set[tuple[str, str]]:
    """The documents of every build of `wid` whose exact spec `actor` approved (the ledger's own record, which the build writes only after
    the owner's consumed card, `buildspec_destination._project_card`), read from the immutable record of that build and proven against the
    approved hash. Nothing when a record cannot be proven: the start then asks. Caller holds the writer."""
    from agentogami.hosts.committed_build import build_manifests
    from agentogami.kernel.compose.load import spec_hash
    found = set()
    try:
        receipts = [row for row in (store.status(wid).get('build_keys') or {}).values() if isinstance(row, dict) and row.get('spec_ref')]
        refs = {SpecRef.model_validate(row['spec_ref']) for row in receipts}
        approved = {ref for ref in refs if spec_approval_state(store, wid, actor, ref).approved}
        for manifest in build_manifests(store, wid) if approved else ():
            pins = pins_of(manifest.get('spec') or {})
            ref = SpecRef.model_validate(manifest['spec_ref']) if pins and manifest.get('spec_ref') else None
            if ref in approved and ref.spec_hash == spec_hash(AgentSpec.model_validate(manifest['spec'])):
                found.update(pins.items())
    except (GuardViolation, OSError, ValueError, KeyError, TypeError, AttributeError) as error:   # a WorkspaceError is a ValueError
        logger.warning('golive: the approved builds of %s could not be read: %s', wid, type(error).__name__)
        return set()
    return found


async def approved_pins(products, principal, wid, pins):
    """`pins` and, after them, every other content of the same documents the owner of `wid` confirmed: what the workspace's own preview,
    the self-test's agent and its judge place, so that they see what the live agent does. `pins` alone for anyone but the owner."""
    pins = tuple(pins)
    if products is None or not wid or not pins:
        return pins
    try:
        store = await asyncio.to_thread(products.owned, principal, wid)
        confirmed = await asyncio.to_thread(confirmed_documents, store, wid, principal)
    except (HTTPException, GuardViolation, NotFound, OSError, ValueError):
        return pins
    carried = {source for source, _ in pins}
    return (*pins, *sorted(pair for pair in confirmed if pair[0] in carried and pair not in pins))


def with_confirmed(spec, knowledge: dict[str, KnowledgeExport], confirmed):
    """`spec` (an AgentSpec) with each carried document's hash moved to the content this package carries, when the owner confirmed
    exactly that content. Unchanged documents leave the spec as it is, so its package is the same bytes. `DocumentRefused` for changed
    content nobody confirmed, and for a document too long to be carried by an agent that cannot search it."""
    from agentogami.capabilities.knowledge.structured_read import exported_document
    from agentogami.capabilities.retrieval.pinned import not_placed
    pins = pins_of(spec)
    retrieval = spec.capabilities.get('retrieval') or {}
    snapshot = knowledge.get(retrieval.get('index'))
    if not pins or snapshot is None:
        return spec
    held = {row['source_id']: row for row in snapshot.sources if row['source_id'] in pins}
    unknown = [row['source'] for source, row in held.items()
               if row['content_sha256'] != pins[source] and (source, row['content_sha256']) not in confirmed]
    if unknown:
        raise DocumentRefused('document_changed', sorted(unknown))
    if retrieval.get('search') is False:
        pieces: dict[str, list] = {}
        for chunk in snapshot.chunks:
            pieces.setdefault(chunk['source_id'], []).append(chunk)
        long = not_placed([exported_document(row, pieces.get(source, ())) for source, row in held.items()])
        if long:
            raise DocumentRefused('document_too_long', sorted(document.name for document in long))
    if all(row['content_sha256'] == pins[source] for source, row in held.items()):
        return spec
    moved = [{**pin, 'sha256': held[pin['source']]['content_sha256'] if pin['source'] in held else pin['sha256']}
             for pin in retrieval['pinned']]
    return spec.model_copy(update={'capabilities': {**spec.capabilities, 'retrieval': {**retrieval, 'pinned': moved}}})
