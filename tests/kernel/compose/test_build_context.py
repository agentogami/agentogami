"""04.02 BuildContext: governed roles, secret-at-use, and contained paths (spec 04 Contracts/R3;
design sections 4.1 and 12.2; spec 01 BuildContext/SecretResolver). No tools or requests execute.
"""
from __future__ import annotations

from pathlib import Path
import os
import subprocess
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic_ai.models.test import TestModel

from agentogami.contracts import BuildContext, GovernanceBypass, SecretRef, SpecRejected
from agentogami.kernel.compose import capabilities
from agentogami.kernel.gateway import GovernedModel
from agentogami.testing.db import run_async
from compose_harness import DictSecrets


class Config(BaseModel):
    count: int = 2


def context(tmp_path: Path, **changes: Any) -> Any:
    implementation = getattr(capabilities, "CapabilityBuildContext", None)
    assert implementation is not None, "compose must provide the BuildContext implementation"
    kwargs = dict(config=Config(), binding={"auth": {"secret": "fake/rotating"}}, env="dev",
                  models={}, secrets=DictSecrets({"fake/rotating": "fake-first-0402"}), root=tmp_path)
    kwargs.update(changes)
    return implementation(**kwargs)


def governed(role: str) -> GovernedModel:
    # Access only: no request, admission or unit of work is called by constructing this gateway model.
    return GovernedModel(TestModel(), role=role, budget=None, units=None,
                         bound=lambda *args: None, cost=lambda *args: None)  # type: ignore[arg-type]


def test_build_context_gives_only_governed_models_by_role(tmp_path: Path) -> None:
    model = governed("judge")
    ctx = context(tmp_path, models={"judge": model})
    assert isinstance(ctx, BuildContext)
    assert ctx.store is None, "custom capabilities receive files, never a table store"
    assert ctx.models("judge") is model
    with pytest.raises(SpecRejected):
        ctx.models("missing")
    for raw in (TestModel(), "openai:gpt-4.1", object()):
        with pytest.raises(GovernanceBypass):
            context(tmp_path, models={"main": raw})
    for forbidden in ("database", "db", "policy", "events", "provider", "raw_client"):
        assert not hasattr(ctx, forbidden)


def test_build_context_secret_resolves_at_use_and_observes_rotation(tmp_path: Path) -> None:
    resolver = DictSecrets({"fake/rotating": "fake-first-0402"})
    ctx = context(tmp_path, secrets=resolver)
    assert resolver.resolved == []
    first = run_async(ctx.secret(SecretRef(secret="fake/rotating")))
    resolver._values["fake/rotating"] = "fake-second-0402"
    second = run_async(ctx.secret(SecretRef(secret="fake/rotating")))
    assert first.reveal() == "fake-first-0402" and second.reveal() == "fake-second-0402"
    assert resolver.resolved == ["fake/rotating", "fake/rotating"]
    assert "fake-first-0402" not in repr(ctx) and "fake-second-0402" not in repr(ctx)


@pytest.mark.parametrize("escape", ["../outside", "a/../../outside", "/outside", "C:\\outside", "C:outside", "\\outside", "~/outside"])
def test_build_context_path_resolution_refuses_escapes(tmp_path: Path, escape: str) -> None:
    ctx = context(tmp_path)
    with pytest.raises(SpecRejected):
        ctx.resolve_path(escape)
    assert ctx.resolve_path("data/new.txt") == (tmp_path / "data" / "new.txt").resolve()
    assert ctx.resolve_path("data\\new.txt") == (tmp_path / "data" / "new.txt").resolve()


def test_build_context_isolates_its_binding_from_the_callers_dict(tmp_path: Path) -> None:
    binding = {"auth": {"secret": "fake/rotating"}}
    ctx = context(tmp_path, binding=binding)
    binding["auth"]["secret"] = "fake/changed"
    assert ctx.binding["auth"]["secret"] == "fake/rotating"
    with pytest.raises(TypeError):
        ctx.binding["auth"]["secret"] = "fake/changed"


def test_build_context_canonical_path_refuses_filesystem_link_escape(tmp_path: Path) -> None:
    root, outside = tmp_path / "client", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    link = root / "data"
    if os.name == "nt":
        # A directory junction needs no symlink privilege; its target is this test's own folder.
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    ctx = context(root)
    with pytest.raises(SpecRejected):
        ctx.resolve_path("data/new.txt")
    assert outside.is_dir(), "containment validation never alters the outside directory"
