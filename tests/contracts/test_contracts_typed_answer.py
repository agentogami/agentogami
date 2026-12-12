"""A typed answer in the agent file (`AgentSpec.output`, `OutputSpec`): what the schema may not be, refused at load, and an
agent without `output` that keeps its bytes and its hash. No database, no model."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError
from test_contracts_agentspec import design_example

import agentogami.contracts as c
from agentogami.kernel.compose.load import spec_hash

# The design example's hash before `output` existed (computed on the tree before this field): an agent without `output`
# keeps it byte for byte, so every pin and snapshot of an existing agent stays valid.
DESIGN_EXAMPLE_HASH = "0ba84dbd166c4df8f43341e97afe6f42e2d91a6c0ef1697b70a7b28c5b8eaf9d"

INVOICE: dict[str, Any] = {
    "type": "object",
    "required": ["number", "total", "lines"],
    "properties": {
        "number": {"type": "string"},
        "total": {"type": "number"},
        "issued": {"type": "string", "format": "date"},
        "lines": {"type": "array", "items": {"$ref": "#/$defs/line"}},
    },
    "$defs": {"line": {"type": "object", "required": ["amount"], "properties": {"amount": {"type": "number"}}}},
    "additionalProperties": False,
}


def typed(schema: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {**design_example(), "output": {"schema": schema, **more}}


def refused(raw: dict[str, Any]) -> str:
    with pytest.raises(ValidationError) as caught:
        c.AgentSpec.model_validate(raw)
    return str(caught.value)


def test_an_agent_without_output_keeps_its_bytes_and_its_hash() -> None:
    older = c.AgentSpec.model_validate(design_example())
    assert older.output is None and "output" not in older.model_dump(mode="json")
    assert spec_hash(older) == DESIGN_EXAMPLE_HASH
    assert spec_hash(c.AgentSpec.model_validate({**design_example(), "output": None})) == DESIGN_EXAMPLE_HASH


def test_an_invoice_schema_with_a_local_reference_loads_and_dumps_under_its_own_key() -> None:
    spec = c.AgentSpec.model_validate(typed(INVOICE))
    assert spec.output is not None and spec.output.always is False
    dumped = spec.model_dump(mode="json")["output"]
    assert dumped == {"schema": INVOICE, "always": False}
    assert c.AgentSpec.model_validate(spec.model_dump(mode="json")) == spec, "the dump loads back"
    assert spec_hash(spec) != DESIGN_EXAMPLE_HASH
    assert c.AgentSpec.model_validate(typed(INVOICE, always=True)).output.always is True


@pytest.mark.parametrize("schema, why", [
    pytest.param({**INVOICE, "properties": {"a": {"$ref": "https://evil.example/schema.json"}}},
                 "a reference points inside this schema", id="remote-ref"),
    pytest.param({**INVOICE, "properties": {"a": {"$ref": "other.json#/x"}}}, "a reference points inside", id="relative-ref"),
    pytest.param({**INVOICE, "properties": {"a": {"$ref": "#/$defs/missing"}}}, "a reference points inside", id="dangling-ref"),
    pytest.param({**INVOICE, "$id": "urn:invoice"}, "names no other", id="id"),
    pytest.param({**INVOICE, "$defs": {"line": {"$id": "urn:x", "type": "object"}}}, "names no other", id="nested-id"),
    pytest.param({**INVOICE, "$schema": "urn:draft"}, "names no other", id="schema-keyword"),
    pytest.param({"type": "array", "items": {"type": "number"}}, "type: object", id="root-not-an-object"),
    pytest.param({"properties": {"a": {"type": "string"}}}, "type: object", id="root-without-type"),
])
def test_a_schema_that_names_another_document_or_is_not_an_object_is_refused_at_load(schema: dict, why: str) -> None:
    assert why in refused(typed(schema))


def test_a_schema_too_deep_is_refused_at_load() -> None:
    node: dict[str, Any] = {"type": "string"}
    for _ in range(c.ANSWER_SCHEMA_MAX_DEPTH):
        node = {"type": "object", "properties": {"a": node}}
    assert f"nested deeper than {c.ANSWER_SCHEMA_MAX_DEPTH}" in refused(typed(node))
    shallow: dict[str, Any] = {"type": "string"}
    for _ in range(c.ANSWER_SCHEMA_MAX_DEPTH // 2 - 1):
        shallow = {"type": "object", "properties": {"a": shallow}}
    assert c.AgentSpec.model_validate(typed(shallow)).output is not None, "within the limit loads"


def test_a_schema_too_large_is_refused_at_load() -> None:
    wide = {"type": "object", "properties": {f"field_{n}": {"type": "string", "description": "x" * 100} for n in range(400)}}
    assert f"longer than {c.ANSWER_SCHEMA_MAX_CHARS}" in refused(typed(wide))


@pytest.mark.parametrize("leak", [
    pytest.param({"description": "sk-ant-api03-" + "A" * 40}, id="secret-in-a-description"),
    pytest.param({"default": "ghp_" + "a" * 36}, id="secret-as-a-default"),
    pytest.param({"enum": ["postgresql://user:hunter2@db.internal:5432/app"]}, id="connection-string-in-an-enum"),
    pytest.param({"description": "see https://internal.example/fields"}, id="url-in-a-description"),
])
def test_a_schema_with_a_secret_shaped_value_is_refused_by_the_leak_checks(leak: dict) -> None:
    schema = {**INVOICE, "properties": {**INVOICE["properties"], "note": {"type": "string", **leak}}}
    text = refused(typed(schema))
    assert "output.schema.properties.note" in text and "deploy/<env>.yaml" in text
    for value in leak.values():
        assert str(value) not in text, "a refusal never repeats the value"


def test_only_the_schemas_own_dollar_keywords_pass_the_key_check_and_only_inside_the_schema() -> None:
    """The key check reads a `$word` key as an environment reference: inside an answer schema `$ref` and `$defs` are the
    schema's own words, any other `$` key is still refused; outside it, `$ref` is still refused."""
    assert "reads the environment" in refused(typed({**INVOICE, "$anchor": "x"}))
    assert "reads the environment" in refused(typed({**INVOICE, "properties": {"$HOME": {"type": "string"}}}))
    outside = {**design_example(), "capabilities": {"memory": {"$ref": "#/a"}}}
    assert "reads the environment" in refused(outside)


def test_output_is_a_closed_record_with_a_strict_flag() -> None:
    for wrong in ({"schema": INVOICE, "always": "yes"}, {"schema": INVOICE, "strict": True}, {"always": True}):
        with pytest.raises(ValidationError):
            c.AgentSpec.model_validate({**design_example(), "output": wrong})


def test_the_assembled_agent_carries_the_output() -> None:
    spec = c.AgentSpec.model_validate(typed(INVOICE))
    fields = c.AssembledAgent.model_fields
    assert fields["output"].default is None
    assert c.OutputSpec.model_validate(spec.output.model_dump(mode="json")) == spec.output
