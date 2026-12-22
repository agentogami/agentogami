"""05.44 knowledge in a client export: the owner's ingested index content, never vectors or keys.

What leaves the workspace: for each locally served retrieval index the committed spec names, only the
sources that a COMPLETE ingest job of this owner, run in this workspace's own runs, selected (the same
rule as `KnowledgeStore.owned_chunk`; index names are tenant-wide, so the index alone is not
ownership). Per source: its kind, citation label (page URL or document name), content hash and its
chunk texts. R4 adds, all optional: a structured chunk's section, span and pages (a chunk line carries them only when it has them),
and a source's anatomy (a manifest entry carries it only when it has one). The `FORMAT` string is unchanged: an old export has none of
them and loads, a new one loads on a release that predates them only by ignoring the extra keys. The embedding vectors are NOT exported: they are derived data, large, and the delivered
project re-embeds the texts through its own governed embedding route and its own credential reference.
No embedding key, provider route or credential is read here at all: this module touches only the
knowledge tables.

What is hidden, not refused: a secret-shaped literal in a chunk text, a summary or an ANATOMY string (a section title, a term, a
removed running line: all document text) is replaced in place by `HIDDEN` and padding of the same length (`hide_secret_literals`),
so every chunk span and anatomy offset stays exact, and the manifest counts the hidden spans per source (`hidden_spans`). The
content hash and the export digest stay those of what was ingested. What is refused: a source label (page address or document
name) holding a credential, and a text that still trips the check after hiding. The diagnostic names the index and the source's
number, never the content.

Everything is scoped by the caller's tenant on every query (I4) and by the owner's subject on the job
rows. The read is repeated after rendering (`sources_digest`): a re-ingest during export refuses it.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import NamedTuple
from urllib.parse import urlsplit

from sqlalchemy import Text, cast, func, select

from agentogami.buildspec_compile import _url_has_credential_param
from agentogami.capabilities.knowledge.store import chunk_rows, indexes, ingest_results, selected_source_id, sources
from agentogami.contracts import AgentSpec, TenantScope, _PRIVATE_KEY_RE, _private_key_block, _secret_spans, _text_leak
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.workspace_reads import associated_workspace_runs

FORMAT = "agentogami.knowledge-export/1"
# Chunks are about 400 tokens, so this stays under the 25 MiB archive ceiling with room to spare.
MAX_CHUNKS = 10_000
MAX_SOURCES = 1_000
# NET-NEW (R4): the anatomies of one index's exported sources, in JSON bytes. One anatomy is at most 256 KiB (anatomy.MAX_ANATOMY_BYTES);
# the cap stops a workspace of many large documents from being read whole into memory for an export the 25 MiB ceiling (client_export.py,
# which sums every file, the manifest with its anatomies included) would refuse anyway. A typical anatomy is 50 to 150 KB.
MAX_ANATOMY_EXPORT_BYTES = 8 * 1024 * 1024
# R4: the optional fields of a structured chunk, in a chunk line and a loaded chunk.
CHUNK_PLACE_FIELDS = ("section_id", "start_char", "end_char", "page_from", "page_to")


class KnowledgeExportRefused(ValueError):
    """A fixed diagnostic; never source text, a URL or a vector."""


@dataclass(frozen=True)
class KnowledgeExport:
    index: str
    model_id: str | None
    dimensions: int | None
    sources: tuple[dict, ...]
    chunks: tuple[dict, ...]

    @property
    def digest(self) -> str:
        return sources_digest(self.sources)


MAX_SUMMARY_CHARS = 6_000   # hosts/knowledge_summary.SUMMARY_CHARS: the stored bound of a summary


def sources_digest(rows) -> str:
    """The identity of what an export carries: source ids with their content hashes, in a fixed order."""
    body = json.dumps(sorted((row["source_id"], row["content_sha256"], row["kind"], row["source"]) for row in rows),
        separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(body.encode()).hexdigest()


def local_indexes(spec: AgentSpec, deploy) -> tuple[str, ...]:
    """Retrieval indexes this deployment serves from its own store; a hosted (HTTP) index keeps its binding."""
    config = spec.capabilities.get("retrieval")
    if config is None:
        return ()
    hosted = deploy.capabilities.get("retrieval")
    declared = () if hosted is None else hosted.indexes
    return () if config["index"] in declared else (config["index"],)


def _selected_ids(selections) -> set[str]:
    chosen = set()
    for selection in selections:
        if not isinstance(selection, dict) or not isinstance(selection.get("kind"), str) \
                or not isinstance(selection.get("sources"), list):
            continue
        for source in selection["sources"]:
            # hosts/knowledge.py:_publish keys a source by `selected_source_id`.
            if (source_id := selected_source_id(selection, source)) is not None:
                chosen.add(source_id)
    return chosen


async def _owned_source_rows(connection, scope, index, owner_subject_id, run_ids, listed=None, *, with_anatomy=False):
    jobs = (await connection.execute(select(ingest_results.c.selection).where(
        ingest_results.c.client_id == scope.client_id, ingest_results.c.tenant_id == scope.tenant_id,
        ingest_results.c.index_name == index, ingest_results.c.owner_subject_id == owner_subject_id,
        ingest_results.c.run_id.in_(run_ids), ingest_results.c.state == "complete"))).scalars().all()
    selected = _selected_ids(jobs)
    if listed is not None:
        # A delivered agent carries only the sources it may read, never the rest of the workspace's knowledge.
        selected &= set(listed)
    if not selected:
        return ()
    where = (sources.c.client_id == scope.client_id, sources.c.tenant_id == scope.tenant_id,
             sources.c.index_name == index, sources.c.source_id.in_(selected), sources.c.status == "ready")
    columns = [sources.c.source_id, sources.c.kind, sources.c.source, sources.c.content_sha256]
    if with_anatomy:
        # R4: the size is measured only when the anatomies are going to be read.
        columns.append(func.coalesce(func.octet_length(cast(sources.c.anatomy, Text)), 0).label("anatomy_bytes"))
    rows = (await connection.execute(select(*columns).where(*where).order_by(sources.c.source_id).limit(MAX_SOURCES + 1))).mappings().all()
    if len(rows) > MAX_SOURCES:
        raise KnowledgeExportRefused(f"knowledge: index {index!r} has too many sources for one export")
    owned = [{key: value for key, value in row.items() if key != "anatomy_bytes"} for row in rows]
    if with_anatomy:
        # R4: the size is known before a single anatomy is read. The stored JSONB text is NOT an upper bound of the manifest (it is
        # written with indent=2, so it is larger); the ceiling that counts is on the real bytes written (MAX_EXPORT_BYTES), which
        # the caller checks on the rendered text, so this earlier bound only keeps one read small.
        if sum(row["anatomy_bytes"] for row in rows) > MAX_ANATOMY_EXPORT_BYTES:
            raise KnowledgeExportRefused(f"knowledge: index {index!r} has anatomies too large for one export")
        found = dict((await connection.execute(select(sources.c.source_id, sources.c.anatomy).where(*where,
            sources.c.anatomy.is_not(None)))).all())
        for row in owned:
            if row["source_id"] in found:
                row["anatomy"] = found[row["source_id"]]
        # Issue #80, (review I1): a document's AI summary travels with it, only when the call finished (`done`) and only its text: never the
        # model, the attempt or the usage. It is model-written text, so `render_index` scans it for secrets like every other string.
        summaries = dict((await connection.execute(select(sources.c.source_id, sources.c.summary).where(*where,
            sources.c.summary.is_not(None)))).all())
        for row in owned:
            held = summaries.get(row["source_id"])
            if isinstance(held, dict) and held.get("state") == "done" and isinstance(held.get("text"), str) and held["text"].strip():
                row["summary"] = held["text"][:MAX_SUMMARY_CHARS]
    return tuple(owned)


async def _workspace_run_ids(units, principal, workspace_id):
    # A copied workspace's ingest job names a run id that has no run; the copy row is its proof.
    from agentogami.hosts.agent_copy_origins import knowledge_origins
    async with units(scope_of(principal)) as uow:
        associated = await associated_workspace_runs(uow, principal, workspace_id)
        return await knowledge_origins(uow.session, principal.client_id, principal.tenant_id, principal.subject_id, workspace_id,
                                       tuple(run.run_id for run, _ in associated))


async def read_owned_index(host, principal, workspace_id, index, *, with_chunks=True, listed=None) -> KnowledgeExport:
    """This owner's complete-ingest sources of `index` in this workspace, with their chunk texts.

    `listed` (`hosts/knowledge_scope.spec_source_ids` of the committed spec): None keeps them all (an internal
    agent reads its whole workspace); a tuple keeps only those sources (empty: none)."""
    scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
    run_ids = await _workspace_run_ids(host.units, principal, workspace_id)
    if not run_ids:
        return KnowledgeExport(index, None, None, (), ())
    async with host.engine.connect() as connection:
        if with_chunks:
            # R4 review: the sources (with their anatomy) and their chunks are one snapshot. In READ COMMITTED a re-chunk could commit
            # between the two statements and ship form-2 chunks with the old (or no) anatomy; REPEATABLE READ gives every statement
            # below the same view, so the pair is whole or the digest check after rendering refuses it.
            await connection.execution_options(isolation_level="REPEATABLE READ")
        row = (await connection.execute(select(indexes.c.model_id, indexes.c.dimensions).where(
            indexes.c.client_id == scope.client_id, indexes.c.tenant_id == scope.tenant_id,
            indexes.c.name == index))).mappings().first()
        if row is None:
            return KnowledgeExport(index, None, None, (), ())
        owned = await _owned_source_rows(connection, scope, index, principal.subject_id, run_ids, listed, with_anatomy=with_chunks)
        chunks = ()
        if with_chunks and owned:
            found = (await connection.execute(select(chunk_rows.c.chunk_id, chunk_rows.c.source_id,
                chunk_rows.c.position, chunk_rows.c.total, chunk_rows.c.text,
                *(chunk_rows.c[name] for name in CHUNK_PLACE_FIELDS)).where(
                chunk_rows.c.client_id == scope.client_id, chunk_rows.c.tenant_id == scope.tenant_id,
                chunk_rows.c.index_name == index, chunk_rows.c.source_id.in_([item["source_id"] for item in owned])
                ).order_by(chunk_rows.c.source_id, chunk_rows.c.position).limit(MAX_CHUNKS + 1))).mappings().all()
            if len(found) > MAX_CHUNKS:
                raise KnowledgeExportRefused(f"knowledge: index {index!r} has too many chunks for one export")
            chunks = tuple(dict(item) for item in found)
    return KnowledgeExport(index, row["model_id"], row["dimensions"], owned, chunks)


async def current_digest(host, principal, workspace_id, index, *, listed=None) -> str:
    """The identity of the owner's sources now; compared with the exported snapshot after rendering."""
    return (await read_owned_index(host, principal, workspace_id, index, with_chunks=False, listed=listed)).digest


def holds_secret_literal(text: str) -> bool:
    """Whether prose `text` holds a secret-shaped literal by the repo's credential check (`contracts._text_leak`, the port of Hermes
    agent/redact.py: prefixed keys such as sk-proj-, sk_live_, github_pat_, glpat-, a JWT, the BEGIN line of a private key (not its
    body: a caller that shows text line by line withholds the whole block itself, as brain/project_files.without_secrets does), a
    URL's user:password, a credential header such as Authorization: Bearer, or a credential assignment). Not covered: a URL password
    with no user name (redis://:pass@host) or a key with an invisible character inside it. An environment reference in
    documentation is prose, not a credential. The public spelling
    for the other host modules (tests/test_private_imports.py), as `capabilities.memory.safety.scan_memory_content` is."""
    return _text_leak(text, prose=True) == "holds a secret-shaped literal"


def _leaks(text: str, *, url: bool = False) -> bool:
    if url:
        parts = urlsplit(text)
        if parts.username or parts.password or _url_has_credential_param(text):
            return True
    # An environment reference in documentation is prose, not a credential; only a secret-shaped literal refuses.
    return holds_secret_literal(text)


# What a hidden span reads as. It starts with Hermes's own sentinel word (`_should_redact_assignment` leaves a value that starts
# with «redacted alone, so `API_KEY=«redacted»` is not a credential again) and holds only lowercase letters, so a header value of it
# is never opaque (`_looks_like_opaque_credential`). The padding keeps every length (see `hide_secret_literals`).
HIDDEN = "«redacted»"
_PAD = "*"
_HIDE_ROUNDS = 3   # NET-NEW: passes over one text; hiding a URL's userinfo can show a second one behind it, nothing needs more


class Hidden(NamedTuple):
    text: str
    spans: int          # how many spans were hidden: a count, never what they held
    inside_key: bool    # the text ends inside a private key block whose END line is not in it


def _cover(segment: str) -> str:
    """`segment` as `HIDDEN` and padding of the same length, its line breaks kept where they were."""
    fill = iter(HIDDEN + _PAD * len(segment) if len(segment) >= len(HIDDEN) else _PAD * len(segment))
    return "".join(char if char == "\n" else next(fill) for char in segment)


def hide_secret_literals(text: str, *, inside_key: bool = False) -> Hidden:
    """`text` with every span the credential check objects to (`contracts._secret_spans`, the source of `holds_secret_literal`)
    replaced in place by `HIDDEN` and padding. Ported from hermes-agent@0a374d167 agent/redact.py:redact_sensitive_text, with changes:
    the spans come from the check itself instead of a second set of patterns; a URL's userinfo is hidden with its `@` (so no
    `scheme://token@` is left) where Hermes keeps `user:***@`; and a span is covered character for character, never shortened,
    because a structured chunk's body is `text[-(end_char - start_char):]` (`ingest.chunk_body`) and an anatomy's offsets index
    the cleaned text: every place field the served host slices with stays exact. A credential shorter than `HIDDEN` is padded
    together with what makes it one (`PASSWORD=abcd` becomes `PASSWORD*****`: the name stays, the `=` goes; a short header goes
    whole). A private key block is hidden from its BEGIN line through its END line; `inside_key` says the text starts inside a
    block an earlier chunk began, so it is hidden up to its END line (or whole). The caller checks the result: a text that still
    trips is refused, never shipped."""
    hidden = 0
    if inside_key:
        end, closed = _private_key_block(text, 0)
        text, hidden = _cover(text[:end]) + text[end:], 1
        if not closed:
            return Hidden(text, hidden, True)
    # Does a block begun here run past the end? Read before hiding covers its BEGIN line.
    begun = None
    for begun in _PRIVATE_KEY_RE.finditer(text):
        pass
    inside_key = begun is not None and not _private_key_block(text, begun.end())[1]
    for _ in range(_HIDE_ROUNDS):
        spans = sorted(credential if credential[1] - credential[0] >= len(HIDDEN) else fallback
                       for credential, fallback in _secret_spans(text, prose=True))
        if not spans:
            break
        merged = [list(spans[0])]
        for start, end in spans[1:]:
            if start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        for start, end in reversed(merged):
            text = text[:start] + _cover(text[start:end]) + text[end:]
        hidden += len(merged)
    return Hidden(text, hidden, inside_key)


def _strings(value):
    """Every string VALUE inside an anatomy (keys are the anatomy's own fixed names)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _strings(child)


def _hide_strings(value):
    """An anatomy with every string VALUE hidden (keys are the anatomy's own fixed names), and the count."""
    if isinstance(value, str):
        found = hide_secret_literals(value)
        return found.text, found.spans
    if isinstance(value, dict):
        pairs = {key: _hide_strings(child) for key, child in value.items()}
        return {key: pair[0] for key, pair in pairs.items()}, sum(pair[1] for pair in pairs.values())
    if isinstance(value, (list, tuple)):
        pairs = [_hide_strings(child) for child in value]
        return [pair[0] for pair in pairs], sum(pair[1] for pair in pairs)
    return value, 0


def render_index(export: KnowledgeExport) -> dict[str, str]:
    """`{relative path: text}` for one index; refuses a torn read or a secret-shaped literal."""
    by_source: dict[str, list[dict]] = {}
    for chunk in export.chunks:
        by_source.setdefault(chunk["source_id"], []).append(chunk)
    manifest_sources = []
    lines = []
    leaking = []
    for number, source in enumerate(export.sources, 1):
        pieces = by_source.get(source["source_id"], [])
        # A re-ingest between the reads would leave a source with a different or partial chunk set.
        if not pieces or [piece["position"] for piece in pieces] != list(range(1, len(pieces) + 1)) \
                or any(piece["total"] != len(pieces) for piece in pieces):
            raise KnowledgeExportRefused(f"knowledge: source {number} of index {export.index!r} changed during export; retry")
        # The address or document name is the source's label and part of `sources_digest`: it is never rewritten, so one that
        # holds a credential refuses as it always did.
        if _leaks(source["source"], url=source["kind"] == "page"):
            leaking.append(number)
            continue
        # Text is hidden, not refused (`hide_secret_literals`). A delivered agent must never carry a secret, but a refusal with
        # no way out stopped normal users: an agent built over developer documentation, whose example setting lines
        # (`OPENROUTER_API_KEY=sk-or-v1-...`) are key-shaped, could not go live, and nobody can "remove it" from a public page.
        # Hiding keeps every length, so the place fields and the anatomy's offsets stay exact; the content hash and the digest
        # stay those of what was ingested. A text that still trips after hiding refuses (fail closed).
        hidden, texts, inside_key = 0, [], False
        for piece in pieces:
            found = hide_secret_literals(piece["text"], inside_key=inside_key)
            texts.append(found.text)
            hidden, inside_key = hidden + found.spans, found.inside_key
        anatomy, summary = source.get("anatomy"), source.get("summary")
        if anatomy is not None:
            anatomy, count = _hide_strings(anatomy)
            hidden += count
        if summary is not None:
            found = hide_secret_literals(summary)
            summary, hidden = found.text, hidden + found.spans
        if (any(_leaks(text) for text in texts) or any(_leaks(string) for string in _strings(anatomy))
                or (summary is not None and _leaks(summary))):
            # P64: every source that leaks is named in the one refusal (by its number, the diagnostic stays fixed), so the
            # client fixes them all in one round instead of one per export attempt.
            leaking.append(number)
            continue
        manifest_sources.append({"source_id": source["source_id"], "kind": source["kind"], "source": source["source"],
            "content_sha256": source["content_sha256"], "chunks": len(pieces),
            **({"anatomy": anatomy} if anatomy is not None else {}),
            **({"summary": summary} if summary is not None else {}),
            # How many spans were hidden, so a later screen can tell the owner; never what they held.
            **({"hidden_spans": hidden} if hidden else {})})
        lines.extend(json.dumps({"chunk_id": piece["chunk_id"], "source_id": piece["source_id"],
            "position": piece["position"], "total": piece["total"], "text": text,
            **{name: piece[name] for name in CHUNK_PLACE_FIELDS if piece.get(name) is not None}},
            ensure_ascii=False, sort_keys=True) for piece, text in zip(pieces, texts))
    if leaking:
        # Positions only: the class doc forbids source text and URLs in a diagnostic. Exporting the other sources and leaving
        # these out is not offered: the exported digest covers every source, and a delivered agent that silently lacks a document
        # answers differently from the one that was tested.
        where = (f"source {leaking[0]}" if len(leaking) == 1
                 else f"sources {', '.join(map(str, leaking[:20]))}{f' and {len(leaking) - 20} more' if len(leaking) > 20 else ''}")
        raise KnowledgeExportRefused(
            f"knowledge: {where} of index {export.index!r} {'holds' if len(leaking) == 1 else 'hold'} a secret-shaped literal; "
            "remove it and ingest again")
    manifest = {"format": FORMAT, "index": export.index, "embedding": {"model_id": export.model_id,
        "dimensions": export.dimensions, "vectors_included": False,
        "note": "Re-embed the chunk texts through the project's own embedding route; no key or vector is exported."},
        "sources": manifest_sources}
    base = f"knowledge/{export.index}/"
    return {base + "manifest.json": json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            base + "chunks.jsonl": "".join(line + "\n" for line in lines)}
