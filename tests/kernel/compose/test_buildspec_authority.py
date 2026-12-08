"""05.18 compiler authority: exact approved versions and inline helper prompts."""

import pytest

from agentogami.buildspec_compile import BuildSpecCompileError, CompileMeta, to_agentspec


def test_t0518_registered_tool_requires_the_approved_version():
    meta = CompileMeta(name="notes", version="1", model="anthropic:claude-sonnet-4-6",
                       max_output_tokens=4000, tool_modules={"notes.read": "compose_probe_tools"})
    draft = {"v": 1, "system_prompt": "Read the notes.",
             "registered_tools": [{"name": "notes.read", "version": 2}]}
    with pytest.raises(BuildSpecCompileError, match="approved.*version|name and version"):
        to_agentspec(draft, meta)
    approved = CompileMeta(name="notes", version="1", model="anthropic:claude-sonnet-4-6",
                           max_output_tokens=4000, tool_modules={("notes.read", 1): "compose_probe_tools"})
    with pytest.raises(BuildSpecCompileError, match="name and version"):
        to_agentspec(draft, approved)
    draft["registered_tools"][0]["version"] = 1
    compiled, _ = to_agentspec(draft, approved)
    assert compiled.tools.modules == ("compose_probe_tools",)


@pytest.mark.parametrize("prompt", ["prompts/reader.md", "prompts\\reader.txt", "reader.md"])
def test_t0518_helper_prompt_files_are_refused_before_composition(prompt):
    meta = CompileMeta(name="notes", version="1", model="anthropic:claude-sonnet-4-6",
                       max_output_tokens=4000, capability_configs={"delegation": {}})
    draft = {"v": 1, "system_prompt": "Read the notes.", "toggles": {"subagents": True},
             "subagents": [{"name": "reader", "system_prompt": prompt, "tools": []}]}
    with pytest.raises(BuildSpecCompileError, match=r"subagents\.0\.system_prompt.*inline"):
        to_agentspec(draft, meta)
