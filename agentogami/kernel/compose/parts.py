"""Checked capability object assembly (04.03; spec 04 R2-R10; design sections 4.1, 5 and 10).

The host supplies the catalog and package root. Build receives detached checked config,
governed models and its own deploy slice (04.33 adds retrieval destination bindings).
No I/O, discovery, grants, table handle or provider client is supplied here.
"""

from __future__ import annotations

import importlib
import inspect
import re
from collections.abc import Mapping
from pathlib import Path

from pydantic_ai.toolsets import AbstractToolset

from agentogami.contracts import (
    AgentSpec, ArtifactStore, CapabilityParts, CapabilityStore, Instruction, SecretResolver, SpecRejected, ToolBinding, ToolSpec, ToolsetBinding,
)
from agentogami.kernel.compose.capabilities import CapabilityBuildContext, CheckedCapability
from agentogami.kernel.compose.construction import capability_refusals
from agentogami.kernel.compose.deploy import DeploySpec
from agentogami.kernel.compose.validation import _contributed_tools
from agentogami.kernel.dispatch.spill import RESERVED_TOOL_NAMES
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.gateway import GovernedEmbedder, GovernedModel


_MODULE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")

# Ported from hermes-agent@0a374d167 hermes_cli/plugins.py:PluginContext.register_tool
# (L457-497), with changes: registration is declarative and compose owns the guarded path;
# no plugin override, mutable host facade or warn-and-skip registration is accepted.
def build_parts(
    checked: Mapping[str, CheckedCapability], *, spec: AgentSpec, deploy: DeploySpec,
    models: Mapping[str, GovernedModel | GovernedEmbedder], secrets: SecretResolver, root: Path,
    execution: _ExecutionBinding | None = None,
    stores: Mapping[str, CapabilityStore] | None = None,
    task_artifacts: ArtifactStore | None = None,
    memory=None,
    verification=None,
    quality=None,
    pr=None,
    skills=None,
    woocommerce=None,
    retrieval=None,
    knowledge_refs=None,
    knowledge=None,
    code_sandbox=None,
    email=None,
    _dry: bool = False,
) -> dict[str, CapabilityParts]:
    """The checked parts of each capability. `_dry` (`Composer.validate_build`): the design check runs this same
    function before any build card. A descriptor that cannot build without the run's own handles (models, stores, a host
    port) is left to the build, which judges it; a named refusal (`_checked_parts`) or a missing dependency still refuses."""
    result: dict[str, CapabilityParts] = {}
    # spec_hash sorts mapping keys; assembly must not depend on the original YAML key order.
    for capability_id in sorted(checked):
        item = checked[capability_id]
        try:
            if item.config is None or item.problems:
                raise TypeError("capability was not checked")
            binding = deploy.capabilities.get(capability_id)
            # Host-only handle: an unrelated descriptor named tasks receives none.
            shipped_tasks = (capability_id == "tasks" and task_artifacts is not None
                             and item.descriptor is importlib.import_module(
                                 "agentogami.capabilities.tasks.descriptor").descriptor)
            shipped_ver = (capability_id == "ver" and verification is not None
                           and item.descriptor is importlib.import_module(
                               "agentogami.capabilities.ver.descriptor").descriptor)
            shipped_exec = (capability_id == "exec"
                            and item.descriptor is importlib.import_module(
                                "agentogami.capabilities.exec.descriptor").descriptor)
            shipped_quality = (capability_id == "quality" and quality is not None
                               and item.descriptor is importlib.import_module(
                                   "agentogami.capabilities.quality.descriptor").descriptor)
            shipped_woo = (capability_id == "woocommerce" and woocommerce is not None
                           and item.descriptor is importlib.import_module(
                               "agentogami.capabilities.woocommerce.descriptor")._SHIPPED_DESCRIPTOR)
            shipped_retrieval = (capability_id == "retrieval" and retrieval is not None
                and item.descriptor is importlib.import_module(
                    "agentogami.capabilities.retrieval.descriptor")._SHIPPED_DESCRIPTOR)
            # 96-R: a quality-enabled spec's host handle for authentic knowledge SourceRefs reaches
            # only the shipped retrieval descriptor type (a host-injected instance included).
            shipped_refs = (capability_id == "retrieval" and knowledge_refs is not None
                and type(item.descriptor) is importlib.import_module(
                    "agentogami.capabilities.retrieval.descriptor").RetrievalDescriptor)
            # 05.38: the host's ingest/search binding reaches only the shipped knowledge descriptor.
            shipped_knowledge = (capability_id == "knowledge" and knowledge is not None
                and item.descriptor is importlib.import_module(
                    "agentogami.capabilities.knowledge.descriptor")._SHIPPED_DESCRIPTOR)
            # S1 / the host's code sandbox port reaches only the shipped code_sandbox descriptor.
            shipped_code_sandbox = (capability_id == "code_sandbox" and code_sandbox is not None
                and item.descriptor is importlib.import_module("agentogami.capabilities.code_sandbox.descriptor").descriptor)
            # The host's mail account binding reaches only the shipped email descriptor.
            shipped_email = (capability_id == "email" and email is not None
                and item.descriptor is importlib.import_module("agentogami.capabilities.email.descriptor")._SHIPPED_DESCRIPTOR)
            ctx = CapabilityBuildContext(config=item.config.model_copy(deep=True),
                                         binding={} if binding is None else binding.model_dump(mode="json"),
                                         env=deploy.environment, models=models, secrets=secrets, root=root,
                                         store=None if stores is None else stores.get(capability_id),
                                         _task_artifacts=task_artifacts if shipped_tasks else None,
                                         _verification=verification if shipped_ver else None,
                                         _quality=quality if shipped_quality else None,
                                         _pr=pr if shipped_exec else None,
                                         _skills=skills if shipped_exec else None,
                                         _woocommerce=woocommerce if shipped_woo else None,
                                         _retrieval=_audience_bound(retrieval, spec) if shipped_retrieval else None,
                                         _knowledge_refs=knowledge_refs if shipped_refs else None,
                                         _knowledge=knowledge if shipped_knowledge else None,
                                         _code_sandbox=code_sandbox if shipped_code_sandbox else None,
                                         _email=email if shipped_email else None,
                                         _with_web=capability_id == "code_sandbox" and "web" in checked,
                                         _installer=bool(shipped_exec and execution is not None
                                             and execution.permits('install_packages')),
                                         _scaffold=bool(shipped_exec and execution is not None
                                             and execution.permits('test_scaffold')))
            descriptor = item.descriptor
            if capability_id == "memory" and memory is not None and shipped_memory(item):
                descriptor = importlib.import_module("agentogami.capabilities.memory.descriptor").MemoryDescriptor(port=memory)
            result[capability_id] = _checked_parts(descriptor.build(ctx), spec=spec, deploy=deploy,
                                                   execution=execution, owner=capability_id,
                                                   _verifier=verification if shipped_ver else None)
        except _ContributedRefused as error:
            raise SpecRejected(error.report(f"capability {capability_id}")) from None
        except ModuleNotFoundError as error:
            # A missing dependency is a cause an operator can act on, and its module name is the only thing
            # reported: the message may carry config/credential text, and the name must itself look like a module.
            name = error.name
            if isinstance(name, str) and len(name) <= 100 and _MODULE_NAME.fullmatch(name):
                raise SpecRejected({"refusals": [f"capability {capability_id}: missing dependency {name}"]}) from None
            raise SpecRejected({"refusals": [f"capability {capability_id}: invalid build or capability parts"]}) from None
        except Exception:
            if _dry:
                continue   # needs what only the run has, or a fault the build reports itself: the build decides
            # Descriptor properties, validators and build code may disclose config/credential text.
            raise SpecRejected({"refusals": [f"capability {capability_id}: invalid build or capability parts"]}) from None
    return result


def _audience_bound(port, spec):
    """A host retrieval port that scopes reads per agent learns THIS spec's audience (an agent without a source list
    reads its whole workspace only when internal). A port without the hook (the 04.97 test world's pinned copy) is
    passed unchanged."""
    bind = inspect.getattr_static(type(port), "for_audience", None)
    return port if bind is None else port.for_audience(spec.audience)


class _ContributedRefused(Exception):
    """A contributed tool that `validate`'s own rule names (not an opaque build fault): its refusals say what to fix."""

    def __init__(self, refusals):
        super().__init__("contributed tool refused")
        self.refusals = tuple(refusals)

    def report(self, owner: str) -> dict:
        """The refusals as `validate`'s own report shape (rule, where, message, hint), the owner named in the message."""
        return {"refusals": [{"rule": item.rule, "where": item.where, "message": f"{owner}: {item.message}",
                              "hint": item.hint} for item in self.refusals]}


def shipped_memory(item):
    """Same identity check as shipped task handles; a name grants nothing."""
    return (item is not None and item.descriptor is
            importlib.import_module("agentogami.capabilities.memory.descriptor").descriptor)


def build_skill_parts(snapshots: tuple[tuple, ...],
                      *, spec: AgentSpec, deploy: DeploySpec,
                      execution: _ExecutionBinding | None = None, designer: bool = False) -> CapabilityParts:
    """04.21: fixed release loader, enabled only by top-level pinned skills.

    Like load_capabilities, the module string keeps the kernel independent of
    capability implementations. Verified bytes and virtual sandbox paths cross
    this seam; no host path, resource resolver, tool grant or provider handle does.
    """
    try:
        loader = importlib.import_module("agentogami.capabilities.skills.loader")
        return _checked_parts(loader.build_parts(snapshots, skill_search=spec.skill_search,
                                                 sandbox="code_sandbox" in spec.capabilities, designer=designer),
                              spec=spec, deploy=deploy, execution=execution)
    except _ContributedRefused as error:
        raise SpecRejected(error.report("skills")) from None
    except Exception:
        raise SpecRejected({"refusals": ["skills: invalid pinned skill metadata or contribution"]}) from None


def skill_gates(snapshots: tuple[tuple, ...]) -> dict[str, frozenset[str]]:
    """The tools the pinned skills hold back, each with the skills whose opening offers it (`on_demand.py`). From the
    same verified snapshots as `build_skill_parts`, through the loader's module string as there."""
    loader = importlib.import_module("agentogami.capabilities.skills.loader")
    return loader.tool_gates(loader.discover_skills(snapshots))


def _checked_parts(proposed: CapabilityParts, *, spec: AgentSpec, deploy: DeploySpec,
                   execution: _ExecutionBinding | None = None, _verifier=None, owner: str | None = None) -> CapabilityParts:
    """The same contribution checks for descriptors and the fixed skill loader."""
    if not isinstance(proposed, CapabilityParts):
        raise TypeError("build must return CapabilityParts")
    parts = CapabilityParts.model_validate({name: getattr(proposed, name) for name in CapabilityParts.model_fields})
    if parts.verifier is not _verifier:
        raise TypeError("verification requires the registered host reader")
    instructions = tuple(Instruction.model_validate({"layer": item.layer, "text": item.text})
                         for item in parts.instructions)
    # Layers 1/2 belong to platform/profile; 5/6 are structural. The request-tail
    # owner has no contribution port yet for dynamic layers 7/8 (retrieval/compaction).
    if any(item.layer not in (3, 4) for item in instructions):
        raise TypeError("unsupported capability instruction layer")
    if any(not callable(processor) for processor in parts.processors):
        raise TypeError("a history processor must be callable")
    if capability_refusals(parts.sdk_capabilities):
        raise TypeError("capability parts contain a forbidden SDK capability")
    tools = tuple(ToolBinding(spec=_tool_spec(binding.spec), fn=binding.fn, fixtures=binding.fixtures)
                  for binding in parts.tools)
    if any(not inspect.iscoroutinefunction(binding.fn) for binding in tools):
        raise TypeError("a native tool body must be async def, as @tool requires")
    toolsets = []
    declarations = list(tools)
    for binding in parts.toolsets:
        if not isinstance(binding.toolset, AbstractToolset):
            raise TypeError("toolset must be an SDK toolset")
        specs = tuple(_tool_spec(tool) for tool in binding.specs)
        toolsets.append(ToolsetBinding(toolset=binding.toolset, specs=specs))
        declarations.extend(ToolBinding(spec=tool, fn=binding.toolset.call_tool) for tool in specs)
    refused = _contributed_tools(spec, deploy.environment, declarations, execution=execution, owner=owner)
    if refused:
        # named (every rule, not only the reviewer's): the rules' own words name a tool and what it lacks,
        # never config or credential text, so the client and the designer can act on them
        raise _ContributedRefused(refused)
    return parts.model_copy(update={"tools": tools, "toolsets": tuple(toolsets), "instructions": instructions})


def _tool_spec(proposed: ToolSpec) -> ToolSpec:
    if not isinstance(proposed, ToolSpec):
        raise TypeError("a contributed tool must declare a ToolSpec")
    spec = ToolSpec.model_validate({name: getattr(proposed, name) for name in ToolSpec.model_fields})
    if spec.name in RESERVED_TOOL_NAMES:
        raise ValueError("a capability cannot shadow a kernel tool")
    return spec
