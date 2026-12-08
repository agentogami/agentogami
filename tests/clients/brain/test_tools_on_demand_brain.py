"""The never-stuck check for the brain's tools on demand.

A tool one of the brain's playbooks holds back (`tools:` in its front matter) must stay reachable from what the brain's prompt
shows: the tool is one the brain holds, its playbook is pinned and listed for every prompt version that pins it (p12, and the
p11 rollback, which pins the same folders and so gets the same mechanism), and the always-visible skills catalog names the tool
with its family on that playbook's line. A ratchet: it holds for every family a later change moves behind a playbook.
"""
import pytest

from agentogami.capabilities.skills.loader import discover_skills, render_catalog
from brain import kernel


def _playbooks(version):
    names = kernel.playbooks_for(version)
    return discover_skills(tuple(((kernel.BRAIN_CLIENT / "skills" / name / "SKILL.md").read_bytes(), True) for name in names))


@pytest.mark.parametrize("version", ["p12", "p11"])
def test_every_tool_a_brain_playbook_holds_back_is_named_on_its_catalog_line(version):
    skills = _playbooks(version)
    catalog = render_catalog(skills)
    tools = set(kernel.brain_tool_names())
    seen = {}
    for skill in skills:
        for name in skill.tools:
            assert name in tools, f"{skill.name} holds back {name}, which the brain does not have"
            seen.setdefault(name, []).append(skill.name)   # a tool may be offered by several playbooks: opening any one offers it
        if skill.tools:
            assert skill.family, f"{skill.name} holds tools back but names no family"
            line = next(row for row in catalog.splitlines() if f"<name>{skill.name}</name>" in row)
            assert all(name in line for name in skill.tools) and f'family="{skill.family}"' in line, line
    assert not {"invoke_skill", "skill_view", "skill_search"} & set(seen), "the skill tools themselves are never held back"
