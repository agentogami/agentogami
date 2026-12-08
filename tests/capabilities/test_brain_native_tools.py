"""05.74: properties of the brain's native tool declarations that the retired legacy factory tests used to pin."""
from pydantic import BaseModel

from agentogami.api import ToolBinding
from brain import kernel


def test_no_native_brain_tool_takes_a_secret_value() -> None:
    """The founding secrets rule (VAULT section 5, BRAIN-SPEC 3.4): a value is entered in the credential card straight to the vault,
    never through the brain. No brain tool has a parameter that would carry a secret value. (Ported from the legacy
    `test_no_brain_tool_accepts_a_credential_value`; a `credential` argument here is a stored connection's NAME, never its value.)"""
    banned = {"value", "secret", "password", "passwd", "token", "api_key", "apikey", "dsn", "connection_string"}
    seen = 0
    for binding in (value for value in vars(kernel).values() if isinstance(value, ToolBinding)):
        model: type[BaseModel] = binding.spec.input_model
        assert not (set(model.model_fields) & banned), (binding.spec.name, set(model.model_fields) & banned)
        seen += 1
    assert seen >= 25


def _doc(name: str) -> str:
    for value in vars(kernel).values():
        if isinstance(value, ToolBinding) and value.spec.name == name:
            return value.fn.__doc__ or ""
    raise AssertionError(name)


def test_native_tool_descriptions_ship_the_teaching_text() -> None:
    """Ported from the retired `test_tool_descriptions_ship_the_whole_teaching_text`: the native propose_spec doc carries the whole
    shape, and the record tools say what their arguments mean."""
    propose = " ".join(_doc("propose_spec").split())
    assert '"v": 1' in propose and "toggles" in propose and "max_cost_usd" in propose
    # RF-22: at p11 design_decision is no longer offered (update_project replaces it); its p10 text still teaches the kinds
    from brain import document_tools
    assert "you-said" in " ".join((document_tools.design_decision.fn.__doc__ or "").split())
    assert "you-said" in " ".join(_doc("update_project").split())


def test_prompt_renders_constitution_and_ladder_on_the_native_names() -> None:
    """Ported from the retired `test_prompt_renders_constitution_and_ladder`: p8 renders from the tools the request sends."""
    from brain import render_system_prompt
    from brain.kernel import brain_tool_names

    p = " ".join(render_system_prompt(stage="understand", tools=list(brain_tool_names())).split())
    assert "Inference proposes, confirmation commits" in p
