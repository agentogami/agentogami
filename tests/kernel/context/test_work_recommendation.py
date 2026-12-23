"""05.31 precautions: request-local exposure, bounded data and fail-closed output."""
from copy import deepcopy

import pytest
from pydantic import BaseModel, ValidationError
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RunUsage

from test_tool_exposure import _deps, _scope
from agentogami.contracts import ApprovalNever, EffectClass, LimitReason, ToolSpec
from agentogami.kernel.budget.summary import summary_request
from agentogami.kernel.context.tools import ToolExposure
from agentogami.kernel.context.work import WorkRecommendation
from agentogami.testing.db import run_async


class Empty(BaseModel):
    pass


def _exposure():
    def tool(name, scope, effect=EffectClass.READ):
        return ToolSpec(name=name, version="1", input_model=Empty, effect=effect,
                        scopes=frozenset({scope}), approval=ApprovalNever())
    return ToolExposure(((tool("read_task", "probe.read"), "tasks"),
                         (tool("secret_task", "probe.admin"), "execution"),
                         (tool("ordinary_read", "probe.read"), "memory")))


@pytest.mark.parametrize("payload", [
    {}, {"required_capability": ""}, {"required_capability": "tasks\x00"},
    {"required_capability": "tasks", "input": "model replacement"},
    {"required_capability": "tasks", "session_id": "model-target"},
    {"required_capability": "tasks", "request_key": "model-key"},
    {"required_capability": 1},
])
def test_work_recommendation_rejects_replacement_request_fields_and_invalid_names(payload):
    with pytest.raises(ValidationError):
        WorkRecommendation.model_validate(payload)


def test_work_recommendation_exposure_is_principal_scoped_child_safe_and_request_local():
    definition = ToolDefinition(name="recommend_work", parameters_json_schema=WorkRecommendation.model_json_schema())
    question = ToolDefinition(name="final_result", parameters_json_schema={"type": "object", "properties": {"questions": {}}})
    parameters = ModelRequestParameters(output_tools=[question, definition], allow_text_output=True)
    untouched = deepcopy(definition.parameters_json_schema)
    model = TestModel()
    request = ModelRequestContext(model=model, messages=[], model_settings=None, model_request_parameters=parameters)
    deps = _deps(_scope())
    child = deps.model_copy(update={"identity": deps.identity.model_copy(update={"parent_run_id": "parent"})})
    no_scopes = deps.model_copy(update={"identity": deps.identity.model_copy(update={
        "principal": deps.identity.principal.model_copy(update={"scopes": frozenset()})})})
    work = deps.model_copy(update={"scope": _scope("read_task")})
    seen = []

    async def scenario():
        async def handler(context):
            seen.append(context.model_request_parameters.output_tools)
            return ModelResponse(parts=[TextPart("ok")])
        exposure = _exposure()
        for owner, summary in ((deps, None), (child, None), (no_scopes, None), (work, None),
                               (deps, LimitReason.MODEL_REQUESTS), (deps, None)):
            with summary_request(summary):
                ctx = RunContext(deps=owner, model=model, usage=RunUsage())
                await exposure.wrap_model_request(ctx, request_context=request, handler=handler)
                if owner is not deps or summary:
                    with pytest.raises(ModelRetry):
                        await exposure.before_output_process(ctx, output_context=None,
                            output=WorkRecommendation(required_capability="tasks"))
        ctx = RunContext(deps=deps, model=model, usage=RunUsage())
        for capability in ("execution", "memory", "nonexistent"):
            with pytest.raises(ModelRetry):
                await exposure.before_output_process(ctx, output_context=None,
                    output=WorkRecommendation(required_capability=capability))

    run_async(scenario())
    assert [[item.name for item in items] for items in seen] == [
        ["final_result", "recommend_work"], ["final_result"], ["final_result"], ["final_result"], [],
        ["final_result", "recommend_work"]]
    for items in (seen[0], seen[-1]):
        assert items[1].parameters_json_schema["properties"]["required_capability"]["enum"] == ["tasks"]
        assert items[0] is question
    assert definition.parameters_json_schema == untouched
    assert parameters.output_tools == [question, definition]


def test_a_work_run_the_host_narrowed_is_never_offered_the_way_into_work():
    """A run holding a tool Chat never gives is a Work run: narrowed to one of its Work reads (the report after a self-test), it
    lacks the others and still has nothing to recommend. On the old rule it was offered `recommend_work` for what it lacks."""
    from agentogami.kernel.context.work import work_candidates
    tools = tuple((ToolSpec(name=name, version="1", input_model=Empty, effect=EffectClass.READ, scopes=frozenset({"probe.read"}),
                            approval=ApprovalNever()), capability)
                  for name, capability in (("read_task", "tasks"), ("list_tasks", "tasks"), ("ordinary_read", "memory")))
    deps = _deps(_scope())
    assert work_candidates(deps.model_copy(update={"scope": _scope("ordinary_read")}), tools) == ("tasks",), "a Chat run"
    assert work_candidates(deps.model_copy(update={"scope": _scope("ordinary_read", "read_task")}), tools) == ()
