"""/ 05.52: `agentogami knowledge load`, the delivered project's loader for the knowledge its export carried.

05.44 exports the owner's knowledge as TEXTS, never vectors or keys: `knowledge/<index>/manifest.json` and `chunks.jsonl`
(`client_export_knowledge.py`). A delivered project has no index until someone embeds them, and the embedding is the
project's own business: its spec's `embedding` role, its deploy file's provider and key reference. This command does exactly
that, once, as the operator, and stores each source with the product's `KnowledgeStore` (the writer of the index; a source is
replaced whole, so a second load is a refresh, not a duplicate):

    agentogami knowledge load [--env ENV] [--index NAME] [--tenant ACCOUNT] [--dry-run] [--json]   # run in the project folder

- Found as `agentogami migrate` finds its deployment: `AGENTOGAMI_CLIENT_ROOT`, the database URL from its variable, its secret
  variable or the deploy file's `state.postgres_dsn`, and the provider key from the deploy file's reference.
- The index is read-only data for the account that will search it: `--tenant` names that account (the client's id by
  default, as `inspect` and `reconcile` do).
- The embedding model is the project's own role, not the exporting deployment's: the index takes that model's name and the
  size it answers (1536 on a route that selects it, else the route's native size, which must be one the store was
  migrated for). A project that already holds the index under another model refuses (`re-embed a new index`).
- R4: a chunk line may carry `section_id`, `start_char`, `end_char`, `page_from` and `page_to`, and a manifest source an `anatomy` (a
  JSON object of at most `MAX_ANATOMY_BYTES`). All are optional, so an export that predates them loads unchanged; a present one is
  checked the way the store's CHECK constraints check it (the span both or neither, `0 <= start < end`; the pages both or neither,
  `1 <= from <= to`; a non-empty section id) and a bad one refuses the load before a text is embedded.
- Issue #80: a manifest source may carry a `summary` (its AI-written summary, a string of at most `MAX_SUMMARY_CHARS`; model-written and untrusted, scanned at export). It loads as a finished summary of that source's content hash; a malformed one refuses the load.
- Nothing outside the manifest is read. The manifest is checked against its chunks (every source, every position, the
  counts) before a single request is sent; a count over the export bounds is refused. `--dry-run` stops after that check
  and says what would be embedded. The command is an operator step, not a run, but its requests are governed and recorded
  like a run's (A2-07, (9); design I2): each batch of at most 100 texts is admitted before it is sent, as a
  reservation under the operator's budget scope (`kernel/budget/operator.py`: the deployment's day, the operator `cli`'s day
  and the step's own cap, the agent's per-run cap), and settled with the usage the route reports. A day already spent refuses
  the load before anything is sent.
- Never printed: a key, a vector, a chunk's text. Only index names and counts.

Ported from the ladder's operator script (tests/ladder/ladder_steps.py, 05.39), which this replaces. The request goes through
the gateway's embedding module (`kernel/gateway/embeddings.py:OperatorEmbedder`, the wire and the accounting of
`GovernedEmbedder._send`, admitted through the operator's ledger instead of a run's): this host imports no provider SDK. The loader's own checks stay here: finite values, one size.
"""
from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from agentogami.hosts.provider_keys import host_secrets
from sqlalchemy import select

from agentogami.capabilities.knowledge.store import SUPPORTED_DIMENSIONS, KnowledgeChunk, KnowledgeStore, indexes
from agentogami.contracts import Cost, Principal, PrincipalKind, TenantScope
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import check_environment, load_client
from agentogami.capabilities.knowledge.anatomy import MAX_ANATOMY_BYTES
from agentogami.hosts.client_export_knowledge import CHUNK_PLACE_FIELDS, FORMAT, MAX_CHUNKS, MAX_SOURCES, MAX_SUMMARY_CHARS
from agentogami.hosts.inspect_run import SUBJECT_ID, InspectError
from agentogami.hosts.refusals import REFUSED, refusal_for
from agentogami.hosts.settings import ENV_VAR, HostSettings
from agentogami.kernel.budget.operator import OperatorAttempts
from agentogami.kernel.compose import period_allowances
from agentogami.kernel.gateway.embeddings import EmbeddingRefused, EmbeddingVector, OperatorEmbedder, request_batches
from agentogami.kernel.gateway.pricing import Prices
from agentogami.kernel.state.event_loop import run_async

__all__ = ["KnowledgeLoadError", "carried_left_out", "load_knowledge", "render_failure", "render_load", "read_export"]

_INDEX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
Embed = Callable[[Sequence[str], int | None], Awaitable[list[list[float]]]]


class KnowledgeLoadError(InspectError):
    """The export or the project cannot be loaded; one line, never a text, a key or a vector. `code` is the embedding refusal's
    (`EmbeddingRefused.code`), None for any other reason."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


def _place_ok(chunk: dict) -> bool:
    """R4: the optional place of a structured chunk, valid as the store would take it: a non-empty section id; the span both or
    neither (whole numbers, `0 <= start < end`, and a span that can be the chunk's body: shorter than its text, after the header's line break, not blank, as
    `ingest.chunk_body` takes it); the pages both or neither (`1 <= from <= to`)."""
    def whole(value):
        return type(value) is int and value <= 2**31 - 1
    section = chunk.get("section_id")
    if section is not None and not (isinstance(section, str) and 0 < len(section) <= 64):
        return False
    start, end = chunk.get("start_char"), chunk.get("end_char")
    if (start is None) != (end is None) or (start is not None and not (whole(start) and whole(end) and 0 <= start < end)):
        return False
    if start is not None:
        text = chunk.get("text")
        # a body is `text[-(end - start):]` and sits after the header's blank line (`ingest`: header, "\n\n", body): so the character
        # before it is that line break, and a body never starts with one (a chunk start drops blank lines, `ingest.stitch_spans`): a span
        # longer than the body but shorter than the whole text would take the header's line break or more of the header.
        if (not isinstance(text, str) or end - start >= len(text) or text[len(text) - (end - start) - 1] != "\n"
                or not text[-(end - start):].strip() or text[-(end - start)] == "\n"):
            return False
    first, last = chunk.get("page_from"), chunk.get("page_to")
    return (first is None) == (last is None) and (first is None or (whole(first) and whole(last) and 1 <= first <= last))


def _anatomy_ok(anatomy: Any) -> bool:
    return isinstance(anatomy, dict) and len(json.dumps(anatomy, ensure_ascii=False).encode("utf-8")) <= MAX_ANATOMY_BYTES


def read_export(root: Path, only: str | None = None) -> list[dict]:
    """Every `knowledge/<index>` of the project, checked against itself: `[{index, sources, chunks}]` with each source's chunk
    list in order. Raises KnowledgeLoadError for a torn or unknown export."""
    base = root / "knowledge"
    if not base.is_dir():
        raise KnowledgeLoadError("this project carries no knowledge folder: nothing to load")
    folders = sorted(path for path in base.iterdir() if path.is_dir())
    if only is not None:
        if not _INDEX.fullmatch(only):
            raise KnowledgeLoadError("--index is not an index name")
        folders = [path for path in folders if path.name == only]
        if not folders:
            raise KnowledgeLoadError(f"knowledge/{only} is not in this project")
    if not folders:
        raise KnowledgeLoadError("knowledge/ holds no index: nothing to load")
    found, total = [], 0
    for folder in folders:
        try:
            manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
            lines = [json.loads(line) for line in (folder / "chunks.jsonl").read_text(encoding="utf-8").splitlines() if line]
        except (OSError, UnicodeDecodeError, ValueError):
            raise KnowledgeLoadError(f"knowledge/{folder.name}: manifest.json or chunks.jsonl is missing or not readable") from None
        where = f"knowledge/{folder.name}"
        if (not isinstance(manifest, dict) or manifest.get("format") != FORMAT or manifest.get("index") != folder.name
                or not _INDEX.fullmatch(folder.name) or not isinstance(manifest.get("sources"), list)):
            raise KnowledgeLoadError(f"{where}: this is not a knowledge export this release loads")
        if len(manifest["sources"]) > MAX_SOURCES or len(lines) > MAX_CHUNKS:
            raise KnowledgeLoadError(f"{where}: more sources or chunks than an export carries")
        by_source: dict[str, list[dict]] = {}
        for chunk in lines:
            if (not isinstance(chunk, dict) or not all(isinstance(chunk.get(name), str) and chunk[name]
                                                      for name in ("chunk_id", "source_id", "text"))
                    or type(chunk.get("position")) is not int or type(chunk.get("total")) is not int or not _place_ok(chunk)):
                raise KnowledgeLoadError(f"{where}: a chunk is malformed")
            by_source.setdefault(chunk["source_id"], []).append(chunk)
        sources = []
        for source in manifest["sources"]:
            ok = (isinstance(source, dict) and all(isinstance(source.get(name), str) and source[name]
                                                   for name in ("source_id", "kind", "source", "content_sha256")))
            if ok and "anatomy" in source and not _anatomy_ok(source["anatomy"]):
                raise KnowledgeLoadError(f"{where}: a source's anatomy is malformed")
            if ok and "summary" in source and not (isinstance(source["summary"], str) and source["summary"].strip()
                                                   and len(source["summary"]) <= MAX_SUMMARY_CHARS and "\x00" not in source["summary"]):
                raise KnowledgeLoadError(f"{where}: a source's summary is malformed")
            pieces = sorted(by_source.pop(source["source_id"], []), key=lambda piece: piece["position"]) if ok else []
            if (not ok or not pieces or [piece["position"] for piece in pieces] != list(range(1, len(pieces) + 1))
                    or any(piece["total"] != len(pieces) for piece in pieces) or source.get("chunks") != len(pieces)):
                raise KnowledgeLoadError(f"{where}: a source does not match its chunks; export again")
            sources.append({**source, "pieces": pieces})
        if by_source:
            raise KnowledgeLoadError(f"{where}: chunks of a source the manifest does not list")
        total += len(lines)
        found.append({"index": folder.name, "sources": sources, "chunks": len(lines)})
    return found


def carried_left_out(root: Path, agent: dict) -> tuple[str, ...]:
    """The source ids of the documents `agent` (its agent.yaml) carries whole that this project's own knowledge could not put in front
    of it: another content than the one agent.yaml names, or too long for an agent that cannot search. A source the package does not
    have is not one: its owner removed it."""
    from agentogami.capabilities.knowledge.structured_read import exported_document
    from agentogami.capabilities.retrieval.pinned import not_placed
    retrieval = (agent.get("capabilities") or {}).get("retrieval") or {}
    pins = {pin["source"]: pin["sha256"] for pin in retrieval.get("pinned") or ()}
    if not pins or not (root / "knowledge" / str(retrieval.get("index"))).is_dir():
        return ()
    [exported] = read_export(root, retrieval["index"])
    held = [source for source in exported["sources"] if source["source_id"] in pins]
    out = {source["source_id"] for source in held if source["content_sha256"] != pins[source["source_id"]]}
    if retrieval.get("search") is False:
        out |= {document.source_id for document in not_placed([exported_document(source, source["pieces"]) for source in held])}
    return tuple(sorted(out))


async def _openai_embed(base_url: str, key: str, model: str, http_client: Any = None, *, ledger: Any, prices: Prices,
                        unbilled_errors: bool = False) -> Embed:
    """The gateway's embedding wire for a step that is not a run (`kernel.gateway.embeddings.OperatorEmbedder`; the
    provider SDK stays in the gateway), admitting and recording each request through `ledger`. Its refusals are status-only
    lines, carried here as KnowledgeLoadError."""
    embedder = OperatorEmbedder(base_url, key, model, http_client=http_client, ledger=ledger, prices=prices,
                                unbilled_errors=unbilled_errors)

    async def embed(texts: Sequence[str], dimensions: int | None) -> list[list[float]]:
        try:
            return await embedder.embed(texts, dimensions)
        except EmbeddingRefused as error:
            raise KnowledgeLoadError(str(error), code=error.code) from None
    embed.close = embedder.close  # type: ignore[attr-defined]
    return embed


def load_knowledge(*, env: str = "dev", index: str | None = None, tenant: str | None = None, dry_run: bool = False,
                   environ: Mapping[str, str] | None = None, root: Path | None = None,
                   embed: Embed | None = None, http_client: Any = None, begun: list[str] | None = None) -> list[dict]:
    """Embed and store the project's exported knowledge. Returns `[{index, sources, chunks, embedded}]`. `embed` is for
    a test (a stand-in route) and so is `http_client` (the HTTP client the call goes through); production builds the OpenAI-compatible call from the project's own role and deploy file.
    `begun` collects the id of every source just before it is written, so a caller knows what a failed load may have changed."""
    environ = dict(os.environ if environ is None else environ)
    environ[ENV_VAR] = env
    settings = None
    try:
        settings = HostSettings.from_env(environ)
        project = settings.client_root if root is None else root
        client = load_client(project, settings.env)
        check_environment(client)
        exported = read_export(project, index)
        role = client.spec.models.get("embedding")
        if role is None:
            raise KnowledgeLoadError("agent.yaml has no `embedding` model role: there is nothing to embed with")
        provider_name, _, model_name = role.model.partition(":")
        provider = client.deploy.providers.get(provider_name)
        known = None if provider is None else provider.models.get(model_name)
        if known is None or provider.wire != "openai":
            raise KnowledgeLoadError("the embedding role must name an OpenAI-compatible provider model of the deploy file")
        account = tenant or settings.client_id
        if dry_run:
            return [{"index": item["index"], "sources": len(item["sources"]), "chunks": item["chunks"], "embedded": 0}
                    for item in exported]

        per_run = client.spec.budget.per_run_micro
        if embed is None and per_run is None:
            raise KnowledgeLoadError("agent.yaml has no budget.per_run: the load has no cap of its own to run under")

        async def apply() -> list[dict]:
            secrets = host_secrets(environ)  # the appliance's sealed provider keys first (Docker feature step 4)
            key = (await secrets.resolve(provider.api_key)).reveal()
            send = embed
            asked = None if not known.embedding_dimensions_supported else 1536
            results = []
            try:
                async with bootstrap(settings, secrets=secrets,
                                     database_ref=client.deploy.state.postgres_dsn) as host:
                    if send is None:   # A2-07: the load's requests are admitted and recorded under the operator's budget scope
                        operator = Principal(client_id=settings.client_id, tenant_id=account, subject_id=SUBJECT_ID,
                                             kind=PrincipalKind.SERVICE, scopes=frozenset())
                        ledger = OperatorAttempts(
                            host.units, operator, allowances=period_allowances(client.spec, client.deploy),
                            limit=Cost(amount=per_run, currency=client.spec.budget.currency), step="knowledge-load")
                        send = await _openai_embed(provider.base_url, key, model_name, http_client, ledger=ledger,
                                                   prices=Prices(**known.prices.model_dump()),
                                                   unbilled_errors=provider.unbilled_errors_source is not None)
                    store = KnowledgeStore(host.engine)
                    scope = TenantScope(client_id=settings.client_id, tenant_id=account)
                    # Before a single text is embedded (and paid for): an index that already holds another model, or a size
                    # this route would not give it, refuses now.
                    async with host.engine.connect() as connection:
                        held = {row["name"]: row for row in (await connection.execute(select(indexes).where(
                            indexes.c.client_id == scope.client_id, indexes.c.tenant_id == scope.tenant_id,
                            indexes.c.name.in_([item["index"] for item in exported])))).mappings()}
                    for name, row in held.items():
                        if row["model_id"] != model_name or (asked is not None and row["dimensions"] != asked):
                            raise KnowledgeLoadError(f"index {name} already holds another embedding model or size; "
                                                     "load into a new index")
                    for item in exported:
                        created = False
                        embedded = 0
                        for source in item["sources"]:
                            vectors: list[list[float]] = []
                            texts = [piece["text"] for piece in source["pieces"]]
                            # The requests fit the model's window (P64, as an ingest sends them), not a fixed 100 texts:
                            # production 2026-11-08, Go live of an 8-document agent on baai/bge-m3 (window 8194) failed on HTTP 429
                            # three times while 100-chunk requests went out; the platform's ingest of the same chunks did not.
                            for batch in request_batches(tuple(texts), known.window):
                                vectors.extend(await send(list(batch), asked))
                            size = len(vectors[0]) if vectors else 0
                            if (not vectors or size not in SUPPORTED_DIMENSIONS or any(len(vector) != size for vector in vectors)
                                    or any(not math.isfinite(value) for vector in vectors for value in vector)):
                                raise KnowledgeLoadError("the embedding route answered vectors of a size the store was not "
                                                         "migrated for, or not numbers")
                            if begun is not None:
                                begun.append(source["source_id"])     # before the store is asked: a write that fails may have happened
                            if not created:
                                try:
                                    await store.create_index(item["index"], scope=scope, model_id=model_name, dimensions=size)
                                except ValueError:
                                    raise KnowledgeLoadError(f"index {item['index']} already holds another embedding model "
                                                             "or size; load into a new index") from None
                                created = True
                            await store.replace_source(item["index"], source["source_id"], scope=scope, kind=source["kind"],
                                source=source["source"], content_sha256=source["content_sha256"], chunks=[
                                    KnowledgeChunk(piece["chunk_id"], piece["text"],
                                                   EmbeddingVector(model_name, size, tuple(float(v) for v in vector)),
                                                   None, *(piece.get(name) for name in CHUNK_PLACE_FIELDS))
                                    for piece, vector in zip(source["pieces"], vectors)], anatomy=source.get("anatomy"),
                                # Issue #80 (review I1): the AI summary of the exported agent, loaded as it was (done), for this content hash
                                summary=None if "summary" not in source else {"state": "done", "text": source["summary"], "sha": source["content_sha256"],
                                                                              "tries": 1, "model": "export"})
                            embedded += len(texts)
                        results.append({"index": item["index"], "sources": len(item["sources"]), "chunks": item["chunks"],
                                        "embedded": embedded})
            finally:
                close = getattr(send, "close", None)
                if close is not None:
                    await close()
            return results

        return run_async(apply())
    except KnowledgeLoadError:
        raise
    except REFUSED as error:
        raise InspectError(refusal_for(error, settings).why) from None


def render_failure(error: InspectError, begun: Sequence[str]) -> str:
    """The JSON line of a load that failed. `written`: how many sources it had begun to write; 0 means the index is as it was."""
    return json.dumps({"error": error.message, "code": getattr(error, "code", None), "written": len(begun)}, sort_keys=True)


def render_load(results: Sequence[dict], *, as_json: bool, dry_run: bool = False) -> str:
    if as_json:
        return json.dumps({"dry_run": dry_run, "indexes": list(results)}, sort_keys=True)
    verb = "would embed" if dry_run else "embedded"
    return "\n".join(f"{item['index']}: {verb} {item['chunks'] if dry_run else item['embedded']} chunk(s) of "
                     f"{item['sources']} source(s)" for item in results)
