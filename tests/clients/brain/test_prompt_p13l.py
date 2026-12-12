"""Brain prompt p13l ("p13 with lazy tools"), a trial arm beside the default p13, never the default.

What these tests hold, offline but for the last one:
- the switch names p13l, p13 stays the default, and a p13l file in a p13 process (or the reverse) is refused;
- in a p13l process the brain has p13's tools, p13's core text and p13's tool texts; only the pinned playbooks differ;
- the playbooks that hold a family are p13's with only `family:` and `tools:` added, the three new ones pass the skill lint, the
  core set is held by no skill, and every held tool is one the brain has;
- the committed `clients/brain/rollback/agent.p13l.yaml` is what the writer builds at p13l;
- tests/hosts/test_p13l_lazy_tools.py (what the requests offer, the refusal by name, Home) passes in a p13l process.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from brain import kernel, tool_text

REPO = Path(__file__).resolve().parents[3]
BRAIN = REPO / "clients" / "brain"
WRITER = REPO / "tests" / "kernel" / "compose" / "brain_client_writer.py"
P13L_FILE = BRAIN / "rollback" / "agent.p13l.yaml"
NEW_SKILLS = ("p13l/project-history", "p13l/outside-research", "p13l/long-tasks")

_PROBE = """
import json, inspect
from brain import kernel, tool_text
from agentogami.capabilities.skills.loader import discover_skills, tool_gates
docs = {}
for value in vars(kernel).values():
    if hasattr(value, "spec") and hasattr(value, "fn"):
        docs[value.spec.name] = inspect.getdoc(value.fn) or ""
skills = discover_skills(tuple(((kernel.BRAIN_CLIENT / "skills" / name / "SKILL.md").read_bytes(), True)
                               for name in kernel.playbooks_for(kernel.PROMPT_VERSION)))
print(json.dumps({"version": tool_text.PROMPT, "meta": kernel.brain_meta().version, "tools": kernel.brain_tool_names(),
                  "instructions": kernel.static_prompt_for(kernel.PROMPT_VERSION), "docs": docs, "at_p13": tool_text.at_p13(),
                  "skills": [entry["path"] for entry in kernel.brain_agentspec(skill_pins={n: "sha256:" + "0" * 64
                             for n in kernel.playbooks_for(kernel.PROMPT_VERSION)}).model_dump(mode="json")["skills"]],
                  "gates": {name: sorted(owners) for name, owners in tool_gates(skills).items()}}))
"""


def _env(value: str | None) -> dict[str, str]:
    env = {key: item for key, item in os.environ.items() if key != tool_text.BRAIN_PROMPT_ENV}
    if value is not None:
        env[tool_text.BRAIN_PROMPT_ENV] = value
    env["PYTHONPATH"] = os.pathsep.join([str(REPO), str(BRAIN / "src"), env.get("PYTHONPATH", "")])
    return env


def _probe(value: str | None) -> dict:
    done = subprocess.run([sys.executable, "-c", _PROBE], capture_output=True, text=True, env=_env(value), cwd=str(REPO), timeout=180)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def probes():
    return {"p13": _probe(None), "p13l": _probe("p13l")}


def test_the_switch_names_p13l_and_p13_stays_the_default():
    assert tool_text.DEFAULT_BRAIN_PROMPT == "p13" and tool_text.brain_prompt_version({}) == "p13"
    assert tool_text.brain_prompt_version({"AGENTOGAMI_BRAIN_PROMPT": "p13l"}) == "p13l"
    assert tool_text.prompt_drift("v0-p13l-scaffold1").startswith("selects p13, but the brain's agent.yaml was written for p13l")
    assert tool_text.prompt_drift("v0-p13-scaffold1") is None


def test_p13l_is_p13_but_for_its_playbooks(probes):
    p13, p13l = probes["p13"], probes["p13l"]
    assert (p13l["version"], p13l["meta"], p13l["at_p13"]) == ("p13l", "v0-p13l-scaffold1", True)
    assert p13l["tools"] == p13["tools"], "the same tools: p13l holds some back, it removes none"
    assert p13l["instructions"] == p13["instructions"], "the same core text"
    assert p13l["docs"] == p13["docs"], "the same tool descriptions"
    assert p13["skills"] == [f"skills/{name}" for name in kernel.P13_PLAYBOOKS] and p13["gates"] == {}, "p13 holds nothing back"
    assert p13l["skills"] == [f"skills/{name}" for name in kernel.P13L_PLAYBOOKS]


def test_the_core_set_is_held_by_no_skill_and_every_held_tool_is_the_brains(probes):
    from agentogami.testing.brain_census import classes_for
    gates, held = probes["p13l"]["gates"], set(classes_for("p13l"))
    # 19 and the designer's checklist, offered from the first request as at p13 and p14
    assert len(kernel.P13L_CORE) == 20 and not set(kernel.P13L_CORE) & set(gates)
    assert set(gates) <= held and set(kernel.P13L_CORE) - {"read_artifact", "search_artifact"} <= held
    # one family per playbook that holds tools; a tool may open from two (introspect_database: connections and named-queries)
    assert gates["try_named_query"] == ["named-queries"] and gates["introspect_database"] == ["connections", "named-queries"]
    assert len(gates) == 51   # 50, and find_connection behind the connections playbook (ready connections)


def test_the_family_playbooks_are_p13s_with_only_their_family_and_tools_added():
    for name in kernel.P13L_PLAYBOOKS:
        if not name.startswith("p13l/") or name in NEW_SKILLS:
            continue
        copy = (BRAIN / "skills" / name / "SKILL.md").read_text(encoding="utf-8").splitlines()
        original = (BRAIN / "skills" / name.removeprefix("p13l/") / "SKILL.md").read_text(encoding="utf-8").splitlines()
        added = [line for line in copy if line not in original]
        assert [line.split(":")[0] for line in added] == ["family", "tools"], (name, added)
        assert [line for line in copy if line not in added] == original, name


def test_the_new_family_playbooks_pass_the_skill_lint():
    from agentogami.capabilities.skills.lint import lint_catalog, lint_skill
    from agentogami.testing.brain_census import CLASSES
    entries = []
    for name in NEW_SKILLS:
        text = (BRAIN / "skills" / name / "SKILL.md").read_text("utf-8")
        verdict = lint_skill(name.removeprefix("p13l/"), {"SKILL.md": text}, known_tools=frozenset(CLASSES))
        assert list(verdict.findings) == [], (name, verdict.findings)
        entries.append((verdict.name, verdict.description))
    assert lint_catalog(entries) == []


def test_the_committed_p13l_file_is_what_the_writer_builds():
    done = subprocess.run([sys.executable, str(WRITER), "--check", "--out", str(P13L_FILE)], capture_output=True, text=True,
                          env=_env("p13l"), cwd=str(REPO), timeout=180)
    assert done.returncode == 0, (done.stdout + done.stderr)[-2000:]


@pytest.mark.postgres
@pytest.mark.slow
def test_the_p13l_host_tests_pass_in_a_p13l_process():
    if tool_text.PROMPT == "p13l":
        pytest.skip("already a p13l process: the prompt_p13l tests run in this one")
    env = {key: value for key, value in _env("p13l").items() if key != "PYTEST_CURRENT_TEST"}
    done = subprocess.run([sys.executable, "-m", "pytest", "tests/hosts/test_p13l_lazy_tools.py", "-q", "-p", "no:cacheprovider",
                           "-rfEs"], capture_output=True, text=True, env=env, cwd=str(REPO), timeout=900)
    tail = (done.stdout + done.stderr)[-3000:]
    assert done.returncode == 0 and "3 passed" in done.stdout, tail
