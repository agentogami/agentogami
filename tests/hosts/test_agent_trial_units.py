"""The pure parts of `try_agent` (hosts/agent_trial.py): the conversation file's turns, the pasted attachment, the
part check that decides what a try may run, and the tool's argument bounds pinned to the host's limits."""
from __future__ import annotations

from agentogami.contracts import AgentSpec
from agentogami.hosts import agent_trial


def _spec(**extra):
    return AgentSpec.model_validate({"spec_version": 1, "name": "bakery", "version": "1", "profile": "assist",
                                     "models": {"main": {"model": "anthropic:claude-opus-4-6", "max_output_tokens": 1000}},
                                     "instructions": "Answer.", **extra})


def test_a_conversation_file_splits_on_a_line_of_five_equals_signs_only():
    text = "Hello\n  =====  \nTwo lines\nof one turn\n=====\n\n=====\nlast ===== not a separator\n"
    assert agent_trial.split_turns(text) == ["Hello", "Two lines\nof one turn", "last ===== not a separator"]


def test_an_attachment_is_pasted_as_the_client_would_paste_it():
    assert agent_trial.pasted([("a.csv", "x,y\n1,2")]) == "[File: a.csv]\nx,y\n1,2\n[End of file a.csv]"


def test_the_part_check_runs_documents_email_handoff_memory_and_code_and_refuses_only_what_no_design_has(tmp_path):
    """D-895: the web, a connector and memory's agent-wide notes are left out of a try (tests/hosts/test_d895_partial_try.py), so
    they are not refused; a database capability and a module the platform did not make or cannot read still are."""
    from agentogami.hosts.trial_parts import refused_parts
    assert refused_parts(_spec(capabilities={"retrieval": {"index": "docs"}, "email": {}, "handoff": {}, "memory": {}, "web": {},
                                             "code_sandbox": {}}), tmp_path) == []
    assert refused_parts(_spec(capabilities={"memory": {"agent_notes": True}}), tmp_path) == []
    refused = refused_parts(_spec(capabilities={"sql": {}}, tools={"modules": ["agentogami_conn_" + "0" * 64,
                                                                              "agentogami_mcp_" + "1" * 64, "some_module"]}), tmp_path)
    assert refused == sorted(["a database", "a tool module that could not be read", "a tool module the platform did not generate"])


def test_the_tools_argument_bounds_are_the_hosts_limits():
    from brain.trial_tools import TryAgentArgs
    fields = TryAgentArgs.model_json_schema()["properties"]
    turns = next(item for item in fields["turns"]["anyOf"] if item.get("type") == "array")
    assert turns["maxItems"] == agent_trial.TURNS_PER_TRY and turns["items"]["maxLength"] == agent_trial.TURN_CHARS
    assert fields["attach"]["maxItems"] == agent_trial.ATTACH_FILES
    from brain.trial_tools import try_agent
    from agentogami.hosts.draft_trial import OPEN_S, SETTLE_S, _WAIT_SLACK_S
    # the try's wall time, its kernel's open, the slack and the settling, and 30 s more to read the runs and write the transcript
    assert try_agent.spec.timeout_s == agent_trial.TRY_WALL_S + OPEN_S + _WAIT_SLACK_S + SETTLE_S + 30


def test_a_designed_tool_whose_declaration_cannot_be_read_is_refused(tmp_path, monkeypatch):
    """Fail closed: a binding of an `agentogami_tool_` module without the platform's declaration is never tried."""
    from types import SimpleNamespace
    from agentogami.kernel.compose import tools
    monkeypatch.setattr(tools, "collect_bindings", lambda modules, _client_root=None: [SimpleNamespace(fn=lambda: None)])
    from agentogami.hosts.trial_parts import refused_parts
    assert refused_parts(_spec(tools={"modules": ["agentogami_tool_" + "0" * 64]}), tmp_path) == [
        "a designed tool the platform cannot read"]
