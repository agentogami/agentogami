"""The compose tests' harness (T02.90; compose-context.md sections 4 and 6): the assist example and its
dev deploy file, a dict secret resolver, a fixed ceiling, the census transport taught to call a tool,
and the deps runtime would build for a run (runtime 02.32 is not built, so the tests build them).

- The schema, the seeded run with its root-run budget row and the recording emit are the budget
  tests' own (`tests/kernel/budget/budget_harness.py`, 02.60), imported from their folder, as
  `tests/kernel/gateway/gateway_harness.py` does: pytest puts a test folder on `sys.path` only while it
  collects that folder.
- `ToolCallCensus` is the census transport (`agentogami.testing.census.models`) with one more reply,
  `ToolUse`: an assistant turn that calls one tool, on either wire. The census transport has no such
  reply yet (02.56 owns the census's growth); the shapes follow Hermes's fake provider.

Every async step runs through `run_async` on its own loop (rule 5), with an engine made for it
(`BudgetDb.run`), so no connection outlives its loop.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

_BUDGET_TESTS = str(Path(__file__).resolve().parents[1] / "budget")
if _BUDGET_TESTS not in sys.path:
    sys.path.insert(0, _BUDGET_TESTS)

from budget_harness import (  # noqa: E402
    CURRENCY,
    DEADLINE,
    BudgetDb,
    RecordingEmit,
    SeededRun,
    make_budget,
    migrated_budget_db,
    new_id,
)

from agentogami.contracts import (  # noqa: E402
    AgentSpec,
    Limits,
    Principal,
    PrincipalKind,
    RunDeps,
    RunIdentity,
    RunScope,
    Secret,
    SecretErrorKind,
    SecretRef,
    SecretUnavailable,
)
from agentogami.kernel.budget import Budget  # noqa: E402
from agentogami.kernel.compose import Composer, DeploySpec, load_deploy  # noqa: E402
from agentogami.kernel.dispatch import DispatchObserver  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.census.models import CensusTransport, CensusWire, Text  # noqa: E402
from agentogami.hosts.requirements import act_requirements  # noqa: E402

__all__ = [
    "AGENT_YAML",
    "CLIENT_ID",
    "CURRENCY",
    "DEV_YAML",
    "EXAMPLE",
    "FAKE_KEY",
    "BudgetDb",
    "DictSecrets",
    "RecordingEmit",
    "SeededRun",
    "StopFlag",
    "ToolCallCensus",
    "ToolUse",
    "composer",
    "dev_secrets",
    "fixed_ceiling",
    "make_budget",
    "migrated_budget_db",
    "new_id",
    "run_deps",
    "tools_on_path",
]

REPO = Path(__file__).resolve().parents[3]
EXAMPLE = REPO / "examples" / "assist_minimal"
AGENT_YAML = EXAMPLE / "agent.yaml"
DEV_YAML = EXAMPLE / "deploy" / "dev.yaml"
CLIENT_ID = "c1"  # the seeded runs' client (budget_harness)
FAKE_KEY = "sk-fake-compose-key-0123456789abcdef"  # a literal fake, never a real credential
"""The value the dict resolver gives for the dev file's API key reference."""


class DictSecrets:
    """A `SecretResolver` over a dict of fake values (contracts `SecretResolver`; 02.49 builds the real
    adapters). It counts each resolve, so a test can see the key is resolved at assemble time."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = dict(values)
        self.resolved: list[str] = []

    async def resolve(self, ref: SecretRef) -> Secret:
        self.resolved.append(ref.secret)
        value = self._values.get(ref.secret)
        if value is None:
            raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
        return Secret(value)


def dev_secrets(value: str = FAKE_KEY) -> DictSecrets:
    """The dev file's API key reference, resolved to `value`."""
    return DictSecrets({"assist-minimal/dev/anthropic": value})


def fixed_ceiling(allowed_tools: Iterable[str] = ("text.word_count",), *, spend: int = 500_000) -> Any:
    """Stands in for policy's ceiling (02.81, 02.82 are not built): the same `RunScope` for any spec."""
    scope = RunScope(
        allowed_tools=frozenset(allowed_tools),
        limits=Limits(model_requests=10, tool_calls=10, active_time_s=120.0, policy_denials=3, spend=spend),
        depth=0,
        deadline=DEADLINE,
    )

    async def ceiling(spec: AgentSpec) -> RunScope:
        return scope

    return ceiling


class StopFlag:
    """Stands in for runtime's stop signal (the `StopSignal` port), as in tests/contracts."""

    def __init__(self) -> None:
        self._reason: str | None = None

    def is_set(self) -> bool:
        return self._reason is not None

    def reason(self) -> str | None:
        return self._reason

    def set(self, reason: str) -> None:
        self._reason = reason


def run_deps(run: SeededRun, scope: RunScope, *, scopes: Iterable[str] = ("text.read",)) -> RunDeps:
    """The deps runtime builds for the seeded run (02.32 is not built): its principal holds `scopes`,
    and the run's scope is `scope`, the ceiling compose returned."""
    identity = RunIdentity(
        principal=Principal(
            client_id=CLIENT_ID, tenant_id=run.tenant_id, subject_id=run.subject_id, kind=PrincipalKind.USER,
            scopes=frozenset(scopes),
        ),
        acting_as=None,
        session_id=run.session_id,
        run_id=run.run_id,
        segment_id=run.segment_id,
        root_run_id=run.run_id,
        parent_run_id=None,
        policy_revision=0,
        generation=run.fence.generation,
    )
    return RunDeps(identity=identity, scope=scope, stop=StopFlag())


def composer(
    units: SqlUnitOfWorkFactory,
    *,
    deploy: DeploySpec | None = None,
    secrets: DictSecrets | None = None,
    budget: Budget | None = None,
    ceiling: Any = None,
    client_deps: Any = None,
    http_client: httpx.AsyncClient | None = None,
    observer: DispatchObserver | None = None,
    catalog: Mapping[str, str] | None = None,
    client_root: Path | None = None,
    act_services: Any = None,
    text_only_sessions: tuple[str, ...] = (),
    reranker: Any = None,
) -> Composer:
    """A composer for client `c1` with the test's ports, on the dev deploy file unless `deploy` is given. It is
    given no capability catalog (04.01) unless `catalog` is."""
    return Composer(
        client_id=CLIENT_ID,
        deploy=deploy if deploy is not None else load_deploy(DEV_YAML),
        units=units,
        budget=budget if budget is not None else make_budget(RecordingEmit()),
        secrets=secrets if secrets is not None else dev_secrets(),
        ceiling=ceiling if ceiling is not None else fixed_ceiling(),
        client_deps=client_deps,
        http_client=http_client,
        observer=observer,
        catalog=catalog,
        client_root=client_root,
        act_requirements=act_requirements() if act_services is None else act_services,
        _text_only_sessions=text_only_sessions,   # The client host's public prefixes; none for a bare composer
        _reranker=reranker,
    )


@contextmanager
def tools_on_path(folder: Path, module: str) -> Iterator[None]:
    """`folder` first on `sys.path`, and `module` imported fresh from it, for the block only: the
    example's `tools.modules: [tools]` is an import path, which a client's installed package provides
    (design section 12.2 L1155, L1183)."""
    before = sys.modules.pop(module, None)
    sys.path.insert(0, str(folder))
    try:
        yield
    finally:
        sys.path.remove(str(folder))
        sys.modules.pop(module, None)
        if before is not None:
            sys.modules[module] = before


@dataclass(frozen=True)
class ToolUse:
    """An assistant turn that calls the tool `name` with `args`."""

    name: str
    args: dict[str, Any] = field(default_factory=dict)
    input_tokens: int = 100
    output_tokens: int = 20
    # Further calls issued by the same model response (parallel tool calls); ids are `toolu_census_<turn>_<n>`.
    also: tuple["ToolUse", ...] = ()


class ToolCallCensus(CensusTransport):
    """The census transport, with `ToolUse` turns beside `Text` ones (see the module docstring)."""

    # Pattern from hermes-agent@0a374d167 tests/fakes/fake_llm_provider.py:ToolCall (L54-67) and
    # _message_for (L381-405, the tool-call branch: `tool_calls` with a function name and JSON
    # arguments, finish reason `tool_calls`), with the Anthropic wire's `tool_use` block beside it.
    def __init__(self, wire: CensusWire, turns: Iterable[Text | ToolUse]) -> None:
        self._turns = list(turns)
        super().__init__(
            wire,
            [turn if isinstance(turn, Text) else Text("", turn.input_tokens, turn.output_tokens) for turn in self._turns],
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        index = len(self.requests)
        response = await super().handle_async_request(request)
        turn = self._turns[index]
        if not isinstance(turn, ToolUse):
            return response
        body = json.loads(response.content)
        calls = [(f"toolu_census_{index}", turn)] + [
            (f"toolu_census_{index}_{n}", more) for n, more in enumerate(turn.also, 1)]
        if self.wire == "anthropic":
            body["content"] = [{"type": "tool_use", "id": call_id, "name": use.name, "input": use.args}
                               for call_id, use in calls]
            body["stop_reason"] = "tool_use"
        else:
            body["choices"][0]["message"] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": call_id, "type": "function", "function": {"name": use.name, "arguments": json.dumps(use.args)}}
                    for call_id, use in calls
                ],
            }
            body["choices"][0]["finish_reason"] = "tool_calls"
        return httpx.Response(200, json=body, request=request)
