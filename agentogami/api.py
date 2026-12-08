"""`agentogami.api`, the one module a client imports (design §4.5 L353; work item 02.72; spec 02
dispatch-policy §5 row 02.72). A client's tools and calling code take every agentogami name from here,
and nothing from the kernel, the SDK or the legacy core (`agentogami check` reports a direct import).

- `tool`: dispatch's native tool form, `@tool(ToolSpec(...))` on `async def f(action: AuthorizedAction,
  ctx: ToolContext) -> ToolOutcome` (design §12.2 L1230–1255; `kernel/dispatch/native.py`). It is not
  the legacy `agentogami.tools.tool`.
- `ToolSpec`, `EffectClass`, `AuthorizedAction`, `ToolContext`, `ToolOutcome` and `Lookup`: what a tool
  declares, receives and returns (design §5 L379–463, L1230–1231); `RunStatus`: a run's status, which
  calling code reads (L465).
- `NEVER` and `ALWAYS`: the approval rules "never" and "always" (L393). The design imports `ALWAYS`
  (L1230, L1246) and names no constant for "never", which a READ tool needs: `NEVER` is its mirror.
- `LookupFound`, `LookupAbsent`, `LookupIndeterminate`, `LookupResumable`: validated lookup variants
  a client constructs (03.14). `Lookup` is their discriminated union annotation.
- `SpecReport`, `Refusal`, `render_json`: the existing offline validation findings and canonical
  JSON renderer (05.48). A report describes findings; trusted validation and preparation
  stay with their existing host owners.
- `NativeToolLostResponseFixture`: the existing lazy native conformance declaration (05.48,
  ). Declaring a fixture retains its exact callback and setup without executing either.
- `volatile`: `@volatile` on `async def f(identity, messages) -> str | None`, the client's volatile state (layer 7;
  work items 02.97 and 02.02 part b; `kernel/context/volatile.py`), read before every model request. the
  text is stated in the conversation and kept there (stored with the request it came with, and sent there again on every
  later request), and stated again only when it changes; a text that changes on every step grows the history by the whole
  text each step, so keep values that move on every call out of it. It sits in one of the client's `tools.modules`, as its tools do;
  compose collects it, at most one per composition. The brain renders its stage, briefing and needs with it. The
  marker lives in, or is imported into, a module that declares a tool: a module with only a marker is refused as
  declaring no tool.

- `SecretRef` (A1-02): a secret's name as the deploy file writes it (`{secret: name}`), never a value. A client's
  own services module (its `agentogami.services` entry, `hosts/services.py`) lists the references its deps factory may resolve in
  `SECRETS = (SecretRef(secret="acme_token"),)`; the factory's resolver resolves those and no other. Contracts' own class,
  re-exported.

- `sanitize_error`, `StreamRedactor`, `register_secret_value` and `looks_like_secret`: the one error sanitizer and the stream
  redaction helpers a product module needs (05.48, (a)); the same objects as `adapters/http/sanitize.py` and
  `kernel/events/redact.py`, re-exported, not copied. `looks_like_secret(text)` is the static credential-pattern test.

- Item 05.49 (the brain package, contracts MINOR, style): what the brain package takes from the core
  now that it imports only this module. `SpecRef` and `SpecRejected` (contracts); the BuildSpec authoring surface
  (`BUILDSPEC_OPTIONAL_CARDS`, `BUILDSPEC_DIAL_DEFAULTS`, `resolve_buildspec`, `buildspec_defaults`, `buildspec_diff`,
  `buildspec_built_status`, `buildspec_not_built_cards`, `buildspec_auto_enabled_reasons`, `buildspec_archetypes`,
  `check_buildspec_limit`, `validate_buildspec_input`, `CARD_CAPABILITIES`) which are `agentogami.buildspec_schema`'s and
  `agentogami.buildspec_compile`'s own objects; the capability catalog (`capability_catalog()`) and the memory index and
  scan the workspace store reuses (`INDEX_CAPS`, `IndexFile`, `SessionIndex`, `scan_memory_content`,
  `FILE_READ_MAX_BYTES`); `core_version()`; and the host's check pipeline (`check_agent`, `ClientFiles`,
  `ClientFileMissing`, `check_environment`, `load_client`, `HostSettings`, `SettingsError`). The last group loads the
  database driver and the provider SDKs, and the memory names must not load a disabled capability, so those resolve on first
  use (`__getattr__`), never by `import agentogami.api`.

Names are added here only with the work item that gives a client a use for them (`serve`: 02.40).
Kernel modules and hosts never import this module (`.importlinter`, contract 6).
"""

from agentogami.contracts import ApprovalAlways as _ApprovalAlways
from agentogami.contracts import ApprovalNever as _ApprovalNever
from agentogami.contracts import (
    AgentSpec, Profile, RunIdentity, ToolBinding,
    AuthorizedAction, CancellationToolContext, CitationToolContext, EffectClass, Lookup, LookupAbsent, LookupFound,
    LookupIndeterminate, LookupResumable, Passage, Retriever, RunStatus, SecretRef, TenantScope, ToolContext, ToolOutcome, ToolSpec,
)
from agentogami.buildspec_schema import BuildSpecError
from agentogami.buildspec_compile import (
    BuildSpecCompileError, CompileMeta, MappingEntry, MappingReport, McpToolRecord, ToolEffect, to_agentspec,
)
from agentogami.check_reports import SpecReport, render_json
from agentogami.validation_reports import Refusal
from agentogami.kernel.dispatch.fixtures import NativeToolLostResponseFixture
from agentogami.kernel.context.volatile import volatile
from agentogami.kernel.dispatch import tool
from agentogami.adapters.sql.kept import kept_read
from agentogami.adapters.http.sanitize import sanitize_error
from agentogami.kernel.events.redact import StreamRedactor, looks_like_secret, register_secret_value
from agentogami.contracts import SpecRef, SpecRejected
from agentogami._version import __version__ as _core_version
from agentogami.buildspec_compile import CARD_CAPABILITIES
from agentogami.buildspec_compile import _validated_input as validate_buildspec_input
from agentogami.buildspec_schema import OPTIONAL_CARDS as BUILDSPEC_OPTIONAL_CARDS
from agentogami.buildspec_schema import _DIAL_DEFAULTS as BUILDSPEC_DIAL_DEFAULTS
from agentogami.buildspec_schema import _check_limit as check_buildspec_limit
from agentogami.buildspec_schema import auto_enabled_reasons as buildspec_auto_enabled_reasons
from agentogami.buildspec_schema import built_status as buildspec_built_status
from agentogami.buildspec_schema import list_archetypes as buildspec_archetypes
from agentogami.buildspec_schema import not_built_cards as buildspec_not_built_cards
from agentogami.buildspec_schema import resolve as resolve_buildspec
from agentogami.buildspec_schema import resolved_defaults as buildspec_defaults
from agentogami.buildspec_schema import spec_diff as buildspec_diff
from agentogami.capabilities.catalog import CATALOG as _CATALOG


def core_version() -> str:
    """The core release this process runs (`agentogami/_version.py`, the one version source)."""
    return _core_version


def scan_memory_content(content: str) -> str | None:
    """The memory capability's strict content scan (`agentogami.capabilities.memory.safety`), looked up at the call, so the
    capability stays unloaded until a scan runs and a test that replaces the scan still takes effect."""
    from agentogami.capabilities.memory import safety

    return safety._scan_memory_content(content)


def capability_catalog():
    """The capability catalog composition reads: capability id -> descriptor (`agentogami.capabilities.catalog.CATALOG`)."""
    return _CATALOG


# The host's check pipeline loads SQLAlchemy and the provider SDKs, the tasks capability's file text module reaches
# the host through lazy imports, and the memory capability must not load while it is disabled, so these names are resolved
# on first use (PEP 562) and `import agentogami.api` stays light (tests/test_api_surface.py; the `api-loads-no-driver-or-sdk` and `kernel-imports-no-web-framework` contracts).
_LAZY_NAMES = {
    "check_agent": ("agentogami.hosts.check", "check_agent"),
    "ClientFiles": ("agentogami.hosts.client", "ClientFiles"),
    "ClientFileMissing": ("agentogami.hosts.client", "ClientFileMissing"),
    "check_environment": ("agentogami.hosts.client", "check_environment"),
    "load_client": ("agentogami.hosts.client", "load_client"),
    "HostSettings": ("agentogami.hosts.settings", "HostSettings"),
    "SettingsError": ("agentogami.hosts.settings", "SettingsError"),
    "FILE_READ_MAX_BYTES": ("agentogami.capabilities.tasks.file_text", "MAX_READ_BYTES"),
    # the memory capability must not load when it is disabled (tests/capabilities/test_catalog.py: tasks-only parts)
    "INDEX_CAPS": ("agentogami.capabilities.memory.index", "INDEX_CAPS"),
    "IndexFile": ("agentogami.capabilities.memory.index", "IndexFile"),
    "SessionIndex": ("agentogami.capabilities.memory.index", "SessionIndex"),
}


def __getattr__(name: str):
    target = _LAZY_NAMES.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    value = getattr(importlib.import_module(target[0]), target[1])
    globals()[name] = value
    return value

NEVER = _ApprovalNever()
ALWAYS = _ApprovalAlways()

__all__ = [
    "AgentSpec",
    "Profile",
    "RunIdentity",
    "ToolBinding",
    "BuildSpecError",
    "BuildSpecCompileError",
    "CompileMeta",
    "MappingEntry",
    "MappingReport",
    "McpToolRecord",
    "ToolEffect",
    "to_agentspec",
    "SpecReport",
    "Refusal",
    "render_json",
    "NativeToolLostResponseFixture",
    "ALWAYS",
    "NEVER",
    "AuthorizedAction",
    "CitationToolContext",
    "CancellationToolContext",
    "EffectClass",
    "Lookup",
    "LookupAbsent",
    "LookupFound",
    "LookupIndeterminate",
    "LookupResumable",
    "Passage",
    "Retriever",
    "RunStatus",
    "SecretRef",
    "TenantScope",
    "ToolContext",
    "ToolOutcome",
    "ToolSpec",
    "tool",
    "kept_read",
    "sanitize_error",
    "StreamRedactor",
    "register_secret_value",
    "looks_like_secret",
    "volatile",
    "SpecRef",
    "SpecRejected",
    "core_version",
    "CARD_CAPABILITIES",
    "validate_buildspec_input",
    "BUILDSPEC_OPTIONAL_CARDS",
    "BUILDSPEC_DIAL_DEFAULTS",
    "check_buildspec_limit",
    "buildspec_auto_enabled_reasons",
    "buildspec_built_status",
    "buildspec_archetypes",
    "buildspec_not_built_cards",
    "resolve_buildspec",
    "buildspec_defaults",
    "buildspec_diff",
    "capability_catalog",
    "INDEX_CAPS",
    "IndexFile",
    "SessionIndex",
    "scan_memory_content",
    "FILE_READ_MAX_BYTES",
    "check_agent",
    "ClientFiles",
    "ClientFileMissing",
    "check_environment",
    "load_client",
    "HostSettings",
    "SettingsError",
]
