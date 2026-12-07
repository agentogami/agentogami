"""RF-18b: the narrow exemption of a trial of an unbuilt draft, checked without a database (docs/use-cases/TRY-DRAFT-DESIGN.md,
manager decisions 3 and 4).

`open_kernel(_draft_trial=)` takes only an exact `DraftTrial`, only together with that trial's own test-world host, never beside an
evaluation, and only with the trial's own spec (a `trial-` version that runs nothing a trial cannot run): a built agent's spec, a
live adapter or another world cannot reach it. Every host that is not the trial's own kernel leaves `trial:` runs alone, and the
four places that name the prefix name one value.
"""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from agentogami.contracts import AgentSpec, GuardViolation, Principal, PrincipalKind, SpecRef, SpecRejected
from agentogami.hosts import draft_trial
from agentogami.hosts.draft_trial import DraftTrial, TrialOwnership
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.state.event_loop import run_async

SPEC = {"spec_version": 1, "name": "ws_aaaaaaaaaaaa", "version": "trial-" + "ab" * 20, "profile": "assist",
        "models": {"main": {"model": "anthropic:claude-opus-4-6", "max_output_tokens": 8192}},
        "instructions": "Answer customers.", "budget": {"mode": "brake", "currency": "USD", "per_run": "1"}}


def _owner(engine):
    person = Principal(client_id="c1", tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER, scopes=frozenset())
    return NS(source=NS(spec_ref=NS(client_id="c1"), host=NS(engine=engine)),
              identity=NS(principal=person, session_id="brain:ws_aaaaaaaaaaaa", root_run_id="run_x", run_id="run_x"),
              workspace_id="ws_aaaaaaaaaaaa")


def _trial(spec, engine, session="trial:ws_aaaaaaaaaaaa:c:run_x:k"):
    ref = SpecRef(client_id="c1", name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    return DraftTrial(_owner(engine), spec, ref, session)


@pytest.fixture
def engine():
    engine = create_async_engine("postgresql+psycopg://nobody@127.0.0.1:1/nothing_test")
    yield engine
    run_async(engine.dispose())


def test_the_trial_prefix_is_one_value_everywhere_it_is_read():
    from agentogami.hosts.home_conversation import RESERVED_SESSION_PREFIXES
    from agentogami.hosts.quality_starter import TRIAL_SESSION_PREFIX
    from agentogami.hosts.spec_routing import TRIAL_PREFIX
    assert draft_trial.TRIAL_PREFIX == TRIAL_PREFIX == TRIAL_SESSION_PREFIX == "trial:"
    assert "trial:" in RESERVED_SESSION_PREFIXES
    # project_record.tried_evidence names the same prefix without importing this host
    from pathlib import Path
    record = (Path(__file__).resolve().parents[2] / "agentogami/hosts/project_record.py").read_text(encoding="utf-8")
    assert draft_trial.workspace_prefix("ws_aaaaaaaaaaaa") == "trial:ws_aaaaaaaaaaaa:" and "f'trial:{wid}:'" in record


def test_a_draft_trial_takes_only_a_trial_spec_and_a_trial_session(engine):
    spec = AgentSpec.model_validate(SPEC)
    trial = _trial(spec, engine)
    assert trial.world.target_ref.version.startswith("trial-") and trial.scope.workspace_id == "ws_aaaaaaaaaaaa"
    built = AgentSpec.model_validate({**SPEC, "version": "ab" * 32})   # the version a build gives (buildspec_destination)
    with pytest.raises(GuardViolation):
        _trial(built, engine)
    for session in ("brain:ws_aaaaaaaaaaaa", "agent:ws_aaaaaaaaaaaa", "session_" + "a" * 32):
        with pytest.raises(GuardViolation):
            _trial(spec, engine, session)
    with pytest.raises(GuardViolation):
        TrialOwnership("brain:ws_aaaaaaaaaaaa")


def test_the_trial_spec_check_refuses_a_built_spec_another_spec_and_anything_a_trial_cannot_run(engine):
    spec = AgentSpec.model_validate(SPEC)
    trial = _trial(spec, engine)
    trial.require_spec(spec)
    for other in (AgentSpec.model_validate({**SPEC, "instructions": "Something else."}),
                  AgentSpec.model_validate({**SPEC, "version": "ab" * 32}),
                  AgentSpec.model_validate({**SPEC, "tools": {"modules": ["agentogami_conn_shop"]}}),
                  # Search over the draft's own documents is tried; reading new documents in (`knowledge`) is not
                  AgentSpec.model_validate({**SPEC, "capabilities": {"knowledge": {}}})):
        with pytest.raises(SpecRejected):
            trial.require_spec(other)


def test_a_trial_runs_search_over_its_own_documents_but_never_reads_new_documents_in(engine):
    """A trial's own spec may search the documents it lists (its world pins them); one that reads new documents in (the
    `knowledge` capability, the brain's own) is still refused by wiring's check, and named to the brain."""
    searching = AgentSpec.model_validate({**SPEC, "capabilities": {"retrieval": {"index": "docs", "sources": ["menu"]}}})
    _trial(searching, engine).require_spec(searching)
    assert draft_trial.unsupported(searching) == []
    ingesting = AgentSpec.model_validate({**SPEC, "capabilities": {"knowledge": {}, "retrieval": {"index": "docs"}}})
    with pytest.raises(SpecRejected):
        _trial(ingesting, engine).require_spec(ingesting)
    assert draft_trial.unsupported(ingesting) == ["reading new documents in"]


def test_open_kernel_takes_a_draft_trial_only_with_its_own_world_never_with_an_evaluation_or_another_spec(engine):
    from agentogami.hosts.test_world import TestWorldHost
    from agentogami.hosts.wiring import open_kernel
    spec = AgentSpec.model_validate(SPEC)
    trial = _trial(spec, engine)
    other_world = _trial(spec, engine).world
    client = NS(spec=spec)

    async def opened(**kwargs):
        async with open_kernel(NS(settings=None, secrets=None), client, **kwargs):
            raise AssertionError("never opened")
    cases = ({"_draft_trial": NS(world=trial.world, require_spec=trial.require_spec), "_test_world": trial.world},  # not the type
             {"_draft_trial": trial},                                            # no world
             {"_draft_trial": trial, "_test_world": other_world},                # another world
             {"_draft_trial": trial, "_test_world": trial.world, "_evaluation_case": NS(world=trial.world)})
    for kwargs in cases:
        with pytest.raises(TypeError):
            run_async(opened(**kwargs))
    built = NS(spec=AgentSpec.model_validate({**SPEC, "version": "ab" * 32}))

    async def built_spec():
        async with open_kernel(NS(settings=None, secrets=None), built, _draft_trial=trial, _test_world=trial.world):
            raise AssertionError("never opened")
    with pytest.raises(SpecRejected):
        run_async(built_spec())
    assert type(trial.world) is TestWorldHost


def test_every_host_but_the_trials_own_leaves_trial_runs_alone():
    """The default run selection of every kernel (claim, execute, recover, sweeps) excludes a `trial:` session, and the routes of
    a host that is not the trial's own answer a trial run as not there."""
    from sqlalchemy.dialects import postgresql
    from agentogami.contracts import NotFound
    from agentogami.hosts.quality_starter import EvaluationOwnership
    from agentogami.hosts.spec_routing import _SpecRoutes
    sql = str(EvaluationOwnership().clause().compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "trial:" in sql and "NOT" in sql.upper()
    routes = _SpecRoutes.__new__(_SpecRoutes)
    with pytest.raises(NotFound):
        routes._refuse_trial(NS(session_id="trial:ws_aaaaaaaaaaaa:c:run_x:k"))
    routes._refuse_trial(NS(session_id="brain:ws_aaaaaaaaaaaa"))
    routes.__dict__["_draft_trial"] = NS(session_id="trial:ws_aaaaaaaaaaaa:c:run_x:k")
    routes._refuse_trial(NS(session_id="trial:ws_aaaaaaaaaaaa:c:run_x:k"))      # its own trial kernel resolves it
    with pytest.raises(NotFound):
        routes._refuse_trial(NS(session_id="trial:ws_aaaaaaaaaaaa:c:run_x:other"))  # never another trial's


def test_settling_is_bounded_so_a_persons_stop_never_hangs(monkeypatch, caplog):
    """Review round 1, M8: a settle step that hangs is given up after SETTLE_S (logged; the scanner's sweep settles the trial)."""
    import asyncio
    monkeypatch.setattr(draft_trial, "SETTLE_S", 0.1)

    async def hang():
        await asyncio.sleep(30)

    async def timed():
        loop = asyncio.get_running_loop()
        began = loop.time()
        await draft_trial._bounded(hang(), "settling", "run_x")
        return loop.time() - began
    assert run_async(timed()) < 5
    assert "the scanner settles it" in caplog.text
    assert draft_trial.SETTLE_S == 0.1 and 30.0 == 3 * 10.0, "three times the world's 10 s lock bound"


def test_a_trial_world_spares_every_live_trial_and_the_cancel_reader_is_per_call(engine, monkeypatch):
    """Review round 1, M2: the trial kernel's world recovery is given the live trial runs to spare. M3: `run` reads dispatch's
    cancel signal for its own call (in the tool's own task) and hands it down; nothing is kept on the shared host object."""
    import asyncio
    spec = AgentSpec.model_validate(SPEC)
    trial = _trial(spec, engine)
    assert trial.world.spare is not None
    seen = []
    from agentogami.kernel.dispatch import cancellation

    def reader():
        token = object()
        return lambda: token
    monkeypatch.setattr(cancellation, "cancellation_reader", reader)

    class Host(draft_trial.DraftTrials):
        def __init__(self):
            pass

        async def answer(self, question, key, cancelled=None):
            seen.append(cancelled)
            return {"ok": True}

    async def twice():
        host = Host()
        action = NS(prepared=NS(args={"question": "q"}), idempotency_key="k")
        await asyncio.gather(host.run(action), host.run(action))
        return host
    host = run_async(twice())
    assert len(seen) == 2 and seen[0] is not seen[1] and seen[0]() is not seen[1](), "each call its own reader"
    assert not hasattr(host, "_cancelled"), "never kept on the shared object"


def test_a_trial_is_started_only_with_the_time_its_turn_has_left():
    """Review round 2, N2 (1): the active time a trial gets fits its kernel's open, the run, the host's slack and the settling inside
    the brain run's time left; below the floor it is refused by name before anything starts."""
    from agentogami.hosts.draft_trial import OPEN_S, SETTLE_S, TRIAL_ACTIVE_S, TRIAL_FLOOR_S, TrialRefused, _WAIT_SLACK_S, _active_budget
    reserve = OPEN_S + _WAIT_SLACK_S + SETTLE_S
    assert (OPEN_S, _WAIT_SLACK_S, SETTLE_S, TRIAL_FLOOR_S, reserve) == (30.0, 30.0, 30.0, 30.0, 90.0)
    assert _active_budget(900.0) == TRIAL_ACTIVE_S == 120.0, "a fresh turn: the trial's own 120 s"
    assert _active_budget(150.0) == 60.0, "narrowed: 150 - 90"
    assert _active_budget(reserve + TRIAL_FLOOR_S) == TRIAL_FLOOR_S
    for left in (reserve + TRIAL_FLOOR_S - 1, 60.0, 0.0, -5.0):
        with pytest.raises(TrialRefused, match="Ask in the next turn"):
            _active_budget(left)
    assert reserve + TRIAL_ACTIVE_S <= 240.0, "a full trial fits the tool's own timeout"


def test_the_lookup_waits_longer_than_settling_one_poll_and_one_lease_renewal():
    """Review round 2, N2 (3): derived from the existing values, not a new number."""
    from agentogami.hosts.draft_trial import SETTLE_S, _CANCEL_POLL_S, _lookup_wait_s
    from agentogami.kernel.runtime.lease import RENEW_EVERY_S
    assert _lookup_wait_s() == SETTLE_S + _CANCEL_POLL_S + RENEW_EVERY_S == 41.0


@pytest.mark.parametrize("version", ["p11", "p12"])
def test_the_trial_host_is_bound_at_every_prompt_version_and_p11_still_offers_no_trial(version, monkeypatch):
    """Review round 2, M-c: the designer services bind try_draft's host (its lookup only reads) at p11 as at p12, so a p11 process
    holds it for an operation a p12 process admitted. p11 still offers no try_draft (its brain module does not define it; the
    writers' checks hold agent.yaml and the goldens)."""
    from brain import kernel, tool_text
    from agentogami.hosts.brain_designer_tools import designer_client_deps
    monkeypatch.setattr(tool_text, "PROMPT", version)
    services = designer_client_deps(None, kernel=lambda: NS(), products=object())
    identity = NS(principal=Principal(client_id="c1", tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER, scopes=frozenset()),
                  run_id="run_x", root_run_id="run_x", session_id="brain:ws_aaaaaaaaaaaa")
    bound = services._trial(identity, None, NS(workspace_id="ws_aaaaaaaaaaaa", store=None))
    assert type(bound) is draft_trial.DraftTrials and bound.workspace_id == "ws_aaaaaaaaaaaa"
    # the brain module is imported once, at the process's prompt: p12 (the default since 2026-11-19) offers try_draft, a p11 process
    # (the rollback) does not
    assert ("try_draft" in kernel.brain_tool_names()) == (kernel.PROMPT_VERSION in ("p12", "p13"))


def test_a_trial_refusal_never_sends_the_brain_to_a_self_test_the_world_cannot_run():
    """kf-5, the gap left: try_draft refused a draft with memory and told the brain to "ask for the build and run the
    self-test on the sample world", but the test world cannot build such an agent, so every case of that self-test would be
    invalid and Go live would stay blocked. The refusal now says that ('s one sentence), so the client hears it before the
    build; a draft the world can build (a connector) keeps the self-test as its way on."""
    from agentogami.hosts.quality_evidence import self_test_cannot_run
    # The world builds a person's own memory now, so the example is memory's agent-wide notes, which it cannot
    remembering = AgentSpec.model_validate({**SPEC, "profile": "act", "capabilities": {"memory": {"agent_notes": True}}})
    parts = draft_trial.unsupported(remembering)
    assert parts == ["memory"]
    words = draft_trial.unsupported_refusal(parts, remembering)
    assert "run the self-test" not in words
    assert self_test_cannot_run(remembering) in words and "capability memory with agent notes" in words
    personal = AgentSpec.model_validate({**SPEC, "capabilities": {"memory": {}}})
    assert "ask for the build and run the self-test on the sample world" in draft_trial.unsupported_refusal(["memory"], personal)
    assert words.startswith("try_draft refused: this draft uses memory.") and words.endswith("Nothing was run or spent.")
    connected = AgentSpec.model_validate({**SPEC, "tools": {"modules": ["agentogami_conn_shop"]}})
    words = draft_trial.unsupported_refusal(draft_trial.unsupported(connected), connected)
    assert "ask for the build and run the self-test on the sample world" in words
