"""B2-03 / B2-07: a refused coding or task call says why and how to fix it, and every task tool is described.

Before, a ws_edit that did not match, matched twice, was made before a full read, or changed a file read earlier; a
set_task_state(done); and a task revision conflict all reached the model as "This call could not be authorized." (dispatch
shows a refusal's text only when it carries a `model_reason`), and the seven task tools reached it with no description. The
reference: hermes-agent@0a374d16 tools/fuzzy_match.py:fuzzy_find_and_replace ("Could not find a match for old_string",
"Found N matches ... Provide more context ... or use replace_all=True. Matches:", "old_string is empty ... Do not re-send
this call unchanged") and tools/file_tools_write_guards.py:_stale_write_refusal.

The expected texts are literals. No reason holds file content beyond the numbered lines the model already read.
"""
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agentogami.kernel.dispatch.capability import _named_reason

CONTENT = "import os\n\ndef total(items):\n    return sum(i.price for i in items)\n\ndef count(items):\n    return len(items)\n"


def _reason(call):
    with pytest.raises(Exception) as caught:
        call()
    reason = _named_reason(caught.value)
    assert reason is not None, f"{type(caught.value).__name__} reaches the model as the fixed sentence"
    return reason


def test_an_edit_that_matches_nothing_says_so_and_shows_the_closest_lines():
    from agentogami.capabilities.tasks.file_text import replace_text
    reason = _reason(lambda: replace_text(CONTENT, "def totl(items):", "def total2(items):"))
    assert "old text was not found" in reason and "ws_read" in reason and "Do not send this call unchanged" in reason
    assert "   3| def total(items):" in reason, "the closest lines are numbered (Hermes find_closest_lines)"


def test_an_ambiguous_edit_names_each_match_line_and_the_two_ways_out():
    from agentogami.capabilities.tasks.file_text import replace_text
    reason = _reason(lambda: replace_text(CONTENT, "(items)", "(rows)"))
    assert "3 matches" in reason and "lines 3, 6, 7" in reason
    assert "more surrounding text" in reason and "replace_all" in reason


@pytest.mark.parametrize("old,new,fragment", [
    ("", "x", "Old must be the exact existing text"),
    ("   ", "x", "Old must be the exact existing text"),
    ("same", "same", "Old and new are the same"),
])
def test_an_empty_or_unchanged_edit_says_what_to_send(old, new, fragment):
    from agentogami.capabilities.tasks.coding_files import EditInput
    with pytest.raises(ValidationError) as caught:
        EditInput.model_validate({"task": "task-a", "path": "a.py", "old": old, "new": new})
    shown = caught.value.json(include_context=False, include_url=False)
    assert fragment in shown and "Workspace request refused" not in shown


def test_a_bad_path_says_what_a_path_is():
    from agentogami.capabilities.tasks.workspace import _WriteInput
    with pytest.raises(ValidationError) as caught:
        _WriteInput.model_validate({"task": "task-a", "path": "../escape", "content": "x"})
    shown = caught.value.json(include_context=False, include_url=False)
    assert "relative path" in shown and "Workspace request refused" not in shown


# The whole-read rule run_code's bridge kept after is gone (complete_read removed); what stays is the next test's.


def test_a_file_changed_since_the_run_saw_it_says_so_and_to_read_it_again():
    from agentogami.hosts.task_files import changed_since_seen
    def refuse():
        raise changed_since_seen(2, 5)
    reason = _reason(refuse)
    assert "changed since you last read or wrote it" in reason and "Read it again" in reason


def test_a_file_changed_since_the_read_says_to_read_it_again():
    from agentogami.hosts.task_files import changed_since_read
    def refuse():
        raise changed_since_read()
    reason = _reason(refuse)
    assert "changed after your last full ws_read" in reason and "Read it again" in reason


def test_completing_a_task_is_not_a_state_the_model_can_set():
    from agentogami.capabilities.tasks.mutations import SetTaskState, state_conditions
    with pytest.raises(ValidationError) as caught:
        SetTaskState.model_validate({"task": "t", "expected_revision": 1, "state": "done", "reason": "finished"})
    [error] = caught.value.errors(include_input=False, include_context=False, include_url=False)
    assert "'verifying'" in error["msg"], "the validation error lists the states that are accepted"
    assert "'done'" not in error["msg"] and "'partial'" not in error["msg"]
    # a state a caller builds anyway is still refused in preparation, with a reason that names the real path
    args = SimpleNamespace(task="t", expected_revision=1, state="done", reason="finished")
    context = SimpleNamespace(_task_facts={"task_id": "t", "task": {"revision": 1, "state": "active", "waiting_reason": None}})
    reason = _reason(lambda: state_conditions(args, context))
    assert "verification" in reason and "set_task_state" in reason


def test_a_task_revision_that_moved_says_to_read_the_task_again():
    from agentogami.capabilities.tasks.mutations import state_conditions
    args = SimpleNamespace(task="t", expected_revision=1, state="paused", reason="x")
    context = SimpleNamespace(_task_facts={"task_id": "t", "task": {"revision": 4, "state": "active", "waiting_reason": None}})
    reason = _reason(lambda: state_conditions(args, context))
    assert "read_task" in reason and "revision" in reason


def test_an_impossible_lifecycle_transition_names_the_state_and_what_is_allowed():
    from agentogami.capabilities.tasks.mutations import state_conditions
    args = SimpleNamespace(task="t", expected_revision=1, state="waiting", reason="input")
    context = SimpleNamespace(_task_facts={"task_id": "t", "task": {"revision": 1, "state": "paused", "waiting_reason": None}})
    reason = _reason(lambda: state_conditions(args, context))
    assert "paused" in reason and "active" in reason and "stopped" in reason


@pytest.mark.parametrize("name", ["create_task", "revise_task", "set_task_state", "set_auto_resume", "attach_task",
                                  "read_task", "list_tasks", "run_in_sandbox", "run_code", "test_scaffold", "ws_read",
                                  "ws_write", "ws_edit", "ws_list", "ws_grep", "ws_glob"])
def test_every_task_and_file_tool_has_a_description_that_says_when_to_use_it(name):
    descriptions = _descriptions()
    text = descriptions[name]
    assert len(text) >= 120, f"{name}: {len(text)} characters"
    assert "at most100" not in text and "up to2000" not in text and "2000lines" not in text, f"{name}: a typo"


def test_create_task_fields_say_their_units_and_the_spend_is_micro_usd():
    from agentogami.capabilities.tasks.adapter import CreateTask
    schema = CreateTask.model_json_schema()
    properties = schema["properties"]
    assert "micro" in schema["$defs"]["TaskLimits"]["properties"]["spend"]["description"].lower()
    for field in ("objective", "constraints", "done_criteria", "limits", "execution_scope"):
        assert properties[field].get("description"), f"create_task.{field} has no description"


def _descriptions():
    """The description the model gets for each tool, from the real tool bodies (`dispatch/native.py:sdk_tool`)."""
    import inspect
    from agentogami.capabilities.exec import runner, scaffold
    from agentogami.capabilities.tasks import adapter, auto_resume, coding_files, mutations

    class Store:
        current = None

    window = dict(idempotency_window_s=60.0)
    bindings = (*adapter.make_tools(Store(), **window).tools, *mutations.make_tools(Store(), **window),
                *auto_resume.make_tools(Store(), **window), *coding_files.make_tools(Store(), artifacts=None, **window),
                runner.make_tool(timeout_s=60.0), runner.make_code_tool(timeout_s=60.0), scaffold.make_tool(timeout_s=60.0))
    return {binding.spec.name: inspect.getdoc(binding.fn) or "" for binding in bindings}


# Lean8-uc09-p14 call 68, a ws_edit sent without `task`, was answered "Workspace request refused; check the path, content
# and current file hash." with no cause. Every refusal of the file tools' arguments names its cause, by field name only.
@pytest.mark.parametrize("model, value, expected", [
    # `task` may be left out (the conversation's task); the call of lean8 call 68 now validates (test_d758_designer_friction)
    ("edit", {"old": "assumed:", "new": "why: x\nassumed:"}, "ws_edit needs path"),
    ("edit", {"task": "t", "path": "a.txt", "old": "a", "new": "b", "base_hash": "0" * 64}, "ws_edit has no field base_hash"),
    ("edit", {"task": "t", "path": "a.txt", "old": "a", "new": "b", "replace_all": "yes"}, "replace_all is true or false"),
    ("write", {"task": "t", "path": "a.txt"}, "ws_write needs content"),
    ("write", {"task": "t", "path": "a.txt", "content": "x", "base_hash": "abc"}, "base_hash, when you send it, is the file's sha256"),
    ("write", {"task": " ", "path": "a.txt", "content": "x"}, "task is the task id"),
])
def test_d755_a_refused_file_tool_call_names_its_cause(model, value, expected):
    from agentogami.capabilities.tasks.coding_files import EditInput
    from agentogami.capabilities.tasks.workspace import _REFUSED, _WriteInput
    with pytest.raises(ValidationError) as caught:
        (EditInput if model == "edit" else _WriteInput).model_validate(value)
    shown = caught.value.json(include_context=False, include_url=False)
    assert expected in shown and _REFUSED not in shown
