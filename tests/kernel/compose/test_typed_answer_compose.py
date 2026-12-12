"""Compose and a typed answer (`AgentSpec.output`): the `typed-answer` rule of `validate` (compose/validation.py). No
database, no network, no model."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from compose_harness import AGENT_YAML, DEV_YAML, tools_on_path

from agentogami.contracts import AgentSpec
from agentogami.hosts.requirements import act_requirements
from agentogami.kernel.compose import DeploySpec, validate

SCHEMA = {"type": "object", "required": ["total"], "properties": {"total": {"type": "number"}}}

REPLY_MODULE = '''
from pydantic import BaseModel
from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(name="probe.letter", version="1", input_model=NoArgs, effect=EffectClass.READ,
               scopes=frozenset({"probe.read"}), approval=NEVER, reply=True))
async def letter(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    """A finished letter the model may place in its reply."""
    return ToolOutcome.success(receipt=None, model_result="Dear client, ...")
'''


def raw_spec(**more: Any) -> dict[str, Any]:
    raw = yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8"))
    raw.update(name="typed-probe", tools={"modules": ["compose_probe_tools"]})
    raw.update(more)
    return raw  # type: ignore[no-any-return]


def refusals(raw: dict[str, Any]) -> list[tuple[str, str, str]]:
    deploy = DeploySpec.model_validate(yaml.safe_load(DEV_YAML.read_text(encoding="utf-8")))
    report = validate(AgentSpec.model_validate(raw), deploy, act_requirements=act_requirements())
    return [(item.rule, item.where, item.message) for item in report.refusals if item.rule == "typed-answer"]


def test_a_typed_answer_with_a_valid_schema_passes() -> None:
    assert refusals(raw_spec(output={"schema": SCHEMA})) == []
    assert refusals(raw_spec()) == [], "an agent without output is not read by the rule"


def test_a_schema_that_breaks_the_json_schema_meta_schema_is_refused_without_its_values() -> None:
    bad = {"type": "object", "properties": {"total": {"type": "PRIVATE-TYPE-NAME"}, "n": {"minimum": "PRIVATE-MIN"}}}
    found = refusals(raw_spec(output={"schema": bad}))
    assert [where for _, where, _ in found] == ["output.schema", "output.schema"]
    messages = " ".join(message for _, _, message in found)
    assert "schema.properties.total.type" in messages and "schema.properties.n.minimum" in messages
    assert "PRIVATE" not in messages, "a refusal names where and which rule, never the value"


def test_a_typed_answer_with_answer_signals_is_refused() -> None:
    found = refusals(raw_spec(output={"schema": SCHEMA}, answer_signals=True))
    assert [(rule, where) for rule, where, _ in found] == [("typed-answer", "output")]
    assert refusals(raw_spec(answer_signals=True)) == [], "the signal line alone is not this rule's"


def test_a_typed_answer_with_a_reply_tool_is_refused(tmp_path: Path) -> None:
    (tmp_path / "typed_reply_tools.py").write_text(REPLY_MODULE, encoding="utf-8")
    with tools_on_path(tmp_path, "typed_reply_tools"):
        found = refusals(raw_spec(output={"schema": SCHEMA}, tools={"modules": ["typed_reply_tools"]}))
        alone = refusals(raw_spec(tools={"modules": ["typed_reply_tools"]}))
    assert [(rule, where) for rule, where, _ in found] == [("typed-answer", "tools.probe.letter")]
    assert alone == [], "a reply tool alone is not this rule's"
