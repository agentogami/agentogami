"""Private pure host compilation shared by compose reports and durable builds.

Metadata is person-owned; policy is the deployment's existing
object. No registration, publication, workspace mutation or authority lookup.
"""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace

from agentogami.buildspec_compile import CompileMeta, MappingEntry, MappingReport, to_agentspec
from agentogami.contracts import AgentSpec, McpAllowEntry, _thaw
from agentogami.kernel.compose import load_profile
from agentogami.hosts.kept_queries import capture_kept_queries, stage_kept_query


def kept_query_candidate(binding, query) -> dict:
    """04.88(5): inert canonical data; only the existing build may activate it.

    Reuse the reviewed NamedQuery and SqlBinding identity, including companion
    SSH custody. No credential resolution, tool registration or executable
    model-written source is part of making a candidate.
    """
    from agentogami.adapters.sql.kept import _candidate
    return _candidate(binding, query)


@dataclass(frozen=True)
class BuildMeta(CompileMeta):
    """A host build's compile record: the public `CompileMeta` and the main role's fallback chain, the deployment's for a
    new build (`built_agent_base.fallbacks_for`). Kept on the host side, so the public record and its surface are unchanged; the
    host's own compile (`_compile_candidate`) puts the chain on the agent, and the build's metadata records it (`fallback`, written
    only when there is one), so a restore compiles to the spec it was built as. Empty: model only, as every build before it."""

    fallback: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        object.__setattr__(self, "fallback", tuple(self.fallback))


def _kept_query_meta(meta, records):
    from brain.ext.workspace import WorkspaceError
    modules = dict(meta.tool_modules)
    for record in records:
        key = (record['name'], record['registered_version'])
        if key in modules and modules[key] != record['module']:
            raise WorkspaceError('kept query conflicts with trusted tool module')
        modules[key] = record['module']
    return replace(meta, tool_modules=modules)


def _candidate_meta(proposed: dict, meta: CompileMeta, deployment_spec: AgentSpec) -> CompileMeta:
    """Snapshot only immutable deployment bindings, never proposal configuration.

    A selected server requests its existing approved allowlist. Private legacy
    records retain their established injection seam; deployment records win
    where the selected server is already configured there.
    """
    block = proposed.get("mcp")
    servers = block.get("servers") if isinstance(block, Mapping) else None
    names = {server.get("name") for server in servers if isinstance(server, Mapping)
             and isinstance(server.get("name"), str)} if isinstance(servers, list) else set()
    mcp = dict(meta.mcp_tools)
    for name in names & deployment_spec.mcp.keys():
        mcp[name] = deployment_spec.mcp[name].allow
    # 05.18: the deployment's governed embedding role travels with its retrieval configuration (04.84 store).
    return replace(meta, capability_configs=deployment_spec.capabilities,
                   skill_pins=deployment_spec.skills, mcp_tools=mcp,
                   embedding=deployment_spec.models.get("embedding"))


def _metadata_manifest(meta: CompileMeta) -> dict:
    """Complete canonical-copy input for both durable manifest captures."""
    return {"name": meta.name, "version": meta.version, "model": meta.model,
        "max_output_tokens": meta.max_output_tokens, "profile": meta.profile.value, "audience": meta.audience,
        "tool_modules": [{"name": name, "version": version, "module": module}
            for (name, version), module in sorted(meta.tool_modules.items())],
        "mcp_tools": {server: {name: (record.model_dump(mode="json")
            if isinstance(record, McpAllowEntry) else asdict(record)) for name, record in sorted(records.items())}
            for server, records in sorted(meta.mcp_tools.items())},
        "capability_configs": _thaw(meta.capability_configs),
        "skill_pins": [pin.model_dump(mode="json") for pin in meta.skill_pins],
        # RF-02: only when the build had it; a record from before has no key and restores without it.
        **({"summarizer": meta.summarizer.model_dump(mode="json")} if meta.summarizer is not None else {}),
        # Only when the build had a chain; a record from before has no key and restores model-only.
        **({"fallback": list(meta.fallback)} if getattr(meta, "fallback", ()) else {})}


def _compile_candidate(proposed: dict, meta: CompileMeta,
                       deployment_spec: AgentSpec) -> tuple[AgentSpec, MappingReport]:
    meta = _candidate_meta(proposed, meta, deployment_spec)
    compiled, mapping = to_agentspec(proposed, meta)
    raw = compiled.model_dump(mode="json")
    raw["policy"] = deployment_spec.policy.model_dump(mode="json")
    numbers = load_profile(compiled.profile).run_limits(compiled)
    maximum = load_profile(deployment_spec.profile).run_limits(deployment_spec)
    raw["limits"]["per_run"] = {
        "model_requests": min(numbers.model_requests, maximum.model_requests),
        "tool_calls": min(numbers.tool_calls, maximum.tool_calls),
        "active_time_s": min(numbers.active_time_s, maximum.active_time_s),
        "deadline": f"{min(numbers.deadline_s, maximum.deadline_s)}s",
    }
    budget = compiled.budget.per_run
    ceiling = deployment_spec.budget.per_run
    raw["budget"]["currency"] = compiled.budget.currency or deployment_spec.budget.currency
    raw["budget"]["per_run"] = str(min(ceiling, ceiling if budget is None else budget))
    chain = getattr(meta, "fallback", ())
    if chain and not raw["models"]["main"].get("fallback"):
        # The host build's chain for the agent's model (a BuildSpec names no model, so none of its own)
        raw["models"]["main"]["fallback"] = list(chain)
        mapping = mapping.model_copy(update={"entries": (*mapping.entries, MappingEntry(
            key="meta.fallback", to="agentspec:models.main.fallback",
            note="the deployment's fallback chain for the built agent's model, used when its provider fails",
            value=list(chain)))})
    return AgentSpec.model_validate(raw), mapping


def refuse_unlisted_knowledge(spec: AgentSpec, deploy) -> None:
    """A BuildSpec cannot say which sources an agent reads, so a customer-facing agent it turns search over the
    local store on for is refused, at the build and at the Composition check alike (it would read nothing). An internal
    agent without a list reads its own workspace; an index the deployment serves over HTTP keeps its own scope; the
    typed draft's add_knowledge always lists its sources. A restore (rollback_service) re-registers history unchanged.
    The reason is bare: it names the rule, never a next step."""
    from agentogami.buildspec_schema import BuildSpecError
    retrieval = spec.capabilities.get("retrieval")
    if spec.audience == "internal" or retrieval is None or retrieval.get("sources") is not None:
        return
    hosted = deploy.capabilities.get("retrieval")
    if hosted is not None and retrieval.get("index") in hosted.indexes:
        return
    raise BuildSpecError("a customer agent's knowledge needs a source list")
