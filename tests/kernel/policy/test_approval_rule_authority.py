"""Who can make an approval rule. Only the served agent's staff route calls the functions that write one; no spec, import,
brain module, tool or model has a path to the table. A guard tested by its attack: a spec that carries a rule is refused, and the
code that could write a rule is pinned to one caller.
"""
import ast
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentogami.contracts import PolicySpec

REPO = Path(__file__).resolve().parents[3]
WRITERS = {"add", "change"}


def _python_files():
    for root in ("agentogami", "clients"):
        yield from (path for path in (REPO / root).rglob("*.py") if "__pycache__" not in path.parts)


def test_a_spec_or_an_imported_agent_cannot_carry_a_rule():
    rule = {"tool": "book_slot", "max_per_day": 200, "conditions": []}
    for key in ("approval_rules", "rules", "auto_approve"):
        with pytest.raises(ValidationError):
            PolicySpec.model_validate({key: [rule]})


def test_only_policy_imports_the_rule_rows_and_only_the_staff_route_sets_a_rule():
    rows, setters = set(), set()
    for path in _python_files():
        name = path.relative_to(REPO).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "approval_rule_rows" in node.module + "".join(
                    alias.name for alias in node.names):
                rows.add(name)
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in WRITERS
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "by_rule"):
                setters.add(name)
    assert rows == {"agentogami/kernel/policy/by_rule.py"}, rows
    assert setters == {"agentogami/hosts/staff_desk.py"}, "only the served agent's staff route writes a rule"


def test_the_brain_never_reaches_the_rule_functions():
    for path in (REPO / "clients").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "by_rule" not in text and "approval_rule" not in text, path
