"""T05.17: actual brain surface, explicit document-write migration boundary."""
from brain import kernel
from agentogami.testing.brain_census import brain_tool_census
from tests.legacy_brain_names import names as legacy_tool_names


def test_every_brain_tool_has_toolspec_and_write_fixture(tmp_path):
    census = brain_tool_census
    assert callable(census), "05.17 needs an exhaustive native/legacy brain tool census"
    inventory = census()
    # 05.74: the legacy factory (`make_brain_tools`) is gone; the census lists the names it sent. Those are the version-3 names
    # with every optional part on, plus the four research tools (tests/legacy_brain_names.py holds them as data).
    assert {row.name for row in inventory if row.legacy} == set(legacy_tool_names("v3", "p9", research=True))
    assert {row.name for row in inventory if row.native} == set(kernel.brain_tool_names())
    from agentogami.kernel.compose.tools import collect_bindings
    native = collect_bindings([kernel.MODULE])
    for binding in native:
        assert binding.spec.effect is not None
        if binding.spec.effect.value.startswith("write_"):
            [fixture] = binding.fixtures
            assert fixture.spec == binding.spec and fixture.callback is binding.fn
    pending = {row.name: row.pending for row in inventory if row.pending}
    assert pending["promote_to_eval"] == "05.55", "the one designer tool still to come"
    rows = {row.name: row for row in inventory}
    # 05.17 / 05.38: classified now, natively: the module's own tools and the capabilities' (knowledge, quality)
    for name, effect in (("propose_domain_tool", "write_idempotent"), ("record_connection_need", "write_idempotent"),
                         ("introspect_database", "read"), ("eval_run", "write_reconcilable"), ("run_agent_test", "write_reconcilable"),
                         ("ingest_document", "write_unsafe"), ("propose_cases", "write_idempotent")):
        assert rows[name].effect == effect and rows[name].pending is None, name
    assert {name for name, row in rows.items() if row.capability} >= {"eval_run", "run_agent_test", "propose_cases", "ingest_pages"}
    assert all(row.effect is not None or row.pending for row in inventory)
    # D134's stage-3 governed file writes replace the stage-2 READ aliases.
    from brain import document_tools
    assert all(getattr(document_tools, name).spec.effect.value == "write_idempotent"
        for name in ("record_needs", "design_decision", "write_adr", "update_briefing", "update_project"))
    # RF-22: at p11 the kernel offers update_project in place of the three (their bindings stay for p10 and replay); a p12 process
    # (the default since 2026-11-19) offers p12's own binding of it, which takes the new arguments (brain/p12_writes.py)
    from brain import tool_text
    assert kernel.record_needs is document_tools.record_needs
    if tool_text.PROMPT in tool_text.P12_SURFACE:
        from brain.p12_writes import update_project_p12
        assert kernel.update_project is update_project_p12 and kernel.update_project.spec.name == "update_project"
    else:
        assert kernel.update_project is document_tools.update_project
    assert not any(hasattr(kernel, name) for name in ("design_decision", "write_adr", "update_briefing"))
    assert "workspace.notes" in kernel.brain_agentspec().policy.roles["client"]


def test_brain_census_distinguishes_opt_in_document_writes_from_current_read_records():
    from brain import document_tools
    from agentogami.contracts import ToolBinding
    documents = {name: value for name, value in vars(document_tools).items() if isinstance(value, ToolBinding)}
    assert set(documents) == {"record_needs", "design_decision", "write_adr", "update_briefing", "update_lessons",
                            "update_knowledge_map", "update_project"}
    rows = {row.name: row for row in brain_tool_census()}
    for name, binding in documents.items():
        assert getattr(rows[name], "opt_in_effect", None) == binding.spec.effect.value, "census omits the opt-in native document binding"
        offered = name not in ("design_decision", "write_adr", "update_briefing")    # RF-22: p10-only at p11
        if name == "update_project":
            from brain import tool_text
            from brain.p12_writes import update_project_p12
            binding = update_project_p12 if tool_text.PROMPT in tool_text.P12_SURFACE else binding   # p12 offers its own binding (new arguments)
        assert rows[name].effect == "write_idempotent" and (getattr(kernel, name) is binding if offered
                                                            else not hasattr(kernel, name))
        assert rows[name].pending is None
