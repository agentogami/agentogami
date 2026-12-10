"""T02.02c: the brain's composition, the client folder `clients/brain/` (work item 02.02 part c; spec 02
README row 02.02 L49; docs/refactor/clients/brain.md sections 1 and 3).

The brain is a client folder served by the one host: `agent.yaml` is its BuildSpec compiled under `assist`
(02.94), `deploy/dev.yaml` is where it runs, and its tools, `research_read` and `check_spec` (02.03), come from the
kernel module `clients/brain/src/brain/kernel.py` as native declarations. The spec (T02.02) names
`tests/clients/brain/test_brain_kernel.py`; this file is `tests/clients/test_brain_client.py` (the folder has one
file today, and pytest's prepend import mode wants a unique basename).

- `test_brain_compiles_under_assist`: the brain's BuildSpec compiles under `assist`, its mapping report refuses
  nothing, and `validate` on the brain's own dev deploy file refuses nothing.
- `test_brain_tools_read_only` (Postgres): `open_kernel` on the folder with the census transport (no network)
  serves `research_read`, `check_spec` and the compose-owned `read_artifact`, all READ tools; `check --json`
  lists the client's two declared READ tools.
- `test_brain_client_folder_is_its_compiled_buildspec`: the folder's AgentSpec is the compiled BuildSpec
  (`spec_hash`), and the writer's `--check` is clean.
- `test_brain_deploy_row_and_secret_names_equal_the_platforms`: the brain's deploy row for its model (window,
  max_output, prices) and its two secret references equal `deploy/dev.yaml`'s.
- `test_brain_research_read_finds_the_platform_store` (Postgres): a call through dispatch reads the platform
  store under `WORKSPACES_DIR`, set after the kernel is open: the active pack's record, or the tool's own
  no-pack answer.
- `test_client_folder_scan_is_clean`: `scan_client` reports nothing for the folder.

Part e (the prompt split: static instructions, the per-turn part in layer 7; spec 02 README row 02.02 L49;
clients/brain.md section 1, prompt row; compose-context.md section 5 row 02.97):

- `test_static_and_turn_parts_join_to_the_p9_prompt`: over a matrix of research, briefing, needs, stage and two tool
  sets, the static part, a blank line and the per-turn part are `render_system_prompt` for p9, byte for byte.
- `test_static_prompt_does_not_depend_on_turn_state`: the static part is the same whatever the turn's state, and
  the new functions refuse any prompt version but p9, naming it.
- `test_brain_instructions_are_the_static_part`: the brain's AgentSpec instructions are the static part for its tool
  names, and hold no heading, rule or data of the turn.
- `test_brain_turn_context_survives_an_unreadable_pack`: a damaged research pack gives the stage alone and one
  warning, never a raise (a raise fails the run closed).
- `test_brain_turn_context_reaches_layer_7` (Postgres): two runs of one session through `open_kernel` on the folder:
  the system text is byte-identical, the stage line and the research rule come after the history, and nothing
  stores them.
- `test_brain_research_rule_follows_the_active_pack` (Postgres): a pack copied in between two runs reaches the
  second request's tail and nothing else.

No live model and no network: the model is the census transport. The Postgres tests take a schema of their own.
"""

from __future__ import annotations

import json
from dataclasses import replace
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

_HERE = Path(__file__).resolve()
REPO = _HERE.parents[2]
BRAIN = REPO / "clients" / "brain"
for _helpers in (REPO / "tests" / "kernel" / "compose", REPO / "tests" / "hosts"):
    if str(_helpers) not in sys.path:
        sys.path.insert(0, str(_helpers))

import httpx  # noqa: E402
import pytest  # noqa: E402
import yaml  # noqa: E402
from pydantic_ai.toolsets import FunctionToolset  # noqa: E402
from sqlalchemy import text  # noqa: E402
from wiring_harness import FAKE_KEY, new_id, principal, settings_for  # noqa: E402

from brain import limits  # noqa: E402
from agentogami.adapters.secrets import EnvSecretResolver, variable_for  # noqa: E402
from agentogami.buildspec_compile import to_agentspec  # noqa: E402
from agentogami.contracts import AgentSpec, ApprovalAlways, ApprovalNever, EffectClass, Profile, RunStatus, SecretRef  # noqa: E402
from brain import kernel as brain_kernel  # noqa: E402
from brain.prompt import render_static_prompt, render_system_prompt, render_turn_context  # noqa: E402
from brain.ext.research import ResearchStore, research_prompt_rule  # noqa: E402
from agentogami.hosts.bootstrap import bootstrap  # noqa: E402
from agentogami.hosts.cli import main  # noqa: E402
from agentogami.hosts.client import load_client  # noqa: E402
from agentogami.hosts.wiring import open_kernel  # noqa: E402
from agentogami.hosts.product import ProductServices  # noqa: E402
from agentogami.kernel.compose import DeploySpec, load_deploy, scan_client, spec_hash, validate  # noqa: E402
from agentogami.kernel.compose.deploy import PricesSpec, ProviderSpec  # noqa: E402
from agentogami.kernel.dispatch import GuardToolset, KernelToolCapability  # noqa: E402
from agentogami.kernel.state.migrate import upgrade  # noqa: E402
from agentogami.testing.census.models import CensusTransport, Text, ToolCall  # noqa: E402
from agentogami.testing.conformance.composition import dispatch_route_problems  # noqa: E402
from agentogami.testing.db import PgSchema, isolated_schema, run_async  # noqa: E402

postgres = pytest.mark.postgres  # the tests that need the Postgres test database

# The brain's deploy file names two references (clients/brain/deploy/dev.yaml), the platform's own names (
# deploy/dev.yaml); the host resolves each from the variable the environment adapter names for it
# (AGENTOGAMI_SECRET_ANTHROPIC_API_KEY, AGENTOGAMI_SECRET_POSTGRES_DSN). The values are fakes.
KEY_REFERENCE = SecretRef(secret="anthropic_api_key")
EMBED_KEY_REFERENCE = SecretRef(secret="openrouter_api_key")  # The embedding route's key
DSN_REFERENCE = SecretRef(secret="postgres_dsn")
PLATFORM_DEPLOY = REPO / "deploy" / "dev.yaml"
OPUS = "claude-opus-4-6"  # the brain's model (agent.yaml models.main)
FAKE_DSN = "postgresql+psycopg://brain:fake-password@127.0.0.1:1/brain"  # never connected to
PACK = REPO / "tests" / "fixtures" / "research" / "pack-r17-budgets.js"  # the research tests' pack A
PACK_ID = "5d77445a3e406ebf"
READ_SCOPE = "tools.read"  # the scope a native READ tool declares
NO_PACK = "no research pack is active on this platform"  # make_research_tools._no_pack


def _brain_deploy() -> DeploySpec:
    return DeploySpec.model_validate(yaml.safe_load((BRAIN / "deploy" / "dev.yaml").read_text(encoding="utf-8")))


def _offline_brain_client():
    from dataclasses import replace
    from agentogami.testing.tasks import fixture_client
    client = load_client(BRAIN,'dev')
    deploy = client.deploy.model_dump(mode='json')
    # Fake-model fixture budget; production budget provisioning remains explicit.
    deploy['budget'] = fixture_client().deploy.budget.model_dump(mode='json')
    return replace(client,deploy=DeploySpec.model_validate(deploy))


def _offline_sandbox(settings):
    from agentogami.contracts import ExecLimits
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    digest = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'
    return TaskSandboxHost(image_digest=digest,image='python@'+digest,staging_root=settings.artifacts_dir.parent,
        limits=ExecLimits(cpus=1.0,memory_bytes=64*1024*1024,max_processes=24,wall_time_s=20.0,output_bytes=4096),
        scratch_quota_bytes=5*1024*1024,manifest_limit_bytes=65536,sandbox_python='python')


def test_brain_compiles_under_trusted_operator_metadata() -> None:
    """Precautions: the compile is the one the golden writer and the client writer share (`brain_buildspec`,
    `brain_meta`); every key it sets lands where the compiler says, none is refused, `store_path` is not set
    (history is `messages`, I11) and `max_cost_usd` gives 's spend limit and currency; `validate` runs on the
    brain's own deploy file (the assist example's names another model) and imports the tool module."""
    spec, report = to_agentspec(brain_kernel.brain_buildspec(), brain_kernel.brain_meta())

    assert isinstance(spec, AgentSpec)
    assert spec.profile is Profile.OPERATOR
    assert spec.tools.modules == ("brain.kernel",)
    assert spec.models["main"].model == "anthropic:claude-opus-4-6"
    assert spec.budget.per_run == 40.0 and spec.budget.currency == "USD"
    where = {entry.key: entry.to for entry in report.entries}
    assert where["system_prompt"] == "agentspec:instructions"
    assert where["dials.max_cost_usd"] == "agentspec:budget.per_run"
    assert where["registered_tools.0"] == "agentspec:tools.modules"
    assert where["store_path"] == "unset"
    assert sorted(entry.key for entry in report.entries if entry.to == "report") == ["sandbox.tier", "toggles"]
    # The legacy BuildSpec carries no `policy:`: its one tool that asks has no reviewer rule here; the
    # shipped `clients/brain/agent.yaml` has one.
    assert {finding.where for finding in validate(spec, _brain_deploy()).refusals} == {
        "profile.requires.postgres", "profile.requires.approval-endpoint",
        "profile.requires.scanner", "profile.requires.operator-queue",
        "profile.requires.execution-backend", "policy.approvals.brain.build_agent",
    }
    from agentogami.hosts.requirements import act_requirements
    assert {finding.where for finding in validate(spec, _brain_deploy(),act_requirements=act_requirements()).refusals} == {
        'profile.requires.execution-backend', 'policy.approvals.brain.build_agent'}


def test_brain_client_folder_is_its_compiled_buildspec() -> None:
    """Precautions: the folder is read by the host's own loader (`load_client`), not by a second parser; its
    AgentSpec equals the compiled one by value and by `spec_hash`; and the writer's `--check` finds no drift, so
    the file carries nothing by hand (a character of the prompt changed in it is a difference)."""
    import brain_client_writer as client_writer

    spec = brain_kernel.brain_agentspec(skill_pins=client_writer.playbook_pins())  # pins are read by the writer
    client = load_client(BRAIN, "dev")

    assert spec_hash(client.spec) == spec_hash(spec)
    assert client.spec == spec
    assert client.deploy.environment == "dev"
    assert client_writer.check() == [], f"run `{client_writer.REGENERATE}`"


def test_brain_deploy_row_and_secret_names_equal_the_platforms() -> None:
    """The brain's deploy file carries the platform's own row for its model and the platform's own secret names, so
    the gateway's facts have one place to change (`deploy/dev.yaml`). Precautions: both files are read by the one
    loader (`load_deploy`), not by a second parser; the row is compared whole where it is a fact of the gateway
    (window, max_output: the legacy brain ran on DEFAULT_WINDOW_TOKENS 200000, and the gateway's 1M window
    is unverified); the references are the platform's (one variable per secret, so a brain host and the
    platform host read `AGENTOGAMI_SECRET_ANTHROPIC_API_KEY` and `AGENTOGAMI_SECRET_POSTGRES_DSN` from one
    environment); and the references this file's tests resolve are the ones the brain's file names, so the fakes
    cannot drift from it."""
    brain = load_deploy(BRAIN / "deploy" / "dev.yaml")
    # D231 changes only the per-person daily ceiling to USD10 in microUSD.
    assert brain.budget.principal_day.amount == 10000000
    assert brain.budget.principal_day.currency == 'USD'
    assert brain_kernel.brain_agentspec().budget.per_deployment_day == 5000  # USD 5,000; not below the paid plan's USD 50
    assert brain_kernel.brain_agentspec().budget.per_run == 40
    platform = load_deploy(PLATFORM_DEPLOY)
    ours, theirs = brain.providers["anthropic"], platform.providers["anthropic"]

    # The brain's prices are the provider's list (tests/hosts/test_billing_provider_prices.py), not the platform file's gateway rate.
    def row(provider: ProviderSpec) -> tuple[int, int]:
        model = provider.models[OPUS]
        return model.window, model.max_output

    assert row(ours) == row(theirs)
    assert brain.state.postgres_dsn == platform.state.postgres_dsn
    assert ours.api_key == theirs.api_key
    assert (KEY_REFERENCE, DSN_REFERENCE) == (ours.api_key, brain.state.postgres_dsn)
    assert variable_for(ours.api_key) == "AGENTOGAMI_SECRET_ANTHROPIC_API_KEY"


def test_client_folder_scan_is_clean() -> None:
    """05.49: the folder holds the brain's own package (`src/brain`, `app.py`), and `scan_client` reads all of it like any
    client's: it imports only `agentogami.api` (and `agentogami.testing` from its `tests` package) and patches nothing."""
    assert list(BRAIN.rglob("*.py")), "the client folder holds the package since 05.49"
    assert scan_client(BRAIN).problems == ()


# --------------------------------------------------------------------------------------------
# The prompt split (02.02 part e)
# --------------------------------------------------------------------------------------------

TURN_HEADINGS = (
    "## Current workspace state",
    "## Research",
    "## Progress briefing (your memory)",
    "## Needs captured so far",
)
READ_ONLY_TOOLS = ["research_read"]
BUILD_TOOLS = [
    "record_needs", "design_decision", "write_adr", "propose_spec", "update_briefing", "record_connection_need",
    "research_read", "research_search", "propose_enhancement",
]
RULE = "Research snapshot 0123456789abcdef (as of 2026-01-01) is available, read-only. One rule: look it up."
BRIEFING = "Asked for a refund agent.\nNext: confirm the channel."
NEEDS = "- [S1] The agent answers refund questions.\n- [S2] It never issues a refund itself. (replaces S1)"
OVER_BRIEFING = "\n".join(f"note {number}: the client said something about the refund policy" for number in range(80))
OVER_NEEDS = "\n".join(f"- [S{number}] need number {number}: the agent handles one more refund case" for number in range(1, 160))


def test_static_and_turn_parts_join_to_the_p9_prompt() -> None:
    """The split loses and moves nothing: for every input, the static part, one blank line and the per-turn part are
    `render_system_prompt` for p9 (which the legacy `BrainHost` path keeps calling), byte for byte. Precautions: a
    matrix of two tool sets (the second adds the connection address, which is a static part), the research rule
    with and without, a briefing and a needs list empty, short and over their caps (the capped branches), and two
    stages; the case count is asserted so a loop that stops running cannot pass; the whole is never rebuilt from the
    parts, it is rendered by the old entry point."""
    assert len(OVER_BRIEFING) > limits.BRAIN_BRIEFING_MAX_CHARS and len(OVER_NEEDS) > limits.BRAIN_NEEDS_MAX_CHARS
    cases = 0
    for tools in (READ_ONLY_TOOLS, BUILD_TOOLS):
        static = render_static_prompt(prompt_version="p9", tools=tools)
        for research in ("", RULE):
            for briefing in ("", BRIEFING, OVER_BRIEFING):
                for needs in ("", NEEDS, OVER_NEEDS):
                    for stage in ("understand", "design"):
                        turn = render_turn_context(
                            stage=stage, briefing=briefing, needs=needs, research=research, prompt_version="p9"
                        )
                        whole = render_system_prompt(
                            stage=stage, briefing=briefing, needs=needs, research=research,
                            prompt_version="p9", tools=tools,
                        )
                        assert static + "\n\n" + turn == whole, (tools, research, briefing[:10], needs[:10], stage)
                        assert turn.startswith(f"## Current workspace state\nStage: {stage}.")
                        cases += 1
    assert cases == 2 * 2 * 3 * 3 * 2


def test_static_prompt_does_not_depend_on_turn_state() -> None:
    """The static part is cache-stable: whatever the stage, research, briefing and needs of a turn, the whole prompt
    starts with the same static text, and the static text holds no heading, rule or datum of the turn. Precautions:
    the property is checked on what the old entry point renders for each state (the static function takes no turn
    state, so a test of it alone would prove nothing); the tool names alone move it (a name given twice is one);
    the new functions refuse every other prompt version, naming it, never mapping it to p9."""
    static = render_static_prompt(prompt_version="p9", tools=BUILD_TOOLS)

    for heading in TURN_HEADINGS:
        assert heading not in static
    for datum in ("Stage:", "Research snapshot", "Asked for a refund agent", "never issues a refund itself"):
        assert datum not in static
    states = [
        {"stage": stage, "research": research, "briefing": briefing, "needs": needs}
        for stage in ("understand", "design", "live")
        for research in ("", RULE)
        for briefing in ("", BRIEFING)
        for needs in ("", NEEDS)
    ]
    for state in states:
        whole = render_system_prompt(prompt_version="p9", tools=BUILD_TOOLS, **state)
        assert whole.startswith(static + "\n\n"), state

    assert render_static_prompt(prompt_version="p9", tools=["research_read", "research_read"]) == render_static_prompt(
        prompt_version="p9", tools=READ_ONLY_TOOLS
    )
    assert render_static_prompt(prompt_version="p9", tools=READ_ONLY_TOOLS) != static

    for version in ("p5", "p6", "p7", "p8", "p15", ""):   # RF-23: p12 is a split prompt now (test_prompt_p12.py), p13 too, p14
        for call in (
            lambda v=version: render_static_prompt(prompt_version=v, tools=READ_ONLY_TOOLS),
            lambda v=version: render_turn_context(stage="understand", briefing="", needs="", research="", prompt_version=v),
        ):
            with pytest.raises(ValueError) as refusal:
                call()
            assert repr(version) in str(refusal.value), version


def test_brain_instructions_are_the_static_part() -> None:
    """The brain's compiled instructions are the static part and nothing of the turn. Precautions: the AgentSpec
    is read from the folder by the host's own loader, so the file is what is compared, not the module's string; the
    BuildSpec's `system_prompt` (what the compiler maps to the instructions) is the same text; the tool names are
    the module's own, so a tool added there moves the prompt's tool list and this test with it; no heading of the
    turn, no research rule, and no briefing or needs block (these start with a tag named for what they hold)."""
    names = brain_kernel.brain_tool_names()
    instructions = load_client(BRAIN, "dev").spec.instructions

    assert instructions == render_static_prompt(prompt_version=brain_kernel.PROMPT_VERSION, tools=brain_kernel.prompt_tool_names())
    assert brain_kernel.prompt_tool_names()[:len(names)] == names
    assert brain_kernel.brain_buildspec()["system_prompt"] == instructions
    for heading in TURN_HEADINGS:
        assert heading not in instructions
    for datum in ("Research snapshot", "<briefing-", "<client-needs-", "Stage: "):
        assert datum not in instructions


def test_brain_design_flow_names_the_live_defect_rules() -> None:
    """Live e2e D1-D3 at p11: each rule is still sent, now in its home. The core says a refusal is read and
    relayed, never retried, and that the turn finishes near the tool-call limit (Lane G's guards return bare reasons),
    a live-data system is asked about and an answered question is never asked again; the build tool's description
    says one build hash, no card before the call and "Act with approvals". Precautions: the core is read from the
    committed p11 agent.yaml (clients/brain/rollback/agent.p11.yaml), the descriptions from `tool_text.P11_DESCRIPTIONS` (what a p11 process sends: the body docstring), so it runs at any default."""
    import inspect
    instructions = " ".join(yaml.safe_load((BRAIN / "rollback" / "agent.p11.yaml").read_text(encoding="utf-8"))["instructions"].split())
    for sentence in ("When a tool refuses, read its reason", "tell the client in one sentence what did not go through",
                     "Never repeat the same call unchanged", "near the turn's tool-call limit, finish and report",
                     "ask once which system holds them", "never assume it works without them", "never one already answered"):
        assert sentence in instructions, sentence
    from brain.tool_text import P11_DESCRIPTIONS   # p11's own words, in any process: what a p11 process sends (the rollback's text)
    build = " ".join(inspect.cleandoc(P11_DESCRIPTIONS["brain.build_agent"]).split())
    for sentence in ("never build the hash of a propose_spec result", "never ask the client for one",
                     "tell the client that reason in plain words", '"Act with approvals"'):
        assert sentence in build, sentence
    connection = " ".join(inspect.cleandoc(P11_DESCRIPTIONS["record_connection_need"]).split())
    assert "you never see or ask for the value" in connection and "ask which system holds them" in connection


def test_brain_turn_context_survives_an_unreadable_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The brain's volatile function runs before every model request and a raise fails the run closed, so a bad
    research pack must not reach it: `BrainHost._research_rule` (host.py L379-390) answers "" and logs, and so does
    the brain's. Precautions: the pack is the real fixture, copied in and active, then damaged on disk in two ways:
    its text edited, which the store's own check refuses as a `ResearchError` that `research_prompt_rule` itself
    answers with "", and its file replaced by a folder, which raises an `OSError` that only the brain's function
    catches (and logs once, without the pack's text); the function is the marker's own (`.fn`), called as the tail
    calls it; each answer is the stage alone, the same bytes as with no pack; a pack that reads gives the rule
    through the same call."""
    good, edited, unreadable = (tmp_path / name for name in ("good", "edited", "unreadable"))
    stores = {root: ResearchStore(root / ".platform") for root in (good, edited, unreadable)}
    for store in stores.values():
        store.copy_in(PACK, PACK_ID)
    (stores[edited].packs_dir / f"{PACK_ID}.js").write_text("this is not a research pack", encoding="utf-8")
    pack_file = stores[unreadable].packs_dir / f"{PACK_ID}.js"
    pack_file.unlink()
    pack_file.mkdir()
    turn = brain_kernel.brain_turn_context.fn
    stage_only = render_turn_context(stage="understand", briefing="", needs="", research="",
                                     prompt_version=brain_kernel.PROMPT_VERSION)

    def render(root: Path) -> str:
        monkeypatch.setenv("WORKSPACES_DIR", str(root))  # the platform's folder is read per call: another store
        return cast(str, run_async(turn(cast(Any, None), ())))

    assert PACK_ID in render(good) and render(good) != stage_only
    with caplog.at_level("WARNING", logger=brain_kernel.__name__):
        assert render(edited) == stage_only
        assert caplog.records == []
        assert render(unreadable) == stage_only
    assert [record.getMessage().split(":")[0] for record in caplog.records] == [
        "research pack unreadable; brain runs without it"
    ]
    assert "this is not a research pack" not in caplog.text


# --------------------------------------------------------------------------------------------
# Through the kernel (Postgres)
# --------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def brain_db(pg_schema: PgSchema) -> Iterator[PgSchema]:
    """A schema of its own for this module's Postgres tests, migrated to head."""
    with isolated_schema(pg_schema.url) as schema:

        async def migrate() -> None:
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()

        run_async(migrate())
        yield schema


def _brain_secrets() -> EnvSecretResolver:
    """The host's resolver over a test mapping holding the brain's two references, never the process environment."""
    return EnvSecretResolver({variable_for(KEY_REFERENCE): FAKE_KEY, variable_for(SecretRef(secret="openai_api_key")): FAKE_KEY,
                              variable_for(EMBED_KEY_REFERENCE): FAKE_KEY, variable_for(DSN_REFERENCE): FAKE_DSN})


@postgres
def test_the_packaged_brain_compacts_at_its_deployment_window_on_its_own_counted_model(
    brain_db: PgSchema, tmp_path: Path
) -> None:
    """H3-01 / A2-08: compaction was never on for the brain: the only production Composer
    (hosts/wiring.py) passes no compaction window and the brain declared no summarizer role, so a long design
    conversation reached `limit_reached(context)` and stopped there for good. The brain declares the governed
    summarizer on its own model and output limit (the deployment's other chat row, the judge's, caps output at 4,096,
    under 's 10K summary), and the production host composes it with compaction at the deployment's window (dev
    and prod: 200,000) and the status block 04.71 requires."""
    from agentogami.kernel.context.compaction import Compaction
    from agentogami.kernel.context.tail import RequestTail

    spec = brain_kernel.brain_agentspec()
    assert spec.models["summarizer"].model == spec.models["main"].model == brain_kernel.BRAIN_MODEL
    assert spec.models["summarizer"].max_output_tokens == brain_kernel.BRAIN_MAX_OUTPUT_TOKENS
    for environment in ("dev", "prod"):
        deploy = load_deploy(BRAIN / "deploy" / f"{environment}.yaml")
        assert deploy.providers["anthropic"].models[OPUS].window == 200_000
    settings = settings_for(brain_db, tmp_path, BRAIN)

    async def scenario() -> Any:
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [Text("ok")])) as http:
            async with bootstrap(settings, secrets=_brain_secrets()) as host:
                from agentogami.hosts.product import ProductServices
                async with open_kernel(host, _offline_brain_client(), http_client=http,
                        _task_sandbox=_offline_sandbox(settings),products=ProductServices(tmp_path/'workspaces')) as kernel:
                    return await kernel.composer.assemble(kernel.spec_ref)

    engine = run_async(scenario()).engine
    [compaction] = [cap for cap in engine.root_capability.capabilities if type(cap) is Compaction]
    assert compaction.window == 200_000
    [tail] = [cap for cap in engine.root_capability.capabilities if type(cap) is RequestTail]
    assert tail.status is not None and tail.canonical_history


OPENAI_SHORT_CONTEXT_TOKENS = 272_000
"""OpenAI's long-prompt line for GPT-5.6 Terra and GPT-6 Luna: above 272K input tokens the whole request costs 2x input and cache
and 1.5x output (developers.openai.com/api/docs/pricing and the two model pages, read 2026-11-18). The deploy rows carry the
short-context prices only, which is right while no request sent to them can pass this line."""
HERMES_WORST_ESTIMATE_RATIO = 0.68
"""Hermes's worst calibration of the rough estimate the gateway fits requests with (`estimate_tokens_rough`'s docstring: Greek at
0.68 of the real count; kernel/gateway/pricing.py's module docstring): the estimate can be that far under the real tokens."""


def test_the_brains_fallback_chains_resolve_on_both_deploy_files_within_the_owners_limits() -> None:
    """The owner's order (2026-11-18; 02.52) as set it: `main` falls back to Terra only, `summarizer` to Terra then Luna,
    and the real agent file and both real deploy files resolve them. For each environment:

    - every link validates with no model refusal (`model-unresolved`, window floor, output, price, currency, echo);
    - the real 272K guard (review of 2026-11-19, finding 1): the gateway fits each request in the window of the model it is SENT to
      (gateway/model.py `_refuse_what_cannot_fit`), and compaction does not always run first, so each fallback's own `window` is
      what bounds its prompt. It is the main model's window (200,000), and that window less the brain's 32,000 output reserve,
      read at Hermes's worst estimate calibration, stays under OpenAI's 272,000-token line: the short-context prices apply to every
      request a fallback can be sent, and a history that fits a fallback fits Opus when the next run starts on it again;
    - each fallback's output limit holds the brain's 32,000 request, and its prices are USD like every other role's;
    - the provider is the gateway's OpenAI wire with the same key reference (no new secret), and dev and prod carry the same
      rows."""
    spec = brain_kernel.brain_agentspec()
    terra, luna = "openai:gpt-5.4", "openai:gpt-5.4-mini"
    assert (brain_kernel.BRAIN_FALLBACKS, brain_kernel.BRAIN_SUMMARIZER_FALLBACKS) == ((terra,), (terra, luna))
    assert (spec.models["main"].fallback, spec.models["summarizer"].fallback) == ((terra,), (terra, luna))  
    assert spec.models["embedding"].fallback == ()
    rows = {}
    for environment in ("dev", "prod"):
        deploy = load_deploy(BRAIN / "deploy" / f"{environment}.yaml")
        report = validate(spec, deploy)
        assert [r for r in report.refusals if r.rule.startswith(("model", "window", "output", "max-output", "unpriced", "currency",
                                                                 "echo", "cache"))] == [], environment
        provider = deploy.providers["openai"]
        assert (provider.wire, provider.base_url, provider.api_key) == ("openai", "https://api.openai.com/v1", SecretRef(secret="openai_api_key"))
        source = provider.unbilled_errors_source or ""
        assert "OpenAI Chat Completions API" in source
        main = deploy.providers["anthropic"].models[OPUS]
        for ref in (terra, luna):
            row = provider.models[ref.partition(":")[2]]
            assert row.window == main.window == 200_000, f"{ref}: the fallback's window is the main model's (NET-NEW, finding 1)"
            sendable = row.window - brain_kernel.BRAIN_MAX_OUTPUT_TOKENS
            assert sendable / HERMES_WORST_ESTIMATE_RATIO < OPENAI_SHORT_CONTEXT_TOKENS, f"{ref}: a prompt could pass 272K"
            assert row.max_output >= brain_kernel.BRAIN_MAX_OUTPUT_TOKENS
            assert row.prices.currency == main.prices.currency == "USD"
            assert row.cache == "auto" and row.reasoning_echo is False
        rows[environment] = provider.model_dump(mode="json")
    assert rows["dev"] == rows["prod"]


def test_the_acceptance_kit_drops_only_the_cross_wire_links_and_leaves_a_client_without_one_as_it_is() -> None:
    """`agentogami test` on the brain (tests/hosts/test_cli_test.py [brain]): its assistant scenarios script the anthropic wire only, so
    the kit runs the brain's chat roles without their OpenAI-wire links and says so in its summary (review of 2026-11-19, finding 4);
    the cross-wire chain is the gateway's tests' (test_retry_fallback.py). A link on the scripted wire stays (a same-wire chain is
    still exercised), and a client with no cross-wire link is the same object: its spec, and so its hash, is what it was."""
    from agentogami.testing.reference.harness import _scripted_wire_chains, cross_wire_links

    client = load_client(BRAIN, "dev")
    terra, luna = "openai:gpt-5.4", "openai:gpt-5.4-mini"
    assert cross_wire_links(client) == {"main": (terra,), "summarizer": (terra, luna)}
    single = _scripted_wire_chains(client)
    assert {name: role.fallback for name, role in single.spec.models.items()} == {name: () for name in client.spec.models}
    assert {name: role.model for name, role in single.spec.models.items()} == {
        name: role.model for name, role in client.spec.models.items()}
    assert _scripted_wire_chains(single) is single and cross_wire_links(single) == {}
    # a same-wire link (the judge's sonnet row, on the anthropic wire) is kept, in its place
    sonnet = "anthropic:claude-sonnet-4-6"
    raw = client.spec.model_dump(mode="json")
    raw["models"]["main"]["fallback"] = [terra, sonnet]
    mixed = replace(client, spec=AgentSpec.model_validate(raw))
    assert cross_wire_links(mixed)["main"] == (terra,)
    assert _scripted_wire_chains(mixed).spec.models["main"].fallback == (sonnet,)


@postgres
def test_the_packaged_brain_assembles_its_fallback_chain_with_each_links_own_limits_and_prices(
    brain_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compose on the production host, from the real agent file and the real dev deploy file: `build_model` is handed Opus on the
    anthropic wire, then on the OpenAI wire Terra alone for `main` and Terra then Luna for `summarizer`, each link with its
    own window (200,000) and output limit from its row, the role's 32,000 request (under each row's 128,000), and its own bound
    and cost from its own prices. The fallbacks' key is the gateway's one reference: nothing new to resolve."""
    from agentogami.kernel.compose import composer as composer_module
    from agentogami.kernel.gateway.pricing import Prices, request_bound
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.usage import RequestUsage

    built: dict[str, dict[str, Any]] = {}
    real = composer_module.build_model

    def spy(role: str, provider: Any, **ports: Any) -> Any:
        built[role] = {"provider": provider, **ports}
        return real(role, provider, **ports)

    monkeypatch.setattr(composer_module, "build_model", spy)
    settings = settings_for(brain_db, tmp_path, BRAIN)

    async def scenario() -> Any:
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [Text("ok")])) as http:
            async with bootstrap(settings, secrets=_brain_secrets()) as host:
                async with open_kernel(host, _offline_brain_client(), http_client=http,
                        _task_sandbox=_offline_sandbox(settings), products=ProductServices(tmp_path / 'workspaces')) as kernel:
                    return await kernel.composer.assemble(kernel.spec_ref)

    run_async(scenario())
    deploy = load_deploy(BRAIN / "deploy" / "dev.yaml")
    usage = ModelResponse(parts=[TextPart("x")], usage=RequestUsage(input_tokens=1_000_000, output_tokens=1_000))
    for role in ("main", "summarizer"):
        main, fallbacks = built[role]["provider"], built[role]["fallbacks"]
        assert (main.wire, main.model_name, main.window, main.max_output_tokens) == ("anthropic", OPUS, 200_000, 32_000)
        links = [("openai", "gpt-5.4", 200_000, 128_000, 32_000, "https://api.openai.com/v1"),
                 ("openai", "gpt-5.4-mini", 200_000, 128_000, 32_000, "https://api.openai.com/v1")]
        assert [(f.provider.wire, f.provider.model_name, f.provider.window, f.provider.max_output, f.provider.max_output_tokens,
                 f.provider.base_url) for f in fallbacks] == (links[:1] if role == "main" else links)  
        for fallback in fallbacks:
            row = deploy.providers["openai"].models[fallback.provider.model_name]
            prices = Prices(**row.prices.model_dump())
            assert fallback.bound(5_000, None) == request_bound(prices, 32_000)(5_000, None)
            assert fallback.provider.api_key.reveal() == FAKE_KEY
            assert fallback.provider.unbilled_errors_source == deploy.providers["openai"].unbilled_errors_source
        # each link costs its own prices: a million input tokens and a thousand output
        assert [built[role]["cost"](usage).amount] + [f.cost(usage).amount for f in fallbacks] == [
            5_000_000 + 25_000, 2_500_000 + 15_000, 750_000 + 4_500][:1 + len(fallbacks)]


def test_brain_tools_have_governed_write_classes(
    brain_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """05.20 extends the governed brain surface with Tasks and isolated EXECUTE.

    The real packaged spec assembles with an explicit offline budget/backend;
    existing READ/write classes and guarded reader stay intact. Ordinary CLI
    check refuses its unconfigured backend without composing or printing
    fake secret values. The native scaffold test separately launches the backend.
    """
    settings = settings_for(brain_db, tmp_path, BRAIN)

    async def scenario() -> Any:
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [Text("ok")])) as http:
            async with bootstrap(settings, secrets=_brain_secrets()) as host:
                from agentogami.hosts.product import ProductServices
                async with open_kernel(host, _offline_brain_client(), http_client=http,
                        _task_sandbox=_offline_sandbox(settings),products=ProductServices(tmp_path/'workspaces')) as kernel:
                    return await kernel.composer.assemble(kernel.spec_ref)

    engine = run_async(scenario()).engine
    [capability] = [cap for cap in engine.root_capability.capabilities if isinstance(cap, KernelToolCapability)]
    # The module's tools are one guarded toolset; the capabilities (05.38: knowledge, retrieval) add their own.
    [served] = [toolset for toolset in engine.toolsets if isinstance(toolset, GuardToolset)
                and isinstance(toolset.wrapped, FunctionToolset) and "research_read" in toolset.wrapped.tools]
    from clients.brain.host_states import with_p13_tools, without_p12_tools
    from agentogami.testing.brain_census import P13_NOT_HELD
    from brain import tool_text
    not_held = P13_NOT_HELD if tool_text.PROMPT == "p13" else frozenset()   # P13 offers no todo_write, no run_agent_test
    assert set(without_p12_tools(served.wrapped.tools)) == set().union({
        "research_read", "check_spec", "research_search", "research_compare", "research_what_is_built",
        "record_needs", "update_lessons", "update_knowledge_map",   # RF-22: the three notes update_project replaced are p10-only
        "update_project", "record_connection_need", "test_connection", "introspect_database", "try_named_query", "try_connector_read",   # RF-18
        "propose_spec", "propose_agent_ops",
        "get_page_selection", "suggest_pages", "propose_connector", "propose_domain_tool", "brain.build_agent", "search_sessions",
        "improvement_step", "ask_critic", "record_weekly_check", "get_sample_world",
        "propose_named_query", "read_artifact", "search_artifact", "invoke_skill",
        "list_my_agents", "read_inbox_summary", "read_agent_quality", "offer_actions",   # Home hand-off card. BF.2: the home reads (read_agent_quality also BF.4's, one tool)
        'create_task','attach_task','read_task','list_tasks','revise_task','todo_write','set_task_state',
        'set_auto_resume','ws_write','ws_edit','ws_read','ws_list','ws_grep','ws_glob',
        'run_in_sandbox','run_code','test_scaffold','propose_skill',
        'stage_quality_set','approve_quality_set','stage_quality_fixture','approve_quality_fixture',
        'propose_cases','transition_quality_case','publish_quality_change','edit_candidate','eval_run','run_agent_test','review_feedback',
    }, with_p13_tools({'update_checklist'})) - not_held   # The designer's checklist, from p13 on
    # The packaged brain (audience internal) holds the intake and search tools; the tick list or upload
    # is the ingest approval (WRITE_UNSAFE + ApprovalNever, as 04.85 ships them).
    for name, effect in (('propose_pages', EffectClass.READ), ('ingest_pages', EffectClass.WRITE_UNSAFE),
                         ('ingest_document', EffectClass.WRITE_UNSAFE), ('remove_source', EffectClass.WRITE_UNSAFE),
                         ('search_knowledge', EffectClass.READ),
                         ('fetch_passage', EffectClass.READ)):
        spec = capability.registry.resolve(name)
        assert spec.effect is effect and spec.approval == ApprovalNever(), name
    execute = capability.registry.resolve('test_scaffold')
    assert execute.effect is EffectClass.EXECUTE and execute.scopes == {'tools.execute'}
    assert capability.registry.resolve('propose_skill').effect is EffectClass.WRITE_IDEMPOTENT
    for name in ('stage_quality_set','approve_quality_set','stage_quality_fixture','approve_quality_fixture'):
        spec = capability.registry.resolve(name)
        assert (spec.effect,spec.scopes,spec.idempotency_window_s)==(EffectClass.WRITE_IDEMPOTENT,{'workspace.propose'},600.0)
        # The set and fixture publications are authorized by the client's build approval (no card of their own)
        assert spec.approval == ApprovalNever()
    # W7b: a passing scaffold test registers the custom tool, with no client card of its own
    assert capability.registry.resolve('approve_scaffold_tool') is None
    # 04.95-04.99 additions: generation and candidate editing stage data only; case transition and
    # evaluation admission each need a human approval (evaluation also has its own scope).
    for name, expected in {
            'propose_cases': (EffectClass.WRITE_IDEMPOTENT, {'workspace.propose'}, ApprovalNever()),
            'edit_candidate': (EffectClass.WRITE_IDEMPOTENT, {'workspace.propose'}, ApprovalNever()),
            'transition_quality_case': (EffectClass.WRITE_IDEMPOTENT, {'workspace.propose'}, ApprovalAlways()),
            # option T: a later set or fixture version of a build has the client's own exact card
            'publish_quality_change': (EffectClass.WRITE_IDEMPOTENT, {'workspace.propose'}, ApprovalAlways()),
            # The self-test is authorized by the client's build approval (no card of its own)
            'eval_run': (EffectClass.WRITE_RECONCILABLE, {'workspace.evaluate'}, ApprovalNever()),
            'run_agent_test': (EffectClass.WRITE_RECONCILABLE, {'workspace.evaluate'}, ApprovalNever())}.items():
        if name in not_held:
            assert capability.registry.resolve(name) is None, name   # Not offered at p13
            continue
        spec = capability.registry.resolve(name)
        assert (spec.effect, set(spec.scopes), spec.approval) == expected, name
    writes = {
        "propose_spec": (EffectClass.WRITE_IDEMPOTENT, frozenset({"workspace.propose"}), ApprovalNever()),
        **{name: (EffectClass.WRITE_IDEMPOTENT, frozenset({"workspace.propose"}), ApprovalNever())
           for name in ("propose_agent_ops", "propose_connector", "propose_domain_tool", "record_weekly_check", "propose_named_query")},
        **{name: (EffectClass.READ, frozenset({"tools.read"}), ApprovalNever()) for name in ("improvement_step", "ask_critic", "read_agent_quality", "get_sample_world", "suggest_pages")},
        "brain.build_agent": (EffectClass.WRITE_RECONCILABLE, frozenset({"workspace.build"}), ApprovalAlways()),
        **{name: (EffectClass.WRITE_IDEMPOTENT, frozenset({"workspace.notes"}), ApprovalNever())
            for name in ("record_needs", "update_lessons", "update_knowledge_map", "update_project", "record_connection_need")},
        **{name: (EffectClass.READ, frozenset({"credentials.write"}), ApprovalNever())
            for name in ("test_connection", "introspect_database", "try_named_query", "try_connector_read")},   # RF-18
        # p12 (the default since 2026-11-19) also offers the project tree's two reads (WS-A, tools.read: the default below) and
        # try_draft (RF-18b: WRITE_RECONCILABLE, no card, workspace.propose; refused at call time unless the person is staff)
        "try_draft": (EffectClass.WRITE_RECONCILABLE, frozenset({"workspace.propose"}), ApprovalNever()),
    }
    for name in brain_kernel.brain_tool_names():
        resolved = capability.registry.resolve(name)
        assert resolved is not None
        assert (resolved.effect, resolved.scopes, resolved.approval) == writes.get(
            name, (EffectClass.READ, frozenset({READ_SCOPE}), ApprovalNever()))
    # The packaged policy lets each served tool be reached and approved (ceiling): its scopes sit in the
    # client role, and a non-read tool that asks has a reviewer rule naming a declared role. `eval_run` is
    # reachable behind the client's approval card; the shop grants are in the ceiling for the agent the brain designs.
    policy = load_client(BRAIN, 'dev').spec.policy
    ceiling = set(policy.roles['client'])
    for name in served.wrapped.tools:
        resolved = capability.registry.resolve(name)
        assert set(resolved.scopes) <= ceiling, (name, set(resolved.scopes) - ceiling)
        if resolved.effect is not EffectClass.READ and (
                resolved.effect is EffectClass.UNKNOWN or resolved.approval == ApprovalAlways()):
            assert name in policy.approvals and policy.approvals[name].reviewers.role in policy.roles, name
    assert capability.registry.resolve('eval_run').approval == ApprovalNever()   # Under the build approval
    assert {'workspace.evaluate', 'woocommerce.read', 'woocommerce.write'} <= ceiling
    reader = capability.registry.resolve("read_artifact")
    assert reader is not None
    assert (reader.effect, reader.scopes, reader.approval) == (EffectClass.READ, frozenset(), ApprovalNever())
    assert reader.untrusted
    search = capability.registry.resolve("search_artifact")
    assert search is not None and search.effect is EffectClass.READ and search.untrusted
    assert "read_artifact" not in brain_kernel.brain_tool_names()
    assert dispatch_route_problems(engine, ()) == []

    monkeypatch.chdir(BRAIN)
    monkeypatch.setenv(variable_for(KEY_REFERENCE), FAKE_KEY)
    monkeypatch.setenv(variable_for(EMBED_KEY_REFERENCE), FAKE_KEY)
    monkeypatch.setenv(variable_for(DSN_REFERENCE), FAKE_DSN)
    capsys.readouterr()
    code = main(["check", "--json"])
    printed = capsys.readouterr().out
    report = json.loads(printed)
    assert (code, report["ok"]) == (1, False), printed
    assert {finding['where'] for finding in report['validation']['refusals']} == {
        'profile.requires.execution-backend'}
    assert report['client']['problems'] == [] and report['composition'] is None
    assert FAKE_KEY not in printed and FAKE_DSN not in printed


@pytest.fixture(scope="module")
def recorded_brain(brain_db: PgSchema, tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    """The recorded run below, with the brain's per-turn context as p11 renders it (the notes in the tail), at any default: these
    tests guard the cached prefix, the history replay and the opened records, which are the prompt's no business, so they run at
    the default (the p12 notes are the host's own block: tests/hosts/test_brain_tail_resume.py; a bare session has no workspace)."""
    from brain import kernel, tool_text

    def pinned():
        pin = pytest.MonkeyPatch()
        pin.setattr(tool_text, "PROMPT", "p11")
        pin.setattr(kernel, "PROMPT_VERSION", "p11")
        return pin
    run = _recorded_brain(brain_db, tmp_path_factory)
    pin = pinned()
    try:
        data = next(run)       # the recorded run is made at p11's volatile text, then the pin is lifted for the other tests
    finally:
        pin.undo()
    try:
        yield data
    finally:
        pin = pinned()
        try:
            run.close()
        finally:
            pin.undo()


def _recorded_brain(brain_db: PgSchema, tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    """Actual SDK batch, Postgres restart and detached layer-7 recovery with write tripwires."""
    import dataclasses
    import functools
    import tempfile
    from pydantic_ai import ModelMessagesTypeAdapter
    from brain.records import brain_state
    from agentogami.hosts import wiring
    from agentogami.kernel.dispatch import authorized_action
    from agentogami.testing.census import ToolCensus, tool_census
    if str(REPO / "tests" / "clients" / "brain") not in sys.path:
        sys.path.insert(0, str(REPO / "tests" / "clients" / "brain"))
    from test_check_spec import RUN_TABLES, _changed_rows, _serve, _tables, _tree
    root = tmp_path_factory.mktemp("conversation-records")
    workspaces, temporary = root / "workspaces", root / "temp"
    workspaces.mkdir()
    temporary.mkdir()
    ResearchStore(workspaces / ".platform").copy_in(PACK, PACK_ID)
    settings = settings_for(brain_db, root, BRAIN)
    who = principal(settings.client_id, READ_SCOPE)
    session = new_id("session")
    census = ToolCensus()
    draft = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Be useful", "dials": {"max_cost_usd": 5},
                        "research": {"snapshot_id": PACK_ID, "recommendations": ["budgets.R1"]}})
    transport = CensusTransport("anthropic", [
        ToolCall("research_read", {"ref": "rec:budgets.R1"}),
        # One assistant response per note: the native READ forms read the committed history, and a same-response sibling's
        # acknowledgment (the retired legacy adapter's bridge) is not part of it.
        ToolCall("record_needs", {"statements": "Fast replies\nPrivate records"}),
        ToolCall("record_needs", {"statements": "Private records\nCheap replies"}),
        ToolCall("design_decision", {"line": "Keep one agent", "why": "Client budget", "kind": "you-said", "traces_to": "S3"}),
        ToolCall("write_adr", {"title": "Simple design", "ladder_path": "One agent", "decision": "Keep it small", "alternatives_rejected": "No planning_tools", "left_out": "planning_tools: none - No planning need"}),
        ToolCall("update_briefing", {"body": "Next: review the small design"}),
        ToolCall("check_spec", {"draft": draft}), Text(draft),
        ToolCall("record_needs", {"statements": "Responsive replies (supersedes: S1)"}), Text("follow-up"),
        Text("other session"), Text("other tenant"),
    ])
    with pytest.MonkeyPatch.context() as patch:
        from clients.brain.test_asgi_brain import _stage2_read_composition
        _stage2_read_composition(patch)
        _serve(patch, BRAIN, client_id=settings.client_id)
        patch.setenv("WORKSPACES_DIR", str(workspaces))
        patch.setenv("TEMP", str(temporary))
        patch.setenv("TMP", str(temporary))
        patch.setattr(tempfile, "tempdir", None)
        # A module the run imports for the first time would leave its bytecode cache under the brain's tree; that is
        # the interpreter's write, not the run's, so it is switched off here and every other write still trips.
        patch.setattr(sys, "dont_write_bytecode", True)
        patch.setattr(wiring, "Composer", functools.partial(wiring.Composer, observer=census))
        def marked_tool(original):
            body = original.fn
            @functools.wraps(body)
            async def marked(action, ctx):
                census.ran(original.spec.name, authorized_action())
                return await body(action, ctx)
            return original.model_copy(update={"fn": marked})
        from agentogami.contracts import ToolBinding
        # The stage-2 composition patched the conversation-fold READ forms in; `brain_tool_names()` lists the packaged declarations.
        # This fixture proves accepted READ records and never calls either governed write: only the nine READ tools are marked.
        nine = {"research_read", "check_spec", "research_search", "research_compare", "research_what_is_built",
                "record_needs", "design_decision", "write_adr", "update_briefing"}
        for name in [n for n, value in vars(brain_kernel).items() if isinstance(value, ToolBinding) and value.spec.name in nine]:
            patch.setattr(brain_kernel, name, marked_tool(getattr(brain_kernel, name)))
        roots = (BRAIN, workspaces, settings.artifacts_dir, temporary)
        async def scenario():
            async with httpx.AsyncClient(transport=transport) as http, bootstrap(settings, secrets=_brain_secrets()) as host:
                async with open_kernel(host, _offline_brain_client(), http_client=http,
                        _task_sandbox=_offline_sandbox(settings),
                        products=ProductServices(settings.artifacts_dir.parent/'quality-workspaces')) as kernel:
                    before_tables, before_trees = await _tables(host), [_tree(path) for path in roots]
                    run_id = await kernel.runtime.start(who, session, "Design it", new_id("request"))
                    [lease] = await kernel.runtime.claim(new_id("worker"), 1)
                    await kernel.runtime.execute(lease)
                    result = await kernel.runtime.result(run_id, who)
                    view = await tool_census(host.units, lease.scope, run_id, census)
                # Reopen the actual host/kernel seam; no brain state object survives this run.
                async with open_kernel(host, _offline_brain_client(), http_client=http,
                        _task_sandbox=_offline_sandbox(settings),
                        products=ProductServices(settings.artifacts_dir.parent/'quality-workspaces')) as kernel:
                    followup = await _run_to_the_end(kernel, who, session, "Be faster")
                    other = await _run_to_the_end(kernel, who, new_id("session"), "Fresh")
                    tenant = who.model_copy(update={"tenant_id": "other-tenant"})
                    other_tenant = await _run_to_the_end(kernel, tenant, session, "Fresh tenant")
                async with host.engine.connect() as connection:
                    payloads = []
                    for rid in (run_id, followup):
                        rows = await connection.execute(text("SELECT payload FROM messages WHERE run_id=:r ORDER BY idx"), {"r": rid})
                        payloads.extend(row.payload for row in rows)
                messages = ModelMessagesTypeAdapter.validate_json(json.dumps(payloads))
                after_tables, after_trees = await _tables(host), [_tree(path) for path in roots]
            return {"result": result, "view": view, "state": brain_state(messages), "messages": messages,
                    "trees": (before_trees, after_trees), "tables": (before_tables, after_tables),
                    "run_ids": {run_id, followup, other, other_tenant}}
        data = run_async(scenario())
        data.update(transport=transport, draft=draft, run_tables=RUN_TABLES, changed_rows=_changed_rows)
    # Historical aliases belong only to this fixture's execution. Its immutable
    # evidence survives; later packaged-census/context tests see shipped tools.
    yield data


def _without_cache_keys(value: Any) -> Any:
    """A wire value with its `cache_control` keys dropped (they mark blocks, they are not content)."""
    if isinstance(value, dict):
        return {key: _without_cache_keys(item) for key, item in value.items() if key != "cache_control"}
    if isinstance(value, list):
        return [_without_cache_keys(item) for item in value]
    return value


@postgres
def test_prompt_prefix_is_byte_stable_while_the_notes_change(recorded_brain: dict[str, Any]) -> None:
    """Within one run, the prefix a prompt cache keys on is the
    same bytes on every model call while the notes change. Precautions: the first seven requests of ONE run, where the
    calls between them wrote needs, a decision, an ADR and a briefing; the system text and the tool definitions
    are compared byte for byte; each request's messages, its own layer-7 text included, are an exact prefix of
    the next request's (a statement stays where it was sent); and the notes did change, stated after the call that
    changed them."""
    bodies = [_without_cache_keys(json.loads(request.body)) for request in recorded_brain["transport"].requests][:7]
    assert len(bodies) == 7
    assert len({json.dumps(body["system"], sort_keys=True) for body in bodies}) == 1, "the system text moved"
    assert len({json.dumps(body["tools"], sort_keys=True) for body in bodies}) == 1, "the tool definitions moved"
    for earlier, later in zip(bodies, bodies[1:]):
        before, after = earlier["messages"], later["messages"]
        assert len(after) > len(before) and after[:len(before)] == before, "a message already sent changed"
    assert "<client-needs-" not in json.dumps(bodies[0]["messages"]), "the first request already holds needs"
    sent = json.dumps(bodies[-1]["messages"])
    assert "<client-needs-" in sent and "Fast replies" in sent, "the new notes were never stated"


@postgres
def test_drafts_are_run_output(recorded_brain: dict[str, Any]) -> None:
    data = recorded_brain
    assert data["result"].status is RunStatus.COMPLETED
    from pydantic_ai.messages import ModelResponse, TextPart
    assert data["draft"] in [p.content for m in data["messages"] if isinstance(m, ModelResponse) for p in m.parts if isinstance(p, TextPart)]
    assert data["trees"][0] == data["trees"][1], "brain records wrote a client/workspace/artifact/temp file"
    changed = data["changed_rows"](*data["tables"])
    assert set(changed) <= data["run_tables"] and {"runs", "messages", "outbox_events"} <= set(changed)
    assert {"spec_snapshots", "policy_revisions", "artifacts"} <= set(data["tables"][0]) - set(changed)
    assert not [(name, row) for name, rows in changed.items() for row in rows if "run_id" in row and row["run_id"] not in data["run_ids"]]
    view = data["view"]
    assert view.mismatches() == []
    assert [i.tool for i in view.connector_invocations] == ["research_read", "record_needs", "record_needs", "design_decision", "write_adr", "update_briefing", "check_spec"]
    assert all(record.audit is not None for record in view.records.values())
    from pydantic_ai.messages import ToolReturnPart
    report = next(json.loads(p.content) for m in data["messages"] for p in m.parts if isinstance(p, ToolReturnPart) and p.tool_name == "check_spec")
    assert report["ok"] is True and report["refusals"] == []


@postgres
def test_opened_records_in_run_state(recorded_brain: dict[str, Any]) -> None:
    state = recorded_brain["state"]
    assert state.opened and all(record.snapshot_id == PACK_ID for record in state.opened)
    assert any(record.topic == "budgets" for record in state.opened)


@postgres
def test_brain_turn_loads_history_from_messages(recorded_brain: dict[str, Any]) -> None:
    data, state = recorded_brain, recorded_brain["state"]
    assert "[S4] Responsive replies (supersedes: S1)" in state.needs
    assert len(state.decisions) == len(state.adrs) == 1 and state.briefing == "Next: review the small design"
    bodies = [json.loads(request.body) for request in data["transport"].requests]
    assert len(bodies) == 12
    assert len({_system_text(body) for body in bodies}) == 1
    # The follow-up run (a kernel opened again) sends the conversation as stored, each statement where it was made,
    # so the earlier needs, briefing, decision and research rule are in its history; the needs it then changes are stated
    # after that change, in the next request's tail
    history = json.dumps(bodies[8]["messages"], ensure_ascii=False)
    assert "[S3] Cheap replies" in history and "Next: review the small design" in history
    assert "Simple design" in history and PACK_ID in history
    assert "[S4] Responsive replies" in _tail_text(bodies[9])
    assert "Cheap replies" not in _tail_text(bodies[10]) and "Cheap replies" not in _tail_text(bodies[11])
    from pydantic_ai.messages import ModelRequest
    plain = [replace(message, metadata=None) if isinstance(message, ModelRequest) else message for message in data["messages"]]
    assert "## Conversation records" not in json.dumps(plain, default=str), "a layer-7 text was stored as a part"


@postgres
def test_brain_research_read_finds_the_platform_store(
    brain_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """02.02 part c: `research_read` reads the platform's research store, `<WORKSPACES_DIR>/.platform`, where
    `BrainHost` finds it, and reads where that is when the tool runs. Precautions: the kernel is open (the module
    imported, the tool built) before `WORKSPACES_DIR` is set, and the variable is then changed between two runs of
    the same kernel; two real runs through dispatch (the census model asks for `topic:budgets`, then answers): with
    an active pack in the folder the model is sent the pack's record, naming its snapshot id; in a folder with
    no pack it is sent the tool's own no-pack answer, and the run still completes (the tool stays in the
    composition whatever the store holds)."""
    with_pack = tmp_path / "with-pack"
    ResearchStore(with_pack / ".platform").copy_in(PACK, PACK_ID)
    without_pack = tmp_path / "without-pack"
    without_pack.mkdir()
    settings = settings_for(brain_db, tmp_path, BRAIN)
    ask = ToolCall("research_read", {"ref": "topic:budgets"})
    census = CensusTransport("anthropic", [ask, Text("first"), ask, Text("second")])
    who = principal(settings.client_id, READ_SCOPE)

    async def scenario() -> list[Any]:
        results = []
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=_brain_secrets()) as host:
            async with open_kernel(host, _offline_brain_client(), http_client=http,
                        _task_sandbox=_offline_sandbox(settings),
                        products=ProductServices(settings.artifacts_dir.parent/'quality-workspaces')) as kernel:
                for root in (with_pack, without_pack):
                    monkeypatch.setenv("WORKSPACES_DIR", str(root))  # after the import and the open: read at call time
                    run_id = await kernel.runtime.start(who, new_id("session"), "what do the budgets say?", new_id("request"))
                    [lease] = await kernel.runtime.claim(new_id("worker"), 1)
                    assert lease.run_id == run_id
                    await kernel.runtime.execute(lease)
                    results.append(await kernel.runtime.result(run_id, who))
        return results

    first, second = run_async(scenario())
    assert (first.status, second.status) == (RunStatus.COMPLETED, RunStatus.COMPLETED)
    answer_one, answer_two = (request.body.decode() for request in census.requests[1::2])
    assert PACK_ID in answer_one and "budgets.R1" in answer_one
    assert NO_PACK not in answer_one
    assert NO_PACK in answer_two
    assert PACK_ID not in answer_two


# --------------------------------------------------------------------------------------------
# The brain's layer 7 through the kernel (Postgres; 02.02 part e)
# --------------------------------------------------------------------------------------------


def _system_text(body: dict[str, Any]) -> str:
    """The request's system text, whether the wire sends it as one string or as blocks."""
    system = body["system"]
    return system if isinstance(system, str) else "".join(block["text"] for block in system)


LAYER_8 = ("[protected context:", "[status block:")  # design section 10.1: layer 8 comes last, after layer 7


def _layer_7_at(content: list[dict[str, Any]]) -> int:
    """The index of the last block before layer 8 (H3-01: compaction for the brain turns on 04.71's protected context
    and status block, which follow the brain's own layer 7)."""
    index = len(content) - 1
    while index > 0 and content[index].get("type") == "text" and content[index]["text"].startswith(LAYER_8):
        index -= 1
    return index


def _tail_text(body: dict[str, Any]) -> str:
    """The last text the request carries before layer 8: a block of its last message, a user message."""
    last = body["messages"][-1]
    assert last["role"] == "user"
    content = last["content"]
    return content if isinstance(content, str) else content[_layer_7_at(content)]["text"]


async def _run_to_the_end(kernel: Any, who: Any, session_id: str, prompt: str) -> str:
    """One run of `session_id`, started, claimed and executed by the test; its ID."""
    run_id = await kernel.runtime.start(who, session_id, prompt, new_id("request"))
    [lease] = await kernel.runtime.claim(new_id("worker"), 1)
    assert lease.run_id == run_id
    await kernel.runtime.execute(lease)
    assert (await kernel.runtime.result(run_id, who)).status is RunStatus.COMPLETED
    return run_id


@postgres
def test_cache_on_marks_the_last_block_of_the_newest_messages_the_stated_tail_included(
    brain_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/ (root, from the live run: under `cache: auto` no message marker was sent, so the gateway wrote the
    whole history again on every call; the operator's probe of 2026-10-17 showed markers on message blocks are read
    incrementally). The shipped deploy sets `cache: on`; the built request marks the system prompt and, as its newest
    history marker, the last stable block right before the layer-7 tail; no block of the tail is marked; at most four
    markers in all. Precautions: the shipped deploy file itself (`cache_checked` from that probe); two runs of one
    session, so the second request carries history; an active pack, so a tail exists; the markers are read off the
    wire body the census received."""
    root = tmp_path / "workspaces"
    ResearchStore(root / ".platform").copy_in(PACK, PACK_ID)
    monkeypatch.setenv("WORKSPACES_DIR", str(root))
    settings = settings_for(brain_db, tmp_path, BRAIN)
    census = CensusTransport("anthropic", [Text("first answer"), Text("second answer")])
    who = principal(settings.client_id, READ_SCOPE)
    session_id = new_id("session")
    client = _offline_brain_client()
    # the brain's own model (its history is what the markers cache); 's judge is one tools-off request
    main_model = client.spec.models["main"].model.partition(":")[2]
    for name, model in client.deploy.providers["anthropic"].models.items():
        if name == main_model:
            assert model.cache == "on" and model.cache_checked is not None

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=_brain_secrets()) as host:
            async with open_kernel(host, client, http_client=http, _task_sandbox=_offline_sandbox(settings),
                        products=ProductServices(settings.artifacts_dir.parent / "quality-workspaces")) as kernel:
                for prompt in ("what do the budgets say?", "and the retries?"):
                    await _run_to_the_end(kernel, who, session_id, prompt)

    def markers(value: Any) -> int:
        if isinstance(value, dict):
            return ("cache_control" in value) + sum(markers(item) for item in value.values())
        if isinstance(value, list):
            return sum(markers(item) for item in value)
        return 0

    run_async(scenario())
    first, second = (json.loads(request.body) for request in census.requests)
    for body in (first, second):
        system = body["system"]
        assert isinstance(system, list) and "cache_control" in system[-1], "the system prompt is not marked"
        assert markers(body) <= 4, markers(body)
    # The tail is stated once and is history from then on, so the newest message's marker is on its last block,
    # the tail; the second turn states nothing new, and its first message's tail keeps its place and its marker
    content = first["messages"][-1]["content"]
    assert PACK_ID in content[_layer_7_at(content)]["text"], "the turn context is not the first request's tail"
    assert "cache_control" in content[-1], "the stated tail (its last block, layer 8's status) is not marked"
    opening = second["messages"][0]["content"]
    assert PACK_ID in opening[_layer_7_at(opening)]["text"] and "cache_control" in opening[-1], "the first tail moved"
    marked = [block["text"] for message in second["messages"] for block in message["content"]
              if isinstance(block, dict) and "cache_control" in block]
    # the second run's first request states its status block after the person's message, and that block is marked
    newest = [block.get("text") for block in second["messages"][-1]["content"]]
    assert newest[0] == "and the retries?" and marked[-1] == newest[-1] and marked[-1].startswith(LAYER_8), marked


@postgres
def test_brain_turn_context_reaches_layer_7(
    brain_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """02.02 part e: the brain's stage and research rule are layer 7, after the history, and never the system text or
    the stored messages (spec 02 README row 02.02; design section 10.1 law L5). Precautions: `open_kernel` on
    the folder itself, with the census as the model; two runs of ONE session, so the second request carries a
    history; an active pack, so the research rule is in play; the system text is compared byte for byte across the
    two requests and holds the static part whole but no turn heading and no rule; the tail is compared with what
    `render_turn_context` renders (not with a substring), is the last block of the last user message, and appears
    once in the request. the second request states nothing new (the context did not change), so it sends the
    first request's tail where it was, once; the stored parts of both runs hold no layer-7 text (the first request's
    record does)."""
    root = tmp_path / "workspaces"
    ResearchStore(root / ".platform").copy_in(PACK, PACK_ID)
    monkeypatch.setenv("WORKSPACES_DIR", str(root))
    settings = settings_for(brain_db, tmp_path, BRAIN)
    census = CensusTransport("anthropic", [Text("first answer"), Text("second answer")])
    who = principal(settings.client_id, READ_SCOPE)
    session_id = new_id("session")

    async def scenario() -> list[Any]:
        stored = []
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=_brain_secrets()) as host:
            async with open_kernel(host, _offline_brain_client(), http_client=http,
                        _task_sandbox=_offline_sandbox(settings),
                        products=ProductServices(settings.artifacts_dir.parent/'quality-workspaces')) as kernel:
                run_ids = [
                    await _run_to_the_end(kernel, who, session_id, prompt)
                    for prompt in ("what do the budgets say?", "and the retries?")
                ]
            async with host.engine.connect() as connection:
                for run_id in run_ids:
                    rows = await connection.execute(
                        text("SELECT payload FROM messages WHERE run_id = :r ORDER BY idx"), {"r": run_id}
                    )
                    stored.extend(row.payload for row in rows)
        return stored

    stored = run_async(scenario())

    rule = research_prompt_rule(ResearchStore(root / ".platform"))
    assert PACK_ID in rule
    turn = render_turn_context(stage="understand", briefing="", needs="", research=rule,
                               prompt_version=brain_kernel.PROMPT_VERSION)
    static = render_static_prompt(prompt_version=brain_kernel.PROMPT_VERSION,
        tools=[*brain_kernel.brain_tool_names(), *brain_kernel.KNOWLEDGE_TOOLS])
    bodies = [json.loads(request.body) for request in census.requests]
    assert len(bodies) == 2
    mark = turn.split("\n", 1)[0]  # the turn part's first line (p11: "## Research"; p10: its stage heading)
    systems = [_system_text(body) for body in bodies]
    assert systems[0] == systems[1]
    assert static.rstrip() in systems[0]  # the wire's system text ends without the static part's final newline
    for heading in TURN_HEADINGS:
        assert heading not in systems[0]
    assert "Research snapshot" not in systems[0]
    assert _tail_text(bodies[0]) == turn, "request 1: the tail is not the brain's turn context"
    for number, body in enumerate(bodies, start=1):
        assert json.dumps(body).count(mark) == 1, f"request {number}: sent more than once"
    history = bodies[1]["messages"]
    assert [message["role"] for message in history] == ["user", "assistant", "user"], "the first run is not the history"
    opening = history[0]["content"]
    assert opening[_layer_7_at(opening)]["text"] == turn, "the first request's tail is not where it was sent"
    assert _tail_text(bodies[1]) == "and the retries?", "the second request stated an unchanged context again"
    assert len(stored) >= 4
    parts = json.dumps([{**payload, "metadata": None} for payload in stored])
    assert mark not in parts and PACK_ID not in parts, "a layer-7 text was stored as a part"


@postgres
def test_brain_research_rule_follows_the_active_pack(
    brain_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """02.02 part e: the research rule is read when the request is built, never at import or at open (the module
    imports once per process; `BrainHost` read it per turn, host.py L379-390). Precautions: `WORKSPACES_DIR` is set
    to a folder with no pack before the kernel opens; one pack is copied in between two runs of the same open
    kernel (and the same session): the first request has no rule anywhere and its tail is the stage alone, the
    second has the rule in its tail, as `render_turn_context` renders it; the system text is the same bytes in both
    requests, so the cached prefix did not move when the pack arrived."""
    root = tmp_path / "workspaces"
    root.mkdir()
    monkeypatch.setenv("WORKSPACES_DIR", str(root))
    settings = settings_for(brain_db, tmp_path, BRAIN)
    census = CensusTransport("anthropic", [Text("first answer"), Text("second answer")])
    who = principal(settings.client_id, READ_SCOPE)
    session_id = new_id("session")

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=_brain_secrets()) as host:
            async with open_kernel(host, _offline_brain_client(), http_client=http,
                        _task_sandbox=_offline_sandbox(settings),
                        products=ProductServices(settings.artifacts_dir.parent/'quality-workspaces')) as kernel:
                await _run_to_the_end(kernel, who, session_id, "what do the budgets say?")
                ResearchStore(root / ".platform").copy_in(PACK, PACK_ID)
                await _run_to_the_end(kernel, who, session_id, "and now?")

    run_async(scenario())

    rule = research_prompt_rule(ResearchStore(root / ".platform"))
    assert PACK_ID in rule
    bodies = [json.loads(request.body) for request in census.requests]
    assert len(bodies) == 2
    without, with_rule = bodies
    # p11: with no pack, no briefing and no needs the turn part is empty, so no layer-7 text is sent and the
    # last text is the client's own message.
    empty = render_turn_context(stage="understand", briefing="", needs="", research="", prompt_version=brain_kernel.PROMPT_VERSION)
    assert _tail_text(without) == (empty or "what do the budgets say?")
    assert "Research snapshot" not in json.dumps(without) and PACK_ID not in json.dumps(without)
    assert _tail_text(with_rule) == render_turn_context(
        stage="understand", briefing="", needs="", research=rule, prompt_version=brain_kernel.PROMPT_VERSION
    )
    assert "Research snapshot" not in _system_text(with_rule)
    assert _system_text(without) == _system_text(with_rule)


AUTHORING_OWNER_TOOLS = {"quality": {"propose_cases", "edit_candidate", "approve_quality_set", "approve_quality_fixture",
                                      "transition_quality_case", "eval_run", "run_agent_test"},
                         "exec": {"propose_skill"}}


@postgres
@pytest.mark.parametrize("owner", ["quality", "exec"])
def test_customer_audience_cannot_compose_the_authoring_tools(brain_db: PgSchema, tmp_path: Path, owner: str) -> None:
    """T04.95 protection (composition): the tools that author or run the protected oracle belong to the internal
    brain. The same packaged spec with only that owner capability composes and exposes its tools for the internal
    audience (the control), and is refused whole for the customer audience, which is what an evaluated target is."""
    from dataclasses import replace
    from agentogami.contracts import SpecRejected
    settings = settings_for(brain_db, tmp_path, BRAIN)

    async def compose(audience: str) -> set[str]:
        client = _offline_brain_client()
        raw = client.spec.model_dump(mode="json")
        raw["audience"] = audience
        # A customer audience's reviewer rule excludes the requester; the refusal under test is assembly's.
        raw["policy"]["approvals"]["brain.build_agent"]["reviewers"]["not_requester"] = True
        raw["capabilities"].pop("exec" if owner == "quality" else "quality")
        for ingest in ("knowledge", "retrieval"):  # refuses ingest for a customer audience on its own
            raw["capabilities"].pop(ingest)
        if owner == "quality":
            raw["capabilities"].pop("tasks", None)
        client = replace(client, spec=AgentSpec.model_validate(raw))
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [Text("ok")])) as http:
            async with bootstrap(settings, secrets=_brain_secrets()) as host:
                async with open_kernel(host, client, http_client=http, _task_sandbox=_offline_sandbox(settings),
                                       products=ProductServices(tmp_path / "workspaces" / audience)) as kernel:
                    built = await kernel.composer.assemble(kernel.spec_ref)
                    declared, _ = kernel.composer._assembled_tools(kernel.spec_ref, engine=built.engine)
                    return {tool.name for tool in declared}

    from agentogami.testing.brain_census import P13_NOT_HELD
    from brain import tool_text
    expected = AUTHORING_OWNER_TOOLS[owner] - (P13_NOT_HELD if tool_text.PROMPT == "p13" else frozenset())   
    assert expected <= run_async(compose("internal"))
    # quality is refused by assembly's publication binding; exec is refused earlier, by validate's static
    # `exec-capability` rule (05.18), which the same compose path runs before assembly.
    refusal = {"quality": "internal host publication binding|invalid build or capability parts",
               "exec": "exec-capability"}[owner]
    with pytest.raises(SpecRejected, match=refusal):
        run_async(compose("customer"))


KNOWLEDGE_TOOLS = {"propose_pages", "ingest_pages", "ingest_document", "remove_source", "search_knowledge", "fetch_passage"}


def test_packaged_brain_declares_the_d315_knowledge_route_and_stays_internal() -> None:
    """The brain enables knowledge + retrieval on its own index, `client-knowledge-m3`, with the governed
    embedding role `openrouter:baai/bge-m3` (1,024 fixed dimensions: no dimension selection is declared, so none is asked for),
    priced in both deploy files. The old model's row stays in both: every index made before the switch (`client-knowledge`) is
    pinned to it, and the agents that read it still embed their queries with it. Its audience is internal, so the
    ingest-audience rule does not lock it out."""
    spec = brain_kernel.brain_agentspec()
    assert spec.audience == "internal" and spec.profile is Profile.OPERATOR
    assert spec.capabilities["knowledge"] == {} and spec.capabilities["retrieval"] == {"index": "client-knowledge-m3"}
    assert spec.models["embedding"].model == "openrouter:baai/bge-m3" == brain_kernel.BRAIN_EMBEDDING_MODEL
    assert brain_kernel.LEGACY_KNOWLEDGE_INDEX == "client-knowledge" != brain_kernel.BRAIN_KNOWLEDGE_INDEX
    for name in ("dev", "prod"):
        deploy = load_deploy(BRAIN / "deploy" / f"{name}.yaml")
        # The gateway has no embeddings route. Its OpenAI wire is in the file since the owner's fallback order (2026-11-18), for
        # the chat roles' chain only: no embedding row, and the embedding role is not on it.
        assert all(row.max_output > 1 and not row.embedding_dimensions_supported
                   for row in deploy.providers["openai"].models.values())
        assert not spec.models["embedding"].model.startswith("anthropic")
        provider = deploy.providers["openrouter"]
        assert (provider.wire, provider.base_url) == ("openai", "https://openrouter.ai/api/v1")
        assert provider.api_key == SecretRef(secret="openrouter_api_key")  # a reference, never a value
        assert variable_for(provider.api_key) == "AGENTOGAMI_SECRET_OPENROUTER_API_KEY"
        old = provider.models["openai/text-embedding-3-small"]      # kept for every index made before 
        assert old.embedding_dimensions_supported is True
        assert (old.prices.currency, old.prices.input, old.prices.output) == ("USD", 20000, 0)
        assert str(old.price_date) == "2026-10-17" and "" in old.price_source
        new = provider.models["baai/bge-m3"]
        assert new.embedding_dimensions_supported is False and (new.window, new.max_output) == (8194, 1)
        assert (new.prices.currency, new.prices.input, new.prices.output, new.prices.cache_read, new.prices.cache_write) == (
            "USD", 10000, 0, 0, 0)
        assert str(new.price_date) == "2026-11-08" and "openrouter.ai/api/v1/embeddings/models" in new.price_source
        assert "" in (BRAIN / "deploy" / f"{name}.yaml").read_text(encoding="utf-8")
    # the role resolves in the dev deploy: provider:model splits at the first colon, the model id keeps its slash
    provider_name, _, model_id = spec.models["embedding"].model.partition(":")
    assert (provider_name, model_id) == ("openrouter", "baai/bge-m3")
    assert not [r for r in validate(spec, load_deploy(BRAIN / "deploy" / "dev.yaml")).refusals if r.rule.startswith("model")]
    from agentogami.hosts.knowledge_wiring import new_index_size
    deploy = load_deploy(BRAIN / "deploy" / "prod.yaml")
    assert new_index_size(model_id, deploy.providers["openrouter"].models[model_id]) == ("baai/bge-m3", 1024)


@postgres
def test_packaged_brain_composes_the_knowledge_tools_and_a_service_through_the_production_host(
    brain_db: PgSchema, tmp_path: Path
) -> None:
    """05.38 / the packaged brain composes the intake and search tools and builds the ingest service; the same
    spec without the capabilities and the embedding role exposes none of them and builds no service."""
    from dataclasses import replace
    settings = settings_for(brain_db, tmp_path, BRAIN)

    async def compose(enabled: bool):
        client = _offline_brain_client()
        raw = client.spec.model_dump(mode="json")
        if not enabled:
            for name in ("knowledge", "retrieval"):
                raw["capabilities"].pop(name)
            raw["models"].pop("embedding")
        client = replace(client, spec=AgentSpec.model_validate(raw))
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [Text("ok")])) as http:
            async with bootstrap(settings, secrets=_brain_secrets()) as host:
                async with open_kernel(host, client, http_client=http, _task_sandbox=_offline_sandbox(settings),
                                       products=ProductServices(tmp_path / "workspaces" / str(enabled))) as kernel:
                    built = await kernel.composer.assemble(kernel.spec_ref)
                    declared, _ = kernel.composer._assembled_tools(kernel.spec_ref, engine=built.engine)
                    return {tool.name for tool in declared}, kernel.knowledge is not None

    names, service = run_async(compose(True))
    assert KNOWLEDGE_TOOLS <= names and service
    names, service = run_async(compose(False))
    assert not names & KNOWLEDGE_TOOLS and not service


def test_brain_design_flow_tells_the_model_to_keep_notes_short_and_current() -> None:
    """Live e2e D4 / at p11: the typed records are capped, so the notes stay short bullets edited in place.
    The core says the notes are optional, short and edited in place; record_needs' description carries the 15-word
    bullets, no duplicates and replace/remove by id."""
    import inspect
    instructions = " ".join(yaml.safe_load((BRAIN / "rollback" / "agent.p11.yaml").read_text(encoding="utf-8"))["instructions"].split())
    assert "Your notes are optional" in instructions and "edited in place" in instructions
    from brain.tool_text import P11_DESCRIPTIONS   # p11's own words, in any process
    needs = " ".join(inspect.cleandoc(P11_DESCRIPTIONS["record_needs"]).split())
    assert "about 15 words" in needs and "no duplicates" in needs
    assert "action replace (id + the new text) or remove (id) edits an entry in place" in needs