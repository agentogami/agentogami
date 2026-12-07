"""`read_artifact`: a spilled tool result read back, page by page (work item 04.37; spec 04 v1 row 04.37 and its
tools table; design section 10.1 "Spill after commit": "The model gets an excerpt and a reference, which it can read
through a READ tool under the same authority").

A result over its tool's limit, or over the step's budget, is spilled (02.75, `spill.py`): the model gets a
`<persisted-output>` block that names an artifact. This is the tool that block tells the model to use. It is a
native tool of dispatch, with its own `ToolSpec` (`READ_ARTIFACT_SPEC`: READ, no scope, never asks), and it goes
through dispatch like any tool: the guard, the token, the audit and the census (A2). Compose adds it to every
composition that can spill, the one given the artifact store and the run fence (`compose/composer.py:assemble`),
and the host puts it in the root scope's allowed tools (`hosts/wiring.py:open_kernel`). Its name is reserved
(`spill.RESERVED_TOOL_NAMES`): a client tool of that name is refused at compose.

The authority. The reference is read in the caller's client and
tenant (`scope_of` its principal), so another tenant's row is not seen. The producing tool is the one the row's run
and call name in that run's tool-call index (`message_tool_calls`, runtime's writer). Its owner must equal the
authenticated principal's subject. The caller's run must allow
that tool (`RunScope.allowed_tools`), its composition must hold it, and its principal must hold the tool's scopes:
policy's own rule for a call of that tool (`policy/evaluation.py`). Whatever fails, the answer is the one a
reference that never existed gets (`_NOT_FOUND`), so no answer tells the caller that a row exists. An upload
(04.39) instead requires an explicit attachment association under the caller's
client, tenant, owner and actual persisted run session. Its converted text is read.

The page (manager's ruling 4, `artifact_page`). `offset` is in characters of the stored text, `max_tokens` is
clamped to 1..10,000 ("at most 10K tokens per call"), and the page, its frame included, is the longest
that fits, cut back to a line's end when one is within 500 characters (reference `cap_range`,
simplified to a line). It starts with reference's range label `[chars a-b of N]` and ends with the offset to read
next, in Hermes's words, or says the end is reached. A page is never spilled again (`spill.PINNED_RESULT_LIMITS`):
the step fitter returns a bounded continuation when the aggregate exceeds (5). The reader is conservatively
untrusted: raw pages persist, and only request copies carry its fence, counted inside the page limit.

Errors are results, never raises (manager's ruling 7): not-found, a bad reference, a non-text artifact and bytes
the store cannot read are each `{"error": ...}`, as every denial (Hermes `tool_error`). The store's failure is
logged by its class, with no content. A database that cannot be reached (`StateUnavailable`) goes on as raised:
the run cannot go on without its state.

Not imported by the package's `__init__`: it reads state's repositories, and the client surface that reaches
dispatch (`agentogami.api`) loads no driver (`.importlinter` contract `api-loads-no-driver-or-sdk`).

Benchmark: reference-app@bc909070 backend/app/services/stored_content_service.py:StoredContentService.get_owned
(L530-557: the reference resolved in its owner's scope, else None), `cap_range` (L182-189), `range_label`
(L264-275) and backend/app/services/stored_read_tools.py:read_stored (L657; the longest range that fits, by
binary search, L930-940; "Unknown reference ...", L69-72; "temporarily unreadable ...", L504-506);
hermes-agent@0a374d167 tools/file_tools.py:_truncate_to_char_budget (L65-92: the cursor always advances) and
`_apply_char_budget` (L95-107: "Use offset=N to continue."); tools/budget_config.py:PINNED_THRESHOLDS (L9-10).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Final, cast

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import RunContext
from pydantic_ai.tools import Tool

from agentogami.contracts import (
    ApprovalNever,
    ArtifactStore,
    BlobRef,
    EffectClass,
    NotFound,
    RunDeps,
    ToolSpec,
)
from agentogami.kernel.dispatch.artifact_page import MAX_PAGE_TOKENS, artifact_page
from agentogami.kernel.dispatch.native import authorized_for
from agentogami.kernel.dispatch.registry import ToolRegistry
from agentogami.kernel.dispatch.spill import READ_ARTIFACT
from agentogami.kernel.events.untrusted import maybe_wrap_untrusted
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import SqlUnitOfWorkFactory
from agentogami.kernel.state.repositories import ArtifactRepository, ToolCallIndexRepository

__all__ = ["READ_ARTIFACT_SPEC", "ReadArtifactArgs", "artifact_page", "read_artifact_tool"]

_log = logging.getLogger(__name__)

# An artifact's ID (`artifacts.insert_artifact`: a `uuid4().hex`).
_REF: Final = re.compile(r"[0-9a-f]{32}")


# changes: our references are the ones a `<persisted-output>` block names. One text for every denial, so the
# answer for another tenant's row, or a tool the caller may not use, is the answer for no row at all.
_NOT_FOUND: Final = (
    "Unknown artifact reference. Use the reference a <persisted-output> block of an earlier tool result names."
)
_BAD_REF: Final = (
    "Not an artifact reference: a reference is the 32 hexadecimal characters after "
    "'Full output saved to: artifact' in a <persisted-output> block."
)

_UNREADABLE: Final = (
    "This artifact is temporarily unreadable. Do not conclude that the information is absent; retry later."
)


class ReadArtifactArgs(BaseModel):
    """`read_artifact`'s arguments. Out-of-range numbers are clamped, never refused (Hermes's `read_file`)."""

    model_config = ConfigDict(extra="forbid")

    ref: str = Field(description="The artifact reference a <persisted-output> block names.")
    offset: int = Field(default=0, description="The character to start at (0 = the start).")
    max_tokens: int = Field(
        default=MAX_PAGE_TOKENS, description=f"The page's size in tokens, at most {MAX_PAGE_TOKENS:,}."
    )


READ_ARTIFACT_SPEC: Final = ToolSpec(
    name=READ_ARTIFACT,
    version="1",
    input_model=ReadArtifactArgs,
    effect=EffectClass.READ,
    scopes=frozenset(),  # the producing tool's scopes are checked on each read
    approval=ApprovalNever(),
    untrusted=True,  # request copies label every reader page conservatively
)

_DESCRIPTION: Final = (
    "Read a tool result that was too large to show and was saved instead, one page at a time. Give the "
    "reference a <persisted-output> block names. A page starts with [chars a-b of N] and ends with the offset "
    "to read next, or says the end is reached; read on from that offset to see the rest. A page is at most "
    f"{MAX_PAGE_TOKENS:,} tokens (max_tokens)."
)


def _error(message: str) -> str:
    """A denial's result: `{"error": message}` (Hermes `tools/registry.py:tool_error`, L1022)."""
    return json.dumps({"error": message}, ensure_ascii=False)


def _readable(media_type: str) -> bool:
    """Whether bytes of `media_type` are text: `text/*`, or JSON (a spilled structured result)."""
    base = media_type.split(";", 1)[0].strip().lower()
    return base.startswith("text/") or base == "application/json"


async def resolve_artifact(*, units, registry, deps, ref):
    """Shared read/search authority. Preserve producer rights; uploads need actual session."""
    from agentogami.kernel.dispatch.attachments import attachment_source
    async with units(scope_of(deps.identity.principal)) as uow:
        row = await ArtifactRepository(uow.session, uow.scope).get(ref)
        if row.owner != deps.identity.principal.subject_id:
            raise NotFound(_NOT_FOUND)
        if row.run_id is None and row.tool_call_id is None:
            run = await uow.runs.get(deps.identity.run_id)
            if run.principal.subject_id != deps.identity.principal.subject_id:
                raise NotFound(_NOT_FOUND)
            source = await attachment_source(uow, deps.identity.principal, run.session_id, ref)
            if source is None:
                raise NotFound(_NOT_FOUND)
            text_row = await ArtifactRepository(uow.session, uow.scope).get(source["text_artifact_id"])
            index_row = await ArtifactRepository(uow.session, uow.scope).get(source["index_artifact_id"])
            if text_row.owner != row.owner or index_row.owner != row.owner:
                raise NotFound(_NOT_FOUND)
            return text_row, index_row
        if row.run_id is None or row.tool_call_id is None:
            raise NotFound(_NOT_FOUND)
        name = await ToolCallIndexRepository(uow.session, uow.scope).tool_of(row.run_id, row.tool_call_id)
        spec = None if name is None else registry.resolve(name)
        if (spec is None or spec.name not in deps.scope.allowed_tools
                or not spec.scopes <= deps.identity.principal.scopes):
            raise NotFound(_NOT_FOUND)
        return row, None


def read_artifact_tool(*, store: ArtifactStore, units: SqlUnitOfWorkFactory, registry: ToolRegistry) -> Tool[Any]:
    """The SDK tool `read_artifact`, for a composition whose spill writes to `store` and whose tools are
    `registry`'s: the caller registers it with `READ_ARTIFACT_SPEC` (see the module docstring)."""

    # `ctx` is positional-only, as `native.sdk_tool`'s: the SDK calls `call(run_ctx, **args)`.
    async def call(ctx: RunContext[Any], /, **_args: Any) -> str:
        # The args are the ones dispatch authorized (`native.sdk_tool`), never the SDK's.
        action = authorized_for(READ_ARTIFACT_SPEC, ctx)
        deps = cast(RunDeps, ctx.deps)  # dispatch runs a tool only with the run's deps
        args = ReadArtifactArgs.model_validate(dict(action.prepared.args))
        ref = args.ref.strip()
        if _REF.fullmatch(ref) is None:
            return _error(_BAD_REF)
        
        # row only in its owner's scope, else None), with changes: the scope is the caller's client and tenant,
        # and the row's producing tool must be one the caller may call.
        try:
            row, _ = await resolve_artifact(units=units, registry=registry, deps=deps, ref=ref)
        except NotFound:
            return _error(_NOT_FOUND)
        if not _readable(row.media_type):
            return _error(f"This artifact is {row.media_type}, not text: read_artifact reads text only.")
        try:
            data = await store.open(BlobRef(name=row.name, sha256=row.sha256, size=row.size))
        except Exception as error:  # the store's failure is the call's result, logged without content
            _log.warning("read_artifact: artifact %s is unreadable (%s)", row.artifact_id, type(error).__name__)
            return _error(_UNREADABLE)
        text = data.decode("utf-8", errors="replace")

        def fenced(page: str) -> str:
            """Size the request copy's label without storing it."""
            return cast(str, maybe_wrap_untrusted(READ_ARTIFACT, page))

        return artifact_page(text, args.offset, args.max_tokens, wrap=fenced)

    return Tool.from_schema(
        call,
        name=READ_ARTIFACT,
        description=_DESCRIPTION,
        json_schema=ReadArtifactArgs.model_json_schema(),
        takes_ctx=True,
    )
