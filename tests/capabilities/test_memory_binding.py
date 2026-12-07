"""04.65 inert catalog, packaged capability and fixed ownership inputs."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agentogami.contracts import GuardViolation
from agentogami.capabilities.memory.adapter import WriteInput
from agentogami.capabilities.memory.descriptor import MemoryConfig, descriptor


def test_memory_unbound_catalog_descriptor_fails_closed():
    with pytest.raises(GuardViolation, match="trusted host folder bindings"):
        descriptor.build(SimpleNamespace(config=MemoryConfig()))


def test_memory_capability_is_in_explicit_wheel_package_list():
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
    root = Path(__file__).resolve().parents[2]
    metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert "agentogami.capabilities.memory" in metadata["tool"]["setuptools"]["packages"]


@pytest.mark.parametrize("extra", [{"owner": "another-user"}, {"members": ["u1"]},
                                   {"tenant": "another-tenant"}, {"client_id": "another-client"}])
def test_memory_write_arguments_cannot_supply_ownership_or_membership(extra):
    with pytest.raises(ValidationError):
        WriteInput.model_validate({"folder": "user", "path": "note.md", "content": "note", **extra})
