"""T04.05: generated views stay honest about static metadata and tested parts."""

from __future__ import annotations

import json
import sys
import warnings
from dataclasses import replace
from pathlib import Path, PurePosixPath

import pytest
from pydantic import BaseModel, ConfigDict, Field, SecretStr, create_model

from agentogami.contracts import AgentSpec
from agentogami.hosts import check
from agentogami.hosts.cli import main
from agentogami.hosts.client import load_client
from agentogami.testing.fakes.capability import FakeDescriptor
from agentogami.testing.reference.harness import CLIENT_ROOT


def test_check_json_lists_catalog(tmp_path, monkeypatch, capsys):
    """R2: check lists disabled IDs without importing them or building enabled ones."""
    from agentogami.testing.fakes import capability_alpha
    descriptor = FakeDescriptor("fake-alpha", provides=frozenset({"z", "a"}))
    monkeypatch.setattr(capability_alpha, "descriptor", descriptor)
    monkeypatch.setattr(descriptor, "build", lambda ctx: pytest.fail("static catalog called build"))
    catalog = {"disabled": "agentogami.testing.fakes.capability_explosive:descriptor",
               "fake-alpha": "agentogami.testing.fakes.capability_alpha:descriptor"}
    monkeypatch.setattr(check, "CATALOG", catalog)
    client = load_client(CLIENT_ROOT, "dev")
    spec = client.spec.model_copy(update={"capabilities": {"fake-alpha": {}}})
    report = check.check_agent(spec, client.deploy)
    view = json.loads(check.render_json(report))
    assert "catalog" in view, "check JSON has no descriptor catalog"
    assert view["catalog"] == [
        {"id": "disabled", "status": "disabled", "version": None, "provides": [], "requires": [],
         "config_schema": None},
        {"id": "fake-alpha", "status": "checked", "version": "1.0.0", "provides": ["a", "z"],
         "requires": [], "config_schema": {"additionalProperties": False, "properties": {},
                                            "title": "FakeConfig", "type": "object"}},
    ]
    assert "agentogami.testing.fakes.capability_explosive" not in sys.modules
    # The real CLI prints the identical shared view, while its own reference validation stays separate.
    root = tmp_path / "client"
    root.mkdir()
    (root / "deploy").mkdir()
    (root / "agent.yaml").write_text(json.dumps(spec.model_dump(mode="json")), encoding="utf-8")
    (root / "deploy" / "dev.yaml").write_text(json.dumps(client.deploy.model_dump(mode="json")), encoding="utf-8")
    monkeypatch.chdir(root)
    main(["check", "--json"])
    assert json.loads(capsys.readouterr().out)["catalog"] == view["catalog"]


@pytest.fixture
def card_composition(pg_schema, monkeypatch):
    from agentogami.contracts import CapabilityParts
    from agentogami.testing.conformance import composition
    from agentogami.testing.fakes.capability_catalog import CATALOG
    from agentogami.testing.fakes.capability_conformance import read_alpha
    from agentogami.testing.reference.act import act_client
    from agentogami.testing.reference.writes import idempotent

    # Contribute the reviewed declaration, callback and actual F3 fixture intact.
    # The synthetic approval probe remains a READ; it cannot certify a write.
    build = read_alpha.build
    monkeypatch.setattr(read_alpha, "build", lambda ctx: CapabilityParts(tools=(*build(ctx).tools, idempotent)))
    composition.migrate(pg_schema)
    client = act_client(load_client(CLIENT_ROOT, "dev"))
    raw = client.spec.model_dump(mode="json")
    raw.update(tools={"modules": []}, capabilities={"conformance-read-alpha": {}})
    raw["policy"]["approvals"]["records.write_idempotent"] = {"reviewers": {"role": "supervisor", "not_requester": True}}
    monkeypatch.setattr(composition, "CATALOG", CATALOG)
    monkeypatch.setattr(check, "CATALOG", CATALOG)
    with composition.assembled(replace(client, spec=AgentSpec.model_validate(raw)), pg_schema) as made:
        yield made


def test_card_generated_for_every_tool_and_server(card_composition):
    import agentogami.testing.conformance as kit
    assert callable(getattr(kit, "render_cards", None)), "no generated card renderer on the shipped test path"
    document = json.loads(kit.render_cards(card_composition, ()))
    cards = document["cards"]
    assert {card["name"] for card in cards if card["kind"] == "tool"} == {
        "read_alpha.external", "read_alpha.large", "read_alpha.restricted", "read_alpha.write",
        "records.write_idempotent",
    }
    assert all(card["capability"] == "conformance-read-alpha" for card in cards)
    write = next(card for card in cards if card["name"] == "records.write_idempotent")
    assert write["capability"] == "conformance-read-alpha" and write["effect"] == "write_idempotent"
    assert write["approval"] == "always" and write["declares_resource_key"]
    assert write["conformance"] == [] and "not exercised" in " ".join(write["unverified"])
    assert document["release"] and document["tested_date"]
    # There is no built MCP descriptor in stage 2: declarations are still cards, never certified tools.
    from agentogami.contracts import McpServerSpec
    client = card_composition.client
    server = McpServerSpec.model_validate({"allow": {}})
    spec = client.spec.model_copy(update={"mcp": {"crm": server}})
    made = replace(card_composition, client=replace(client, spec=spec))
    declared = json.loads(kit.render_cards(made, ()))
    [card] = [card for card in declared["cards"] if card["kind"] == "mcp_server"]
    assert card["name"] == "crm" and card["conformance"] == [] and card["unverified"]
    reversed_bindings = replace(made, bindings=tuple(reversed(made.bindings)))
    assert kit.render_cards(reversed_bindings, ()) == kit.render_cards(made, ())


def test_brain_current_build_uses_the_checked_catalog(monkeypatch):
    from brain import kernel_facts
    from agentogami.testing.fakes import capability_alpha
    descriptor = FakeDescriptor("fake-alpha")
    monkeypatch.setattr(capability_alpha, "descriptor", descriptor)
    monkeypatch.setattr(check, "CATALOG", {"fake-alpha": "agentogami.testing.fakes.capability_alpha:descriptor"})
    client = load_client(CLIENT_ROOT, "dev")
    report = check.check_agent(client.spec.model_copy(update={"capabilities": {"fake-alpha": {}}}), client.deploy)
    monkeypatch.setattr(kernel_facts, "OPTIONAL_CARDS", ())
    monkeypatch.setattr(kernel_facts, "check_draft", lambda draft: report)
    actual = kernel_facts.current_build()
    assert actual.get("catalog") == json.loads(check.render_json(report))["catalog"], "brain omits shared catalog facts"


@pytest.mark.parametrize("secret_default", [False, True])
def test_catalog_schema_omits_client_defaults_and_secret_holders(monkeypatch, secret_default):
    from agentogami.testing.fakes import capability_alpha

    class PublicConfig(BaseModel):
        label: str = Field(default="private-default-0405", examples=["private-example-0405"])
        mapping: dict = {PurePosixPath("data/safe"): "private-default-0405"}

    class RefusedConfig(BaseModel):
        label: SecretStr = SecretStr("private-secret-holder-0405")

    descriptor = FakeDescriptor("fake-alpha")
    descriptor.config_model = RefusedConfig if secret_default else PublicConfig
    monkeypatch.setattr(capability_alpha, "descriptor", descriptor)
    monkeypatch.setattr(check, "CATALOG", {"fake-alpha": "agentogami.testing.fakes.capability_alpha:descriptor"})
    client = load_client(CLIENT_ROOT, "dev")
    raw = {} if secret_default else {"label": "private-client-value-0405"}
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        report = check.check_agent(client.spec.model_copy(update={"capabilities": {"fake-alpha": raw}}), client.deploy)
    assert not captured, "schema warnings disclosed a config default"
    text = check.render_json(report)
    assert "private-" not in text
    if secret_default:
        assert not report.ok and report.catalog[0].config_schema is None
    else:
        assert report.ok and report.catalog[0].config_schema["properties"]["label"]["type"] == "string"


def test_catalog_preserves_schema_property_and_definition_names(monkeypatch):
    from agentogami.testing.fakes import capability_alpha

    nested = create_model("description", __config__=ConfigDict(extra="forbid"), default=(str, ...))
    config = create_model("NamedConfig", __config__=ConfigDict(extra="forbid"),
                          description=(str, ...), default=(str, ...), examples=(nested, ...),
                          example=(str, Field(default="private-schema-default", description="private-annotation")))
    descriptor = FakeDescriptor("fake-alpha")
    descriptor.config_model = config
    monkeypatch.setattr(capability_alpha, "descriptor", descriptor)
    monkeypatch.setattr(check, "CATALOG", {"fake-alpha": "agentogami.testing.fakes.capability_alpha:descriptor"})
    client = load_client(CLIENT_ROOT, "dev")
    spec = client.spec.model_copy(update={"capabilities": {
        "fake-alpha": {"description": "label", "default": "value", "examples": {"default": "nested"}}}})
    report = check.check_agent(spec, client.deploy)
    assert report.ok
    schema = json.loads(check.render_json(report))["catalog"][0]["config_schema"]
    assert set(schema["properties"]) == {"description", "default", "examples", "example"}, (
        "public schema removed legitimate field names")
    assert schema["required"] == ["description", "default", "examples"]
    assert schema["properties"]["examples"] == {"$ref": "#/$defs/description"}
    assert schema["$defs"]["description"]["properties"]["default"]["type"] == "string"
    assert schema["$defs"]["description"]["required"] == ["default"]
    assert schema["additionalProperties"] is False
    assert "private-" not in json.dumps(schema)


def test_card_hash_covers_the_full_checked_input_schema(card_composition, monkeypatch):
    import hashlib
    from agentogami.contracts import ApprovalNever, CapabilityParts, EffectClass, ToolBinding, ToolOutcome, ToolSpec
    from agentogami.testing.conformance import render_cards
    from agentogami.testing.conformance.composition import assembled
    from agentogami.testing.fakes.capability_conformance import read_alpha

    class CardInput(BaseModel):
        text: str = Field(default="private-default", description="checked field description")

    async def body(action, ctx):
        return ToolOutcome.success(receipt=None, model_result="offline")

    tool = ToolSpec(name="alpha.hash", version="1", input_model=CardInput, effect=EffectClass.READ,
                    scopes=frozenset(), approval=ApprovalNever())
    monkeypatch.setattr(read_alpha, "build", lambda ctx: CapabilityParts(tools=(ToolBinding(spec=tool, fn=body),)))
    # Build the actual declaration; neither renderer nor expected hash calls a body.
    from agentogami.testing.db import isolated_schema
    from agentogami.testing.conformance.composition import migrate
    from agentogami.testing.db import read_test_database_url
    with isolated_schema(read_test_database_url()) as schema:
        migrate(schema)
        with assembled(card_composition.client, schema) as made:
            [card] = [item for item in json.loads(render_cards(made, ()))["cards"] if item["name"] == "alpha.hash"]
    expected = {"properties": {"text": {"default": "private-default", "description": "checked field description",
                                        "title": "Text", "type": "string"}}, "title": "CardInput", "type": "object"}
    digest = hashlib.sha256(json.dumps(expected, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert card["schema_hash"] == "sha256:" + digest, "card hash omitted checked defaults/descriptions"
    assert "private-default" not in json.dumps(card)


def test_cards_use_native_and_toolset_assembly_authority(pg_schema, monkeypatch):
    # The legacy-adapter leg (a `check_spec` from the legacy module, capability None) retired in 05.74 with the adapter:
    # the native leg below (`lookup_order`, capability None) is the same assertion for every module tool.
    from pydantic_ai.toolsets import FunctionToolset
    from agentogami.contracts import ApprovalNever, CapabilityParts, EffectClass, ToolModulesSpec, ToolSpec, ToolsetBinding
    from agentogami.testing.conformance import composition, render_cards
    from agentogami.testing.fakes.capability_conformance import alpha
    from agentogami.testing.fakes.capability_catalog import CATALOG

    class NoCardArgs(BaseModel):
        pass

    async def card_lookup():
        pytest.fail("rendering called a toolset body")

    declaration = ToolSpec(name="card_lookup", version="7", input_model=NoCardArgs, effect=EffectClass.READ,
                           scopes=frozenset(), approval=ApprovalNever())
    parts = CapabilityParts(toolsets=(ToolsetBinding(toolset=FunctionToolset([card_lookup]), specs=(declaration,)),))
    monkeypatch.setattr(alpha, "build", lambda ctx: parts)
    monkeypatch.setattr(composition, "CATALOG", CATALOG)
    composition.migrate(pg_schema)
    client = load_client(CLIENT_ROOT, "dev")
    spec = client.spec.model_copy(update={"name": "card-mixed", "capabilities": {"conformance-alpha": {}},
        "tools": ToolModulesSpec(modules=("agentogami.testing.reference.client.orders",))})
    with composition.assembled(replace(client, spec=spec), pg_schema) as made:
        cards = {item["name"]: item for item in json.loads(render_cards(made, ()))["cards"]}
        assert set(cards) == {item.name for item in made.bindings}
        assert cards["lookup_order"]["capability"] is None  # native
        assert cards["card_lookup"]["capability"] == "conformance-alpha"  # contributed toolset
        assert cards["card_lookup"]["version"] == "7"


def test_card_assembly_and_render_keep_input_defaults_out_of_warnings(pg_schema, monkeypatch, capsys):
    from agentogami.contracts import ApprovalNever, CapabilityParts, EffectClass, ToolBinding, ToolSpec
    from agentogami.testing.conformance import composition, render_cards
    from agentogami.testing.fakes.capability_catalog import CATALOG
    from agentogami.testing.fakes.capability_conformance import alpha

    class PrivateCardInput(BaseModel):
        mapping: dict = {PurePosixPath("data/safe"): "private-card-default-review-0405"}

    async def body(action, ctx):
        pytest.fail("card generation invoked a body")

    tool = ToolSpec(name="alpha.private", version="1", input_model=PrivateCardInput, effect=EffectClass.READ,
                    scopes=frozenset(), approval=ApprovalNever())
    monkeypatch.setattr(alpha, "build", lambda ctx: CapabilityParts(tools=(ToolBinding(spec=tool, fn=body),)))
    monkeypatch.setattr(composition, "CATALOG", CATALOG)
    composition.migrate(pg_schema)
    client = load_client(CLIENT_ROOT, "dev")
    raw = client.spec.model_dump()
    raw.update(tools={"modules": []}, capabilities={"conformance-alpha": {}})
    spec = AgentSpec.model_validate(raw)
    # Both the SDK assembly and card authority checks regenerate this input schema.
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        with composition.assembled(replace(client, spec=spec), pg_schema) as made:
            rendered = render_cards(made, ())
    output = capsys.readouterr()
    assert not captured, "card schema warnings disclosed a private input default"
    assert "private-card-default-review-0405" not in rendered + output.out + output.err
    assert json.loads(rendered)["cards"][0]["schema_hash"].startswith("sha256:")
    # Suppression is scoped, so unrelated schema callers still see the warning.
    with pytest.warns(UserWarning, match="private-card-default-review-0405"):
        PrivateCardInput.model_json_schema()


def test_cards_attribute_shared_proof_and_actual_body_execution_separately(pg_schema, monkeypatch):
    from agentogami.testing.conformance import composition, render_cards
    from agentogami.testing.conformance.capabilities import check_capability_conformance
    from agentogami.testing.fakes.capability_catalog import CATALOG

    monkeypatch.setattr(composition, "CATALOG", CATALOG)
    composition.migrate(pg_schema)
    client = load_client(CLIENT_ROOT, "dev")
    raw = client.spec.model_dump()
    raw.update(profile="act", tools={"modules": []}, capabilities={"conformance-read-alpha": {}})
    with composition.assembled(replace(client, spec=AgentSpec.model_validate(raw)), pg_schema) as made:
        evidence = check_capability_conformance(made, pg_schema, "conformance-read-alpha")
        document = json.loads(render_cards(made, (evidence,)))
    assert evidence.body_tools == ("read_alpha.external", "read_alpha.large", "read_artifact")
    cards = {card["name"]: card for card in document["cards"]}
    assert all(card["conformance"] == [] for card in cards.values()), (
        "shared capability checks were claimed as per-tool proof")
    assert document["capability_conformance"] == [{
        "capability": "conformance-read-alpha", "scope": "capability",
        "checks": ["census", "grants nothing", "untrusted content", "control isolation", "spill"],
        "body_tools": ["read_alpha.external", "read_alpha.large", "read_artifact"],
    }]
    for name in ("read_alpha.external", "read_alpha.large"):
        assert cards[name]["body_executed"] is True
    for name in ("read_alpha.restricted", "read_alpha.write"):
        assert cards[name]["body_executed"] is False
        assert "tool body not executed in this run" in cards[name]["unverified"]
    assert all("tool conformance legs are not independently certified by this card" in card["unverified"]
               for card in cards.values())
