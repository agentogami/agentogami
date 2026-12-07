"""Gap 7 of the cache audit (docs/refactor/caching/01-cache-audit-2026-10-18.md section 4; (2); 02.97):
cheap coverage.

- `test_auto_marks_the_vendors_own_anthropic_api`: `cache: auto` on `api.anthropic.com` sends Hermes's markers with
  the deployment's TTL, as `on` does; on the anthropic gateway, and on a host that only looks like the vendor's,
  `auto` sends none.
- `test_the_openai_wire_sends_the_conversations_cache_key`: `cache: on` on the OpenAI wire sends reference's
  `prompt_cache_key` on every request, the run's conversation key, one per conversation; never a marker. `auto` sends
  it only on `api.openai.com`; `off` never; the Anthropic wire never.
- `test_conversation_key_*`: one key per session, a child run's own, and never shared across tenants.

Ported from hermes-agent@0a374d16 agent/agent_runtime_helpers.py:anthropic_prompt_cache_policy (L1755-1757,
L1793-1794),
openai_prompt_cache.py:openai_prompt_cache_model_settings (L28-42).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest
from pydantic_ai import RunContext
from pydantic_ai.messages import CachePoint, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from context_harness import LIMITS, PROMPT, BudgetDb, example
from compose_harness import (  # noqa: E402 - `context_harness` has put the compose tests' folder on `sys.path`
    CLIENT_ID,
    DEV_YAML,
    RecordingEmit,
    SeededRun,
    ToolCallCensus,
    ToolUse,
    dev_secrets,
    fixed_ceiling,
    make_budget,
    run_deps,
)

from agentogami.contracts import (  # noqa: E402
    Limits,
    Principal,
    PrincipalKind,
    RunDeps,
    RunIdentity,
    RunFence,
    RunScope,
)
from agentogami.kernel.compose import Composer, DeploySpec, load_deploy  # noqa: E402
from agentogami.kernel.gateway.cache import (  # noqa: E402
    CacheMarkers,
    conversation_key,
    marker_ttl,
    run_ttl,
    sends_cache_key,
)
from agentogami.kernel.gateway.guard import _guarding  # noqa: E402 - the guard's own run mark, for a unit test
from agentogami.kernel.state import SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.census.models import Text  # noqa: E402

MODEL = "claude-sonnet-4-6"  # the example dev file's one model (a `code/` alias), under its provider `anthropic`
CALL = ToolUse("text.word_count", {"text": "the quick brown fox"})


def _deploy(wire: str, base_url: str, cache: str, ttl: str | None = None) -> DeploySpec:
    raw = load_deploy(DEV_YAML).model_dump(mode="json")
    provider = raw["providers"]["anthropic"]
    provider.update(wire=wire, base_url=base_url)
    provider["models"][MODEL]["cache"] = cache
    if cache == "on":  # `on` only with the admin's check recorded (02.57's rule `cache-unchecked`)
        provider["models"][MODEL]["cache_checked"] = "2026-10-12"
    if ttl is not None:
        raw["cache_ttl"] = ttl
    return DeploySpec.model_validate(raw)


def _drive(db: BudgetDb, deploy: DeploySpec, wire: str, runs: int = 1, raw: list[bytes] | None = None,
           **options: Any) -> tuple[list[dict[str, Any]], list[Any]]:
    """`runs` runs of the example, each a tool call then an answer, through a fresh composer on `deploy` (with the
    trusted host's `options`): each request's JSON body, and each run's deps. `raw` collects the bodies' bytes as sent."""
    census = ToolCallCensus(wire, [CALL, Text("It has 4 words.")] * runs)  # type: ignore[arg-type]
    seeded = [db.seed_run() for _ in range(runs)]
    deps: list[Any] = []

    async def go(engine: Any) -> None:
        composer = Composer(client_id=CLIENT_ID, deploy=deploy, units=SqlUnitOfWorkFactory(engine),
                            budget=make_budget(RecordingEmit()), secrets=dev_secrets(), ceiling=fixed_ceiling(),
                            http_client=httpx.AsyncClient(transport=census), **options)
        ref = await composer.register(example(name=f"coverage-{wire}"))
        for run in seeded:
            assembled = await composer.assemble(ref)
            deps.append(run_deps(run, assembled.ceiling))
            await assembled.engine.run(PROMPT, deps=deps[-1], usage_limits=LIMITS)

    db.run(go)
    if raw is not None:
        raw.extend(bytes(request.body) for request in census.requests)
    return [json.loads(request.body) for request in census.requests], deps


def _markers(body: dict[str, Any]) -> list[Any]:
    found: list[Any] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if "cache_control" in node:
                found.append(node["cache_control"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(body)
    return found


@pytest.mark.postgres
@pytest.mark.parametrize(("base_url", "marked"), [
    pytest.param("https://api.anthropic.com", True, id="the-vendors-own-api"),
    pytest.param("https://gateway.example.com/api/anthropic", False, id="the-anthropic-gateway"),
    pytest.param("https://api.anthropic.com.example.org", False, id="a-lookalike-host"),
])
def test_auto_marks_the_vendors_own_anthropic_api(
    context_db: BudgetDb, example_tools: None, base_url: str, marked: bool
) -> None:
    bodies, _ = _drive(context_db, _deploy("anthropic", base_url, "auto", ttl="1h"), "anthropic")
    assert len(bodies) == 2, "a tool call, then an answer"
    for number, body in enumerate(bodies, start=1):
        markers = _markers(body)
        if not marked:
            assert markers == [], f"request {number}: auto marked {base_url}"
            continue
        assert markers and all(marker == {"type": "ephemeral", "ttl": "1h"} for marker in markers), markers
        assert "cache_control" in body["system"][-1], f"request {number}: no system marker"
        assert "prompt_cache_key" not in body, "the Anthropic wire got the OpenAI key"


@pytest.mark.postgres
@pytest.mark.parametrize(("base_url", "cache", "keyed"), [
    pytest.param("https://gateway.example.com/api/openai/v1", "on", True, id="on-the-gateway"),
    pytest.param("https://gateway.example.com/api/openai/v1", "auto", False, id="auto-on-the-gateway"),
    pytest.param("https://api.openai.com/v1", "auto", True, id="auto-on-the-vendors-own-api"),
    pytest.param("https://api.openai.com/v1", "off", False, id="off"),
])
def test_the_openai_wire_sends_the_conversations_cache_key(
    context_db: BudgetDb, example_tools: None, base_url: str, cache: str, keyed: bool
) -> None:
    bodies, deps = _drive(context_db, _deploy("openai", base_url, cache), "openai", runs=2)
    assert len(bodies) == 4, "two runs of a tool call, then an answer"
    for body in bodies:
        assert "cache_control" not in json.dumps(body), "the OpenAI wire got an Anthropic marker"
    keys = [body.get("prompt_cache_key") for body in bodies]
    if not keyed:
        assert keys == [None] * 4, f"{cache} on {base_url} sent a prompt_cache_key"
        return
    first, second = (conversation_key(run.identity) for run in deps)
    assert keys == [first, first, second, second], "not each run's conversation key on every request"
    assert first != second, "two sessions share a key"
    assert first.startswith("conv:") and len(first) == len("conv:") + 32


def _identity(*, session: str = "s1", tenant: str = "t1", run: str = "r1", parent: str | None = None) -> RunIdentity:
    principal = Principal(client_id="c1", tenant_id=tenant, subject_id="u1", kind=PrincipalKind.USER, scopes=frozenset())
    return RunIdentity(principal=principal, acting_as=None, session_id=session, run_id=run, segment_id="g1",
                       root_run_id=parent or run, parent_run_id=parent, policy_revision=0, generation=1)


def test_conversation_key_is_the_sessions_a_childs_own_and_per_tenant() -> None:
    assert conversation_key(_identity(run="r1")) == conversation_key(_identity(run="r2")), "a session's runs differ"
    assert conversation_key(_identity(session="s2")) != conversation_key(_identity()), "two sessions share a key"
    assert conversation_key(_identity(tenant="t2")) != conversation_key(_identity()), "two tenants share a key"
    child = _identity(run="child-1", parent="r1")
    assert conversation_key(child) != conversation_key(_identity()), "a child run shares its parent's key"
    assert "s1" not in conversation_key(_identity()) and "c1" not in conversation_key(_identity())


def test_the_rules_without_a_run() -> None:
    gateway, vendor = "https://gateway.example.com/api/anthropic", "https://API.Anthropic.com/"
    assert marker_ttl("anthropic", "auto", "5m", gateway) is None, "auto never marks the gateway"
    assert marker_ttl("anthropic", "auto", "5m", vendor) == "5m", "the host is compared case-insensitively"
    assert marker_ttl("anthropic", "on", "1h", gateway) == "1h"
    assert marker_ttl("anthropic", "off", "5m", vendor) is None
    assert marker_ttl("openai", "on", "5m", "https://api.openai.com/v1") is None, "the OpenAI wire takes no marker"
    assert marker_ttl("anthropic", "auto", "5m", "https://proxy.test/api.anthropic.com/v1") is None, "a path is not a host"
    assert sends_cache_key("anthropic", "on", gateway) is False


BRAIN_DEPLOY = DEV_YAML.parents[3] / "clients" / "brain" / "deploy"


@pytest.mark.postgres
@pytest.mark.parametrize("environment", ["dev", "prod"])
def test_the_brain_sends_one_hour_markers(context_db: BudgetDb, example_tools: None, environment: str) -> None:
    """Gap 1 of the cache audit (one TTL per deployment): the brain's deploy files set `cache_ttl: 1h`
    on its `cache: on` route, checked by the 2026-10-18 live probe, so every marker its model sends is a one-hour one.
    Driven with the brain's own cache settings on the example agent (the brain's spec needs its host)."""
    brain = load_deploy(BRAIN_DEPLOY / f"{environment}.yaml")
    assert brain.cache_ttl == "1h"
    # The brain's own model is its `cache: on` row; added the judge row (no recorded check, so not `on`).
    [model] = [model for provider in brain.providers.values() for name, model in provider.models.items()
               if provider.wire == "anthropic" and model.cache == "on"]
    [provider] = [provider for provider in brain.providers.values() if provider.wire == "anthropic"]
    assert (model.cache, str(model.cache_checked)) == ("on", "2026-10-18"), "1h needs its recorded check"
    bodies, _ = _drive(context_db, _deploy("anthropic", provider.base_url, model.cache, ttl=brain.cache_ttl), "anthropic")
    markers = [marker for body in bodies for marker in _markers(body)]
    assert len(markers) >= 2 * len(bodies), "each request marks its system prompt and its newest history"
    assert all(marker == {"type": "ephemeral", "ttl": "1h"} for marker in markers), markers


# --------------------------------------------------------------------------------------------
# Review M3: one hour for a person's conversation only
# --------------------------------------------------------------------------------------------


def _run(identity: RunIdentity) -> RunDeps:
    limits = Limits(model_requests=10, tool_calls=10, active_time_s=120.0, policy_denials=3, spend=500_000)
    scope = RunScope(allowed_tools=frozenset(), limits=limits, depth=0, deadline=datetime(2030, 1, 1, tzinfo=timezone.utc))
    seeded = SeededRun(run_id="r1", segment_id="g1", fence=RunFence(run_id="r1", generation=1))
    return run_deps(seeded, scope).model_copy(update={"identity": identity})


def _kind(identity: RunIdentity, kind: PrincipalKind) -> RunIdentity:
    return identity.model_copy(update={"principal": identity.principal.model_copy(update={"kind": kind})})


def test_only_a_persons_own_run_takes_the_deployments_ttl() -> None:
    person = _run(_identity())
    assert run_ttl("1h", person) == "1h"
    assert run_ttl("5m", person) == "5m", "a 5m deployment stays 5m"
    assert run_ttl("1h", _run(_identity(run="child-1", parent="r1"))) == "5m", "a child run is machine-paced"
    assert run_ttl("1h", _run(_kind(_identity(), PrincipalKind.TRIGGER))) == "5m", "a schedule or an auto-resume"
    assert run_ttl("1h", _run(_kind(_identity(), PrincipalKind.SERVICE))) == "5m", "a service's run"
    assert run_ttl("1h", None) == "1h", "no run: the model's own TTL"


class _Recorder(TestModel):
    """The provider model under `CacheMarkers`: what it was handed."""

    seen: Any = None

    async def request(self, messages: Any, model_settings: Any, model_request_parameters: Any) -> ModelResponse:
        self.seen = (messages, model_settings)
        return ModelResponse(parts=[TextPart("ok")])


@pytest.mark.parametrize(("identity", "ttl"), [
    pytest.param(_identity(), "1h", id="a-persons-run"),
    pytest.param(_identity(run="child-1", parent="r1"), "5m", id="a-child-run"),
    pytest.param(_kind(_identity(), PrincipalKind.TRIGGER), "5m", id="a-schedule-or-auto-resume"),
])
def test_cache_markers_send_the_runs_ttl(identity: RunIdentity, ttl: str) -> None:
    history: list[Any] = [ModelRequest(parts=[UserPromptPart("hello")])]
    recorder = _Recorder()
    markers = CacheMarkers(recorder, "1h")
    ctx = RunContext(deps=_run(identity), model=recorder, usage=RunUsage(), messages=history)
    with _guarding(ctx):
        asyncio.run(markers.request(history, None, ModelRequestParameters()))
    messages, settings = recorder.seen
    assert settings["anthropic_cache_instructions"] == ttl, "the system marker's TTL"
    points = [item for message in messages for part in message.parts if isinstance(part, UserPromptPart)
              and not isinstance(part.content, str) for item in part.content if isinstance(item, CachePoint)]
    assert points and {point.ttl for point in points} == {ttl}, "the message markers' TTL"



# --------------------------------------------------------------------------------------------
# Evaluation is machine-paced; a judge request carries no marker
# --------------------------------------------------------------------------------------------

GATEWAY = "https://api.anthropic.com"


@pytest.mark.postgres
def test_a_test_world_kernels_runs_send_five_minute_markers_and_nothing_else_differs(
    context_db: BudgetDb, example_tools: None
) -> None:
    """The composer of a test-world kernel (a self-test case, a draft trial: `_machine_paced`, set by the
    trusted host) sends its markers with the 5-minute TTL on a deployment whose TTL is one hour, although the run is a person's
    own root run. Precautions: the same inputs through a person's composer send one-hour markers, byte for byte the same request
    whether the option is left out or given False (a person's turn is unchanged); and the machine-paced request differs from
    the person's in the markers' TTL only (the same bytes once its `"ttl":"5m"` reads `"ttl":"1h"`)."""
    deploy = _deploy("anthropic", GATEWAY, "on", ttl="1h")
    person, left_out, machine = [], [], []
    _drive(context_db, deploy, "anthropic", raw=left_out)
    _drive(context_db, deploy, "anthropic", raw=person, _machine_paced=False)
    bodies, deps = _drive(context_db, deploy, "anthropic", raw=machine, _machine_paced=True)
    assert all(run.identity.parent_run_id is None and run.identity.principal.kind is PrincipalKind.USER for run in deps)
    assert len(bodies) == 2 and all(_markers(body) for body in bodies), "a machine-paced run still caches"
    assert {json.dumps(marker) for body in bodies for marker in _markers(body)} == {'{"type": "ephemeral", "ttl": "5m"}'}
    assert person == left_out, "a person's request changed with the option given False"
    assert all({marker["ttl"] for marker in _markers(json.loads(body))} == {"1h"} for body in person)
    assert [body.replace(b'"ttl":"5m"', b'"ttl":"1h"') for body in machine] == person, "the pace changed more than the TTL"


@pytest.mark.parametrize("role", ["judge", "summarizer"])
@pytest.mark.parametrize("keyed", [False, True], ids=["no-key", "rotating-key"])
def test_a_one_shot_role_sends_no_cache_marker_on_the_anthropic_wire(role: str, keyed: bool) -> None:
    """A judge's (and the summarizer's) request is one tools-off request with a unique body, so a marker would buy a
    cache write nobody reads: the role's model carries neither the system marker's setting nor message markers, on every link of
    its chain, even when the deploy row says `cache: on` with an hour's TTL and after a key rotation rebuilt the client. Another
    role keeps its markers; the OpenAI wire is left as it is (its conversation key, no marker)."""
    from agentogami.contracts import Secret
    from agentogami.kernel.gateway.build import Fallback, KeyedModel, ProviderModel, build_model

    async def key() -> Secret:
        return Secret("rotated")

    def provider(wire: str, base_url: str) -> ProviderModel:
        return ProviderModel(wire=wire, base_url=base_url, model_name=MODEL, api_key=Secret("k"), max_output_tokens=256,
                             cache="on", cache_ttl="1h", key_source=key if keyed else None)

    def links(role_: str, wire: str = "anthropic", base_url: str = GATEWAY) -> list[Any]:
        model = build_model(role_, provider(wire, base_url), budget=None, units=None, bound=lambda *_: 0,  # type: ignore[arg-type]
                            cost=lambda *_: 0, fallbacks=[Fallback(provider(wire, base_url), lambda *_: 0, lambda *_: 0)])  # type: ignore[arg-type]
        found = []
        for inner in model.chain:
            if isinstance(inner, KeyedModel):
                asyncio.run(inner.refresh())  # a rotated key rebuilds the client from the link's own provider row
                inner = inner.wrapped
            found.append(inner)
        return found

    def marked(model: Any) -> tuple[Any, Any]:
        while not isinstance(model, CacheMarkers):
            model = model.wrapped
        return model.ttl, model.wrapped.settings.get("anthropic_cache_instructions")

    assert [marked(model) for model in links(role)] == [(None, None)] * 2, f"the {role} role sends a marker"
    assert [marked(model) for model in links("main")] == [("1h", "1h")] * 2, "another role lost its markers"
    from agentogami.kernel.gateway.cache import CacheKey
    openai = links(role, "openai", "https://api.openai.com/v1")
    assert all(isinstance(model, CacheKey) for model in openai), "the OpenAI wire's key changed"
