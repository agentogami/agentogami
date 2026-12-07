"""04.39 / governed BM25 search of an authorized artifact, <=5K units."""

import asyncio
import logging

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.tools import Tool

from agentogami.contracts import ApprovalNever, BlobRef, EffectClass, NotFound, ToolSpec
from agentogami.kernel.dispatch.artifact_page import fit_search_result
from agentogami.kernel.dispatch.attachments import text_index
from agentogami.kernel.dispatch.bm25 import BM25Index, ranked_passages
from agentogami.kernel.dispatch.native import authorized_for
from agentogami.kernel.dispatch.read_artifact import _BAD_REF, _NOT_FOUND, _REF, _UNREADABLE, _error, _readable, resolve_artifact
from agentogami.kernel.events.estimate import normalize_result_text

SEARCH_ARTIFACT = "search_artifact"
_log = logging.getLogger(__name__)


class SearchArtifactArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ref: str
    questions: list[str] = Field(min_length=1, max_length=5)


SEARCH_ARTIFACT_SPEC = ToolSpec(name=SEARCH_ARTIFACT, version="1", input_model=SearchArtifactArgs,
    effect=EffectClass.READ, scopes=frozenset(), approval=ApprovalNever(), untrusted=True)


def search_artifact_tool(*, store, units, registry):
    async def call(ctx, /, **_args):
        action = authorized_for(SEARCH_ARTIFACT_SPEC, ctx)
        args = SearchArtifactArgs.model_validate(dict(action.prepared.args))
        ref = args.ref.strip()
        if _REF.fullmatch(ref) is None:
            return _error(_BAD_REF)
        try:
            row, index_row = await resolve_artifact(units=units, registry=registry, deps=ctx.deps, ref=ref)
        except NotFound:
            return _error(_NOT_FOUND)
        if not _readable(row.media_type):
            return _error("This artifact is not text: search_artifact searches text only.")
        try:
            def blob(row):
                return BlobRef(name=row.name, sha256=row.sha256, size=row.size)
            if index_row is not None:
                raw = await store.open(blob(index_row))
                index = await asyncio.to_thread(BM25Index.loads, raw)
            else:
                raw = await store.open(blob(row))
                index = await asyncio.to_thread(text_index, normalize_result_text(raw.decode("utf-8", errors="replace")))
            hits = await asyncio.to_thread(ranked_passages, index, args.questions)
            lines = [f"Search results for artifact {ref}; ranked by BM25."]
            for hit in hits:
                start = int(hit.metadata["start_char"])
                if start < 0:
                    raise ValueError("invalid search offset")
                lines.append(f"[chars {start}-{start + len(hit.text)}]\n{hit.text}")
        except Exception as error:
            _log.warning("search_artifact: artifact unreadable (%s)", type(error).__name__)
            return _error(_UNREADABLE)
        if not hits:
            lines.append("No matching passages. Try another question or read_artifact.")
        return fit_search_result("\n\n".join(lines), 5000)
    return Tool.from_schema(call, name=SEARCH_ARTIFACT,
        description="Search an artifact using 1 to 5 questions. Returns BM25-ranked passages with source character offsets, at most 5K tokens.",
        json_schema=SearchArtifactArgs.model_json_schema(), takes_ctx=True)
