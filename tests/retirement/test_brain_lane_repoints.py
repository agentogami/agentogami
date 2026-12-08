"""Brain-lane guards: the limits the product modules own are pinned to their literal values, and the hosted-path containment rule holds.

(05.73 deleted the server, rag and the dry build, and 05.74 deleted the legacy layers and `agentogami/config.py`, so the guards that named
them retired: the "no importer of the deleted layers" scan is gone with the layers, and the limits are pinned as literals copied from
`config.py` before it was deleted. The hosted BuildSpec rules live in `ext/brain/hosted_spec.py`.)"""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def imported(path):
    found = set()
    for node in ast.walk(ast.parse((ROOT / path).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found |= {node.module + "." + alias.name for alias in node.names}
    return found


def test_the_hosted_rules_keep_a_symlinked_store_or_memory_path_inside_the_workspace(tmp_path):
    import os
    import pytest
    from agentogami.buildspec_schema import BuildSpecError
    from brain.hosted_spec import _workspace_bound_spec, _workspace_memory_path
    from brain.ext.workspace import WorkspaceStore
    store = WorkspaceStore(tmp_path / "w")
    wid = store.create("t1")
    spec = {"v": 1, "toggles": {}, "system_prompt": "x"}
    bound = _workspace_bound_spec(store, wid, spec, hosted=True, public=True)
    assert bound["store_path"].endswith(os.path.join("transcripts", "client.jsonl"))
    for escape in ("../../../etc/passwd", "/etc/passwd", "memory/other.jsonl"):
        with pytest.raises(BuildSpecError):
            _workspace_bound_spec(store, wid, {**bound, "store_path": escape}, hosted=True)
    memory = _workspace_memory_path(store, wid)
    assert memory.endswith(os.path.join("memory", "client-memory.jsonl"))
    link = tmp_path / "elsewhere.jsonl"
    link.write_text("x")
    (store._find(wid) / "memory").mkdir(exist_ok=True)
    os.symlink(link, store._find(wid) / "memory" / "client-memory.jsonl")
    with pytest.raises(BuildSpecError):
        _workspace_memory_path(store, wid)


# --------------------------------------------------------------------------- #
# 05.74 / 05.75 (brain lane): no legacy tool, type, protocol, config, model or provider layer
# --------------------------------------------------------------------------- #

def imported_at_import_time(path):
    """The modules a file imports when it is imported: its top-level statements, not the imports inside functions."""
    found = set()
    for node in ast.parse((ROOT / path).read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found |= {node.module + "." + alias.name for alias in node.names}
    return found


def test_the_research_store_reaches_no_client_surface_so_the_hosts_that_read_it_may_import_it():
    # contract `api-is-the-top` (hosts must not reach agentogami.api): since 05.49 the brain package is outside the root
    # contracts, so what is kept is the import-time half: importing ext.research (which hosts do) loads no agentogami.api.
    # Its two engine-version facts import `core_version` inside the function that states them ((a) style).
    assert "agentogami.api" not in imported_at_import_time("clients/brain/src/brain/ext/research.py")
    assert "agentogami.api" in imported("clients/brain/src/brain/ext/research.py")
    assert "agentogami.api" in imported("clients/brain/src/brain/ext/research_tools.py")


def test_the_four_research_tools_are_native_reads(tmp_path):
    from agentogami.api import EffectClass
    from brain.ext.research import ResearchStore
    from brain.ext.research_tools import make_research_tools
    tools = make_research_tools(ResearchStore(tmp_path / ".platform"))
    assert [t.spec.name for t in tools] == ["research_search", "research_read", "research_compare", "research_what_is_built"]
    assert {t.spec.effect for t in tools} == {EffectClass.READ}


def test_the_product_limits_keep_the_values_agentogami_config_pinned_before_05_74_deleted_it():
    # The design assistant states these numbers to the model and the compiler, the intake, the connection tester and the judge enforce
    # them: each owner module holds the literal value the legacy `agentogami/config.py` carried (the label discipline, REFERENCE-PARAMETERS).
    from agentogami import buildspec_limits
    from brain.ext import connections_limits, ingest_limits, judge_limits
    from brain import limits
    assert (buildspec_limits.SUBAGENT_HELPERS_MAX, buildspec_limits.SUBAGENT_PROMPT_MAX_CHARS) == (5, 2_000)
    # the brain states the compiler's helper bounds
    assert (limits.HELPERS_MAX, limits.HELPER_PROMPT_MAX_CHARS) == (
        buildspec_limits.SUBAGENT_HELPERS_MAX, buildspec_limits.SUBAGENT_PROMPT_MAX_CHARS)
    assert (limits.HELPER_MAX_TURNS, limits.HELPER_TIMEOUT_S, limits.HELPER_RETURN_TOKEN_CAP) == (25, 300.0, 1500)
    assert (limits.BRAIN_BRIEFING_MAX_CHARS, limits.BRAIN_NEEDS_MAX_CHARS) == (2_000, 8_000)
    assert limits.HOSTED_SYSTEM_PROMPT_MAX_BYTES == 64 * 1024
    assert (ingest_limits.RAG_RELEVANCE_FLOOR, ingest_limits.RAG_PREVIEW_CHARS) == (0.1, 800)
    assert (ingest_limits.INGEST_MAX_PAGES, ingest_limits.INGEST_MAX_DEPTH) == (200, 3)
    assert (ingest_limits.INGEST_MAX_FILE_BYTES, ingest_limits.INGEST_MAX_CORPUS_BYTES) == (25 * 1024 * 1024, 500 * 1024 * 1024)
    assert (ingest_limits.INGEST_FETCH_TIMEOUT_S, ingest_limits.INGEST_CHUNK_CHARS) == (30.0, 1_500)
    assert ingest_limits.INGEST_CONTENT_TYPES == frozenset({
        "text/html", "text/markdown", "text/plain", "text/csv", "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"})
    assert (connections_limits.CONNECTION_TEST_TIMEOUT_S, connections_limits.DB_SAMPLE_ROW_CAP) == (10.0, 20)
    assert (judge_limits.JUDGE_SAMPLE_COUNT, judge_limits.JUDGE_CALIBRATION_MIN_CASES,
            judge_limits.JUDGE_CALIBRATION_MIN_AGREEMENT) == (3, None, None)


def test_no_legacy_factory_or_decorator_is_left_in_the_brain_files():
    for path in ("clients/brain/src/brain/tools.py", "clients/brain/src/brain/records.py", "clients/brain/src/brain/draft_check.py",
                 "clients/brain/src/brain/kernel.py", "clients/brain/src/brain/ext/research.py"):
        text = (ROOT / path).read_text(encoding="utf-8")
        for needle in ("make_brain_tools", "PACKS_BY_VERSION", "@tool(name="):
            assert needle not in text.replace("`make_brain_tools`", ""), (path, needle)


def test_the_hosts_brain_module_builds_no_model_client():
    from agentogami.hosts import brain
    assert not hasattr(brain, "client_model_factory"), "05.75: the legacy activation factory had no production caller"
