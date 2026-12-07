"""`agentogami package` checks pinned skills at the client root, as the host's start check does.

Before, `package._load` ran pure validation only, which refuses every pinned skill ("require verification at the
trusted client or released library root"), so a client with playbooks (the brain's) could never be packaged.
Precautions: the shipped minimal example, copied; a skill pinned by its real content hash loads; the same skill edited
after pinning is refused with the usual one line, which echoes no file content.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from agentogami.hosts.package import PackageError, _load
from agentogami.kernel.compose.skill_pins import skill_tree_pin

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "assist_minimal"


def _skilled(tmp_path: Path) -> Path:
    root = tmp_path / "client"
    shutil.copytree(EXAMPLE, root, ignore=shutil.ignore_patterns("__pycache__"))
    skill = root / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: Use when testing.\n---\nSteps.\n", encoding="utf-8")
    spec = yaml.safe_load((root / "agent.yaml").read_text(encoding="utf-8"))
    spec["skills"] = [{"path": "skills/demo", "hash": skill_tree_pin(skill), "listed": True}]
    (root / "agent.yaml").write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    return root


def test_a_correctly_pinned_skill_packages(tmp_path):
    client = _load(_skilled(tmp_path), "dev")
    assert [entry.path for entry in client.spec.skills] == ["skills/demo"]


def test_a_skill_edited_after_pinning_is_refused(tmp_path):
    root = _skilled(tmp_path)
    (root / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: Use when testing.\n---\nOther.\n",
                                                        encoding="utf-8")
    with pytest.raises(PackageError) as refused:
        _load(root, "dev")
    assert "agentogami check" in str(refused.value) and "Other." not in str(refused.value)
