"""04.43 pure Hermes todo semantics; durable acceptance stays separate."""
from copy import deepcopy
from types import MappingProxyType

from agentogami.capabilities.tasks.todo_state import TODO_SCHEMA, apply_todos


def _item(key, content="work", status="pending", **extra):
    return {"id": key, "content": content, "status": status, **extra}


def test_task_todo_omission_reads_empty_replace_clears_and_empty_merge_is_noop():
    snapshot = {"todos": [_item("a")], "revision": 7}
    expected = {"todos": [_item("a")], "revision": 7,
                "summary": {"total": 1, "pending": 1, "in_progress": 0, "completed": 0, "cancelled": 0}}
    assert apply_todos(snapshot) == expected
    assert apply_todos(snapshot, None) == expected
    assert apply_todos(snapshot, [], merge=True) == expected
    assert apply_todos(snapshot, []) == {"todos": [], "revision": 8,
        "summary": {"total": 0, "pending": 0, "in_progress": 0, "completed": 0, "cancelled": 0}}
    assert apply_todos({"todos": [], "revision": 8}, [])["revision"] == 8


def test_task_todo_replacement_dedupes_at_last_position_and_orders_flat_active():
    result = apply_todos({"todos": [], "revision": 0}, [
        _item("a", "old"), _item("b", "done", "completed"),
        _item("a", "new"), _item("c", "doing", "in_progress")])
    assert result == {"todos": [_item("b", "done", "completed"), _item("c", "doing", "in_progress"),
                                _item("a", "new")], "revision": 1,
        "summary": {"total": 3, "pending": 1, "in_progress": 1, "completed": 1, "cancelled": 0}}


def test_task_todo_merge_updates_provided_fields_and_parent_without_erasing_content():
    snapshot = {"todos": [_item("root"), _item("a", "keep", parent="root")], "revision": 2}
    result = apply_todos(snapshot, [
        {"id": "a", "content": "", "status": "invalid", "parent": ""},
        _item("b", "child", "cancelled", parent="root")], merge=True)
    assert result["todos"] == [_item("root"), _item("a", "keep"),
                               _item("b", "child", "cancelled", parent="root")]
    assert result["revision"] == 3
    again = apply_todos(result, [{"id": "a", "status": "completed"}], merge=True)
    assert again["todos"][1] == _item("a", "keep", "completed")
    assert again["revision"] == 4
    parent = apply_todos(again, [{"id": "a", "parent": "root"}], merge=True)
    assert parent["todos"][1] == _item("a", "keep", "completed", parent="root")


def test_task_todo_nested_order_is_authored_and_parent_graph_cannot_cycle():
    snapshot = {"todos": [], "revision": 0}
    nested = apply_todos(snapshot, [_item("root"), _item("kid", status="in_progress", parent="root")])
    assert nested["todos"] == [_item("root"), _item("kid", status="in_progress", parent="root")]
    sanitized = apply_todos(snapshot, [_item("self", parent="self"), _item("dangling", parent="missing"),
        _item("a", parent="b"), _item("b", parent="a")])["todos"]
    assert "parent" not in sanitized[0] and "parent" not in sanitized[1]
    by_id = {item["id"]: item for item in sanitized}
    for item in sanitized:
        seen = {item["id"]}
        while item.get("parent"):
            assert item["parent"] not in seen
            seen.add(item["parent"])
            item = by_id[item["parent"]]


def test_task_todo_reference_caps_and_priority_head_survive_parent_cleanup():
    items = [_item(str(i), "x" * 4001) for i in range(257)]
    items[0]["parent"] = "256"
    result = apply_todos({"todos": [], "revision": 0}, items)
    assert len(result["todos"]) == 256
    assert result["todos"][-1]["id"] == "255"
    assert "parent" not in result["todos"][0]
    assert result["todos"][0]["content"] == "x" * 3987 + "\u2026 [truncated]"
    assert len(result["todos"][0]["content"]) == 4000
    assert len(items) == 257 and len(items[0]["content"]) == 4001


def test_task_todo_normalized_replay_does_not_advance_revision_or_share_aliases():
    snapshot = {"todos": [_item("a")], "revision": 9}
    original = deepcopy(snapshot)
    patch = [{"id": "a", "content": " work ", "status": "PENDING"}]
    first = apply_todos(snapshot, patch, merge=True)
    assert first["revision"] == 9
    first["todos"][0]["content"] = "caller mutation"
    first["summary"]["pending"] = 99
    patch[0]["content"] = "changed patch"
    assert snapshot == original
    assert apply_todos(snapshot)["todos"] == [_item("a")]
    frozen = MappingProxyType({"todos": (MappingProxyType(_item("a")),), "revision": 9})
    assert apply_todos(frozen)["todos"] == [_item("a")]


def test_task_todo_reference_fallbacks_and_guidance_only_cardinality():
    result = apply_todos({"todos": [], "revision": 0}, [
        {"id": "", "content": "", "status": "unknown"},
        _item("a", status="in_progress"), _item("b", status="in_progress")])
    assert result["todos"] == [_item("a", status="in_progress"),
        _item("?", "(no description)"), _item("b", status="in_progress")]
    assert result["summary"]["in_progress"] == 2


def test_task_todo_schema_preserves_hermes_description_and_json_shape():
    assert TODO_SCHEMA == {
        "name": "todo_list",
        "description": (
            "Track a task list for multi-step work (3+ steps). Use for complex tasks "
            "with 3+ steps or when the user provides multiple tasks. "
            "For 'all N items' tasks, enumerate every instance as its own checklist "
            "item so none are silently dropped. "
            "Call with no parameters to read the current list.\n"
            "List order is priority. Only ONE item in_progress at a time. "
            "Break large phases into subtasks via parent. "
            "Mark an item completed only after the work is verified done, never "
            "based on intent. If something fails, cancel it and add a revised "
            "item. Always returns the full current list."),
        "parameters": {"type": "object", "properties": {
            "todos": {"type": "array", "description": "Task items to write.", "items": {
                "type": "object", "properties": {"id": {"type": "string"},
                    "content": {"type": "string", "description": "Task description"},
                    "status": {"type": "string", "enum": ["pending", "in_progress", "completed", "cancelled"]},
                    "parent": {"type": "string", "description":
                        "Optional id of another item, making this a nested subtask. Omit for top-level."}},
                "required": ["id", "content", "status"]}},
            "merge": {"type": "boolean", "description":
                "true: update existing items by id, add new ones. false (default): replace the entire list with a fresh plan.",
                "default": False}}, "required": []},
    }
