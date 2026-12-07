"""05.48/05.49: the pure authoring owner keeps its object identities and package data; the brain package's facade
(`brain.buildspec`, the former core module of that name) re-exports the same objects through `agentogami.api`."""

import importlib.util
from pathlib import Path


def test_legacy_buildspec_reexports_the_single_pure_authoring_owner():
    assert importlib.util.find_spec("agentogami.buildspec_schema") is not None, "missing pure authoring owner"
    from agentogami import buildspec_schema
    from brain import buildspec

    assert not (Path(buildspec_schema.__file__).parent / "buildspec.py").exists(), "05.49 moved it into the brain package"
    for name in (*buildspec.__all__, "_DIAL_DEFAULTS", "_check_limit"):
        assert getattr(buildspec, name) is getattr(buildspec_schema, name), name
    assert buildspec_schema.resolve.__module__ == "agentogami.buildspec_schema"
    assert not any(hasattr(buildspec_schema, name) for name in ("build", "_NoPerson", "agent_tool_names"))
    assert not any(hasattr(buildspec, name) for name in ("build", "_NoPerson", "agent_tool_names"))  # 05.73
    assert buildspec_schema._GRAPH_PATH == Path(buildspec_schema.__file__).resolve().parent / "data/card-graph.json"

    for name in buildspec_schema.list_archetypes():
        raw = buildspec_schema.load_archetype(name)
        resolved = buildspec_schema.resolve(raw)
        assert buildspec.resolve(raw) == resolved
        assert buildspec_schema.resolve(resolved) == resolved
        assert buildspec.resolved_defaults(resolved) == buildspec_schema.resolved_defaults(resolved)
