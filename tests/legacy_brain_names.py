"""The names of the tools each retired brain version sent (BRAIN-SPEC section 9.6), as plain data.

The legacy prompt tests (p5 to p9 rendering rules) need a tool-name list to render against. They used to build the names from the
legacy `make_brain_tools` factory; 05.74 removed that factory (the brain's tools are native declarations now), so the lists it
returned for each version are written out here, once, verbatim. They describe the legacy prompt's input, not a live tool set."""

_V0 = ["record_needs", "design_decision", "write_adr", "propose_spec", "update_briefing"]
_INTAKE = ["propose_golden_case", "crawl_website", "ingest_document", "make_knowledgebase", "learn_business_from_website",
           "search_knowledge", "fetch_passage", "run_agent_test", "eval_run"]
_CONNECTIONS = ["record_connection_need", "request_connection_test", "introspect_database", "propose_domain_tool"]

# prompt p8 and p9 (p8 added `propose_enhancement` in every version); v3 also had promote_to_eval after propose_golden_case
NAMES = {
    "v0": [*_V0, "propose_enhancement"],
    "v1": [*_V0, *_INTAKE, "propose_enhancement"],
    "v2": [*_V0, *_INTAKE, *_CONNECTIONS, "propose_enhancement"],
    "v3": [*_V0, "propose_golden_case", "promote_to_eval", *_INTAKE[1:], *_CONNECTIONS, "propose_enhancement"],
}
# prompt p7 and earlier sent no `propose_enhancement`
NAMES_P7 = {version: [name for name in names if name != "propose_enhancement"] for version, names in NAMES.items()}


_RESEARCH = ["research_search", "research_read", "research_compare", "research_what_is_built"]


def names(version: str, prompt_version: str = "p9", research: bool = False) -> list[str]:
    """The tool names the factory sent. `research=True` is a ResearchStore handed in: the four research tools come before
    `propose_enhancement` (p8 and later)."""
    out = list((NAMES_P7 if prompt_version in ("p5", "p6", "p7") else NAMES)[version])
    if research:
        at = out.index("propose_enhancement") if "propose_enhancement" in out else len(out)
        out[at:at] = _RESEARCH
    return out
