"""The gateway tests' harness (T02.50; gateway-budget.md section 6): a governed model on the census
transport, the real budget brake on a migrated schema, and the run it serves.

- The schema, the seeded run with its root-run budget row, the test fence and the recording emit are
  the budget tests' own (`tests/kernel/budget/budget_harness.py`, 02.60), imported from their folder:
  pytest puts a test folder on `sys.path` only while it collects that folder, so this module puts the
  budget folder there itself, as `tests/ring0/test_engine_laws.py` does for the repository root.
- `Gateway` holds what one test drives: the census transport (`agentogami.testing.census.models`) for
  the wire under test, the `GovernedModel` that `build_model` made on it, and the agent compose will
  build (02.90), wired by hand here: the model guard innermost, on a dispatch ledger. 02.52 adds the
  role's fallbacks (other models on the same wire and transport), the HTTP client's timeout, and the
  gateway's sleep: it records each wait (`Gateway.waits`) and returns at once, so no test waits.
- `offline(fn)` runs a test whose request must be refused before admission, on a database nobody
  listens on (`UNREACHABLE`).

Every async step runs through `run_async` on its own loop (rule 5), with an engine made for it
(`BudgetDb.run`), so no connection outlives its loop.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse

_BUDGET_TESTS = str(Path(__file__).resolve().parents[1] / "budget")
if _BUDGET_TESTS not in sys.path:
    sys.path.insert(0, _BUDGET_TESTS)

from budget_harness import (  # noqa: E402
    CURRENCY,
    DEADLINE,
    NOW,
    BudgetDb,
    RecordingEmit,
    SeededRun,
    make_budget,
    migrated_budget_db,
    new_id,
)

from agentogami.contracts import (  # noqa: E402
    Cost,
    Limits,
    Principal,
    PrincipalKind,
    RunDeps,
    RunIdentity,
    RunScope,
    Secret,
)
from agentogami.kernel.budget import Budget  # noqa: E402
from agentogami.kernel.dispatch.ledger import TokenLedger  # noqa: E402
from agentogami.kernel.gateway import (  # noqa: E402
    BoundFn,
    CostFn,
    Fallback,
    GovernedModel,
    ModelGuard,
    ProgressClock,
    ProviderModel,
    Wire,
    build_model,
)
from agentogami.kernel.state import SqlUnitOfWorkFactory, make_engine, run_async  # noqa: E402
from agentogami.testing.census.models import CensusTransport, Reply  # noqa: E402

__all__ = [
    "BOUND",
    "FAKE_KEY",
    "NOW",
    "UNREACHABLE",
    "WIRES",
    "BudgetDb",
    "Gateway",
    "SeededRun",
    "gateway",
    "migrated_budget_db",
    "offline",
    "price",
    "run_deps",
]

UNREACHABLE = "postgresql+psycopg://agentogami:not-the-password@127.0.0.1:1/agentogami_test?connect_timeout=1"
"""A database nobody listens on: admitting there raises `StateUnavailable`."""


def offline(fn: Callable[[SqlUnitOfWorkFactory], Awaitable[Any]]) -> Any:
    """`fn(units)` on a factory whose database nobody listens on: admitting would raise
    `StateUnavailable`, so a test that expects another refusal proves the gateway never got there."""

    async def go() -> Any:
        engine = make_engine(UNREACHABLE, pooled=False)
        try:
            return await fn(SqlUnitOfWorkFactory(engine))
        finally:
            await engine.dispose()

    return run_async(go())


WIRES: tuple[Wire, ...] = ("anthropic", "openai")
BASE_URLS: dict[Wire, str] = {
    # The anthropic wire rule (scripts/models.py:anthropic_base_url): `{base}/anthropic` and
    # `{base}/openai/v1`. The host is never reached: the census transport answers every request.
    "anthropic": "https://anthropic.test/api/anthropic",
    "openai": "https://anthropic.test/api/openai/v1",
}
FAKE_KEY = "sk-fake-key-for-tests"  # a literal fake, never a real credential
BOUND = Cost(amount=1_000, currency=CURRENCY)
"""The fixed bound the tests pass for 02.53's fit-and-bound seam."""


def bound(*_args: Any) -> Cost:
    return BOUND


def price(response: ModelResponse) -> Cost:
    """The stub for 02.55's prices: 2 micro-units per input token, 5 per output token."""
    return Cost(amount=response.usage.input_tokens * 2 + response.usage.output_tokens * 5, currency=CURRENCY)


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


def run_deps(run: SeededRun | None = None, *, generation: int = 1) -> RunDeps:
    """The deps runtime builds for the seeded run (or for a run no database knows)."""
    run_id = run.run_id if run is not None else new_id("run")
    segment_id = run.segment_id if run is not None else new_id("segment")
    identity = RunIdentity(
        principal=Principal(client_id="c1", tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER, scopes=frozenset()),
        acting_as=None,
        session_id=new_id("session"),
        run_id=run_id,
        segment_id=segment_id,
        root_run_id=run_id,
        parent_run_id=None,
        policy_revision=0,
        generation=generation,
    )
    scope = RunScope(
        allowed_tools=frozenset({"search"}),
        limits=Limits(model_requests=40, tool_calls=80, active_time_s=600.0, policy_denials=3, spend=10_000_000),
        depth=0,
        deadline=DEADLINE,
    )
    return RunDeps(identity=identity, scope=scope, stop=StopFlag())


@dataclass
class Gateway:
    """One wire's governed model on a census transport, and the agent that runs it."""

    wire: Wire
    transport: CensusTransport
    model: GovernedModel
    ledger: TokenLedger
    agent: Agent[RunDeps, str]
    waits: list[float] = field(default_factory=list)
    """Each wait the gateway took before a retry, in seconds, in order (its sleep records them)."""


def gateway(
    wire: Wire,
    replies: Iterable[Reply],
    units: SqlUnitOfWorkFactory,
    *,
    budget: Budget | None = None,
    model_name: str = "census-model",
    cost: CostFn = price,
    bound_fn: BoundFn = bound,
    unbilled_errors_source: str | None = None,
    fallbacks: Sequence[str] = (),
    timeout: httpx.Timeout | None = None,
    provider_changes: Mapping[str, Mapping[str, Any]] | None = None,
    progress_clock: ProgressClock | None = None,
) -> Gateway:
    """`build_model` for `wire` on a census transport that answers with `replies`, and an agent with
    the model guard innermost on a dispatch ledger (02.90 will wire it so; here by hand). `cost` is the
    cost seam (02.55's prices; the stub `price` by default), `bound_fn` the bound seam (02.53's; the fixed
    `BOUND` by default) and `unbilled_errors_source` the provider's recorded source for "this wire's error
    responses are not billed" (`None`: none recorded). `fallbacks` names the role's fallback
    models, in order, each on the same wire, transport, bound and price; `timeout` is the HTTP client's (the
    SDK client's default when `None`). `provider_changes` maps a model's name to the fields of its
    `ProviderModel` that differ from the defaults (its `max_output_tokens` of 8192, its `cache` of `off`:
    02.97; its `window`, none by default, so no fit check: 02.53; its `max_output`, none by default, so no
    ceiling on a cut-off retry's boost: 02.52b). The gateway's sleep records each wait in `Gateway.waits` and
    returns at once. `progress_clock` is the stream progress rule's clock (a census `VirtualClock`), the event
    loop's when `None`."""
    transport = CensusTransport(wire, replies)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    def provider(name: str) -> ProviderModel:
        fields: dict[str, Any] = dict(
            wire=wire, base_url=BASE_URLS[wire], model_name=name, api_key=Secret(FAKE_KEY), max_output_tokens=8192,
            unbilled_errors_source=unbilled_errors_source,
        )
        return ProviderModel(**{**fields, **(provider_changes or {}).get(name, {})})

    http_client = (
        httpx.AsyncClient(transport=transport) if timeout is None else httpx.AsyncClient(transport=transport, timeout=timeout)
    )
    model = build_model(
        "brain",
        provider(model_name),
        budget=budget if budget is not None else make_budget(RecordingEmit()),
        units=units,
        bound=bound_fn,
        cost=cost,
        fallbacks=[Fallback(provider(name), bound=bound_fn, cost=cost) for name in fallbacks],
        http_client=http_client,
        sleep=sleep,
        progress_clock=progress_clock,
    )
    ledger = TokenLedger()
    agent = Agent(model, deps_type=RunDeps, capabilities=[ModelGuard(ledger, model)])
    return Gateway(wire, transport, model, ledger, agent, waits)
