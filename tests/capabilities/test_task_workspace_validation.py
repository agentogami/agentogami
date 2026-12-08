"""04.45: pinned parser retries must never echo refused workspace content."""
import importlib.util
import json

import pytest
from pydantic import ValidationError
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tool_manager import ToolManager


@pytest.mark.parametrize("malformed", [
    {"task":"task-a","path":"notes.txt","content":"API_KEY=fixture-only-password"},
    {"task":"task-a","path":"notes.txt","content":{"API_KEY":"fixture-only-password"}},
    {"task":"task-a","content":"API_KEY=fixture-only-password"},
    {"task":"task-a","path":"notes.txt","content":"safe","extra":"fixture-only-password"},
])
def test_workspace_write_input_fixed_retry_never_echoes_submitted_secret(malformed):
    assert importlib.util.find_spec("agentogami.capabilities.tasks.workspace") is not None, (
        "04.45 requires input-safe recoverable workspace refusal before persistence"
    )
    from agentogami.capabilities.tasks.workspace import _WriteInput
    with pytest.raises(ValidationError) as caught:
        _WriteInput.model_validate(malformed)
    error = caught.value
    shown = error.json(include_context=False,include_url=False)
    assert "fixture-only-password" not in shown
    assert "API_KEY" not in shown
    assert all(item.get("input") is None for item in error.errors())
    # Exact SDK conversion used before execute hooks (tool_manager184-191).
    retry = ToolManager._wrap_error_as_retry("ws_write",ToolCallPart("ws_write",malformed,"fixture-call"),error)
    assert "fixture-only-password" not in str(retry)
    assert "fixture-only-password" not in json.dumps(retry.tool_retry.content)


@pytest.mark.parametrize("content",[
    'password: fixture-only-password',
    'db.password=fixture-only-password',
    '"api_key": "fixture-only-password"',
    "{'api_key': 'fixture-only-password'}",
    "API_KEY=sk-"+"a1"*4+"\u200b"+"a1"*12,
])
def test_workspace_refuses_hermes_assignment_and_control_split_credentials(content):
    from agentogami.capabilities.tasks.workspace import _WriteInput
    with pytest.raises(ValidationError) as caught:
        _WriteInput.model_validate({"task":"task-a","path":"notes.txt","content":content})
    assert content not in caught.value.json(include_context=False)


@pytest.mark.parametrize("wrapper,suffix",[("{}","Ab12"*4),("'{}'","ReviewFixtureAb12"*2)])
def test_workspace_refuses_benchmarked_zhipu_shape_without_retry_echo(wrapper,suffix):
    from agentogami.capabilities.tasks.workspace import _WriteInput
    # Synthetic shape only, never a real provider credential.
    content=wrapper.format("0"*32+"."+suffix)
    args={"task":"task-a","path":"note.txt","content":content}
    with pytest.raises(ValidationError) as caught:
        _WriteInput.model_validate(args)
    assert all(item.get("input") is None for item in caught.value.errors())
    assert suffix not in caught.value.json(include_context=False)
    retry=ToolManager._wrap_error_as_retry("ws_write",ToolCallPart("ws_write",args,"fixture-call"),caught.value)
    assert suffix not in str(retry) and suffix not in json.dumps(retry.tool_retry.content)


@pytest.mark.parametrize("content",[
    "blob "+"0123456789abcdef"*2+".png",
    "git bundle create "+"0123456789abcdef"*2+"01234567.bundle",
    "/cache/"+"0123456789abcdef"*2+".sqlite3",
    "cp "+"a1"*18+".example",
    "commit "+"0123456789abcdef"*2+"01234567",
    "sk-short sk-abc.def",
    "release="+"a"*31+".ZpSh99AbCdEfGh12",
    "0"*33+"."+"Ab12"*4,
    "0"*32+"."+"Ab12"*4+".bundle",
    "name-"+"0"*32+"."+"Ab12"*4,
    "0"*32+"."+"Ab12"*4+"_filename",
])
def test_workspace_zhipu_boundaries_preserve_benign_reference_text(content):
    from agentogami.capabilities.tasks.workspace import _WriteInput
    # Hermes test_redact.py:53-67 and exact matcher boundary counterexamples.
    assert _WriteInput.model_validate({"task":"task-a","path":"note.txt","content":content}).content==content


def test_workspace_utf8_file_cap_is_bytes_and_index_bound_is_explicit(monkeypatch):
    from agentogami.capabilities.tasks import workspace
    assert workspace.MAX_FILE_BYTES == 25*1024*1024  # OBSERVED Hermes kanban_db132
    assert workspace.MAX_MANIFEST_BYTES == 25*1024*1024  # declared NET-NEW index ceiling
    monkeypatch.setattr(workspace,"MAX_FILE_BYTES",4)
    assert workspace._content("\u00e9\u00e9") == b"\xc3\xa9\xc3\xa9"
    with pytest.raises(workspace.WorkspaceRefused): workspace._content("\u00e9\u00e9\u00e9")

def test_workspace_tool_declarations_revalidate_before_durable_preparation():
    from agentogami.capabilities.tasks import workspace
    from agentogami.contracts import EffectClass
    assert callable(getattr(workspace,"make_tools",None)), "04.45 needs the agreed private workspace tool factory"
    with pytest.raises(TypeError): workspace.make_tools(object(),artifacts=object())
    bindings={binding.spec.name:binding for binding in workspace.make_tools(object(),artifacts=object(),idempotency_window_s=600.0)}
    assert set(bindings)=={"ws_read","ws_list","ws_write"}
    write=bindings["ws_write"].spec
    assert write.effect is EffectClass.WRITE_IDEMPOTENT and write.scopes==frozenset({"tasks.write"})
    assert write.idempotency_window_s==600.0 and write.approval.kind=="never"
    valid=write.input_model.model_validate({"task":"task-a","path":"PLAN.md","content":"safe"})
    assert write.resolve_resource(valid,None)=="tasks:file:task-a/plan.md"
    assert write.resolve_preconditions(valid,None)=={"base_hash":None}
    for content in ("API_KEY=fixture-only-password","0"*32+"."+"ReviewFixtureAb12"*2):
        unsafe=write.input_model.model_construct(task="task-a",path="PLAN.md",content=content,base_hash=None)
        for resolver,args in ((write.resolve_resource,(unsafe,None)),(write.domain_key,(unsafe,))):
            with pytest.raises(workspace.WorkspaceRefused) as caught: resolver(*args)
            assert content not in str(caught.value) and "fixture-only-password" not in str(caught.value)
    assert all(bindings[name].spec.effect is EffectClass.READ and bindings[name].spec.scopes==frozenset({"tasks.read"})
               for name in ("ws_read","ws_list"))
