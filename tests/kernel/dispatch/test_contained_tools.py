"""Which tools are `contained`, the declaration that turns an error the outcome lookup cannot settle into a failed result
instead of a stopped run. It is declared in reviewed code only, and only for a tool whose effects stay in the platform's own
records; a tool that writes to a client system or the outside world (a connector write, email, a webhook, a shop action, Go live,
credential storage) never carries it. The behaviour, both directions, is pinned by
tests/hosts/test_draft_trial_journey.py::test_a_trial_that_raises_after_it_ran_is_a_failed_result_and_only_a_declared_outside_write_stops_the_run."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

# Each entry is a decision. Adding one needs a row of its own saying why the tool has no effect outside the platform.
CONTAINED = {("clients/brain/src/brain/trial_tools.py", "try_draft"),
             # A try's effects are the platform's own too (its trial runs, made-up worlds, spend, one workbench file)
             ("clients/brain/src/brain/trial_tools.py", "try_agent")}


def _declared() -> set[tuple[str, str]]:
    found = set()
    for base in ("agentogami", "clients"):
        for path in (ROOT / base).rglob("*.py"):
            if "tests" in path.relative_to(ROOT).parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                keywords = {keyword.arg: keyword.value for keyword in node.keywords}
                if "contained" not in keywords or "effect" not in keywords:
                    continue
                value = keywords["contained"]
                name = keywords.get("name")
                assert isinstance(value, ast.Constant) and isinstance(name, ast.Constant), (
                    f"{path}: `contained` is declared with literals only, so this scan can read it")
                if value.value is True:
                    found.add((path.relative_to(ROOT).as_posix(), name.value))
    return found


def test_only_the_draft_trials_are_declared_contained():
    assert _declared() == CONTAINED


def test_contained_is_off_by_default_and_only_a_strict_bool_turns_it_on():
    import pytest
    from pydantic import BaseModel, ValidationError

    from agentogami.contracts import ApprovalNever, EffectClass, ToolSpec

    class Args(BaseModel):
        key: str

    base = dict(name="seam.write", version="1", input_model=Args, effect=EffectClass.WRITE_RECONCILABLE,
                scopes={"tools.write"}, approval=ApprovalNever())
    assert ToolSpec(**base).contained is False
    for value in (1, "true"):
        with pytest.raises(ValidationError):
            ToolSpec(**base, contained=value)
