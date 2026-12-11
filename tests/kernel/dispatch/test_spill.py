"""T02.75: present and spill (work item 02.75; spec 02 dispatch-policy §5 row 02.75, §6 T02.75; design §7.3
step 8, §10.1 L1003, I6, I9; as amended by (7), (4)–(5)).

- `test_large_result_spilled_with_start_end_and_ref`: a result over its tool's `max_result_tokens` (a
  40K-token result, a failed read's error text too) is stored as an artifact, bytes then row, and the
  model gets Hermes's `<persisted-output>` block with its start, its end and the artifact's reference,
  naming `read_artifact` and `search_artifact`. The block reaches the model only once the row has
  committed; the stored history keeps the block, exactly as it was sent; the read's audit names the
  artifact, and `artifact.stored` is in the outbox with the row (I-1). A result at its limit is untouched.
  Another tenant cannot read the row (`NotFound`).
- `test_step_results_share_window_budget`: the results of one step share 30% of the window, clamped to
  4K–50K tokens; when they exceed it the largest are spilled first until they fit (Hermes
  `enforce_turn_budget`). Each bound of the clamp is tested from both sides.
- `test_kill_between_bytes_and_row`: a unit of work that fails after the bytes are stored and
  before the row commits leaves no row and an unreferenced file, which `collect_unreferenced` removes
  after the grace period, never before; the model gets the start and the end with no reference. A store
  that cannot store the bytes writes no row either.
- `test_stale_worker_cannot_write_the_spill_row` (I9): the row's unit is fenced first; a worker whose
  run moved on to another generation writes no row, its run stops with `StaleGeneration`, and no
  reference reaches the model.
- `test_compose_gives_the_kernel_its_window_and_spill`: compose hands the kernel capability the main
  model's `window` from the deploy file, and the spill when the host gives it the store and the fence.

The review's fixes (I-1 to I-3, M-1, M-2):
- `test_a_run_missing_at_the_spill_fence_stops_the_call` (M-1): `NotFound` from the spill's fence goes on as
  raised; an `OSError` from the store still falls back to the inline truncation.
- `test_spill_leaves_a_result_it_would_grow_inline` (M-2): the `shrinks` guard.
- `test_a_spilled_result_is_fingerprinted_by_its_content` (I-2): the block carries the content's sha256, and
  the no-progress guard's fingerprint of a block is that sha256 alone. The run-level proof, with the spill
  on a real run, is `tests/kernel/runtime/test_runtime_spill_progress.py`.
- `test_tokens_are_estimated_as_hermes_does` (I-3): Hermes's `estimate_tokens_rough`.

Postgres, with the budget tests' harness (a schema migrated to head and a seeded run), runtime's real run
fence (`Runtime.fence`, 02.31) and the filesystem store. Offline: 00.6's scripted model. A token is Hermes's
result bound, so an ASCII text of N characters is N bound units. The
tests retain their budget-boundary scenarios with `_text` expressed in these units.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic_ai import Agent, AgentRunResult, RunContext, Tool
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.toolsets import FunctionToolset
from sqlalchemy.ext.asyncio import AsyncEngine

_KERNEL_TESTS = Path(__file__).resolve().parents[1]
for _folder in ("budget", "runtime", "compose"):
    if str(_KERNEL_TESTS / _folder) not in sys.path:
        sys.path.insert(0, str(_KERNEL_TESTS / _folder))

from budget_harness import BudgetDb, RecordingEmit, SeededRun, make_budget, migrated_budget_db  # noqa: E402
from compose_harness import AGENT_YAML, DEV_YAML, EXAMPLE, dev_secrets, fixed_ceiling, tools_on_path  # noqa: E402
from runtime_harness import Ports, make_runtime  # noqa: E402

from agentogami.adapters.artifacts import FilesystemArtifactStore  # noqa: E402
from agentogami.contracts import (  # noqa: E402
    ApprovalNever,
    Artifact,
    BlobRef,
    EffectClass,
    Limits,
    NotFound,
    OutcomeKind,
    RunDeps,
    RunFence,
    RunScope,
    Scope,
    StaleGeneration,
    ToolSpec,
)
from agentogami.kernel.compose import Composer, load_agent_spec, load_deploy  # noqa: E402
from agentogami.kernel.dispatch import KernelToolCapability, ToolRegistry  # noqa: E402
from agentogami.kernel.dispatch.artifact_spill import ArtifactSpill  # noqa: E402
from agentogami.kernel.budget import result_fingerprint  # noqa: E402
from agentogami.kernel.dispatch.spill import (  # noqa: E402
    PERSISTED_OUTPUT_TAG,
    estimate_tokens_rough,
    persisted_block,
    presented,
    step_budget,
    truncated,
)
from agentogami.kernel.state import SqlUnitOfWork, SqlUnitOfWorkFactory, artifact_names  # noqa: E402
from agentogami.kernel.state.repositories import ArtifactRepository  # noqa: E402
from agentogami.testing.census import ToolCensus  # noqa: E402
from agentogami.testing.db import PgSchema, run_async  # noqa: E402
from agentogami.testing.fakes.model import ScriptedModel  # noqa: E402

DEADLINE = datetime(2030, 1, 1, tzinfo=timezone.utc)
CLOSING_TAG = "</persisted-output>"
REF = "0" * 32  # an artifact ID's length (`insert_artifact`: a uuid4 hex)
SHA = "0" * 64  # a sha256 hex


# --------------------------------------------------------------------------------------------
# The run's deps, READ tools and the agent compose builds (02.90): the kernel capability first, its
# guard on the toolset, and its spill on the real store, units and run fence.
# --------------------------------------------------------------------------------------------


class _Stop:
    """A `StopSignal`, as runtime will place it in the run's deps (02.32)."""

    def __init__(self) -> None:
        self._reason: str | None = None

    def is_set(self) -> bool:
        return self._reason is not None

    def reason(self) -> str | None:
        return self._reason

    def set(self, reason: str) -> None:
        self._reason = reason


def _deps(run: SeededRun, tools: Sequence[str]) -> RunDeps:
    """The deps runtime builds for the seeded run: its identity, with the scope its tools need."""
    identity = run.identity
    principal = identity.principal.model_copy(update={"scopes": frozenset({"crm.read"})})
    limits = Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=10_000_000)
    scope = RunScope(allowed_tools=set(tools), limits=limits, depth=0, deadline=DEADLINE)
    return RunDeps(identity=identity.model_copy(update={"principal": principal}), scope=scope, stop=_Stop())


class _Query(BaseModel):
    q: str


def _spec(name: str, **changes: Any) -> ToolSpec:
    fields: dict[str, Any] = dict(
        name=name, version="1", input_model=_Query, effect=EffectClass.READ, scopes=["crm.read"],
        approval=ApprovalNever(),
    )
    return ToolSpec(**{**fields, **changes})


Body = Callable[[str], Awaitable[Any]]


def _returning(value: Any) -> Body:
    async def body(q: str) -> Any:
        return value

    return body


def _raising(error: Exception) -> Body:
    async def body(q: str) -> Any:
        raise error

    return body


class _Script:
    """The model's script, and the history each request sent, as JSON taken when it was sent: what the
    model got, whatever happens to the message objects after."""

    def __init__(self, items: Sequence[Any]) -> None:
        self.items = list(items)
        self.sent: list[list[ModelMessage]] = []

    def __call__(self, messages: list[ModelMessage], info: Any) -> Any:
        self.sent.append(ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(messages)))
        return self.items.pop(0)


@dataclass
class _Built:
    census: ToolCensus
    kernel: KernelToolCapability
    script: _Script
    fake: ScriptedModel
    agent: Agent[Any, Any]

    async def run(self, deps: RunDeps) -> AgentRunResult[Any]:
        return await asyncio.wait_for(self.agent.run("hi", deps=deps), timeout=30)


def _build(
    script: Sequence[Any],
    bodies: Mapping[str, Body],
    *,
    specs: Sequence[ToolSpec] = (),
    inner: Sequence[AbstractCapability[Any]] = (),
    **keywords: Any,
) -> _Built:
    """One READ tool per entry of `bodies`, `name(q: str)`, registered with its spec in `specs` or the
    default one; `inner` are capabilities inside the kernel's; `keywords` are the kernel's."""
    census = ToolCensus()
    registry = ToolRegistry()
    kernel = KernelToolCapability(registry, observer=census, **keywords)
    named = {spec.name: spec for spec in specs}

    def tool(name: str, body: Body) -> Tool[Any]:
        async def run(ctx: RunContext[Any], q: str) -> Any:
            census.ran(name, ctx)
            return await body(q)

        return Tool(run, name=name, max_retries=1)

    tools = {name: tool(name, body) for name, body in bodies.items()}
    for name, made in tools.items():
        registry.register(named.get(name, _spec(name)), made.function)
    scripted = _Script(script)
    fake = ScriptedModel(scripted)
    agent = Agent(fake, toolsets=[kernel.guard(FunctionToolset(list(tools.values())))],
                  capabilities=[kernel, *inner], end_strategy="early")
    return _Built(census, kernel, scripted, fake, agent)


def _calls(*names: str) -> ModelResponse:
    """One step: a call of each tool, `call-<name>`, run concurrently."""
    return ModelResponse(parts=[ToolCallPart(name, {"q": "x"}, tool_call_id=f"call-{name}") for name in names])


def _returns(messages: Sequence[ModelMessage]) -> dict[str, Any]:
    return {
        part.tool_call_id: part.content
        for m in messages if isinstance(m, ModelRequest) for part in m.parts if isinstance(part, ToolReturnPart)
    }


def _text(tokens: int, tag: str) -> str:
    """An ASCII text of exactly `tokens` result-bound units (one byte each), its start, middle and
    end marked."""
    size = tokens
    head, middle, tail = f"START-{tag}\n", f"MIDDLE-{tag}\n", f"\nEND-{tag}"
    line = f"{tag} row of filler text for the spill tests\n"
    room = size - len(head) - len(middle) - len(tail)
    first = (line * (room // len(line) + 2))[: room // 2]
    second = (line * (room // len(line) + 2))[: room - room // 2]
    text = head + first + middle + second + tail
    assert len(text.encode()) == size
    return text


def _tokens(text: str) -> int:
    """A text's result bound, written apart from the code under test: UTF-8 bytes. Right for
    these tests' texts (ASCII, and the block's one em dash), which have no CJK character."""
    assert not re.search("[\u1100-\u11ff\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]", text)
    return len(text.encode("utf-8"))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


_REF_LINE = re.compile(r"^Full output saved to: artifact ([0-9a-f]{32})$", re.MULTILINE)
_SHA_LINE = re.compile(r"^sha256: ([0-9a-f]{64})$", re.MULTILINE)


def _ref(block: str) -> str:
    found = _REF_LINE.search(block)
    assert found is not None, block[:600]
    return found.group(1)


def _sha_of(block: str) -> str:
    found = _SHA_LINE.search(block)
    assert found is not None, block[:600]
    return found.group(1)


# --------------------------------------------------------------------------------------------
# The database, the store and the spill.
# --------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def spill_db(pg_schema: PgSchema) -> Iterator[BudgetDb]:
    """A schema of its own for this module, migrated to head. Tests share it by using new runs."""
    yield from migrated_budget_db(pg_schema)


Fence = Callable[[SqlUnitOfWork, RunFence], Awaitable[Any]]


def _store(root: Path, units: SqlUnitOfWorkFactory) -> FilesystemArtifactStore:
    """The store as the host wires it (02.40): the rows' names of client c1, through `artifact_names`."""
    return FilesystemArtifactStore(root, client_id="c1", referenced=artifact_names(units, "c1"))


def _spill(
    engine: AsyncEngine, root: Path, *, fence: Callable[[Fence], Fence] | None = None, store: Any = None
) -> ArtifactSpill:
    """The spill compose builds: the store, state's units and runtime's run fence (its clock at the
    seeded runs' `NOW`, inside their lease). `fence` wraps the real fence; `store` replaces the store."""
    units = SqlUnitOfWorkFactory(engine)
    real = make_runtime(engine, Ports()).fence
    return ArtifactSpill(
        store=store if store is not None else _store(root, units),
        units=units,
        fence=fence(real) if fence is not None else real,
    )


def _rows(db: BudgetDb, run: SeededRun) -> dict[str, dict[str, Any]]:
    """The run's `artifacts` rows by tool call."""
    found = db.execute("SELECT * FROM artifacts WHERE run_id = :r", {"r": run.run_id})
    return {row._mapping["tool_call_id"]: dict(row._mapping) for row in found}


def _stored_events(db: BudgetDb, run: SeededRun) -> dict[str, dict[str, Any]]:
    """The run's `artifact.stored` events in the outbox, by tool call."""
    return {event["payload"]["tool_call_id"]: event for event in db.events(run) if event["type"] == "artifact.stored"}


def _read(db: BudgetDb, artifact_id: str, scope: Scope) -> Artifact:
    async def get(uow: SqlUnitOfWork) -> Artifact:
        return await ArtifactRepository(uow.session, uow.scope).get(artifact_id)

    return db.in_uow(get, scope=scope)


async def _no_rows_asked(names: list[str]) -> set[str]:
    raise AssertionError(f"reading bytes asks no rows, yet the sweep asked about {names}")


def _bytes_of(root: Path, row: Mapping[str, Any]) -> bytes:
    store = FilesystemArtifactStore(root, client_id="c1", referenced=_no_rows_asked)
    return run_async(store.open(BlobRef(name=row["name"], sha256=row["sha256"], size=row["size"])))


@dataclass
class _SeesTheBlock(AbstractCapability[Any]):
    """Inside the kernel: its `after_tool_execute` sees the result the kernel's wrap returned, as the model
    will. For a spill block it reads the row the block names through a unit of its own, so only a row
    that has committed is found (`seen`: call, artifact ID, or the error the read raised)."""

    units: SqlUnitOfWorkFactory
    scope: Scope
    seen: list[tuple[str, str]] = field(default_factory=list)

    async def after_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, result: Any) -> Any:
        if isinstance(result, str) and result.startswith(PERSISTED_OUTPUT_TAG):
            try:
                async with self.units(self.scope) as uow:
                    row = await ArtifactRepository(uow.session, uow.scope).get(_ref(result))
                self.seen.append((call.tool_call_id, row.artifact_id))
            except NotFound as error:
                self.seen.append((call.tool_call_id, f"not found: {error}"))
        return result


# --------------------------------------------------------------------------------------------
# T02.75
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_a_spilled_artifact_holds_the_redacted_result_even_when_a_key_is_split(spill_db: BudgetDb, tmp_path: Path) -> None:
    """05.74 review: the artifact bytes are the result after redaction, so a key split by a zero-width character after the
    pattern's minimum length is not stored, or shown in the block's start or end, with its tail."""
    run = spill_db.seed_run()
    deps = _deps(run, ["big"])
    key = "sk-ant-api03-" + "A" * 40
    big = _text(40_000, "big").replace("\nEND-big", "\nkey " + key[:30] + "\u200b" + key[30:] + "\nEND-big")
    root = tmp_path / "store"

    async def go(engine: AsyncEngine) -> tuple[AgentRunResult[Any], _Built, _SeesTheBlock]:
        sees = _SeesTheBlock(SqlUnitOfWorkFactory(engine), run.scope)
        built = _build([_calls("big"), "done"], {"big": _returning(big)}, inner=[sees], spill=_spill(engine, root))
        return await built.run(deps), built, sees

    result, _built, _sees = spill_db.run(go)
    row = _rows(spill_db, run)["call-big"]
    stored = _bytes_of(root, row).decode()
    shown = _returns(result.all_messages())["call-big"]
    assert "AAAAAAAAAA" not in stored and "[REDACTED]" in stored
    assert "AAAAAAAAAA" not in shown and "START-big" in shown
    assert "END-big" in stored


@pytest.mark.postgres
def test_large_result_spilled_with_start_end_and_ref(spill_db: BudgetDb, tmp_path: Path) -> None:
    """Three reads in one step: `big` returns 40K tokens (over its 10K limit), `small` exactly 10K (at
    its limit) and `broken` raises with a 40K-token message (a failed read's text is a result like any
    other). `big` and `broken` each become one artifact, bytes and row with the same sha256, and the model
    gets each one's `<persisted-output>` block: the start, the end, the reference and the two tools that
    read it. `small` is untouched."""
    run = spill_db.seed_run()
    deps = _deps(run, ["big", "small", "broken"])
    big, small, error = _text(40_000, "big"), _text(10_000, "small"), _text(40_000, "err")
    root = tmp_path / "store"

    async def go(engine: AsyncEngine) -> tuple[AgentRunResult[Any], _Built, _SeesTheBlock]:
        sees = _SeesTheBlock(SqlUnitOfWorkFactory(engine), run.scope)
        built = _build(
            [_calls("big", "small", "broken"), "done"],
            {"big": _returning(big), "small": _returning(small), "broken": _raising(RuntimeError(error))},
            inner=[sees],
            spill=_spill(engine, root),
        )
        return await built.run(deps), built, sees

    result, built, sees = spill_db.run(go)
    assert result.output == "done" and len(built.script.sent) == 2
    rows = _rows(spill_db, run)
    assert sorted(rows) == ["call-big", "call-broken"]
    shown = _returns(result.all_messages())

    # `big`: bytes and row, the same sha256; the block with its start, its end and the reference.
    row = rows["call-big"]
    assert _bytes_of(root, row) == big.encode()
    assert row["sha256"] == hashlib.sha256(big.encode()).hexdigest() and row["size"] == 40_000
    assert (row["media_type"], row["data_class"], row["owner"]) == ("text/plain", "tool_result", "u1")
    block = shown["call-big"]
    assert block.startswith(PERSISTED_OUTPUT_TAG + "\n") and block.endswith("\n" + CLOSING_TAG)
    assert _ref(block) == row["artifact_id"]
    assert _sha_of(block) == row["sha256"]  # I-2: the block carries the stored content's sha256
    assert "This tool result was too large (40,000 characters, 39.1 KB)." in block
    assert "read_artifact" in block and "search_artifact" in block
    assert "do NOT re-request the same data" in block
    assert "START-big" in block and "END-big" in block and "MIDDLE-big" not in block
    assert block.index("START-big") < block.index("END-big")
    assert _tokens(block) < 10_000 <= step_budget(None)

    # A failed read's error text, spilled the same way.
    failed = rows["call-broken"]
    assert _sha_of(shown["call-broken"]) == failed["sha256"]
    stored = _bytes_of(root, failed).decode()
    assert json.loads(stored) == {"error": f"RuntimeError: {error}"}
    assert failed["sha256"] == hashlib.sha256(stored.encode()).hexdigest()
    assert _ref(shown["call-broken"]) == failed["artifact_id"]
    assert "START-err" in shown["call-broken"] and "END-err" in shown["call-broken"]

    # At its limit: untouched.
    assert shown["call-small"] == small

    # The model got each block only once its row had committed, and the history keeps what was sent.
    assert sorted(sees.seen) == [("call-big", row["artifact_id"]), ("call-broken", failed["artifact_id"])]
    sent = built.script.sent[1]
    history = result.all_messages()[: len(sent)]
    assert ModelMessagesTypeAdapter.dump_json(history) == ModelMessagesTypeAdapter.dump_json(sent)
    assert _returns(sent) == shown

    # Each read's audit names its artifact.
    audits = {audit.tool_call_id: (audit.outcome, audit.artifact_ref) for audit in deps.tally.drain_audits()}
    assert audits == {
        "call-big": (OutcomeKind.SUCCESS, row["artifact_id"]),
        "call-small": (OutcomeKind.SUCCESS, None),
        "call-broken": (OutcomeKind.NO_EFFECT_FAILURE, failed["artifact_id"]),
    }
    assert built.census.check(result.all_messages()) == []

    # I-1: each row's unit also emitted `artifact.stored`, so it is in the outbox once the row has committed,
    # for the run and its segment, with the row's own fields (and nothing for the result at its limit).
    stored = _stored_events(spill_db, run)
    assert sorted(stored) == ["call-big", "call-broken"]
    for call, found in (("call-big", row), ("call-broken", failed)):
        assert (stored[call]["run_id"], stored[call]["segment_id"]) == (run.run_id, run.segment_id)
        assert stored[call]["payload"] == {
            "artifact_id": found["artifact_id"], "tool_call_id": call, "sha256": found["sha256"],
            "size": found["size"], "media_type": found["media_type"], "data_class": "tool_result",
        }

    # Another tenant's scope, or another client's, cannot read the row: `NotFound`, as for no row at all.
    assert _read(spill_db, row["artifact_id"], run.scope).sha256 == row["sha256"]
    for other in (Scope(client_id="c1", tenant_id="t2"), Scope(client_id="c2", tenant_id="t1")):
        with pytest.raises(NotFound):
            _read(spill_db, row["artifact_id"], other)


def _one_step(
    db: BudgetDb, root: Path, sizes: Mapping[str, int], window: int | None
) -> tuple[dict[str, str], dict[str, dict[str, Any]], dict[str, str]]:
    """One step of a READ per entry of `sizes`, each returning a text of that many tokens (each within its
    10K limit), on a kernel with `window`. The texts, the run's rows, and what the model was sent."""
    run = db.seed_run()
    texts = {name: _text(size, name) for name, size in sizes.items()}
    deps = _deps(run, list(sizes))

    async def go(engine: AsyncEngine) -> tuple[AgentRunResult[Any], _Built]:
        built = _build([_calls(*sizes), "done"], {name: _returning(text) for name, text in texts.items()},
                       spill=_spill(engine, root), window=window)
        return await built.run(deps), built

    result, built = db.run(go)
    assert result.output == "done"
    sent = _returns(built.script.sent[1])
    assert _returns(result.all_messages()) == sent  # the stored history is what the model was sent
    assert built.census.check(result.all_messages()) == []
    rows = _rows(db, run)
    audits = {audit.tool_call_id: audit.artifact_ref for audit in deps.tally.drain_audits()}
    assert audits == {f"call-{name}": rows.get(f"call-{name}", {}).get("artifact_id") for name in sizes}
    return texts, rows, sent


def _spilled(sent: Mapping[str, str]) -> set[str]:
    return {call for call, text in sent.items() if text.startswith(PERSISTED_OUTPUT_TAG)}


@pytest.mark.postgres
def test_step_results_share_window_budget(spill_db: BudgetDb, tmp_path: Path) -> None:
    """30% of the window, clamped to 4K–50K tokens (Hermes `budget_for_context_window`'s
    `_PER_TURN_WINDOW_FRACTION`, its 16,000- and 200,000-character bounds at four characters a token),
    and 50K when no window is known (Hermes's default budget)."""
    assert step_budget(45_000) == 13_500
    assert step_budget(10_000) == 4_000 and step_budget(13_333) == 4_000 and step_budget(14_000) == 4_200
    assert step_budget(1_000_000) == 50_000 and step_budget(166_667) == 50_000 and step_budget(160_000) == 48_000
    assert step_budget(None) == 50_000
    root = tmp_path / "store"

    # Three results of 10K, 8K and 6K tokens (24K) on a 45K window (13.5K): the two largest are spilled,
    # largest first, and then the step fits; the smallest is untouched.
    texts, rows, sent = _one_step(spill_db, root, {"a": 10_000, "b": 8_000, "c": 6_000}, window=45_000)
    assert _spilled(sent) == {"call-a", "call-b"} and sorted(rows) == ["call-a", "call-b"]
    assert sent["call-c"] == texts["c"]
    assert _tokens(sent["call-a"]) + 8_000 + 6_000 > 13_500, "spilling the largest alone did not fit"
    assert sum(_tokens(text) for text in sent.values()) <= 13_500
    for name in ("a", "b"):
        block = sent[f"call-{name}"]
        assert _ref(block) == rows[f"call-{name}"]["artifact_id"]
        assert f"START-{name}" in block and f"END-{name}" in block
        assert _bytes_of(root, rows[f"call-{name}"]) == texts[name].encode()

    # The 4K floor: a 10K window gives 3K, raised to 4K. A step of exactly 4,000 tokens fits and nothing is
    # spilled; one token more and the largest result is spilled.
    assert _tokens(persisted_block(_text(3_900, "a"), REF, SHA)) < 3_900, "a 3,900-byte result is worth spilling"
    _, rows, sent = _one_step(spill_db, root, {"a": 3_900, "b": 100}, window=10_000)
    assert _spilled(sent) == set() and rows == {}
    _, rows, sent = _one_step(spill_db, root, {"a": 3_900, "b": 101}, window=10_000)
    assert _spilled(sent) == {"call-a"} and sorted(rows) == ["call-a"]

    # The 50K cap: a 1M window gives 300K, capped at 50K. Exactly 50,000 tokens fit; one more, and one of
    # the largest is spilled, which is enough.
    sizes = {"a": 8_000, "b": 8_000, "c": 8_000, "d": 8_000, "e": 8_000, "f": 8_000, "g": 2_000}
    _, rows, sent = _one_step(spill_db, root, sizes, window=1_000_000)
    assert _spilled(sent) == set() and rows == {}
    _, rows, sent = _one_step(spill_db, root, {**sizes, "g": 2_001}, window=1_000_000)
    [spilled] = _spilled(sent)
    assert spilled != "call-g" and sorted(rows) == [spilled]


def _fails_before_commit(real: Fence) -> Fence:
    """The real fence, then a `before_commit` hook that fails: the unit has written the row and rolls it
    back, as a worker killed before its commit leaves it."""

    async def fence(uow: SqlUnitOfWork, run_fence: RunFence) -> Any:
        found = await real(uow, run_fence)

        async def killed() -> None:
            raise RuntimeError("killed before the row committed")

        uow.before_commit(killed)
        return found

    return fence


class _NoRoom:
    """A store that cannot store the bytes: `put` fails, as on a full disk."""

    async def put(self, scope: Scope, data: bytes, media_type: str) -> BlobRef:
        raise OSError(28, "No space left on device")


@pytest.mark.postgres
def test_kill_between_bytes_and_row(spill_db: BudgetDb, tmp_path: Path) -> None:
    """The bytes are stored, then the row's unit fails before it commits. No row; the file is
    complete and unreferenced; the sweep keeps it while it is younger than the grace period and removes it
    after. The model gets Hermes's inline truncation (the start and the end) and no reference, so it never
    names a row that does not exist. A store that cannot store the bytes writes no row."""
    big = _text(40_000, "big")
    root = tmp_path / "store"
    run = spill_db.seed_run()
    deps = _deps(run, ["big"])

    async def go(engine: AsyncEngine) -> AgentRunResult[Any]:
        built = _build([_calls("big"), "done"], {"big": _returning(big)},
                       spill=_spill(engine, root, fence=_fails_before_commit))
        return await built.run(deps)

    result = spill_db.run(go)
    assert result.output == "done"
    assert _rows(spill_db, run) == {} and _stored_events(spill_db, run) == {}  # the event rolled back with the row
    shown = _returns(result.all_messages())["call-big"]
    assert PERSISTED_OUTPUT_TAG not in shown and "Full output saved to" not in shown
    assert "START-big" in shown and "END-big" in shown and "MIDDLE-big" not in shown
    assert "[Truncated: tool response was 40,000 chars. Full output could not be saved.]" in shown
    [audit] = deps.tally.drain_audits()
    assert audit.artifact_ref is None
    [orphan] = list(root.iterdir())
    assert not orphan.name.startswith(".") and orphan.read_bytes() == big.encode()  # complete, renamed

    mtime = orphan.stat().st_mtime
    before = datetime.fromtimestamp(mtime - 1, tz=timezone.utc)
    after = datetime.fromtimestamp(mtime + 1, tz=timezone.utc)

    async def collect(engine: AsyncEngine, older_than: datetime) -> int:
        return await _store(root, SqlUnitOfWorkFactory(engine)).collect_unreferenced(older_than)

    assert spill_db.run(lambda engine: collect(engine, before)) == 0
    assert orphan.exists()
    assert spill_db.run(lambda engine: collect(engine, after)) == 1
    assert list(root.iterdir()) == []

    # The bytes could not be stored: no row, and the model gets the truncation.
    run = spill_db.seed_run()
    deps = _deps(run, ["big"])

    async def no_room(engine: AsyncEngine) -> AgentRunResult[Any]:
        built = _build([_calls("big"), "done"], {"big": _returning(big)},
                       spill=_spill(engine, root, store=_NoRoom()))
        return await built.run(deps)

    result = spill_db.run(no_room)
    assert _rows(spill_db, run) == {} and _stored_events(spill_db, run) == {}
    shown = _returns(result.all_messages())["call-big"]
    assert PERSISTED_OUTPUT_TAG not in shown and "[Truncated: tool response was 40,000 chars." in shown
    assert "Ask for less" in shown, "the model is told the next step, not only that the result was cut"
    assert not root.exists() or list(root.iterdir()) == []


def test_an_unsaved_cut_result_says_what_was_cut_and_what_to_ask_for_next() -> None:
    """The inline truncation (the result could not be stored) has no reference to read from, so the model is told the
    way on: ask again for less, with a narrower request. The marker line stays last: `result_insert` recognises it."""
    shown = truncated(_text(40_000, "big"))
    assert "START-big" in shown and "END-big" in shown and "MIDDLE-big" not in shown
    assert "was not saved" in shown and "Ask for less" in shown and "narrower request" in shown
    assert "stop" not in shown.lower()
    assert shown.endswith("[Truncated: tool response was 40,000 chars. Full output could not be saved.]")


@pytest.mark.postgres
def test_stale_worker_cannot_write_the_spill_row(spill_db: BudgetDb, tmp_path: Path) -> None:
    """I9: the spill's unit takes runtime's run fence first, like every dispatch write. The run moved on
    to generation 2 (a newer worker holds it) while this worker, at generation 1, ran a read: its bytes
    are stored, its row is refused (`StaleGeneration`), the run stops with that error, and the model is
    never asked again, so no reference reaches it. The file is unreferenced, for the sweep."""
    big = _text(40_000, "big")
    root = tmp_path / "store"
    run = spill_db.seed_run(generation=1)
    deps = _deps(run, ["big"])
    spill_db.execute("UPDATE runs SET generation = 2 WHERE run_id = :r", {"r": run.run_id})

    async def go(engine: AsyncEngine) -> _Built:
        built = _build([_calls("big"), "done"], {"big": _returning(big)}, spill=_spill(engine, root))
        with pytest.raises(StaleGeneration):
            await built.run(deps)
        return built

    built = spill_db.run(go)
    assert _rows(spill_db, run) == {} and _stored_events(spill_db, run) == {}
    assert len(built.script.sent) == 1
    [orphan] = list(root.iterdir())
    assert orphan.read_bytes() == big.encode()


@pytest.mark.postgres
def test_a_run_missing_at_the_spill_fence_stops_the_call(spill_db: BudgetDb, tmp_path: Path) -> None:
    """M-1: `NotFound` from the spill's fence (the run has no `runs` row) goes on as raised, as 02.74's `_admit`
    lets it, so the call and the run stop. It is not turned into the inline truncation, which would let a
    run the fence cannot find go on. The bytes are stored and no row names them. An `OSError` from the store
    is another matter: the model gets the truncation (`test_kill_between_bytes_and_row`)."""
    big = _text(40_000, "big")
    root = tmp_path / "store"
    run = spill_db.seed_run()
    deps = _deps(run, ["big"])

    def run_gone(real: Fence) -> Fence:
        async def fence(uow: SqlUnitOfWork, run_fence: RunFence) -> Any:
            raise NotFound(f"no run {run_fence.run_id!r}")

        return fence

    async def go(engine: AsyncEngine) -> _Built:
        built = _build([_calls("big"), "done"], {"big": _returning(big)}, spill=_spill(engine, root, fence=run_gone))
        with pytest.raises(NotFound):
            await built.run(deps)
        return built

    built = spill_db.run(go)
    assert _rows(spill_db, run) == {} and _stored_events(spill_db, run) == {}
    assert len(built.script.sent) == 1  # the model was never asked again, so it never got a block
    [orphan] = list(root.iterdir())
    assert orphan.read_bytes() == big.encode()


@pytest.mark.postgres
@pytest.mark.parametrize("count", [6, 7], ids=["fits-inline", "refused-over-budget"])
def test_spill_no_growth_guard_preserves_step_cap(spill_db: BudgetDb, tmp_path: Path, count: int) -> None:
    """(5) and M-2: never persist a block that enlarges a result. Six 600-token results fit inline;
    seven 600-token results cannot shrink even with empty previews and refuse the next request, with no artifacts.
    Six 750-byte results can now fit as six 654-byte complete blocks; full-preview growth is not a refusal."""
    from agentogami.contracts import LimitReached

    root = tmp_path / "store"
    tokens = 600
    texts = {name: _text(tokens, name) for name in "abcdefg"[:count]}
    over_budget = count == 7
    assert (sum(_tokens(text) for text in texts.values()) > 4_000) == over_budget
    assert _tokens(persisted_block(texts["a"], REF, SHA, preview_chars=0)) >= tokens
    run = spill_db.seed_run()
    deps = _deps(run, list(texts))

    async def go(engine: AsyncEngine) -> _Built:
        built = _build([_calls(*texts), "done"], {name: _returning(text) for name, text in texts.items()},
                       spill=_spill(engine, root), window=10_000)
        if over_budget:
            with pytest.raises(LimitReached, match="context"):
                await built.run(deps)
        else:
            result = await built.run(deps)
            assert result.output == "done"
        return built

    built = spill_db.run(go)
    assert len(built.script.sent) == (1 if over_budget else 2), "no over-budget provider request"
    if not over_budget:
        assert _returns(built.script.sent[1]) == {f"call-{name}": text for name, text in texts.items()}
    assert _rows(spill_db, run) == {} and _stored_events(spill_db, run) == {}
    assert not root.exists() or list(root.iterdir()) == []  # not even the bytes were stored


# --------------------------------------------------------------------------------------------
# I-2: a spilled result is fingerprinted by its content.
# --------------------------------------------------------------------------------------------


def test_a_spilled_result_is_fingerprinted_by_its_content() -> None:
    """The no-progress stop needs a repeated call's results to repeat. Each spill gets a fresh
    artifact ID, so the block of one raw result differs every time; so the block carries the stored content's
    sha256 (one line, next to the reference), and the guard's fingerprint of a block is that sha256 alone,
    whatever its artifact ID, its preview and its size. Identical raw results have one fingerprint and
    different ones another, though a difference in the middle of a long text is in neither preview."""
    first, same = _text(20_000, "x"), _text(20_000, "x")
    other = first.replace("MIDDLE-x", "MIDDLE-y")
    assert first == same and first != other
    for text in (first, other):  # the block's sha256 is the stored content's: the artifact row's, from `put`
        shown = presented(text)
        assert shown is not None and shown.sha256 == _sha(text)
    block = persisted_block(first, "a" * 32, _sha(first))
    again = persisted_block(same, "b" * 32, _sha(same))
    middle = persisted_block(other, "c" * 32, _sha(other))
    assert f"\nFull output saved to: artifact {'a' * 32}\nsha256: {_sha(first)}\n" in block
    assert block != again and _ref(block) != _ref(again)
    assert block.split("Preview (first")[1] == middle.split("Preview (first")[1], "only the middle differs"
    assert result_fingerprint(block) == result_fingerprint(again)
    assert result_fingerprint(block) != result_fingerprint(middle)
    # The sha256 alone: it is also what the same text has when it is not spilled (Hermes's `_result_hash` of a
    # text that is not JSON). Text that is not a block, or whose header has no sha256 line, is fingerprinted
    # as it was.
    assert result_fingerprint(block) == _sha(first) == result_fingerprint(first)
    assert result_fingerprint(block.replace(f"sha256: {_sha(first)}\n", "")) != _sha(first)
    quoted = "see " + block
    assert result_fingerprint(quoted) == _sha(quoted)


# --------------------------------------------------------------------------------------------
# I-3: Hermes's token estimate.
# --------------------------------------------------------------------------------------------


def test_tokens_are_estimated_as_hermes_does() -> None:
    """request sizing retains Hermes's characters / 4: `estimate_tokens_rough`, copied (`agent/model_metadata.py`
    L2378-2395). ASCII is ceil(characters / 4); a CJK, Hangul or Kana code point is one token; any other text
    is ceil(UTF-8 bytes / 4), so Persian costs about two characters a token. The old rule, one token per
    byte, overcounted all three, ASCII four times over."""
    assert estimate_tokens_rough("") == 0 and estimate_tokens_rough("a") == 1 and estimate_tokens_rough("abcd") == 1
    assert estimate_tokens_rough("abcde") == 2 and estimate_tokens_rough("a" * 40_000) == 10_000
    assert estimate_tokens_rough("a" * 40_001) == 10_001
    # Persian: two bytes a letter, one for the space. "salam donya" is 4 + 1 + 4 characters, 17 bytes.
    persian = "\u0633\u0644\u0627\u0645 \u062f\u0646\u06cc\u0627"
    assert len(persian) == 9 and len(persian.encode()) == 17 and estimate_tokens_rough(persian) == 5
    assert estimate_tokens_rough("\u0633\u0644\u0627\u0645" * 10) == 20  # 40 letters, 80 bytes
    # CJK, Hangul and Kana: one token a code point; the rest of a mixed text by its bytes.
    assert estimate_tokens_rough("\u4f60\u597d\u4e16\u754c") == 4  # four ideographs, 12 bytes
    assert estimate_tokens_rough("\uc548\ub155\ud558\uc138\uc694") == 5  # five Hangul syllables
    assert estimate_tokens_rough("\u3072\u3089\u304c\u306a") == 4  # four Hiragana
    assert estimate_tokens_rough("hello \u4e16\u754c") == 2 + 2  # "hello " is 6 bytes, then two ideographs
    # A lone surrogate does not raise (routine in tool output): it is one replacement byte.
    assert estimate_tokens_rough("ab\ud800cd") == 2
    # separates result bounds from this unchanged request estimate.
    assert presented("a" * 40_000).tokens == 40_000 and presented("a" * 40_001).tokens == 40_001  # type: ignore[union-attr]
    shown = presented({"text": "\u4f60\u597d" * 100})
    assert shown is not None and shown.tokens == len(shown.data) > estimate_tokens_rough(shown.text)
    assert shown.tokens >= 200  # the 200 ideographs, one token each


# --------------------------------------------------------------------------------------------
# Compose hands the kernel its window and its spill.
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_compose_gives_the_kernel_its_window_and_spill(spill_db: BudgetDb, tmp_path: Path) -> None:
    """The main model's `window` comes from the deploy file (the dev file's model: 1,000,000 tokens), and
    the spill from the store and the run fence the host gives compose (02.42 wires them). Without them the
    kernel has no spill: a large result is truncated inline, never referenced. Stage 3 can supply
    only the fence for durable admission and approvals, without enabling artifact storage."""
    deploy = load_deploy(DEV_YAML)

    async def go(engine: AsyncEngine) -> tuple[KernelToolCapability, KernelToolCapability, KernelToolCapability]:
        units = SqlUnitOfWorkFactory(engine)
        ports: dict[str, Any] = dict(
            client_id="c1", deploy=deploy, units=units, budget=make_budget(RecordingEmit()),
            secrets=dev_secrets(), ceiling=fixed_ceiling(),
        )
        store = _store(tmp_path / "store", units)
        fence = make_runtime(engine, Ports()).fence
        with pytest.raises(TypeError, match="requires the run fence"):
            Composer(**ports, artifacts=store)
        kernels = []
        for composer in (Composer(**ports, artifacts=store, fence=fence), Composer(**ports),
                         Composer(**ports, fence=fence)):
            ref = await composer.register(load_agent_spec(AGENT_YAML))
            agent = (await composer.assemble(ref)).engine
            assert isinstance(agent, Agent)
            [kernel] = [cap for cap in agent.root_capability.capabilities if isinstance(cap, KernelToolCapability)]
            kernels.append(kernel)
        return kernels[0], kernels[1], kernels[2]

    with tools_on_path(EXAMPLE, "tools"):
        spilling, plain, fenced = spill_db.run(go)
    window = deploy.providers["anthropic"].models["claude-sonnet-4-6"].window
    assert window == 1_000_000
    assert spilling.window == window and plain.window == window
    assert isinstance(spilling.spill, ArtifactSpill) and plain.spill is None
    assert os.fspath(spilling.spill.store.root) == os.fspath(tmp_path / "store")
    assert spilling.spill.fence is not None and step_budget(spilling.window) == 50_000
    assert fenced.window == window and fenced.spill is None
    assert fenced.admission is not None and fenced.approvals is not None and fenced.audit is not None
    assert plain.admission is None and plain.approvals is None
