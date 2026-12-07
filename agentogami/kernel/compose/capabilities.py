"""Loading a capability by id (work item 04.01; spec 04 README R1, R2 and R10 and "Contracts", the Catalog row;
design section 5 L491-494, section 10.3 L1052).

- `load_capability(catalog, id) -> CapabilityDescriptor`: imports the module of that one catalog entry and
  returns its descriptor.
- `load_capabilities(catalog, enabled) -> {id: descriptor}`: the same for the ids a spec enables, in order, each
  once. The ids the spec leaves out are never looked at, so their modules are never imported and none of their
  module-level code (a secret read, a connection, a client built) runs (R2: a disabled capability resolves
  nothing).

The catalog is an argument, a map of id to `"module:Name"` (`agentogami.capabilities.catalog.CATALOG`, which the host
gives the `Composer`): this module imports nothing of `agentogami.capabilities`, because the kernel never does
(`.importlinter`). `importlib.import_module` on a string is not an import edge, which is how compose already
reaches a client's tool modules (`tools.py`). It is the smaller choice: compose needs the descriptors of whatever
specs it is given, including a brain-generated one the host has not seen (`check_spec`, 02.03), so a loader in
`agentogami.capabilities` that the host calls ahead of compose could not serve it.

Fail closed (R10). An id the catalog lacks, an entry that is not `module:Name`, a module that does not
import, a missing attribute, an object that is not a `CapabilityDescriptor` and a descriptor whose `id` is not
its catalog key each raise `CapabilityRefused`, which names the id. Nothing is skipped or logged and went on
from. An import error is named by its type only, never by its text, which may hold a value (`validation.py` does
the same for a client's tool modules). `build` is not called here. 04.02's `check_capabilities` checks
config, requires and kernel_compat without resolving resources; `CapabilityBuildContext` implements
the existing port. 04.03 constructs contexts and assembles guarded parts separately from static validation.

Ported from hermes-agent@0a374d167 gateway/run.py:_builtin_adapter_import (L3330-3334: `importlib.import_module`
of the module a table row names, then `getattr` of its attribute, only for a platform that is configured) and
_instantiate_builtin_adapter (L3359-3374), with changes: one `"module:Name"` string per row; the imported object
is checked to be a descriptor with the key's id; and an unknown id, an import error or a requirement that is not
met is a refusal, where Hermes logs a warning and returns None (it fails open: the platform is skipped).
"""

from __future__ import annotations

import importlib
import re
import warnings
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Any

from pydantic import AnyUrl, BaseModel, Secret as PydanticSecret, SecretBytes, SecretStr, ValidationError
from pydantic_core import MultiHostUrl, Url
from pydantic.json_schema import PydanticJsonSchemaWarning

from agentogami import __version__
from agentogami.contracts import (
    ArtifactStore, CapabilityDescriptor, CapabilityStore, GovernanceBypass, Secret, SecretRef, SecretResolver, SpecRejected,
    _is_deploy_config_key, _text_leak,
)
from agentogami.kernel.gateway import GovernedEmbedder, GovernedModel

__all__ = ["CapabilityBuildContext", "CapabilityRefused", "known_ids", "load_capabilities", "load_capability"]

_ENTRY = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*:[A-Za-z_]\w*$")


class CapabilityRefused(Exception):
    """A capability that cannot be loaded. `capability_id` is the catalog key (or the unknown id) and `why` says
    what is wrong; the message names the id and never an import error's text."""

    def __init__(self, capability_id: str, why: str) -> None:
        super().__init__(f"capability {capability_id}: {why}")
        self.capability_id = capability_id
        self.why = why


def known_ids(ids: Iterable[str]) -> str:
    """The catalog's ids (a catalog iterates as its ids) for a message: sorted and comma-separated, or `none` when
    it is empty."""
    return ", ".join(sorted(ids)) or "none"


def load_capability(catalog: Mapping[str, str], capability_id: str) -> CapabilityDescriptor:
    """The descriptor of `capability_id`: its entry's module imported and its attribute checked. Raises
    `CapabilityRefused` (see the module docstring)."""
    entry = catalog.get(capability_id)
    if entry is None:
        raise CapabilityRefused(capability_id, f"unknown capability: it is not in the catalog (known: {known_ids(catalog)})")
    if not isinstance(entry, str) or not _ENTRY.match(entry):
        raise CapabilityRefused(capability_id, "its catalog entry is not module:Descriptor, a dotted module and an attribute")
    module_name, _, attribute = entry.partition(":")
    try:
        module = importlib.import_module(module_name)
    except Exception as error:  # an import error of any kind; named by its type only
        raise CapabilityRefused(capability_id, f"module {module_name} does not import ({type(error).__name__})") from error
    try:
        descriptor = getattr(module, attribute)
    except AttributeError:
        raise CapabilityRefused(capability_id, f"module {module_name} has no attribute {attribute}") from None
    except Exception:
        raise CapabilityRefused(capability_id, "invalid descriptor metadata") from None
    try:
        is_descriptor = isinstance(descriptor, CapabilityDescriptor)
        matches_key = bool(is_descriptor and descriptor.id == capability_id)
        if is_descriptor:
            getattr(descriptor, "build")  # from 3.12 isinstance reads attributes statically: a build that cannot be read is refused here too
    except Exception:
        # Runtime protocol checks can invoke descriptor properties on Python 3.10/3.11.
        raise CapabilityRefused(capability_id, "invalid descriptor metadata") from None
    if not is_descriptor:
        raise CapabilityRefused(capability_id, f"{entry} is not a CapabilityDescriptor")
    if not matches_key:
        raise CapabilityRefused(
            capability_id, f"{entry} has a descriptor id that differs from its catalog key"
        )
    return descriptor


def load_capabilities(catalog: Mapping[str, str], enabled: Iterable[str]) -> dict[str, CapabilityDescriptor]:
    """The descriptors of the `enabled` ids, in order and each once; nothing else in `catalog` is imported. The
    first refusal is raised."""
    loaded: dict[str, CapabilityDescriptor] = {}
    for capability_id in enabled:
        if capability_id not in loaded:
            loaded[capability_id] = load_capability(catalog, capability_id)
    return loaded


@dataclass(frozen=True)
class CheckedCapability:
    """A descriptor and validated config, without calling build (04.02; spec 04 R2/R10)."""

    descriptor: CapabilityDescriptor
    config: BaseModel | None
    problems: tuple[str, ...]
    version: str
    provides: frozenset[str]
    requires: frozenset[str]
    config_schema: dict[str, Any] | None


def config_schema(model: type[BaseModel]) -> dict[str, Any] | None:
    """Public schema only: no defaults/examples or credential/provider metadata (04.05, R3).

    Never serialize a validated client config or a secret holder. Schema failures and
    unsafe schema annotations are unavailable metadata, not exception text in a report.
    """
    schema_maps = {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}
    schema_lists = {"allOf", "anyOf", "oneOf", "prefixItems"}
    schema_children = {"items", "additionalItems", "additionalProperties", "unevaluatedItems",
                       "unevaluatedProperties", "propertyNames", "contains", "not", "if", "then", "else",
                       "contentSchema"}
    reserved = {"$defs", "$ref", "$dynamicRef", "$anchor", "$dynamicAnchor", "$id", "$schema", "$comment"}
    problems: set[str] = set()

    def public(node: Any) -> Any:
        if not isinstance(node, dict):
            problems.update(_config_problems(node))
            return node
        result = {}
        for key, value in node.items():
            if key in {"default", "examples", "example", "description"}:
                continue
            if key not in reserved:
                problems.update(_config_problems({key: None}))
            if key in schema_maps and isinstance(value, dict):
                # These keys are client field/definition names, not schema keywords.
                for name in value:
                    problems.update(_config_problems({name: None}))
                result[key] = {name: public(child) for name, child in value.items()}
            elif key in schema_lists and isinstance(value, list):
                result[key] = [public(child) for child in value]
            elif key in schema_children:
                result[key] = ([public(child) for child in value] if isinstance(value, list) else public(value))
            else:
                problems.update(_config_problems(value))
                result[key] = value
        return result

    try:
        # Pydantic's non-serializable-default warning quotes the default's repr.
        # Defaults are deliberately private even when they are legitimate config.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", PydanticJsonSchemaWarning)
            schema = public(model.model_json_schema())
        return schema if not problems else None
    except Exception:
        return None


# Ported from hermes-agent@0a374d167 hermes_cli/plugins_manifest.py:_version_tuple and
# version_satisfies (L439-474), with changes: invalid versions/clauses refuse (R10),
# rather than treating an unparseable constraint as satisfied. No new dependency.
_VERSION_COMPARATOR_RE = re.compile(r"^\s*(>=|<=|==|!=|>|<)\s*(.+?)\s*$")
_VERSION_SEGMENT_RE = re.compile(r"^\d+")
_VERSION_RE = re.compile(r"^v?\d+(?:\.\d+){0,2}$")
# Capability version metadata is semver and is not compared by the core compatibility gate.
_SEMVER_NUMBER = r"(?:0|[1-9][0-9]*)"
_SEMVER_PRERELEASE = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER_RE = re.compile(
    rf"^{_SEMVER_NUMBER}\.{_SEMVER_NUMBER}\.{_SEMVER_NUMBER}"
    rf"(?:-{_SEMVER_PRERELEASE}(?:\.{_SEMVER_PRERELEASE})*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_PROVIDER_STRING_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]*:[^\s:]+$")


def _version_tuple(v: str) -> tuple[int, ...] | None:
    if not isinstance(v, str) or not _VERSION_RE.fullmatch(v.strip()):
        return None
    parts = re.split(r"[-+]", str(v).strip().lstrip("v"), 1)[0].split(".")
    parts += ["0"] * (3 - len(parts))
    out = []
    for x in parts[:3]:
        m = _VERSION_SEGMENT_RE.match(x.strip())
        if m is None:
            return None
        try:
            out.append(int(m.group(0)))
        except (ValueError, OverflowError):
            return None
    return tuple(out)


def _kernel_compatible(spec: str, current: str) -> bool:
    """Comma-AND numeric release comparisons (Hermes's six operators; bare release means >=).

    Qualified releases, wildcards and other operators are unsupported and refused, rather than
    discarding qualifier ordering/equality. This core and the shipped descriptors use releases.
    """
    cur = _version_tuple(current)
    if cur is None or not isinstance(spec, str) or not spec.strip():
        return False
    ops = {">=": cur.__ge__, "<=": cur.__le__, "==": cur.__eq__, "!=": cur.__ne__, ">": cur.__gt__, "<": cur.__lt__}
    for clause in (c.strip() for c in spec.split(",")):
        m = _VERSION_COMPARATOR_RE.match(clause)
        op, target = (m.group(1), m.group(2)) if m else (">=", clause)
        tgt = _version_tuple(target)
        if tgt is None or not ops[op](tgt):
            return False
    return True


def _config_problems(node: Any) -> set[str]:
    """Reuse AgentSpec detectors; report categories, never keys/values. Check model defaults too.

    Pattern from Hermes plugins_settings.py:save_plugin_settings (L123-137): validate the entire
    plan before use. Our secrets are deploy refs, never capability settings (R3, design 12.2).
    """
    # A validated pathlib value follows the same policy as its path text, without
    # resolving it, touching the filesystem, or representing arbitrary objects.
    if isinstance(node, PurePath):
        node = str(node)
    found: set[str] = set()
    if isinstance(node, (Secret, PydanticSecret, SecretStr, SecretBytes, AnyUrl, Url, MultiHostUrl)):
        # Classify holders, never reveal a secret or call an arbitrary string/repr method.
        found.add("config holds a secret or environment binding")
    elif isinstance(node, BaseModel):
        # Serialization may omit excluded fields or mask typed values. Inspect actual fields,
        # including defaults and extras, before any capability can receive its config.
        fields = {name: getattr(node, name) for name in type(node).model_fields}
        fields.update(node.model_extra or {})
        found.update(_config_problems(fields))
    elif isinstance(node, Mapping):
        for key, child in node.items():
            key = str(key) if isinstance(key, PurePath) else key
            if isinstance(key, str) and (_is_deploy_config_key(key) or _text_leak(key, prose=False)):
                found.add("config holds a secret or environment binding")
            found.update(_config_problems(key))
            found.update(_config_problems(child))
    elif isinstance(node, (list, tuple, set, frozenset)):
        for child in node:
            found.update(_config_problems(child))
    elif isinstance(node, str):
        if _text_leak(node, prose=False):
            found.add("config holds a secret or environment binding")
        if _PROVIDER_STRING_RE.fullmatch(node):
            found.add("config holds a provider string; select a model role through ctx.models(role)")
    return found


def check_capabilities(catalog: Mapping[str, str], configs: Mapping[str, Any]) -> tuple[dict[str, CheckedCapability], dict[str, tuple[str, ...]]]:
    """Enabled descriptors only, with no build/resources (04.02; spec 04 R2/R3/R9/R10; design 10.3).

    Requires names match enabled provides, never catalog membership. upgrades Hermes's
    advisory dependency/config warnings to refusals. Collect all problems before returning.
    """
    checked: dict[str, CheckedCapability] = {}
    failed: dict[str, tuple[str, ...]] = {}
    for capability_id, raw in configs.items():
        try:
            descriptor = load_capability(catalog, capability_id)
        except CapabilityRefused as error:
            why = error.why
            if capability_id not in catalog:
                why = f"unknown capability {capability_id} (known: {known_ids(catalog)})"
            failed[capability_id] = (why,)
            continue
        config: BaseModel | None = None
        problems: list[str] = []
        try:
            # Read once, validate once, then use this snapshot for requirements and reports.
            provides, requires = descriptor.provides, descriptor.requires
            version, compat, config_model = descriptor.version, descriptor.kernel_compat, descriptor.config_model
            if not (isinstance(provides, frozenset) and isinstance(requires, frozenset)
                    and all(type(name) is str and name and not any(char.isspace() for char in name)
                            and not _text_leak(name, prose=False) for name in provides | requires)
                    and type(version) is str and _SEMVER_RE.fullmatch(version)):
                failed[capability_id] = ("invalid descriptor metadata",)
                continue
            provides, requires = frozenset(provides), frozenset(requires)
            compatible = _kernel_compatible(compat, __version__)
        except Exception:
            failed[capability_id] = ("invalid descriptor metadata",)
            continue
        if not compatible:
            problems.append("kernel_compat excludes the core release or is an invalid version specifier")
        problems.extend(sorted(_config_problems(raw)))
        try:
            if not (isinstance(config_model, type) and issubclass(config_model, BaseModel)):
                raise TypeError
            config = config_model.model_validate(dict(raw))
            problems.extend(sorted(_config_problems(config)))
        except Exception as error:
            # Errors can contain inputs, credential-shaped keys or arbitrary validator text: only the declared field names and
            # their expected kinds are said (P84), never a value.
            problems.append(_config_refusal(config_model, error) + _setting_hint(descriptor, error))
        schema = config_schema(config_model) if config is not None and not problems else None
        checked[capability_id] = CheckedCapability(descriptor, config, tuple(dict.fromkeys(problems)), version,
                                                 provides, requires, schema)
    provided = frozenset(name for item in checked.values() for name in item.provides)
    for capability_id, item in tuple(checked.items()):
        if item.requires - provided:
            checked[capability_id] = replace(item, problems=item.problems + ("unmet requires",))
    return checked, failed


_SETTING_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SCHEMA_KINDS = {"number": "a number", "integer": "a whole number", "string": "text", "boolean": "true or false",
                 "array": "a list", "object": "a mapping", "null": "empty"}
_SCHEMA_BOUNDS = (("exclusiveMinimum", "above"), ("minimum", "at least"), ("exclusiveMaximum", "below"), ("maximum", "at most"))
_CONFIG_REFUSAL = "invalid config for the capability's config_model"
_CONFIG_REFUSAL_FIELDS = 6   # one line: the first few fields, then the count of the rest


def _expects(node: Any) -> str | None:
    """What a field of the model's own JSON schema expects, in plain words (None when the schema says nothing simple)."""
    if not isinstance(node, dict):
        return None
    if "const" in node:
        return f"exactly {node['const']}"
    if isinstance(node.get("enum"), list) and node["enum"]:
        return "one of " + ", ".join(str(item) for item in node["enum"])
    options = node.get("anyOf") or node.get("oneOf")
    if isinstance(options, list):
        found = list(dict.fromkeys(_expects(option) for option in options))
        return " or ".join(found) if found and None not in found else None
    kind = _SCHEMA_KINDS.get(node.get("type"))
    if kind is None:
        return None
    bounds = [f"{word} {node[key]}" for key, word in _SCHEMA_BOUNDS if type(node.get(key)) in (int, float)]
    return kind + (" " + " and ".join(bounds) if bounds else "")


def _setting_hint(descriptor: Any, error: BaseException) -> str:
    """For a setting the capability does not have, the descriptor's own one sentence on the route it does offer
    (`setting_hint`, a fixed string of the shipped descriptor: the shop says it has no read-only form and how its write is decided),
    so a refusal never ends at "is not a setting". Nothing from the input is said."""
    hint = getattr(descriptor, "setting_hint", None)
    unknown = isinstance(error, ValidationError) and any(
        item["type"] == "extra_forbidden" for item in error.errors(include_url=False, include_context=False, include_input=False))
    return f"; {hint}" if unknown and isinstance(hint, str) and hint else ""


def _config_refusal(model: Any, error: BaseException) -> str:
    """P84: why a config_model refused a capability's config, in ONE line the designer can act on: each field and what it
    expects ("idempotency_window_s is required (a number above 0)"). Only names the model declares, or a setting name that is a
    plain identifier and not secret-shaped, and the kind of value each expects: never an input value, a secret-shaped key or
    the validator's own text (which can hold either). A refusal with no field to name (a whole-model check) stays the bare
    sentence."""
    if not isinstance(error, ValidationError):
        return _CONFIG_REFUSAL
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", PydanticJsonSchemaWarning)
            declared = model.model_json_schema().get("properties", {})
    except Exception:
        declared = {}
    said: dict[str, str] = {}
    withheld = 0
    for item in error.errors(include_url=False, include_context=False, include_input=False):
        path = item["loc"]
        name = path[0] if path and isinstance(path[0], str) else None
        if name is None:
            continue    # a whole-model check: nothing to name
        if name not in declared and (not _SETTING_NAME_RE.fullmatch(name) or _config_problems({name: None})):
            withheld += 1   # an input key the descriptor did not declare, and not a plain name: said by count only
            continue
        if name in said:
            continue
        top = len(path) == 1   # below the top level a name can be an input's own key: only the field is said
        expected = _expects(declared.get(name)) if top else None
        if top and item["type"] == "extra_forbidden":
            said[name] = f"{name} is not a setting of this capability"
        elif top and item["type"] == "missing":
            said[name] = f"{name} is required" + (f" ({expected})" if expected else "")
        else:
            said[name] = f"{name} must be {expected}" if expected else f"{name} is not valid"
    parts = list(said.values())
    if len(parts) > _CONFIG_REFUSAL_FIELDS:
        parts = [*parts[:_CONFIG_REFUSAL_FIELDS], f"{len(parts) - _CONFIG_REFUSAL_FIELDS} more fields are also refused"]
    if withheld:
        parts.append(f"{withheld} more unknown setting{'s' if withheld != 1 else ''} (names withheld)")
    return _CONFIG_REFUSAL + (": " + "; ".join(parts) if parts else "")


def _freeze_binding(node: Any) -> Any:
    """Detach the capability's deploy slice, including nested mappings, without resolving any ref."""
    if isinstance(node, Mapping):
        return MappingProxyType({key: _freeze_binding(value) for key, value in node.items()})
    if isinstance(node, (list, tuple)):
        return tuple(_freeze_binding(value) for value in node)
    if node is None or isinstance(node, (str, int, float, bool)):
        return node
    raise TypeError("a capability binding contains only deploy JSON values")


@dataclass(frozen=True, init=False, slots=True)
class CapabilityBuildContext:
    """Compose's implementation of contracts.BuildContext (04.02; spec 04 Contracts/R2/R3/R7).

    The caller supplies validated config, this capability's deploy slice, and the already built
    governed models. No database, raw provider, policy writer or events port. Like Hermes's
    plugins.py:PluginContext.get_config (L270-280), config belongs to one capability; unlike its
    mutable manager facade, this context holds only the approved ports (design 4.1/4.4).
    SecretResolver remains async and resolves at every use (spec 01 Contracts/SecretResolver).
    04.03 owns constructing these contexts and calling descriptor.build.
    """

    config: BaseModel = field(repr=False)
    binding: Mapping[str, Any] = field(repr=False)
    env: str = field(repr=False)
    store: CapabilityStore | None = field(repr=False)
    _models: Mapping[str, GovernedModel | GovernedEmbedder] = field(repr=False)
    _secrets: SecretResolver = field(repr=False)
    _root: Path = field(repr=False)
    _task_artifacts: ArtifactStore | None = field(repr=False)
    _verification: object | None = field(repr=False)
    _quality: object | None = field(repr=False)
    _pr: object | None = field(repr=False)
    _skills: object | None = field(repr=False)
    _installer: bool = field(repr=False)
    _scaffold: bool = field(repr=False)
    _woocommerce: object | None = field(repr=False)
    _retrieval: object | None = field(repr=False)
    _knowledge_refs: object | None = field(repr=False)
    _knowledge: object | None = field(repr=False)
    _code_sandbox: object | None = field(repr=False)
    _email: object | None = field(repr=False)
    _with_web: bool = field(repr=False)

    def __init__(self, *, config: BaseModel, binding: Mapping[str, Any], env: str,
                 models: Mapping[str, GovernedModel | GovernedEmbedder], secrets: SecretResolver, root: Path,
                 store: CapabilityStore | None = None, _task_artifacts: ArtifactStore | None = None,
                 _verification: object | None = None, _quality: object | None = None, _pr: object | None = None,
                 _skills: object | None = None, _installer: bool = False, _scaffold: bool = False,
                 _woocommerce: object | None = None, _retrieval: object | None = None,
                 _knowledge_refs: object | None = None, _knowledge: object | None = None,
                 _code_sandbox: object | None = None, _with_web: bool = False, _email: object | None = None) -> None:
        if not isinstance(config, BaseModel):
            raise TypeError("BuildContext config is a validated config_model instance")
        if _config_problems(config):
            raise SpecRejected({"refusals": ["capability config contains forbidden deploy details or provider strings"]})
        if any((type(model) is not GovernedEmbedder if role == "embedding" else not isinstance(model, GovernedModel))
               for role, model in models.items()):
            raise GovernanceBypass("BuildContext models must be the gateway's governed handles")
        object.__setattr__(self, "config", config)
        object.__setattr__(self, "binding", _freeze_binding(binding))
        object.__setattr__(self, "env", env)
        object.__setattr__(self, "store", store)
        object.__setattr__(self, "_task_artifacts", _task_artifacts)
        object.__setattr__(self, "_verification", _verification)
        object.__setattr__(self, "_quality", _quality)
        object.__setattr__(self, "_pr", _pr)
        object.__setattr__(self, "_skills", _skills)
        object.__setattr__(self, "_installer", _installer)
        object.__setattr__(self, "_scaffold", _scaffold)
        object.__setattr__(self, "_woocommerce", _woocommerce)
        object.__setattr__(self, "_retrieval", _retrieval)
        object.__setattr__(self, "_knowledge_refs", _knowledge_refs)
        object.__setattr__(self, "_knowledge", _knowledge)
        object.__setattr__(self, "_code_sandbox", _code_sandbox)
        object.__setattr__(self, "_email", _email)   # The host's mail account binding, for the shipped email only
        # Whether the spec also enables web, for the code sandbox's guidance block only (compose sets it)
        object.__setattr__(self, "_with_web", bool(_with_web))
        object.__setattr__(self, "_models", MappingProxyType(dict(models)))
        object.__setattr__(self, "_secrets", secrets)
        object.__setattr__(self, "_root", root.resolve())

    def models(self, role: str) -> object:
        model = self._models.get(role)
        if model is None:
            raise SpecRejected({"refusals": ["capability model role is not configured"]})
        return model

    async def secret(self, ref: SecretRef) -> Secret:
        return await self._secrets.resolve(ref)

    def resolve_path(self, rel: str) -> Path:
        # Same containment mechanism as compose/load.py:_read_instructions (02.90). Deep Agents
        # deepagents@4394bcd libs/deepagents/deepagents/backends/filesystem.py:_resolve_path
        # (L204-214) confirms resolve + relative_to: a lexical prefix alone misses symlink escapes.
        # Python 3.10 and both path dialects, with fixed refusal text rather than a disclosed path.
        relative = PurePosixPath(rel.replace("\\", "/"))
        windows = PureWindowsPath(rel)
        if relative.is_absolute() or windows.drive or windows.root or rel.startswith("~") or ".." in relative.parts:
            raise SpecRejected({"refusals": ["capability path must be relative and inside the client package"]})
        try:
            target = (self._root / relative).resolve()
            target.relative_to(self._root)
        except (ValueError, OSError, RuntimeError):
            raise SpecRejected({"refusals": ["capability path resolves outside the client package or cannot resolve"]}) from None
        return target
