"""03.14 certifies the registered callback, not a disconnected fake's mode."""
from importlib import import_module, util

import pytest

from agentogami.testing.conformance.composition import assembled, migrate


def _kit():
    assert util.find_spec("agentogami.testing.lost_response") is not None, (
        "missing shipped tool-bound lost-response driver"
    )
    return import_module("agentogami.testing.lost_response")


@pytest.mark.postgres
def test_checked_contributions_rejects_changed_client_root_and_keeps_saved_bindings(pg_schema, tmp_path):
    from agentogami.kernel.compose import composer as module
    kit = _kit()
    tools = import_module("agentogami.testing.reference.writes")
    migrate(pg_schema)
    with assembled(tools.fixture_client(), pg_schema) as composition:
        saved = composition.composer._assembled_surface(composition.spec_ref, engine=composition.engine).module_bindings
        modules = composition.client.spec.tools.modules
        original = module.collect_bindings
        with kit._checked_contributions(composition):
            for root in (None, tmp_path / "foreign-client"):
                with pytest.raises(AssertionError, match="runtime client root changed"):
                    module.collect_bindings(modules, _client_root=root)
            with pytest.raises(AssertionError, match="runtime modules changed"):
                module.collect_bindings((), _client_root=composition.client.root)
            actual = module.collect_bindings(modules, _client_root=composition.client.root)
            assert len(actual) == len(saved)
            assert all(current is checked for current, checked in zip(actual, saved))
        assert module.collect_bindings is original


@pytest.mark.postgres
@pytest.mark.parametrize("effect,kinds,status", [
    ("WRITE_IDEMPOTENT", ("send", "send"), "succeeded"),
    ("WRITE_RECONCILABLE", ("send", "lookup"), "succeeded"),
    ("WRITE_UNSAFE", ("send",), "unknown"),
])
def test_registered_write_fixture_runs_actual_callback(pg_schema, effect, kinds, status):
    kit = _kit()
    tools = import_module("agentogami.testing.reference.writes")
    migrate(pg_schema)
    with assembled(tools.fixture_client(), pg_schema) as composition:
        fixture = next(item for item in composition.composer._assembled_fixtures(composition.spec_ref)[0]
                       if item.spec.effect.name == effect)
        proof = kit.lost_response(composition, pg_schema, fixture)
    assert proof.mode == effect and proof.status == status
    assert proof.calls == kinds and proof.effects == 1
    assert len(proof.attempt_ids) == len(kinds) == len(set(proof.attempt_ids))


@pytest.mark.postgres
@pytest.mark.parametrize("effect,kinds,status,result", [
    ("WRITE_IDEMPOTENT", ("send",), "unknown", "needs_reconciliation"),
    ("WRITE_RECONCILABLE", ("send", "lookup"), "succeeded", "cancelled"),
    ("WRITE_UNSAFE", ("send",), "unknown", "needs_reconciliation"),
])
def test_tool_fixture_cancel_before_recovery_keeps_observation_only(pg_schema, effect, kinds, status, result):
    kit = _kit()
    tools = import_module("agentogami.testing.reference.writes")
    migrate(pg_schema)
    with assembled(tools.fixture_client(), pg_schema) as composition:
        fixture = next(item for item in kit.registered_fixtures(composition) if item.spec.effect.name == effect)
        proof = kit.lost_response(composition, pg_schema, fixture, cancel=True)
    assert proof.status == status and proof.calls == kinds and proof.effects == 1
    # I7/03.13: an unresolved write takes needs_reconciliation even after cancel.
    assert proof.cancelled and proof.result_status == result


@pytest.mark.postgres
@pytest.mark.parametrize("defect,message", [
    ("missing", "missing lost-response fixture"),
    ("duplicate", "duplicate lost-response fixture"),
    ("orphan", "orphan lost-response fixture"),
    ("class", "fixture declaration differs"),
    ("callback", "fixture callback differs"),
    ("disconnected", "invalid lost-response fixture declaration"),
])
def test_write_fixture_registration_refuses_unbound_evidence(pg_schema, monkeypatch, defect, message):
    from dataclasses import replace
    from agentogami.contracts import EffectClass, SpecRejected
    from agentogami.testing.connector_fixtures import LostResponseFixture
    from agentogami.testing.fakes.connector import FakeConnector
    kit = _kit()
    tools = import_module("agentogami.testing.reference.writes")
    binding = tools.idempotent
    [fixture] = binding.fixtures
    fixtures = (fixture,)
    if defect == "missing":
        fixtures = ()
    elif defect == "duplicate":
        fixtures = (fixture, fixture)
    elif defect == "orphan":
        fixtures = (replace(fixture, spec=fixture.spec.model_copy(update={"name": "foreign.write"})),)
    elif defect == "class":
        fixtures = (replace(fixture, spec=fixture.spec.model_copy(update={"effect": EffectClass.WRITE_UNSAFE})),)
    elif defect == "callback":
        async def other(action, context):
            raise AssertionError("unrelated callback must never execute")
        fixtures = (replace(fixture, callback=other),)
    elif defect == "disconnected":
        fixtures = (LostResponseFixture(FakeConnector("WRITE_IDEMPOTENT"), "unrelated", {}),)
    monkeypatch.setattr(tools, "idempotent", binding.model_copy(update={"fixtures": fixtures}))
    migrate(pg_schema)
    destination = FakeConnector("WRITE_IDEMPOTENT")
    composed = []
    # Act validates these declarations before a composition can be certified.
    with pytest.raises(SpecRejected) as refused:
        with tools.bind(destination), assembled(tools.fixture_client(), pg_schema) as composition:
            composed.append(composition)
            kit.registered_fixtures(composition)
    [refusal] = refused.value.report["refusals"]
    assert (refusal["rule"], refusal["where"]) == (
        "act-requirement", "tools.records.write_idempotent.fixtures"), (defect, message)
    assert refusal["message"] == "write tool requires one fixture bound to its exact declaration and callback"
    assert refusal["hint"]
    assert composed == [], "invalid fixture produced a composition eligible for certification"
    assert destination.calls == [] and destination.effects == [], "invalid fixture executed a destination write"


@pytest.mark.postgres
@pytest.mark.parametrize("defect", ["hidden_retry", "wrong_key", "wrong_payload", "no_effect", "wrong_resource", "false_lookup"])
def test_tool_bound_fixture_rejects_dishonest_actual_callback(pg_schema, monkeypatch, defect):
    from dataclasses import replace
    from agentogami.contracts import LookupFound, ToolOutcome
    kit = _kit()
    tools = import_module("agentogami.testing.reference.writes")
    attribute = "reconcilable" if defect == "false_lookup" else "idempotent"
    binding = getattr(tools, attribute)
    [fixture] = binding.fixtures

    async def dishonest(action, context):
        if defect == "no_effect":
            return ToolOutcome.success(receipt={}, model_result="pretended success")
        payload = {} if defect == "wrong_payload" else dict(action.prepared.args)
        key = "unrelated-reference" if defect == "wrong_key" else action.idempotency_key
        try:
            receipt = await tools.DESTINATION.get().send(payload, key=key)
        except TimeoutError:
            if defect != "hidden_retry":
                raise
            receipt = await tools.DESTINATION.get().send(payload, key=key)
        return ToolOutcome.success(receipt=receipt, model_result="saved")

    declaration = binding.spec
    if defect == "wrong_resource":
        declaration = declaration.model_copy(update={"resolve_resource": lambda args, ctx: "foreign:resource"})
    if defect == "false_lookup":
        async def false_lookup(key, ctx):
            return LookupFound(receipt={"not": "destination evidence"})
        declaration = declaration.model_copy(update={"lookup_outcome": false_lookup})
    fixture = replace(fixture, spec=declaration, callback=dishonest)
    monkeypatch.setattr(tools, attribute, binding.model_copy(update={
        "spec": declaration, "fn": dishonest, "fixtures": (fixture,)}))
    migrate(pg_schema)
    with assembled(tools.fixture_client(), pg_schema) as composition:
        with pytest.raises(AssertionError):
            kit.lost_response(composition, pg_schema, fixture)


@pytest.mark.postgres
def test_certified_write_proof_is_required_before_card_publication(pg_schema):
    import inspect
    import json
    from agentogami.testing.conformance.cards import check_write_fixtures, render_cards
    kit = _kit()
    tools = import_module("agentogami.testing.reference.writes")
    assert "evidence" in inspect.signature(check_write_fixtures).parameters, (
        "card publication does not consume tool-bound lost-response evidence"
    )
    migrate(pg_schema)
    with assembled(tools.fixture_client(), pg_schema) as composition:
        with pytest.raises(AssertionError, match="not exercised"):
            check_write_fixtures(composition)
        proofs = tuple(kit.lost_response(composition, pg_schema, fixture, cancel=cancel)
                       for fixture in kit.registered_fixtures(composition) for cancel in (False, True))
        check_write_fixtures(composition, evidence=proofs)
        document = json.loads(render_cards(composition, (), write_evidence=proofs))
        assert all(card["fixtures"] == ["F3", "F3-after-cancel"] for card in document["cards"])
        assert all(card["body_executed"] is True for card in document["cards"])
        with pytest.raises(AssertionError, match="not exercised"):
            check_write_fixtures(composition, evidence=proofs[:-1])
        from dataclasses import replace
        with pytest.raises(AssertionError, match="not minted by the tool-bound checker"):
            check_write_fixtures(composition, evidence=(*proofs[:-1], replace(proofs[-1], cancelled=False)))
    with assembled(tools.fixture_client(), pg_schema) as other:
        with pytest.raises(AssertionError, match="another assembly"):
            check_write_fixtures(other, evidence=proofs)


@pytest.mark.postgres
def test_capability_write_fixtures_retain_both_contribution_paths(pg_schema, monkeypatch):
    from dataclasses import replace
    from agentogami.contracts import AgentSpec
    from agentogami.testing.conformance import composition as composition_module
    kit = _kit()
    tools = import_module("agentogami.testing.reference.writes")
    client = tools.fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = []
    raw["capabilities"] = {"reference-writes": {}}
    client = replace(client, spec=AgentSpec.model_validate(raw))
    monkeypatch.setattr(composition_module, "CATALOG", {
        "reference-writes": "agentogami.testing.reference.write_capability:descriptor"})
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        fixtures = kit.registered_fixtures(composition)
        assert len(fixtures) == 3 and set(composition.capability_of.values()) == {"reference-writes"}
        for fixture in fixtures:
            assert kit.lost_response(composition, pg_schema, fixture).effects == 1


@pytest.mark.postgres
def test_write_card_gate_rejects_manually_fabricated_certification(pg_schema):
    from agentogami.testing.conformance.cards import check_write_fixtures
    kit = _kit()
    tools = import_module("agentogami.testing.reference.writes")
    migrate(pg_schema)
    with assembled(tools.fixture_client(), pg_schema) as composition:
        fabricated = tuple(kit.ToolLostResponseEvidence(
            fixture.spec.effect.name, "succeeded", ("send",), 1, ("fabricated-attempt",),
            "fabricated-run", "completed", cancel, composition, fixture)
            for fixture in kit.registered_fixtures(composition) for cancel in (False, True))
        with pytest.raises(AssertionError, match="not minted by the tool-bound checker"):
            check_write_fixtures(composition, evidence=fabricated)


@pytest.mark.postgres
@pytest.mark.parametrize("seam", ["callback", "lookup", "resource", "bind"])
def test_certification_executes_original_checked_binding_after_replacement(pg_schema, monkeypatch, seam):
    """A later honest module must not certify an earlier dishonest executable."""
    from dataclasses import replace
    from contextlib import contextmanager
    kit = _kit()
    tools = import_module("agentogami.testing.reference.writes")
    attribute = "reconcilable" if seam == "lookup" else "idempotent"
    original = getattr(tools, attribute)
    [fixture] = original.fixtures
    called = []

    def refused():
        called.append(seam)
        raise AssertionError("original checked executable refuses")

    async def callback(action, context):
        refused()

    async def lookup(key, context):
        refused()

    def resource(args, context):
        refused()

    @contextmanager
    def bind(destination):
        refused()
        yield

    declaration = original.spec
    if seam == "lookup":
        declaration = declaration.model_copy(update={"lookup_outcome": lookup})
    elif seam == "resource":
        declaration = declaration.model_copy(update={"resolve_resource": resource})
    fixture = replace(fixture, spec=declaration,
                      callback=callback if seam == "callback" else fixture.callback,
                      bind=bind if seam == "bind" else fixture.bind)
    checked = original.model_copy(update={"spec": declaration, "fn": fixture.callback, "fixtures": (fixture,)})
    monkeypatch.setattr(tools, attribute, checked)
    migrate(pg_schema)
    with assembled(tools.fixture_client(), pg_schema) as composition:
        monkeypatch.setattr(tools, attribute, original)
        # Actual runtime may record a callback failure rather than propagate it;
        # either way no proof may be minted and the checked seam must run.
        with pytest.raises((AssertionError, ValueError)):
            kit.lost_response(composition, pg_schema, fixture)
        assert called, "certification skipped the original checked executable"


@pytest.mark.postgres
def test_certification_preserves_fresh_capability_closures_from_checked_build(pg_schema, monkeypatch):
    from dataclasses import replace
    from agentogami.contracts import AgentSpec, CapabilityParts
    from agentogami.testing.conformance import composition as composition_module
    from agentogami.testing.reference.write_capability import descriptor
    kit = _kit()
    tools = import_module("agentogami.testing.reference.writes")
    client = tools.fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = []
    raw["capabilities"] = {"reference-writes": {}}
    client = replace(client, spec=AgentSpec.model_validate(raw))
    built, invoked = [], []

    def build(ctx):
        build_id = len(built)
        binding = tools.idempotent

        async def fresh(action, context):
            invoked.append(build_id)
            return await binding.fn(action, context)

        [fixture] = binding.fixtures
        built.append(fresh)
        return CapabilityParts(tools=(binding.model_copy(update={
            "fn": fresh, "fixtures": (replace(fixture, callback=fresh),)}),))

    monkeypatch.setattr(descriptor, "build", build)
    monkeypatch.setattr(composition_module, "CATALOG", {
        "reference-writes": "agentogami.testing.reference.write_capability:descriptor"})
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        [fixture] = kit.registered_fixtures(composition)
        # Prove a legitimate later build would produce a distinct callback.
        alternative = descriptor.build(None)
        assert alternative.tools[0].fn is not fixture.callback
        proof = kit.lost_response(composition, pg_schema, fixture)
        assert proof.effects == 1 and proof.calls == ("send", "send")
        assert kit.checked_evidence(proof) and proof._fixture is fixture
        assert invoked == [0, 0], "runtime exercised a replacement capability closure"


@pytest.mark.postgres
def test_same_spec_reassembly_preserves_each_engines_checked_surface(pg_schema, monkeypatch):
    from dataclasses import replace
    from agentogami.contracts import AgentSpec, CapabilityParts, SpecRejected
    from agentogami.testing.conformance import composition as composition_module
    from agentogami.testing.conformance.cards import render_cards
    from agentogami.testing.db import run_async
    from agentogami.testing.reference.write_capability import descriptor
    kit = _kit()
    tools = import_module("agentogami.testing.reference.writes")
    built, invoked = [], []

    def build(ctx):
        build_id = len(built)
        original = tools.idempotent

        async def original_callback(action, context):
            invoked.append(build_id)
            return await original.fn(action, context)

        def fresh_resource(args, context):
            return "records:record:" + args.record_id

        declaration = original.spec.model_copy(update={"resolve_resource": fresh_resource})
        fixture = replace(original.fixtures[0], spec=declaration, callback=original_callback)
        binding = original.model_copy(update={"spec": declaration, "fn": original_callback, "fixtures": (fixture,)})
        built.append(binding)
        return CapabilityParts(tools=(binding,))

    monkeypatch.setattr(descriptor, "build", build)
    monkeypatch.setattr(composition_module, "CATALOG", {
        "reference-writes": "agentogami.testing.reference.write_capability:descriptor"})
    client = tools.fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw.update(tools={"modules": []}, capabilities={"reference-writes": {}})
    client = replace(client, spec=AgentSpec.model_validate(raw))
    migrate(pg_schema)
    with assembled(client, pg_schema) as first:
        [fixture_a] = kit.registered_fixtures(first)
        later = run_async(first.composer.assemble(first.spec_ref))
        declarations, owners = first.composer._assembled_tools(first.spec_ref)
        second = replace(first, agent=later, bindings=declarations, capability_of=owners)
        [fixture_b] = kit.registered_fixtures(second)
        assert fixture_a is built[0].fixtures[0] and fixture_b is built[1].fixtures[0]
        assert first.bindings != second.bindings
        # The real report path builds a third legitimate surface. Neither
        # retained engine may silently inherit its fresh callbacks/resources.
        run_async(first.composer.composition_report(first.spec_ref))
        first.composer.check(first.engine)
        first.composer.check(second.engine)
        assert kit.registered_fixtures(first) == (fixture_a,)
        assert kit.registered_fixtures(second) == (fixture_b,)
        assert render_cards(first, ()) == render_cards(second, ())
        for context, fixture, build_id in ((first, fixture_a, 0), (second, fixture_b, 1)):
            proof = kit.lost_response(context, pg_schema, fixture)
            assert kit.checked_evidence(proof) and proof._fixture is fixture
            assert proof.effects == 1 and proof.calls == ("send", "send")
            assert invoked[-2:] == [build_id, build_id]
        assert len(built) == 3 and invoked == [0, 0, 1, 1]
        for bindings in ((), (first.bindings[0].model_copy(update={"version": "changed"}),)):
            altered = replace(first, bindings=bindings)
            with pytest.raises(AssertionError, match="omitted checked tool authority"):
                kit.registered_fixtures(altered)
            with pytest.raises(AssertionError, match="orphan card ownership" if not bindings else "incomplete card tool authority"):
                render_cards(altered, ())
        foreign = replace(first, spec_ref=first.spec_ref.model_copy(update={"name": "foreign"}))
        with pytest.raises(SpecRejected, match="unavailable or mismatched"):
            kit.registered_fixtures(foreign)
        # Mutating A's original registry must still refuse even while the
        # latest spec-hash surface belongs to a different, healthy engine.
        registry = first.composer._entry(first.engine).kernel.registry
        registry.register(first.bindings[0].model_copy(update={"name": "foreign.write"}), tools.idempotent.fn)
        with pytest.raises(SpecRejected, match="unavailable or mismatched"):
            kit.registered_fixtures(first)
        assert kit.registered_fixtures(second) == (fixture_b,)


@pytest.mark.postgres
def test_certification_keeps_checked_write_contributions_with_pinned_skill(pg_schema, tmp_path, monkeypatch):
    from dataclasses import replace
    from agentogami.contracts import AgentSpec, CapabilityParts
    from agentogami.kernel.compose.skill_pins import skill_tree_pin
    from agentogami.testing.conformance import composition as composition_module
    from agentogami.testing.reference.write_capability import descriptor

    kit = _kit()
    tools = import_module("agentogami.testing.reference.writes")
    client = tools.fixture_client()
    guide = tmp_path / "guide"
    guide.mkdir()
    (guide / "SKILL.md").write_bytes(b"---\nname: guide\ndescription: A pinned guide\n---\nOrdinary procedure.\n")
    raw = client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = []
    raw["capabilities"] = {"reference-writes": {}}
    raw["skills"] = [{"path": "guide", "hash": skill_tree_pin(guide), "listed": True}]
    client = replace(client, root=tmp_path, spec=AgentSpec.model_validate(raw))
    built, invoked = [], []

    def build(ctx):
        build_id = len(built)
        binding = tools.idempotent

        async def original(action, context):
            invoked.append(build_id)
            return await binding.fn(action, context)

        [fixture] = binding.fixtures
        built.append(original)
        return CapabilityParts(tools=(binding.model_copy(update={
            "fn": original, "fixtures": (replace(fixture, callback=original),)}),))

    monkeypatch.setattr(descriptor, "build", build)
    monkeypatch.setattr(composition_module, "CATALOG", {
        "reference-writes": "agentogami.testing.reference.write_capability:descriptor"})
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        assert "invoke_skill" in {declaration.name for declaration in composition.bindings}
        [fixture] = kit.registered_fixtures(composition)
        alternative = descriptor.build(None)
        assert alternative.tools[0].fn is not fixture.callback
        proof = kit.lost_response(composition, pg_schema, fixture)
        assert proof.effects == 1 and proof.calls == ("send", "send")
        assert kit.checked_evidence(proof) and proof._fixture is fixture
        assert invoked == [0, 0], "mixed composition replaced the original checked write callback"
