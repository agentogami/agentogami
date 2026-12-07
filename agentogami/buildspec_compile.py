"""The BuildSpec -> AgentSpec compiler (work item 02.94; spec 01 section 4.5; as amended by ).

BuildSpec stays Studio's authoring format: `resolve()` lives in the pure `agentogami.buildspec_schema` owner,
re-exported unchanged by `agentogami.buildspec_schema` beside its legacy runtime factory.
`to_agentspec(buildspec, meta)` compiles one into agentogami's `AgentSpec` (never `pydantic_ai.AgentSpec`) and a
`MappingReport` that says, for every BuildSpec key, where it went: a path of the AgentSpec, the deploy file, the
`Principal`, the report, the provenance or the compiler's input check. Nothing is dropped silently, and a
`_SPEC_KEYS` key with no mapping here is refused by name.

It is pure: it writes nothing and calls no network, database, clock or model (it reads the card graph, as
`resolve()` does). It sits outside the kernel and imports only `agentogami.contracts` and `agentogami.buildspec_schema`:
compose accepts only an `AgentSpec`, and this module is not part of it.

`meta` is what a person's records give, never the BuildSpec: the agent's name and saved version, its profile
(`assist` unless a person chose another: the compiler never picks `act`), its model, and the tools a
person approved, each registered tool's module and each allowlisted MCP tool's pin, scopes and effect class.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import unquote_plus

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError

from agentogami import buildspec_schema as buildspec
from agentogami.buildspec_schema import BuildSpecError
from agentogami.contracts import (AgentSpec, EffectClass, LocalSkillSpec, McpAllowEntry, ModelRoleSpec, Profile, SecretRef,
                                SharedSkillSpec)

# (4) reuses the detector AgentSpec validation runs (work item 01.06), so a BuildSpec and an AgentSpec
# refuse the same literals: one pattern list, ported there from hermes-agent@0a374d167 agent/redact.py. The
# names are private to contracts; no second copy is written here.
from agentogami.refusals import refusal_errors
from agentogami.contracts import _freeze, _is_deploy_config_key, _key_leaks, _looks_like_opaque_credential, _text_leak, _thaw

__all__ = [
    "CARD_CAPABILITIES",
    "BuildSpecCompileError",
    "CompileMeta",
    "MappingEntry",
    "MappingReport",
    "McpToolRecord",
    "ToolEffect",
    "to_agentspec",
]

# Where a report entry says a key went: `agentspec:<path>`, `deploy:<path>` (deploy/<env>.yaml, design section
# 12.2 L1212-1225), `principal:<field>` (the host decides it, spec 01 L59), or one of these.
DEPLOY = "deploy:"
REPORT = "report"  # no home: kept here for a person to read
PROVENANCE = "provenance"  # stays in the BuildSpec, beside the AgentSpec's snapshot
INPUT_CHECK = "input-check"  # read by resolve() to check the BuildSpec
UNSET = "unset"  # the BuildSpec leaves it out

# Actual shipped descriptor ids only. Skills and MCP are top-level pinned
# declarations; legacy planning/delegation/execution cards have no supported
# customer mapping. No capability alias can create an implementation.
CARD_CAPABILITIES: Mapping[str, str] = MappingProxyType(
    {
        "external_memory": "memory",
        "rag_quality": "retrieval",
        "proactive_triggers": "trg",
        # 05.18 (design section 10.4, 04.60-04.63; section 10.3, 04.53): the cards map onto the capabilities that
        # implement them. Neither grants anything: `delegation` needs the deployment's exact child pins and a depth
        # only the dev research stack allows (validate's `delegation-depth`), and `exec` needs the operator profile
        # and an explicitly internal audience (validate's `exec-capability`). Where a deployment cannot
        # give that, validate refuses by rule; the compiler never picks a profile or an audience.
        "subagents": "delegation",
        "code_mode": "exec",
    }
)
# A capability that requires another (`CapabilityDescriptor.requires`), which the compiler must then supply from the
# deployment's trusted configuration too. The compiler may not import capabilities, so the one edge is written here
# and `tests/kernel/compose/test_buildspec_compile.py` checks it against the descriptor.
_CAPABILITY_REQUIRES: Mapping[str, tuple[str, ...]] = MappingProxyType({"exec": ("tasks",)})
_CARD_NOTES = MappingProxyType(
    {
        "skills": "top-level skills selected from approved immutable pins",
        "external_memory": "the memory capability (design section 10.2 L1018)",
        "rag_quality": "the retrieval capability over the local knowledge store (04.84); its config names an index, "
        "and the deployment's governed embedding role comes with it",
        "subagents": "the delegation capability (design section 10.4); its helpers come from subagents, its child pins from "
        "the deployment's trusted configuration, and validate allows a positive depth only in dev under research",
        "code_mode": "the exec capability: its tools are EXECUTE, which needs profile operator and an explicitly internal "
        "audience (design section 10.3)",
        "mcp_auth": "top-level MCP server allowlists from approved immutable pins",
        "planning_tools": "the planning capability (design section 10.2); plan mode is its config's (spec 04)",
        "inwindow_memory": "the planning capability: the same plan tool as planning_tools (buildspec.build)",
        "proactive_triggers": "the trg capability with its exact deployment configuration",
    }
)

# Each dial: where it goes when set, and what holds when it is not.
_DIALS = MappingProxyType(
    {
        "max_turns": (
            "agentspec:limits.per_run.model_requests",
            "turns a run, one model request each; resolve() keeps it at or under DIAL_CEILINGS",
            "compose's default for the profile (02.92)",
        ),
        "max_wall_clock_s": (
            "agentspec:limits.per_run.active_time_s",
            "seconds a run is active; resolve() keeps it at or under DIAL_CEILINGS",
            "compose's default for the profile (02.92)",
        ),
        "max_cost_usd": (
            "agentspec:budget.per_run",
            "US dollars a run, in brake mode (design section 9.2: only brake is built); resolve() keeps it at or under DIAL_CEILINGS",
            "compose's default for the profile (02.92)",
        ),
        "window_tokens": (
            "deploy:providers.<provider>.models.<model>.window",
            "the deployment's model catalog holds each model's window; validate checks its floor",
            "the deployment's model catalog gives the window",
        ),
        "max_tokens_hard": (
            REPORT,
            "a stop on a run's total tokens: AgentSpec has no such limit, and models.<role>.max_output_tokens "
            "limits one response, so it is not that",
            "no stop on a run's total tokens",
        ),
    }
)

# The keys of one legacy MCP server entry (`agentogami/ext/mcp.py:MCPServerSpec`), and those that say where it
# runs: the deploy file's (design section 12.2 L1221).
_MCP_SERVER_KEYS = frozenset(
    {"name", "kind", "trusted", "command", "args", "cwd", "env", "url", "headers", "timeout_s", "connect_timeout_s"}
)
_MCP_DEPLOY_KEYS = MappingProxyType(
    {
        "kind": "text",
        "command": "text",
        "args": "a list of texts",
        "cwd": "text",
        "url": "text",
        "timeout_s": "a number of seconds",
        "connect_timeout_s": "a number of seconds",
    }
)


def _is_shape(value: object, shape: str) -> bool:
    if shape == "text":
        return isinstance(value, str)
    if shape == "a list of texts":
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    return isinstance(value, (int, float)) and not isinstance(value, bool)


_RAG_KEYS = MappingProxyType({"hosted_url": "deploy:retrieval.url", "api_key": "deploy:retrieval.api_key"})
_SANDBOX_KEYS = frozenset({"tier", "workspace"})
_TOOL_RECORD_KEYS = frozenset({"name", "version"})

# What a key would grant. Write power, approvals, profiles, effect classes, scopes, roles and server
# trust come from a record a person owns, never from a spec (roles only narrow, and the compiler emits
# none). Pattern from codex@a956835 codex-rs/core/src/agent/role.rs:AgentRoleOverrides (L37-49) and
# apply_role_to_config (L95-113): a role carries a closed set of overrides, and a feature it names can only
# be switched off; here a key that could switch power on is refused wherever it appears.
_GRANTS = MappingProxyType(
    {
        "trusted": "server trust",
        "profile": "a profile",
        "effect": "an effect class",
        "effect_class": "an effect class",
        "read_only": "an effect class",
        "destructive": "an effect class",
        "approval": "an approval mode",
        "approvals": "an approval mode",
        "requires_approval": "an approval mode",
        "needs_permission": "an approval mode",
        "scopes": "scopes",
        "roles": "roles",
        "grants": "a grant",
        "permissions": "a grant",
        "policy": "a policy",
    }
)
# The maps whose keys a person names freely, an MCP server's headers and environment: not settings.
_FREE_MAP = re.compile(r"^mcp\.servers\.[0-9]+\.(headers|env)$")
# The BuildSpec's secret slots, which hold only a reference. In the environment, a key that names a
# secret or an environment binding (the contracts' `_is_deploy_config_key`) is one too, and so is every header
# (a header's name can hide a credential: `X-Custom-Auth-Header`, `Proxy-Authorization`).
_SECRET_SLOTS = frozenset({"rag.api_key"})
_REFERENCES_ONLY = (
    "a BuildSpec holds references only: put the value in deploy/<env>.yaml and write "
    '{"secret": "<name>"} here'
)
# Where a value is a URL or a command line, which cannot hold a reference: a credential in either goes to
# deploy/<env>.yaml (design section 12.2 L1221).
_DEPLOY_ONLY = "a BuildSpec holds references only: put the credential in deploy/<env>.yaml"
_DEPLOY_URL = re.compile(r"^(?:mcp\.servers\.[0-9]+\.url|rag\.hosted_url)$")
_COMMAND_ARGS = re.compile(r"^mcp\.servers\.[0-9]+\.args$")
# Query parameters that carry a credential whatever their vendor: opaque tokens, OAuth codes and signatures
# that no prefix pattern recognizes. A name `_is_deploy_config_key` flags counts too. Pattern from
# hermes-agent@0a374d167 agent/redact.py:_SENSITIVE_QUERY_PARAMS (L82-87, itself marked there as ported from
# nearai/ironclaw#2529), with _canonical_url_param_name (L742: decode the name up to three rounds, fold its case)
# and _STRICT_URL_PARAM_RE (L557: a parameter follows `?`, `#`, `&` or `;`), the strict mode `redact_cdp_url`
# (L765) uses for endpoint URLs; our own list of names, and a match refuses the BuildSpec where Hermes masks it.
_SENSITIVE_QUERY_PARAMS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "auth",
        "client_secret",
        "code",
        "id_token",
        "jwt",
        "key",
        "password",
        "refresh_token",
        "secret",
        "session",
        "sig",
        "signature",
        "token",
        "x-amz-signature",
        "x-goog-signature",
    }
)
_URL_PARAM = re.compile(r"[?#&;]([^=?#&;\s]+)=")


class BuildSpecCompileError(BuildSpecError):
    """A BuildSpec that cannot compile to an AgentSpec. The message names the key and the rule, never the
    value: a refused value may be the secret it refuses."""


@dataclass(frozen=True)
class McpToolRecord:
    """One MCP tool a person allowlisted, from a record they own: the pin of its
    definition, the scopes a caller needs, and its effect class if they declared one. `None` compiles to
    `unknown`, asked on every call."""

    schema: str
    scopes: tuple[str, ...] = ()
    effect: EffectClass | None = None


@dataclass(frozen=True)
class CompileMeta:
    """What a person's records give the compiler, never the BuildSpec.

    `name` and `version`: Studio's agent id and saved version. `profile`: `assist` unless a person chose
    another. `model` (`provider:model`) and `max_output_tokens`: the main role, which no BuildSpec key
    names. `tool_modules`: each registered tool's approved module, keyed by (name, integer version)
    (05.18). A name-only record cannot approve an arbitrary version, and
    `tools.modules` brings every tool of a module, not only the one named. `mcp_tools`: each allowlisted MCP
    tool, by server and tool name. `embedding`: the deployment's own governed embedding role (04.83), which the
    retrieval capability over the 04.84 store needs; it is copied from the trusted deployment spec, never named by a
    BuildSpec (05.18). `audience`: `customer` unless a person's recorded
    build-time choice says `internal`; like `profile`, no BuildSpec key can set it, and the compiler
    never chooses it (the host that reads the recorded choice passes it here). `capability_configs` also carries the delegation and
    exec configurations (and exec's `tasks`) that the deployment's own spec declares; without them `subagents` and
    `code_mode` are refused, as every other card without its trusted binding. `summarizer` (RF-02): the role that makes a built agent compact a long
    conversation, which the host gives a new build (`hosts/built_agent_base.default_compile_meta`) and records with the build,
    so that restoring a version builds the spec it was built as; no BuildSpec key names it."""

    name: str
    version: str
    model: str
    max_output_tokens: int
    profile: Profile = Profile.ASSIST
    tool_modules: Mapping[tuple[str, int], str] = field(default_factory=dict)
    mcp_tools: Mapping[str, Mapping[str, McpToolRecord | McpAllowEntry]] = field(default_factory=dict)
    capability_configs: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    skill_pins: tuple[SharedSkillSpec | LocalSkillSpec, ...] = ()
    embedding: ModelRoleSpec | None = None
    audience: Literal["customer", "internal"] = "customer"
    summarizer: ModelRoleSpec | None = None

    def __post_init__(self) -> None:
        # Reuse the contracts' canonical JSON freeze/thaw, including nested
        # values. A frozen dataclass alone does not freeze caller-owned maps.
        configs = TypeAdapter(dict[str, dict[str, JsonValue]]).validate_python(_thaw(self.capability_configs))
        pins = TypeAdapter(tuple[SharedSkillSpec | LocalSkillSpec, ...]).validate_python(self.skill_pins)
        object.__setattr__(self, "capability_configs", _freeze(configs))
        object.__setattr__(self, "skill_pins", pins)
        object.__setattr__(self, "tool_modules", MappingProxyType(dict(self.tool_modules)))
        object.__setattr__(self, "mcp_tools", MappingProxyType({server: MappingProxyType({
            name: (McpAllowEntry.model_validate(record.model_dump(mode="json"))
                   if isinstance(record, McpAllowEntry) else
                   McpToolRecord(record.schema, tuple(record.scopes), record.effect))
            for name, record in records.items()}) for server, records in self.mcp_tools.items()}))


class _ReportRecord(BaseModel):
    """The report's records: frozen, an unknown key refused, and no input in an error (as
    `agentogami/kernel/compose/validation.py:_ReportRecord`)."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class MappingEntry(_ReportRecord):
    """Where one key went. `key` is the dotted BuildSpec key (`dials.max_turns`, `mcp.servers.0.url`) or a
    `meta.*` field; `to` is `agentspec:<path>`, `deploy:<path>`, `principal:<field>`, `report`, `provenance`,
    `input-check` or `unset`; `value` is carried for a person to act on where the AgentSpec cannot hold it (a
    deploy detail, the principal, the provenance), and is never a secret: only a reference passes."""

    key: str
    to: str
    note: str
    value: Any = None


class ToolEffect(_ReportRecord):
    """An allowlisted MCP tool's effect class, and whether a person declared it."""

    server: str
    tool: str
    effect: EffectClass
    declared: bool
    note: str


class MappingReport(_ReportRecord):
    """What the compiler did with every key (spec 01 section 4.5: nothing is dropped silently)."""

    entries: tuple[MappingEntry, ...]
    tools: tuple[ToolEffect, ...] = ()

    def keys(self) -> frozenset[str]:
        """The top-level keys the entries cover (`meta` for the meta's fields)."""
        return frozenset(entry.key.split(".", 1)[0] for entry in self.entries)


def to_agentspec(spec: Mapping[str, Any], meta: CompileMeta) -> tuple[AgentSpec, MappingReport]:
    """Compile a BuildSpec into an AgentSpec and its mapping report. Raises `BuildSpecError` (resolve()'s
    input check) or `BuildSpecCompileError`."""
    resolved = _validated_input(spec)
    compiler = _Compiler(spec, resolved, meta)
    for mapper in _MAPPERS.values():
        mapper(compiler)
    return compiler.finish()


def _validated_input(spec: Mapping[str, Any]) -> dict[str, Any]:
    """The compiler's pure input/policy checks, before any platform metadata is needed."""
    unmapped = sorted(set(buildspec._SPEC_KEYS) - set(_MAPPERS))
    if unmapped:
        raise BuildSpecCompileError(
            f"BuildSpec key(s) {unmapped} have no mapping to AgentSpec (spec 01 section 4.5): add one to "
            "buildspec_compile._MAPPERS; a key is never dropped silently"
        )
    if not isinstance(spec, Mapping):
        raise BuildSpecCompileError("a BuildSpec is a JSON object")
    _refuse_literals(spec)  # (4), before resolve() can quote a value in its own message
    _refuse_grants(spec)  # (1), after secret-shaped path keys are refused
    resolved = buildspec.resolve(spec)
    unbuilt = buildspec.not_built_cards(resolved)
    if unbuilt:
        raise BuildSpecCompileError(f"card(s) {unbuilt} are declared but not built: no capability exists for them")
    return resolved


def _refuse_grants(node: object, where: str = "") -> None:
    """Refuse the first key, at any depth, that would grant power. `trusted: false` grants
    nothing and passes (the legacy default, agentogami/ext/mcp.py:MCPServerSpec)."""
    if isinstance(node, Mapping):
        free = bool(_FREE_MAP.match(where))
        for key, child in node.items():
            here = f"{where}.{key}" if where else str(key)
            grant = _GRANTS.get(key.lower()) if isinstance(key, str) and not free else None
            if grant and not (key == "trusted" and child is False):
                raise BuildSpecCompileError(
                    f"{here}: a BuildSpec cannot grant {grant}: write power, approvals, profiles, "
                    "effect classes, scopes, roles and server trust come from a record a person owns; remove the key"
                )
            _refuse_grants(child, here)
    elif isinstance(node, list):
        for index, child in enumerate(node):
            _refuse_grants(child, f"{where}.{index}")


def _is_reference(node: object) -> bool:
    """A `{secret: <name>}` reference, the deploy file's form (contracts `SecretRef`)."""
    return isinstance(node, Mapping) and set(node) == {"secret"}


def _url_has_credential_param(url: str) -> bool:
    """True if a URL's query or fragment has a parameter whose name says it carries a credential."""
    start = re.search(r"[?#]", url)
    for raw in _URL_PARAM.findall(url[start.start() :] if start else ""):
        name = raw
        for _ in range(3):  # a name may be percent-encoded, even twice
            decoded = unquote_plus(name)
            if decoded == name:
                break
            name = decoded
        folded = name.casefold()
        if (
            folded in _SENSITIVE_QUERY_PARAMS
            or folded.replace("-", "_") in _SENSITIVE_QUERY_PARAMS
            or _is_deploy_config_key(name)
        ):
            return True
    return False


def _credential_arg(args: list[object]) -> int | None:
    """The index of the first command-line argument that gives the value of a flag named like a credential
    (`--api-key X`, `--token=X`), or None. A flag followed by another flag has no value."""
    for index, arg in enumerate(args):
        if not isinstance(arg, str) or not arg.startswith("-"):
            continue
        flag, equals, inline = arg.lstrip("-").partition("=")
        if not _is_deploy_config_key(flag):
            continue
        if equals and inline:
            return index
        following = args[index + 1] if index + 1 < len(args) else None
        if not equals and isinstance(following, str) and not following.startswith("-"):
            return index + 1
    return None


def _refuse_literals(spec: Mapping[str, Any]) -> None:
    """Refuse a key or a value that holds a secret, a connection string with its credential or an
    environment reference, and a secret slot that holds anything but a reference: a rag key, an MCP header,
    an environment value that looks like a credential or that its name marks, a URL's credential parameter
    and the value of a credential flag in a command line. A message names the slot, never the value (a key
    that leaks is shown as `<redacted key>`)."""
    found = _key_leaks(spec)
    if found:
        raise BuildSpecCompileError(f"{found[0]}; {_REFERENCES_ONLY}")

    def walk(node: object, where: str) -> None:
        if isinstance(node, Mapping):
            if _is_reference(node):
                try:
                    SecretRef.model_validate(dict(node))
                except ValidationError:
                    raise BuildSpecCompileError(f"{where}: a reference names its secret, as text") from None
            match = _FREE_MAP.match(where)
            group = match.group(1) if match else None  # "headers", "env" or None
            for key, child in node.items():
                here = f"{where}.{key}" if where else str(key)
                slot = here in _SECRET_SLOTS or (
                    group is not None and (group == "headers" or _is_deploy_config_key(str(key)))
                )
                if slot and not _is_reference(child):
                    why = "is a header, whose name can hide a credential" if group == "headers" else "names a secret"
                    raise BuildSpecCompileError(f"{here}: {why}, so it holds a reference; {_REFERENCES_ONLY}")
                if group == "env" and isinstance(child, str) and _looks_like_opaque_credential(child):
                    raise BuildSpecCompileError(
                        f"{here}: looks like a credential, so it holds a reference; {_REFERENCES_ONLY}"
                    )
                walk(child, here)
        elif isinstance(node, list):
            secret_arg = _credential_arg(node) if _COMMAND_ARGS.match(where) else None
            if secret_arg is not None:
                raise BuildSpecCompileError(
                    f"{where}.{secret_arg}: gives the value of a flag that names a secret or an environment "
                    f"binding; {_DEPLOY_ONLY}"
                )
            for index, child in enumerate(node):
                walk(child, f"{where}.{index}")
        elif isinstance(node, str):
            # Prose rules for every text: a URL or a path is a deploy detail the report may carry, but a
            # credential, a connection string with its password or an environment reference never is.
            why = _text_leak(node, prose=True)
            if why:
                raise BuildSpecCompileError(f"{where}: {why}; {_REFERENCES_ONLY}")
            if _DEPLOY_URL.match(where) and _url_has_credential_param(node):
                raise BuildSpecCompileError(
                    f"{where}: has a query parameter that carries a credential; {_DEPLOY_ONLY}"
                )

    walk(spec, "")


class _Compiler:
    """One compile: the AgentSpec's sections as they fill, and the report's entries."""

    def __init__(self, raw: Mapping[str, Any], resolved: Mapping[str, Any], meta: CompileMeta) -> None:
        self.raw = raw
        self.resolved = resolved
        self.meta = meta
        self.enabled = frozenset(resolved["enabled_cards"])
        self.entries: list[MappingEntry] = []
        self.tools: list[ToolEffect] = []
        self.instructions = ""
        self.per_run: dict[str, Any] = {}
        self.budget: dict[str, Any] = {}
        self.capabilities: dict[str, dict[str, Any]] = {}
        self.skills: list[dict[str, Any]] = []
        self.unsupported: set[str] = set()
        self.modules: list[str] = []
        self.mcp: dict[str, dict[str, Any]] = {}
        self.max_depth: int | None = None
        self.embedded = False
        self.parent_tools: set[str] = set()  # the tools a helper may list
        self.profile = Profile(meta.profile)
        self.add("meta.name", "agentspec:name", "Studio's agent id, from a person's record", meta.name)
        self.add("meta.version", "agentspec:version", "the saved version", meta.version)
        self.add(
            "meta.profile",
            "agentspec:profile",
            "a person's choice, assist by default: the compiler never picks act",
            self.profile.value,
        )
        if meta.audience != "customer":
            self.add(
                "meta.audience",
                "agentspec:audience",
                "a person's recorded build-time choice, customer by default: no BuildSpec key can set it",
                meta.audience,
            )
        self.add(
            "meta.model",
            "agentspec:models.main",
            "no BuildSpec key names a model or an output limit",
            {"model": meta.model, "max_output_tokens": meta.max_output_tokens},
        )

    def add(self, key: str, to: str, note: str, value: Any = None) -> None:
        self.entries.append(MappingEntry(key=key, to=to, note=note, value=value))

    def capability(self, key: str, card: str, note: str | None = None) -> None:
        if card in {"planning_tools", "inwindow_memory"}:
            self.unsupported.add(card)
            self.add(key, REPORT, "not supported by the current catalog")
            return
        if card == "skills":
            self.add(key, "agentspec:skills", "only approved immutable skill pins")
            return
        if card == "mcp_auth":
            self.add(key, "agentspec:mcp", "only explicitly requested servers and approved tool pins")
            return
        capability = CARD_CAPABILITIES.get(card)
        if capability is None:
            raise BuildSpecCompileError(f"{key}: the card {card!r} has no capability to compile to (spec 01 section 4.5)")
        _need(capability in self.meta.capability_configs,
              f"{key}: {capability} requires trusted deployment configuration; no binding or default is invented")
        self.capabilities.setdefault(capability, _thaw(self.meta.capability_configs[capability]))
        self.add(key, f"agentspec:capabilities.{capability}", note or _CARD_NOTES[card])
        for required in _CAPABILITY_REQUIRES.get(capability, ()):
            _need(required in self.meta.capability_configs,
                  f"{key}: {capability} requires the {required} capability, which needs trusted deployment "
                  "configuration; no binding or default is invented")
            if required not in self.capabilities:
                self.capabilities[required] = _thaw(self.meta.capability_configs[required])
                self.add(
                    f"meta.{required}",
                    f"agentspec:capabilities.{required}",
                    f"the {required} capability that {capability} requires (descriptor `requires`), "
                    "from the deployment's trusted configuration",
                )
        if capability == "delegation":
            # A spec states its delegation limits. One level of children is the smallest depth that lets
            # the capability act; the deployment's ceiling (`capabilities.delegation.max_depth`) and the dev research
            # stack decide whether validate accepts it, so a compile never grants the depth, and a depth of 0 would
            # configure a capability that could never spawn.
            self.max_depth = 1
            self.add("meta.max_depth", "agentspec:limits.max_depth",
                     "one level of children; validate allows it only in dev under research, within the deployment's "
                     "delegation ceiling and with exact child pins", 1)
        if capability == "retrieval" and self.meta.embedding is not None and not self.embedded:
            # 05.18: the 04.84 store embeds the question through the spec's governed `embedding` role. The role is
            # the deployment's own (trusted metadata); no BuildSpec key names a model, so none is invented here.
            self.embedded = True
            self.add(
                "meta.embedding",
                "agentspec:models.embedding",
                "the deployment's governed embedding role, which the local knowledge store needs (04.83, 04.84)",
                self.meta.embedding.model_dump(mode="json"),
            )

    def finish(self) -> tuple[AgentSpec, MappingReport]:
        _need(not self.unsupported,
              f"card(s) {sorted(self.unsupported)} are not supported by the current catalog; no activation or alias is supplied")
        raw: dict[str, Any] = {
            "spec_version": 1,
            "name": self.meta.name,
            "version": self.meta.version,
            "profile": self.profile.value,
            "models": {"main": {"model": self.meta.model, "max_output_tokens": self.meta.max_output_tokens}},
            "instructions": self.instructions,
        }
        if self.meta.audience != "customer":
            raw["audience"] = self.meta.audience
        if self.embedded:
            raw["models"]["embedding"] = self.meta.embedding.model_dump(mode="json")
        if self.meta.summarizer is not None:
            raw["models"]["summarizer"] = self.meta.summarizer.model_dump(mode="json")
            self.add("meta.summarizer", "agentspec:models.summarizer",
                     "the built agent's governed summarizer role, so a long conversation is compacted",
                     self.meta.summarizer.model_dump(mode="json"))
        if self.modules:
            raw["tools"] = {"modules": self.modules}
        if self.mcp:
            raw["mcp"] = self.mcp
        if self.skills:
            raw["skills"] = self.skills
        limits: dict[str, Any] = {}
        if self.per_run:
            limits["per_run"] = self.per_run
        if self.max_depth is not None:
            limits["max_depth"] = self.max_depth
        if limits:
            raw["limits"] = limits
        if self.budget:
            raw["budget"] = self.budget
        if self.capabilities:
            raw["capabilities"] = self.capabilities
        try:
            spec = AgentSpec.model_validate(raw)
        except ValidationError as error:
            found = "; ".join(
                f"{'.'.join(str(part) for part in item['loc']) or 'spec'}: {item['msg']}"
                for item in refusal_errors(error)
            )
            raise BuildSpecCompileError(f"the compiled spec is not a valid AgentSpec: {found}") from None
        return spec, MappingReport(entries=tuple(self.entries), tools=tuple(self.tools))


# --------------------------------------------------------------------------------------------
# One mapper per BuildSpec key (spec 01 section 4.5's table), in the order they run: the parent's tools are
# known before its helpers are checked.
# --------------------------------------------------------------------------------------------


def _need(ok: bool, message: str) -> None:
    if not ok:
        raise BuildSpecCompileError(message)


def _v(c: _Compiler) -> None:
    c.add("v", INPUT_CHECK, "the BuildSpec version, which resolve() checks", c.resolved["v"])


def _system_prompt(c: _Compiler) -> None:
    prompt = c.resolved.get("system_prompt")
    _need(
        isinstance(prompt, str) and bool(prompt.strip()),
        "system_prompt: an AgentSpec needs instructions; give the agent a system prompt",
    )
    c.instructions = prompt
    c.add("system_prompt", "agentspec:instructions", "the agent's instructions")


def _dials(c: _Compiler) -> None:
    dials = c.resolved["dials"]
    unmapped = sorted(set(dials) - set(_DIALS))
    _need(not unmapped, f"dials {unmapped}: no mapping to AgentSpec (spec 01 section 4.5); add one to _DIALS")
    for name, (to, note, unset) in _DIALS.items():
        key = f"dials.{name}"
        if name not in dials:
            c.add(key, UNSET, unset)
            continue
        value = dials[name]
        if name == "max_turns":
            c.per_run["model_requests"] = value
        elif name == "max_wall_clock_s":
            c.per_run["active_time_s"] = float(value)
        elif name == "max_cost_usd":
            c.budget = {"mode": "brake", "currency": "USD", "per_run": value}
        c.add(key, to, note, value if to.startswith((DEPLOY, REPORT)) else None)


def _toggles(c: _Compiler) -> None:
    toggles = c.resolved.get("toggles") or {}
    if not toggles:
        c.add("toggles", REPORT if "toggles" in c.raw else UNSET, "no optional card is on, so capabilities stays empty")
    for card in sorted(toggles):
        if toggles[card]:
            c.capability(f"toggles.{card}", card)
        else:
            c.add(f"toggles.{card}", REPORT, "off")


def _enabled_cards(c: _Compiler) -> None:
    c.add(
        "enabled_cards",
        INPUT_CHECK,
        "resolve() derives it from toggles with the requires-closure; a given value is not read",
        list(c.resolved["enabled_cards"]),
    )


def _auto_enabled(c: _Compiler) -> None:
    auto = c.resolved["auto_enabled"]
    if not auto:
        c.add("auto_enabled", INPUT_CHECK, "the requires-closure adds no card", [])
    for card in auto:
        if card == "external_memory" and "rag_quality" in c.enabled:
            # 05.18: the legacy card graph made rag_quality require external_memory, a second store. On the kernel the
            # local knowledge store (04.84) IS rag_quality's persistent store, and the memory capability's tools write
            # (a customer ASSIST agent cannot carry them). So the requirement is met without a capability; a person who
            # toggles external_memory itself still gets the memory capability (toggles are not auto-enabled).
            c.add(
                f"auto_enabled.{card}",
                REPORT,
                "met by the local knowledge store (04.84): rag_quality needs no memory capability on the kernel",
            )
            continue
        c.capability(
            f"auto_enabled.{card}",
            card,
            f"{_CARD_NOTES[card]}; an enabled card requires it (card-graph.json), so validate can check requires",
        )


def _registered_tools(c: _Compiler) -> None:
    tools = c.resolved.get("registered_tools")
    if tools is None:
        c.add("registered_tools", UNSET, "no registered tool")
        return
    _need(isinstance(tools, list), 'registered_tools: a list of {"name": "...", "version": <n>} records')
    if not tools:
        c.add("registered_tools", REPORT, "an empty list: no registered tool")
    for index, record in enumerate(tools):
        key = f"registered_tools.{index}"
        _need(isinstance(record, Mapping), f'{key}: a {{"name": "...", "version": <n>}} record')
        unknown = sorted(str(name) for name in set(record) - _TOOL_RECORD_KEYS)
        _need(not unknown, f"{key}: unknown key(s) {unknown}; a registered tool record has only name and version")
        name, version = record.get("name"), record.get("version")
        _need(
            isinstance(name, str) and bool(name) and type(version) is int and version >= 1,
            f"{key}: a registered tool has a name and a positive whole version",
        )
        module = c.meta.tool_modules.get((name, version))
        _need(
            module is not None,
            f"{key}: the registered tool {name!r} has no approved module for its name and version in the person's tool record "
            "(CompileMeta.tool_modules): a tool reaches an AgentSpec only through its module",
        )
        if module not in c.modules:
            c.modules.append(module)
        c.parent_tools.add(name)
        c.add(
            key,
            "agentspec:tools.modules",
            "its module's ToolSpec declares its effect class, which compose reads; validate refuses one the profile cannot run",
            {"name": name, "version": version, "module": module},
        )


def _ask_user(c: _Compiler) -> None:
    ask = c.resolved.get("ask_user")
    if ask is None:
        c.add("ask_user", UNSET, "no ask_user tool")
        return
    _need(isinstance(ask, bool), "ask_user: true or false")
    c.add(
        "ask_user",
        REPORT,
        "kernel agents get no blocking ask_user tool: a question ends the turn (work item 05.15)"
        if ask
        else "off",
        ask,
    )


def _mcp(c: _Compiler) -> None:
    block = c.resolved.get("mcp")
    if block is None:
        c.add("mcp", UNSET, "no MCP server")
    else:
        _need(isinstance(block, Mapping) and set(block) <= {"servers"}, 'mcp: {"servers": [<server>, ...]}')
        servers = block.get("servers") or []
        _need(isinstance(servers, list), "mcp.servers: a list of servers")
        if not servers:
            c.add("mcp", REPORT, "no server")
        for index, server in enumerate(servers):
            _mcp_server(c, f"mcp.servers.{index}", server)
    stray = sorted(set(c.meta.mcp_tools) - set(c.mcp))
    _need(not stray, f"CompileMeta.mcp_tools names server(s) {stray} that this BuildSpec does not connect")


def _mcp_server(c: _Compiler, key: str, server: Any) -> None:
    _need(isinstance(server, Mapping), f"{key}: a server object")
    unknown = sorted(str(name) for name in set(server) - _MCP_SERVER_KEYS)
    _need(not unknown, f"{key}: unknown key(s) {unknown}; a server has only {sorted(_MCP_SERVER_KEYS)}")
    name = server.get("name")
    _need(isinstance(name, str) and bool(name), f"{key}.name: the server's name")
    _need(name not in c.mcp, f"{key}.name: the server {name!r} is listed twice")
    if "mcp_auth" not in c.enabled:
        c.add(key, REPORT, "not used: the mcp_auth card is off")
        return
    allow: dict[str, Any] = {}
    for tool, record in sorted(c.meta.mcp_tools.get(name, {}).items()):
        # The class a person declared, or `unknown`, asked on every call; never a guess
        # from the tool's name or from the
        # server's own hints (agentogami@09bd977 agentogami/ext/mcp.py L428, which `trusted` let set the risk).
        effect = record.effect or EffectClass.UNKNOWN
        allow[tool] = (record.model_dump(mode="json") if isinstance(record, McpAllowEntry) else
                       {"effect": effect.value, "scopes": list(record.scopes), "schema": record.schema})
        c.parent_tools.add(f"{name}__{tool}")  # the BuildSpec's name for it (agentogami/tools.py:namespaced_name)
        c.tools.append(
            ToolEffect(
                server=name,
                tool=tool,
                effect=effect,
                declared=record.effect is not None,
                note="declared in a person's record"
                if record.effect is not None
                else "no declared effect class: unknown, asked on every call",
            )
        )
    c.mcp[name] = {"allow": allow}
    c.add(
        key,
        f"agentspec:mcp.{name}",
        "the tools a person allowlisted, each with its pin"
        if allow
        else "no tool is allowlisted until a person approves each, with its pin",
    )
    for field_name, shape in _MCP_DEPLOY_KEYS.items():
        if field_name in server:
            value = server[field_name]
            _need(_is_shape(value, shape), f"{key}.{field_name}: {shape}")
            c.add(
                f"{key}.{field_name}",
                f"deploy:mcp.{name}.{field_name}",
                "where the server runs (design section 12.2 L1221)",
                value,
            )
    for group in ("headers", "env"):
        entries = server.get(group) or {}
        _need(isinstance(entries, Mapping), f"{key}.{group}: a map of names to values")
        for sub in sorted(entries):
            value = entries[sub]
            _need(
                isinstance(value, str) or _is_reference(value),
                f'{key}.{group}.{sub}: text, or a reference {{"secret": "<name>"}}',
            )
            c.add(
                f"{key}.{group}.{sub}",
                f"deploy:mcp.{name}.{group}.{sub}",
                "how the server is reached",
                dict(value) if _is_reference(value) else value,
            )
    if "trusted" in server:
        c.add(f"{key}.trusted", REPORT, "no trust: the server's own hints never set a tool's effect class", False)


def _skills_roots(c: _Compiler) -> None:
    roots = c.resolved.get("skills_roots")
    _need(roots is None or isinstance(roots, list) and all(isinstance(root, str) for root in roots),
          "skills_roots: a list of folders")
    if "skills" not in c.enabled:
        c.add("skills_roots", UNSET if roots is None else REPORT, "not used: the skills card is off")
        return
    pins = c.meta.skill_pins
    if roots is not None:
        selected = []
        for root in roots:
            # Lexical selection of existing pins only: no filesystem lookup,
            # cwd, environment expansion or arbitrary root admission.
            clean = root.removeprefix("./").rstrip("/")
            matches = [pin for pin in pins if isinstance(pin, LocalSkillSpec)
                       and (pin.path == clean or pin.path.startswith(clean + "/"))]
            _need(bool(matches), "skills_roots: each root must select an approved skill pin")
            selected.extend(pin for pin in matches if pin not in selected)
        pins = tuple(selected)
    _need(bool(pins), "skills: an enabled card requires an approved skill pin; empty success is not supported")
    c.skills = [pin.model_dump(mode="json") for pin in pins]
    c.add("skills_roots", "agentspec:skills", "only approved pins; Composer verifies the actual source bytes")


def _skills_self_authoring(c: _Compiler) -> None:
    authoring = c.resolved.get("skills_self_authoring")
    if authoring is None:
        c.add("skills_self_authoring", UNSET, "no self-authored skill")
        return
    _need(isinstance(authoring, bool), "skills_self_authoring: true or false")
    if not authoring:
        c.add("skills_self_authoring", REPORT, "off", authoring)
        return
    # 05.18: the kernel has no capability of its own for it. `propose_skill` (04.24) is one of the tools the
    # exec capability contributes when the host binds the skill store: it stages SKILL.md and scripts/, Hermes's
    # scanner checks them, and nothing runs or is pinned until a staff member approves. So a design that asks for it
    # must also have code_mode (exec), with its operator profile and internal audience; no card is invented.
    _need("exec" in c.capabilities,
          "skills_self_authoring: skill proposals are a tool of the exec capability (04.24), so turn code_mode on too; "
          "no other capability stages a skill")
    c.add(
        "skills_self_authoring",
        "agentspec:capabilities.exec",
        "propose_skill (04.24) comes with the exec capability: proposals a staff member reviews, never promoted "
        "automatically (design section 10.2 L1022, section 12.7)",
        authoring,
    )


def _skills_user_root(c: _Compiler) -> None:
    root = c.resolved.get("skills_user_root")
    if root is None:
        c.add("skills_user_root", UNSET, "no folder for self-authored skills")
        return
    _need(isinstance(root, str), "skills_user_root: a folder")
    c.add(
        "skills_user_root",
        "deploy:skills.user_root",
        "where self-authored skills are written; skill learning is later (section 12.7)",
        root,
    )


def _rag(c: _Compiler) -> None:
    rag = c.resolved.get("rag")
    if rag is None:
        c.add("rag", UNSET, "no retrieval backend")
        return
    _need(isinstance(rag, Mapping), 'rag: {"hosted_url": "...", "api_key": {"secret": "<name>"}}')
    unknown = sorted(str(name) for name in set(rag) - set(_RAG_KEYS))
    _need(not unknown, f"rag: unknown key(s) {unknown}; rag has only {sorted(_RAG_KEYS)}")
    if "rag_quality" not in c.enabled:
        c.add("rag", REPORT, "not used: the rag_quality card is off")
        return
    if not rag:
        c.add("rag", REPORT, "empty: the retrieval capability's config names its index in the local knowledge store (04.84)")
    _need("hosted_url" not in rag or isinstance(rag["hosted_url"], str), "rag.hosted_url: the backend's URL, as text")
    for name, to in _RAG_KEYS.items():
        if name in rag:
            value = dict(rag[name]) if _is_reference(rag[name]) else rag[name]
            c.add(f"rag.{name}", to, "the retrieval capability's deploy binding (spec 04: BuildContext.binding)", value)


def _subagents(c: _Compiler) -> None:
    helpers = c.resolved.get("subagents")
    if helpers is None:
        note = "no helper is listed: the delegation capability, if the card is on, carries the deployment's configuration alone"
        c.add("subagents", UNSET, note)
        return
    if "subagents" not in c.enabled:
        c.add("subagents", REPORT, "not used: the subagents card is off")
        return
    if not helpers:
        c.add("subagents", REPORT, "an empty list: no helper row; the delegation capability carries the deployment's configuration alone")
        return
    rows: list[dict[str, Any]] = []
    for index, helper in enumerate(helpers):
        prompt = helper.get("system_prompt", "")
        # compose.load.names_a_file's heuristic, kept pure here: helper configs
        # have no client-package prompt loader, so a path must never run as text.
        is_file = not any(char.isspace() for char in prompt) and (
            "/" in prompt or "\\" in prompt or prompt.lower().endswith((".md", ".txt"))
        )
        _need(not is_file, f"subagents.{index}.system_prompt: give inline instructions, not a prompt file")
        tools = list(helper.get("tools", []))
        # Pattern from hermes-agent@0a374d167 tools/delegate_tool_toolsets.py:_resolve_child_toolsets (L77-110:
        # "Children never gain tools the parent lacks"), with a change: Hermes intersects the
        # child's toolsets with the parent's and drops the rest silently; here a tool the parent lacks refuses
        # the spec, never narrowed. The parent's tools are those this spec names: its registered tools and
        # allowlisted MCP tools. A card's tools are spec 04's, so a helper cannot name them yet, which also
        # keeps from children what Hermes's DELEGATE_BLOCKED_TOOLS (L14-22) does: delegation, clarify
        # (ask_user) and memory writes.
        lacking = [tool for tool in tools if tool not in c.parent_tools]
        _need(
            not lacking,
            f"subagents.{index}.tools: the helper {helper['name']!r} lists {lacking}, which its parent does not "
            "have; a child is never looser than its parent: list only the agent's registered or "
            "allowlisted tools",
        )
        rows.append({"name": helper["name"], "description": helper.get("description", ""),
                     "system_prompt": prompt, "tools": tools})
        c.add(
            f"subagents.{index}",
            "agentspec:capabilities.delegation.helpers",
            "helper subset checked; a row of the delegation capability's helpers",
            helper["name"],
        )
    config = c.capabilities["delegation"]
    _need(not config.get("helpers"),
          "subagents: the deployment's delegation configuration already lists helpers; helpers come from the BuildSpec")
    config["helpers"] = rows
    c.add(
        "subagents",
        "agentspec:capabilities.delegation",
        "the helpers, beside the deployment's exact child pins and limits (04.61)",
    )


def _sandbox(c: _Compiler) -> None:
    sandbox = c.resolved["sandbox"]
    unknown = sorted(str(name) for name in set(sandbox) - _SANDBOX_KEYS)
    _need(not unknown, f"sandbox: unknown key(s) {unknown}; sandbox has only tier and workspace")
    tier = sandbox["tier"]
    isolated = tier not in ("", "none")
    if isolated:
        c.add(
            "sandbox.tier",
            "deploy:execution.tier",
            "the isolated backend EXECUTE needs (I14; design section 10.3 L1035-1038)",
            tier,
        )
    else:
        c.add("sandbox.tier", REPORT, "tier none: no isolated backend, so no EXECUTE tool exists (I14)", "none")
    if "workspace" in sandbox:
        if isolated:
            c.add("sandbox.workspace", "deploy:execution.workspace", "the backend's working folder", sandbox["workspace"])
        else:
            c.add("sandbox.workspace", REPORT, "not used: tier none")


def _research(c: _Compiler) -> None:
    research = c.resolved.get("research")
    if research is None:
        c.add("research", UNSET, "no research cited")
        return
    c.add("research", PROVENANCE, "what the design cites; it stays in the BuildSpec", dict(research))


def _store_path(c: _Compiler) -> None:
    path = c.resolved.get("store_path")
    if path is None:
        c.add("store_path", UNSET, "no transcript file")
        return
    _need(isinstance(path, str), "store_path: a file path")
    c.add("store_path", "deploy:state", "Postgres holds the run history: the path is not carried")


def _memory_path(c: _Compiler) -> None:
    path = c.resolved.get("memory_path")
    if path is None:
        c.add("memory_path", UNSET, "no memory file")
        return
    _need(isinstance(path, str), "memory_path: a file path")
    if "external_memory" not in c.enabled:
        c.add("memory_path", REPORT, "not used: the external_memory card is off")
        return
    c.add(
        "memory_path",
        "deploy:state",
        "the memory capability keeps its data in the kernel's store (spec 04 R7): the path is not carried",
    )


def _tenant(c: _Compiler) -> None:
    tenant = c.resolved.get("tenant")
    if tenant is None:
        c.add("tenant", UNSET, "the host's Principal names the tenant")
        return
    _need(isinstance(tenant, str), "tenant: a tenant id")
    c.add("tenant", "principal:tenant_id", "the host's Principal decides the tenant (spec 01 L59): this value is not trusted", tenant)


# Every `buildspec._SPEC_KEYS` key, in the order the mappers run.
_MAPPERS: Mapping[str, Callable[[_Compiler], None]] = MappingProxyType(
    {
        "v": _v,
        "system_prompt": _system_prompt,
        "dials": _dials,
        "toggles": _toggles,
        "enabled_cards": _enabled_cards,
        "auto_enabled": _auto_enabled,
        "registered_tools": _registered_tools,
        "ask_user": _ask_user,
        "mcp": _mcp,
        "skills_roots": _skills_roots,
        "skills_self_authoring": _skills_self_authoring,
        "skills_user_root": _skills_user_root,
        "rag": _rag,
        "subagents": _subagents,
        "sandbox": _sandbox,
        "research": _research,
        "store_path": _store_path,
        "memory_path": _memory_path,
        "tenant": _tenant,
    }
)
