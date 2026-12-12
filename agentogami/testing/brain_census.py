"""05.17: inspect the actual default, legacy and explicit opt-in brain surface."""
from dataclasses import dataclass


@dataclass(frozen=True)
class BrainToolClassification:
    name: str
    legacy: bool
    native: bool
    effect: str | None
    pending: str | None = None
    opt_in_effect: str | None = None
    legacy_effect: str | None = None
    capability: bool = False   # held through an enabled capability (knowledge, quality, tasks, exec), not this module


def brain_tool_census() -> tuple[BrainToolClassification, ...]:
    """Spec 05 product-ux row 05.17, D134/135/163; no activation or execution.

    Legacy closures retain the adapter's READ/unknown classes. Missing designer
    migrations stay explicit, even where their capability prerequisite exists.
    """
    from brain import kernel
    from agentogami.kernel.compose.tools import collect_bindings
    native = {binding.spec.name: binding.spec.effect.value for binding in collect_bindings([kernel.MODULE])}
    document = {binding.spec.name: binding.spec.effect.value
                for binding in collect_bindings(["brain.document_tools"])}
    reads = {"search_knowledge", "fetch_passage", "research_search", "research_read", "research_compare", "research_what_is_built"}
    # Names the legacy closures still carry that are no longer pending: the packaged brain holds them natively now, as module
    # tools or as its capabilities' tools, and CLASSES states their class.
    migrated = {"ingest_document", "record_connection_need", "introspect_database", "propose_domain_tool", "run_agent_test",
                "eval_run"}
    pending = {
        "promote_to_eval": "05.55", "propose_golden_case": "replaced by propose_cases (04.96)",
        "crawl_website": "replaced by propose_pages and ingest_pages (05.38)", "make_knowledgebase": "retired (05.38)",
        "learn_business_from_website": "retired (05.38)", "request_connection_test": "replaced by test_connection (04.88)",
        "propose_enhancement": "05.17 remaining document migration",
    }
    capability = set(CLASSES) - set(native)
    legacy = reads | set(pending) | migrated | {"record_needs", "design_decision", "write_adr", "propose_spec", "update_briefing"}
    return tuple(BrainToolClassification(name, name in legacy, name in native,
        native.get(name) or (CLASSES[name][0] if name in capability else None) or ("read" if name in reads else None)
        # RF-22: the three notes the p10 rollback still offers keep their class when this process runs p11
        or (P10_ONLY_CLASSES[name][0] if name in P10_ONLY_CLASSES else None),
        pending.get(name) if name not in native and name not in capability else None, document.get(name),
        ("read" if name in reads else "unknown") if name in legacy else None, name in capability)
        for name in sorted(legacy | set(native) | capability))


# 05.17 / T05.38c: the effect class and approval kind of EVERY tool the packaged brain holds (module and capability), as the
# assembled production composition resolves them. A new tool with no entry, an entry the brain no longer has, and a changed
# class each fail `classification_problems`; the designer's tools (record_connection_need, test_connection,
# introspect_database, propose_connector, propose_domain_tool, propose_pages, ingest_pages, ingest_document, remove_source,
# get_page_selection, suggest_pages, propose_cases, run_agent_test, eval_run, propose_agent_ops, improvement_step, ask_critic,
# read_agent_quality, record_weekly_check, get_sample_world, propose_named_query) and the home reads (list_my_agents,
# read_inbox_summary; BF.2) and offer_actions are named here on purpose.
CLASSES = {
    'approve_quality_fixture': ('write_idempotent', 'never'),   # Under the build approval
    'approve_quality_set': ('write_idempotent', 'never'),
    'publish_quality_change': ('write_idempotent', 'always'),   # option T: a later version, its own card
    'ask_critic': ('read', 'never'),
    'attach_task': ('write_idempotent', 'never'),
    'brain.build_agent': ('write_reconcilable', 'always'),
    'check_spec': ('read', 'never'),
    'create_task': ('write_idempotent', 'when'),
    'edit_candidate': ('write_idempotent', 'never'),
    'eval_run': ('write_reconcilable', 'never'),   # Under the build approval
    'fetch_passage': ('read', 'never'),
    'get_page_selection': ('read', 'never'),
    'suggest_pages': ('read', 'never'),   # 05.59: the brain's pick for the client's page-choice card; reads and records nothing
    'get_sample_world': ('read', 'never'),
    'improvement_step': ('read', 'never'),
    'ingest_document': ('write_unsafe', 'never'),
    'ingest_pages': ('write_unsafe', 'never'),
    'introspect_database': ('read', 'never'),
    'try_named_query': ('read', 'never'),      # RF-18: checks a draft query, then reads real rows of a dedicated login (brain/trial_tools.py)
    'try_connector_read': ('read', 'never'),   # RF-18: one GET of a staged connector; a write operation is refused
    'list_my_agents': ('read', 'never'),   # BF.2: the person's agents, as Home shows them
    'list_tasks': ('read', 'never'),
    'offer_actions': ('read', 'never'),   # The Home hand-off card (start_build only; brain/home_tools.py)
    'propose_agent_ops': ('write_idempotent', 'never'),
    'propose_cases': ('write_idempotent', 'never'),
    'propose_connector': ('write_idempotent', 'never'),
    'propose_domain_tool': ('write_idempotent', 'never'),
    'propose_named_query': ('write_idempotent', 'never'),
    'propose_pages': ('read', 'never'),
    'propose_skill': ('write_idempotent', 'always'),
    'propose_spec': ('write_idempotent', 'never'),
    'read_agent_quality': ('read', 'never'),   # BF.2/BF.4: the latest self-test as facts (one tool, brain/home_tools.py)
    'read_artifact': ('read', 'never'),
    'read_inbox_summary': ('read', 'never'),   # BF.2: what waits for the person
    'remove_source': ('write_unsafe', 'never'),   # P70: the client's removal selection is the approval, as for ingest
    'read_task': ('read', 'never'),
    'record_connection_need': ('write_idempotent', 'never'),
    'record_needs': ('write_idempotent', 'never'),
    'record_weekly_check': ('write_idempotent', 'never'),
    'research_compare': ('read', 'never'),
    'research_read': ('read', 'never'),
    'research_search': ('read', 'never'),
    'research_what_is_built': ('read', 'never'),
    'review_feedback': ('read', 'never'),
    'revise_task': ('write_idempotent', 'when'),
    'run_agent_test': ('write_reconcilable', 'never'),
    'run_code': ('execute', 'when'),
    'run_in_sandbox': ('execute', 'when'),
    'search_artifact': ('read', 'never'),
    # The brain's playbooks are pinned skills; the skills capability's loader (04.21).
    'invoke_skill': ('read', 'never'),
    'search_knowledge': ('read', 'never'),
    'search_sessions': ('read', 'never'),
    'set_auto_resume': ('write_idempotent', 'when'),
    'set_task_state': ('write_idempotent', 'never'),
    'stage_quality_fixture': ('write_idempotent', 'never'),
    'stage_quality_set': ('write_idempotent', 'never'),
    'test_connection': ('read', 'never'),
    'test_scaffold': ('execute', 'when'),
    'todo_write': ('write_idempotent', 'never'),
    'transition_quality_case': ('write_idempotent', 'always'),
    'update_knowledge_map': ('write_idempotent', 'never'),
    'update_lessons': ('write_idempotent', 'never'),
    # RF-22 (B8): the designer's part of PROJECT.md; a governed write with no card, like the other notes (optional).
    'update_project': ('write_idempotent', 'never'),
    'ws_edit': ('write_idempotent', 'never'),
    'ws_glob': ('read', 'never'),
    'ws_grep': ('read', 'never'),
    'ws_list': ('read', 'never'),
    'ws_read': ('read', 'when'),
    'web_fetch': ('read', 'never'),   # W8: our own fetch, WaterCrawl scraping when it fails
    'web_search': ('read', 'never'),   # W8: WaterCrawl, a per-run cap
    'ws_write': ('write_idempotent', 'never'),
}


# R5 (STUDY-2026-11 5, 9): the retrieval capability's own knowledge tools, by the one list of their names
# (agentogami/capabilities/retrieval/structure.py:KNOWLEDGE_TOOL_NAMES), each a dispatch READ with no approval. The packaged brain mounts the
# capability with `tier=None` until R7b sets a tier, so it still holds only search_knowledge and fetch_passage and CLASSES above lists
# only those; R7b moves list_knowledge, get_outline and find_mentions into CLASSES in the commit that gives the brain those tools.
# tests/capabilities/test_retrieval_structure_tools.py checks this table against the real specs of tier 'full'.
RETRIEVAL_CLASSES = {
    'search_knowledge': ('read', 'never'),
    'fetch_passage': ('read', 'never'),
    'list_knowledge': ('read', 'never'),
    'get_outline': ('read', 'never'),
    'find_mentions': ('read', 'never'),
    'read_around': ('read', 'never'),      # R6
    'read_section': ('read', 'never'),
    'read_pages': ('read', 'never'),
}


# RF-22 (B8): the three notes update_project replaced. The brain holds them only under the p10 rollback prompt (brain/kernel.py
# gates them by prompt version), so they are classified for p10 and are not in CLASSES, which describes the shipped p11 brain.
P10_ONLY_CLASSES = {
    'design_decision': ('write_idempotent', 'never'),
    'update_briefing': ('write_idempotent', 'never'),
    'write_adr': ('write_idempotent', 'never'),
}


# WS-A (docs/use-cases/CLAUDE-CODE-STUDY.md section 3.3): the project tree's two reads, offered only at p12 (brain/kernel.py).
P12_ONLY_CLASSES = {
    'project_list': ('read', 'never'),
    'project_read': ('read', 'never'),
    # RF-18b: the trial of the unbuilt draft, offered only at p12 (brain/kernel.py): no card (owner, 2026-11-14); review round 1, I2:
    # WRITE_RECONCILABLE as eval_run, since a trial makes durable runs, a world and spend and is found again by its lookup
    'try_draft': ('write_reconcilable', 'never'),
}


P13_NOT_HELD = frozenset({'todo_write', 'run_agent_test'})   
# The designer's optional checklist, held from p13 on (p13l and p14 inherit it): a read that writes nothing and is never asked
P13_ONLY_CLASSES = {
    'update_checklist': ('read', 'never'),
    'find_connection': ('read', 'never'),   # The ready connections' lookup (agentogami/connections.py), read only
}
# The tools only the lean profile p14 holds (brain/kernel.py gates each on the prompt); test_scaffold is p13's already.
P14_ONLY_CLASSES = {
    'load_agent': ('write_idempotent', 'never'),   # The folder becomes the typed draft through the batch path, no card
    'try_agent': ('write_reconcilable', 'never'),   # Real runs of the unbuilt draft, every write faked, no card (as try_draft)
    'run_exam': ('write_idempotent', 'never'),   # The final self-test in one call; its five steps are dispatched children
    'find_plugins': ('read', 'never'),   # The plugin library, read only
}


def classes_for(prompt_version: str) -> dict:
    """The census for a brain prompt: p11 holds update_project; p10 holds the three earlier note tools instead. p12 (RF-23)
    holds p11's tools and, since WS-A, the project tree's two reads, and since RF-18b try_draft."""
    if prompt_version == 'p14':
        # P14 holds p13's tools and its own (it offers fewer, `brain.tool_text.P14_TOOLS`; hosts/wiring.py narrows the design run)
        return {**classes_for('p13'), **P14_ONLY_CLASSES}
    if prompt_version in ('p13', 'p13l'):   # P13l holds p13's tools, some of them behind a skill
        # P13's brain holds no todo_write and no run_agent_test (its spec switches both off; brain/kernel.py)
        return {**{name: row for name, row in {**CLASSES, **P12_ONLY_CLASSES}.items() if name not in P13_NOT_HELD}, **P13_ONLY_CLASSES}
    if prompt_version == 'p12':
        return {**CLASSES, **P12_ONLY_CLASSES}
    if prompt_version == 'p11':
        return CLASSES
    return {**{name: row for name, row in CLASSES.items() if name != 'update_project'}, **P10_ONLY_CLASSES}


def classification_problems(specs, prompt_version: str | None = None) -> list[str]:
    """Differences between the census table and the tools' resolved ToolSpecs (name -> spec); empty when they agree. The table
    is the one for the prompt this process runs (`brain.tool_text.PROMPT`) unless `prompt_version` names one."""
    from brain.tool_text import PROMPT
    CLASSES = classes_for(prompt_version or PROMPT)
    problems = []
    for name in sorted(set(specs) - set(CLASSES)):
        problems.append(f'{name}: not classified in the census')
    for name in sorted(set(CLASSES) - set(specs)):
        problems.append(f'{name}: classified but the brain does not hold it')
    for name in sorted(set(CLASSES) & set(specs)):
        got = (specs[name].effect.value, specs[name].approval.kind)
        if got != CLASSES[name]:
            problems.append(f'{name}: census says {CLASSES[name]}, the tool is {got}')
    return problems
