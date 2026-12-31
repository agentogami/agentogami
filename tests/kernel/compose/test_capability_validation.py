"""T04.02: static validation without building or resolving resources (spec 04 R2/R3/R9/R10;
design sections 4.1, 5, 10.3)."""
from __future__ import annotations

import sys
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from types import ModuleType
from typing import Any, Literal

import pytest
import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, SecretBytes, SecretStr, create_model, model_validator

from agentogami.contracts import AgentSpec
from agentogami.kernel.compose import DeploySpec, validate
from agentogami.testing.fakes.capability import FakeDescriptor

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "assist_minimal"


class ProbeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    model: str = "main"
    count: int = 1


PROBE_PUBLIC_SCHEMA = {"additionalProperties": False, "properties": {
    "model": {"title": "Model", "type": "string"}, "count": {"title": "Count", "type": "integer"}},
    "title": "ProbeConfig", "type": "object"}


def probe(monkeypatch: pytest.MonkeyPatch, **changes: Any) -> tuple[FakeDescriptor, dict[str, str]]:
    descriptor = FakeDescriptor("probe")
    descriptor.config_model = ProbeConfig
    for key, value in changes.items():
        setattr(descriptor, key, value)
    module = ModuleType("capability_validation_probe")
    module.descriptor = descriptor
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return descriptor, {"probe": f"{module.__name__}:descriptor"}


def spec(config: dict[str, Any] | None = None) -> AgentSpec:
    raw = yaml.safe_load((EXAMPLE / "agent.yaml").read_text(encoding="utf-8"))
    raw.update(instructions="Capability validation probe instructions.", tools={"modules": []},
               capabilities={"probe": config or {}})
    return AgentSpec.model_validate(raw)


def deploy() -> DeploySpec:
    return DeploySpec.model_validate(yaml.safe_load((EXAMPLE / "deploy" / "dev.yaml").read_text(encoding="utf-8")))


def messages(report: Any) -> str:
    return " ".join(r.message for r in report.refusals if r.rule == "capabilities")


def test_check_rejects_unmet_requires(monkeypatch: pytest.MonkeyPatch) -> None:
    descriptor, catalog = probe(monkeypatch, requires=frozenset({"retrieval"}))
    report = validate(spec(), deploy(), catalog=catalog)
    assert "unmet requires" in messages(report)
    assert not report.ok
    descriptor.provides = frozenset({"retrieval"})
    assert "unmet requires" not in messages(validate(spec(), deploy(), catalog=catalog))


def test_check_rejects_excluded_kernel_compat(monkeypatch: pytest.MonkeyPatch) -> None:
    descriptor, catalog = probe(monkeypatch, kernel_compat=">=0.9.0")
    report = validate(spec(), deploy(), catalog=catalog)
    assert "kernel_compat excludes" in messages(report)
    assert not report.ok
    descriptor.kernel_compat = ">=0.1.0,<0.2.0"      # a range that ends at this release: its upper bound is not in it
    assert "kernel_compat excludes" in messages(validate(spec(), deploy(), catalog=catalog))
    descriptor.kernel_compat = ">=0.2.0,<0.3.0"
    assert "kernel_compat excludes" not in messages(validate(spec(), deploy(), catalog=catalog))


@pytest.mark.parametrize("model", ["openai:gpt-4.1", "anthropic:code/model", "anthropic:claude-sonnet-4-6"])
def test_check_rejects_provider_string_in_capability_config(monkeypatch: pytest.MonkeyPatch, model: str) -> None:
    _, catalog = probe(monkeypatch)
    report = validate(spec({"model": model}), deploy(), catalog=catalog)
    assert "provider string" in messages(report)
    assert not report.ok
    assert model not in str(report.as_report()), "findings never echo capability values"
    assert "provider string" not in messages(validate(spec({"model": "main"}), deploy(), catalog=catalog))


@pytest.mark.parametrize("config", [{"count": True}, {"count": "bad-count"}, {"unknown": "never-echo-this"}])
def test_capability_config_model_refuses_invalid_config(monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]) -> None:
    _, catalog = probe(monkeypatch)
    report = validate(spec(config), deploy(), catalog=catalog)
    assert "invalid config" in messages(report)
    assert all(str(value) not in messages(report) for value in config.values())


class NeedsConfig(BaseModel):
    """What the brain meets in a real descriptor: a required number with a bound, a whole number, a choice."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    window: float = Field(gt=0, allow_inf_nan=False)
    count: int = 1
    mode: Literal["fast", "slow"] = "fast"


def refusal(report: Any) -> str:
    [text] = {r.message for r in report.refusals if r.rule == "capabilities"}
    return text


def test_a_refused_config_names_every_field_and_what_it_expects_in_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """P84: not just "invalid config for the capability's config_model": the brain has to know WHICH field and of what kind."""
    _, catalog = probe(monkeypatch, config_model=NeedsConfig)
    text = refusal(validate(spec({"count": "never-echo-this", "mode": "sideways", "unknown_knob": 1}), deploy(), catalog=catalog))
    assert text.startswith("invalid config for the capability's config_model: ") and "\n" not in text
    assert "window is required (a number above 0)" in text
    assert "count must be a whole number" in text
    assert "mode must be one of fast, slow" in text
    assert "unknown_knob is not a setting of this capability" in text
    assert "never-echo-this" not in text and "sideways" not in text, "names and types, never a value"


def test_a_refused_config_never_names_an_undeclared_key_that_is_not_a_plain_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """An input key the descriptor did not declare is only said when it is a plain identifier (a secret-shaped key never gets
    this far: the spec refuses it earlier); anything else is counted, never echoed."""
    _, catalog = probe(monkeypatch, config_model=NeedsConfig)
    odd = ("with-hyphen", "other-knob")
    text = refusal(validate(spec({"window": 1.0, **{key: 1 for key in odd}}), deploy(), catalog=catalog))
    assert text == "invalid config for the capability's config_model: 2 more unknown settings (names withheld)", text
    assert not any(key in text for key in odd)


def test_a_refusal_with_no_field_to_name_stays_the_bare_sentence(monkeypatch: pytest.MonkeyPatch) -> None:
    class Whole(ProbeConfig):
        @model_validator(mode="after")
        def fail(self):
            raise ValueError("fake-arbitrary-secret-0402")
    _, catalog = probe(monkeypatch, config_model=Whole)
    assert refusal(validate(spec(), deploy(), catalog=catalog)) == "invalid config for the capability's config_model"


def test_a_valid_config_for_the_same_model_has_no_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    _, catalog = probe(monkeypatch, config_model=NeedsConfig)
    assert messages(validate(spec({"window": 5.0}), deploy(), catalog=catalog)) == ""


@pytest.mark.parametrize("default", [
    {"nested": ["openai:gpt-4.1"]},
    {"nested": [{"password": "fake-password-0402"}]},
    {"nested": ["sk-" + "a1b2c3d4e5f6" * 4]},
    {"nested": ["postgresql://fake:fake@db.invalid/db"]},
    frozenset({"anthropic:claude-sonnet-4-6"}),
])
def test_capability_config_defaults_cannot_smuggle_provider_or_secret(monkeypatch: pytest.MonkeyPatch, default: Any) -> None:
    model = create_model("BadDefaults", payload=(Any, default))
    _, catalog = probe(monkeypatch, config_model=model)
    report = validate(spec(), deploy(), catalog=catalog)
    text = messages(report)
    assert "provider string" in text or "secret or environment binding" in text
    assert "fake-password-0402" not in str(report.as_report())
    assert "password" not in str(report.as_report())


def test_capability_config_validator_text_never_enters_findings(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenConfig(ProbeConfig):
        @model_validator(mode="after")
        def fail(self):
            raise ValueError("fake-arbitrary-secret-0402")

    _, catalog = probe(monkeypatch, config_model=BrokenConfig)
    report = validate(spec(), deploy(), catalog=catalog)
    assert "invalid config" in messages(report)
    assert "fake-arbitrary-secret-0402" not in str(report.as_report())


@pytest.mark.parametrize("compat", [">=garbage", ">=0.1.0,", "~=0.1.0", "", ">=0.1.0garbage",
                                    "==0.1.0rc1", "==0.1.0+different", ">=0.1.0-rc1"])
def test_capability_invalid_version_constraint_refuses_closed(monkeypatch: pytest.MonkeyPatch, compat: str) -> None:
    _, catalog = probe(monkeypatch, kernel_compat=compat)
    assert "kernel_compat excludes" in messages(validate(spec(), deploy(), catalog=catalog))


def test_validation_lists_capabilities_without_building_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    _, catalog = probe(monkeypatch, provides=frozenset({"retrieval"}))
    report = validate(spec(), deploy(), catalog=catalog)
    assert report.as_report()["capabilities"] == [{"id": "probe", "version": "1.0.0", "provides": ["retrieval"],
                                                 "requires": [], "config_schema": PROBE_PUBLIC_SCHEMA}]
    assert report.ok and report.refusals == ()


def test_capability_validation_imports_enabled_only_and_never_builds(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentogami.testing.fakes.capability import BUILT

    before = list(BUILT)
    _, catalog = probe(monkeypatch)
    catalog["disabled"] = "disabled_0402_must_not_import:descriptor"
    report = validate(spec(), deploy(), catalog=catalog)
    assert BUILT == before and "disabled_0402_must_not_import" not in sys.modules
    assert [item.id for item in report.capabilities] == ["probe"]


def test_enabled_catalog_id_alone_does_not_satisfy_requires(monkeypatch: pytest.MonkeyPatch) -> None:
    _, catalog = probe(monkeypatch, requires=frozenset({"disabled"}))
    catalog["disabled"] = "disabled_0402_must_not_import:descriptor"
    assert "unmet requires" in messages(validate(spec(), deploy(), catalog=catalog))
    assert "disabled_0402_must_not_import" not in sys.modules


def test_capability_does_not_hide_execute_tools_during_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    _, catalog = probe(monkeypatch)
    raw = spec().model_dump(mode="json")
    raw["tools"] = {"modules": ["compose_probe_execute"]}
    report = validate(AgentSpec.model_validate(raw), deploy(), catalog=catalog)
    assert any(r.rule == "execute" for r in report.refusals)
    assert not any(r.rule == "capabilities" for r in report.refusals)


@pytest.mark.postgres
def test_capability_assembly_refuses_before_resolving_models(compose_db, monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy import insert
    from agentogami.contracts import SpecRef, SpecRejected
    from agentogami.kernel.compose import spec_hash
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    from agentogami.kernel.state.tables import spec_snapshots
    from agentogami.testing.fakes.capability import BUILT
    from compose_harness import CLIENT_ID, EXAMPLE, composer, dev_secrets

    descriptor, catalog = probe(monkeypatch)
    enabled = spec()
    digest = spec_hash(enabled)
    resolver = dev_secrets()
    before = list(BUILT)

    async def run(engine):
        comp = composer(SqlUnitOfWorkFactory(engine), deploy=deploy(), catalog=catalog, secrets=resolver, client_root=EXAMPLE)
        # A snapshot that already exists must still meet today's composition checks.
        async with engine.begin() as conn:
            await conn.execute(insert(spec_snapshots).values(
                client_id=CLIENT_ID, tenant_id="*", spec_hash=digest, spec=enabled.model_dump(mode="json"),
                report={}, core_release="0.1.0",
            ))
        descriptor.kernel_compat = ">=999.0.0"  # today's checked metadata differs from the stored snapshot
        with pytest.raises(SpecRejected) as refused:
            await comp.assemble(SpecRef(client_id=CLIENT_ID, name=enabled.name, version=enabled.version, spec_hash=digest))
        assert "kernel_compat excludes" in str(refused.value.report)
        assert resolver.resolved == [] and BUILT == before

    compose_db.run(run)


def test_capability_semver_metadata_preserves_qualifiers(monkeypatch: pytest.MonkeyPatch) -> None:
    _, catalog = probe(monkeypatch, version="1.0.0-rc1+build.2")
    report = validate(spec(), deploy(), catalog=catalog)
    assert [item.version for item in report.capabilities] == ["1.0.0-rc1+build.2"]
    assert "invalid descriptor metadata" not in messages(report)


@pytest.mark.parametrize("changes", [{"provides": "retrieval"}, {"requires": {"retrieval"}}, {"version": "bad-version"}])
def test_capability_malformed_descriptor_refuses_without_leaking_metadata(monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]) -> None:
    _, catalog = probe(monkeypatch, **changes)
    report = validate(spec(), deploy(), catalog=catalog)
    assert "invalid descriptor metadata" in messages(report)
    assert not report.ok and report.capabilities == ()


@pytest.mark.parametrize("boundary", ["validation", "context"])
@pytest.mark.parametrize("kind", ["excluded", "url", "secret", "secret_bytes", "nested", "extra"])
def test_real_config_fields_refuse_hidden_deploy_details(monkeypatch, tmp_path, boundary, kind):
    """Precaution F1: inspect validated fields/containers, never serialization or secret contents."""
    from agentogami.contracts import SpecRejected
    from agentogami.kernel.compose.capabilities import CapabilityBuildContext
    from compose_harness import DictSecrets

    class Nested(BaseModel):
        payload: str = Field(default="openai:gpt-4.1", exclude=True)

    values = {
        "excluded": Field(default="openai:gpt-4.1", exclude=True),
        "url": HttpUrl("https://db.invalid/private"),
        "secret": SecretStr("fake-hidden-0402"),
        "secret_bytes": SecretBytes(b"fake-hidden-0402"),
        "nested": {"nested": [Nested()]},
        "extra": None,
    }
    annotation = {"url": HttpUrl, "secret": SecretStr, "secret_bytes": SecretBytes}.get(kind, Any)
    model = create_model("ActualFields", __config__=ConfigDict(extra="allow"), payload=(annotation, values[kind]))
    if kind == "extra":
        class ExtraModel(model):
            @model_validator(mode="after")
            def add_extra(self):
                self.__pydantic_extra__["extra"] = Nested()
                return self
        model = ExtraModel
    config = model.model_validate({})
    for secret_type in (SecretStr, SecretBytes):
        def forbidden_read(self):
            pytest.fail("config checking must not read secret contents")
        monkeypatch.setattr(secret_type, "get_secret_value", forbidden_read)
    if boundary == "validation":
        _, catalog = probe(monkeypatch, config_model=model)
        report = validate(spec(), deploy(), catalog=catalog)
        assert "provider string" in messages(report) or "secret or environment binding" in messages(report)
        assert "fake-hidden-0402" not in str(report.as_report())
    else:
        with pytest.raises(SpecRejected) as refused:
            CapabilityBuildContext(config=config, binding={}, env="dev", models={}, secrets=DictSecrets({}), root=tmp_path)
        assert "fake-hidden-0402" not in str(refused.value.report)


@pytest.mark.parametrize("field", ["provides", "requires"])
@pytest.mark.parametrize("name", ["sk-" + "a1b2c3d4e5f6" * 4, "C:/Users/review_probe/private-path", " ", "two names", "retrieval\n", "../outside"])
def test_metadata_names_refuse_unsafe_or_malformed_text(monkeypatch, field, name):
    """Precaution F2: report only safe logical names, never secret/path metadata."""
    _, catalog = probe(monkeypatch, **{field: frozenset({name})})
    report = validate(spec(), deploy(), catalog=catalog)
    assert "invalid descriptor metadata" in messages(report)
    assert report.capabilities == ()
    if name.strip():
        assert name not in str(report.as_report())


@pytest.mark.parametrize("bad_id", ["sk-" + "a1b2c3d4e5f6" * 4, "C:/Users/review_probe/private-path"])
def test_descriptor_id_mismatch_never_echoes_unchecked_id(monkeypatch, bad_id):
    """Precaution F2: identify the enabled catalog key without showing unchecked descriptor IDs."""
    from agentogami.kernel.compose.capabilities import CapabilityRefused, load_capability
    _, catalog = probe(monkeypatch, id=bad_id)
    with pytest.raises(CapabilityRefused) as refused:
        load_capability(catalog, "probe")
    assert "probe" in str(refused.value)
    assert bad_id not in str(refused.value)
    report = validate(spec(), deploy(), catalog=catalog)
    assert bad_id not in str(report.as_report())
    assert report.capabilities == ()


@pytest.mark.parametrize("field", ["id", "version", "provides", "requires", "kernel_compat", "config_model", "build"])
def test_descriptor_metadata_access_failure_is_a_sanitized_refusal(monkeypatch, field):
    """Precaution F3: runtime protocol/property failures cannot escape or echo their payload."""
    descriptor, catalog = probe(monkeypatch)
    class BrokenDescriptor:
        # Declared too: from Python 3.12 the protocol's isinstance reads attributes statically, so only the read below raises.
        id = version = provides = requires = kernel_compat = config_model = None

        def build(self, ctx): ...

        def __getattribute__(self, name):
            if name == field:
                raise ValueError("fake-property-payload-0402")
            return getattr(descriptor, name)
    sys.modules["capability_validation_probe"].descriptor = BrokenDescriptor()
    report = validate(spec(), deploy(), catalog=catalog)
    assert "invalid descriptor metadata" in messages(report)
    assert "fake-property-payload-0402" not in str(report.as_report())
    assert report.capabilities == ()


def test_descriptor_metadata_validation_failure_is_contained(monkeypatch):
    """Precaution F3: malformed containers can raise while their metadata is checked."""
    class BrokenNames(frozenset):
        def __or__(self, other):
            raise ValueError("fake-metadata-payload-0402")
    _, catalog = probe(monkeypatch, provides=BrokenNames({"retrieval"}))
    report = validate(spec(), deploy(), catalog=catalog)
    assert "invalid descriptor metadata" in messages(report)
    assert "fake-metadata-payload-0402" not in str(report.as_report())
    assert report.capabilities == ()


def test_oversized_version_conversion_refuses_closed(monkeypatch):
    """Precaution F3: numeric conversion limits are fixed compatibility refusals."""
    _, catalog = probe(monkeypatch, kernel_compat=">=" + "9" * 5000)
    report = validate(spec(), deploy(), catalog=catalog)
    assert "kernel_compat excludes" in messages(report)
    assert "9999999999" not in str(report.as_report())


def test_checked_metadata_is_not_read_again_for_requirements_or_reports(monkeypatch):
    """Precaution F3/F2: report and dependency checks use the metadata already checked."""
    from agentogami.kernel.compose import capabilities
    descriptor, catalog = probe(monkeypatch, provides=frozenset({"retrieval"}), requires=frozenset({"retrieval"}))
    reads = {}
    class OnceDescriptor:
        def __getattribute__(self, name):
            reads[name] = reads.get(name, 0) + 1
            if reads[name] > 1:
                raise ValueError("fake-second-read-0402")
            return getattr(descriptor, name)
    # Isolate the check/report phase from the loader's independent protocol check.
    monkeypatch.setattr(capabilities, "load_capability", lambda catalog, key: OnceDescriptor())
    report = validate(spec(), deploy(), catalog=catalog)
    assert report.as_report()["capabilities"] == [{"id": "probe", "version": "1.0.0", "provides": ["retrieval"],
                                                 "requires": ["retrieval"], "config_schema": PROBE_PUBLIC_SCHEMA}]
    assert "invalid descriptor metadata" not in messages(report)
    assert "unmet requires" not in messages(report)
    assert all(count == 1 for count in reads.values())


def test_descriptor_id_comparison_failure_is_contained(monkeypatch):
    """Precaution F3: an invalid ID's comparison/truth test is part of metadata validation."""
    class InvalidId:
        def __eq__(self, other):
            return self
        def __bool__(self):
            raise ValueError("fake-id-comparison-0402")
        def __repr__(self):
            pytest.fail("diagnostics must never represent an unchecked ID")
    _, catalog = probe(monkeypatch, id=InvalidId())
    report = validate(spec(), deploy(), catalog=catalog)
    assert "invalid descriptor metadata" in messages(report)
    assert "fake-id-comparison-0402" not in str(report.as_report())
    assert report.capabilities == ()


def test_descriptor_module_attribute_failure_is_contained(monkeypatch):
    """Precaution F3: module attribute resolution errors use the same sanitized refusal."""
    _, catalog = probe(monkeypatch)
    module = sys.modules["capability_validation_probe"]
    del module.descriptor
    def broken(name):
        raise ValueError("fake-module-property-0402")
    module.__getattr__ = broken
    report = validate(spec(), deploy(), catalog=catalog)
    assert "invalid descriptor metadata" in messages(report)
    assert "fake-module-property-0402" not in str(report.as_report())
    assert report.capabilities == ()


@pytest.mark.parametrize("boundary", ["check", "validation", "context"])
@pytest.mark.parametrize("path_type", [Path, PurePath, PurePosixPath, PureWindowsPath])
@pytest.mark.parametrize("shape", ["default", "excluded", "nested", "nested_key"])
def test_typed_paths_cannot_hide_forbidden_config(monkeypatch, tmp_path, boundary, path_type, shape):
    """Precaution F1 follow-on: actual default/excluded/nested paths obey the string policy."""
    from agentogami.contracts import SpecRejected
    from agentogami.kernel.compose.capabilities import CapabilityBuildContext, check_capabilities
    from compose_harness import DictSecrets

    value = path_type("C:/Users/review_probe/private-path")
    annotation = Path if isinstance(value, Path) else PurePath
    nested = create_model("NestedPaths", __config__=ConfigDict(arbitrary_types_allowed=True),
                          payload=(annotation, Field(default=value, exclude=True)))
    default = ({"nested": [{value: "safe"}]} if shape == "nested_key" else
               {"nested": (nested(),)} if shape == "nested" else Field(default=value, exclude=shape == "excluded"))
    model = create_model("PathConfig", __config__=ConfigDict(arbitrary_types_allowed=True),
                         payload=(Any if shape.startswith("nested") else annotation, default))
    config = model.model_validate({})
    _, catalog = probe(monkeypatch, config_model=model)
    if boundary == "check":
        checked, failed = check_capabilities(catalog, {"probe": {}})
        assert failed == {}
        assert "config holds a secret or environment binding" in checked["probe"].problems
        assert all(str(value) not in problem for problem in checked["probe"].problems)
    elif boundary == "validation":
        report = validate(spec(), deploy(), catalog=catalog)
        assert "secret or environment binding" in messages(report)
        assert str(value) not in str(report.as_report())
        assert "review_probe" not in str(report.as_report())
    else:
        with pytest.raises(SpecRejected) as refused:
            CapabilityBuildContext(config=config, binding={}, env="dev", models={}, secrets=DictSecrets({}), root=tmp_path)
        assert "review_probe" not in str(refused.value.report)


@pytest.mark.parametrize("boundary", ["check", "validation", "context"])
@pytest.mark.parametrize("path_type", [Path, PurePath, PurePosixPath, PureWindowsPath])
@pytest.mark.parametrize("shape", ["value", "key"])
def test_typed_relative_paths_remain_legitimate_config(monkeypatch, tmp_path, boundary, path_type, shape):
    """Precaution F1 follow-on: normal relative paths remain safe at every config boundary."""
    from agentogami.kernel.compose.capabilities import CapabilityBuildContext, check_capabilities
    from compose_harness import DictSecrets

    value = path_type("data/config.json")
    annotation = Path if isinstance(value, Path) else PurePath
    default = {value: "safe"} if shape == "key" else value
    model = create_model("RelativePathConfig", __config__=ConfigDict(arbitrary_types_allowed=True),
                         payload=(Any if shape == "key" else annotation, Field(default=default, exclude=True)))
    config = model.model_validate({})
    _, catalog = probe(monkeypatch, config_model=model)
    if boundary == "check":
        checked, failed = check_capabilities(catalog, {"probe": {}})
        assert failed == {} and checked["probe"].problems == ()
    elif boundary == "validation":
        report = validate(spec(), deploy(), catalog=catalog)
        assert report.ok and report.refusals == ()
    else:
        ctx = CapabilityBuildContext(config=config, binding={}, env="dev", models={}, secrets=DictSecrets({}), root=tmp_path)
        assert ctx.config.payload == default


@pytest.mark.parametrize("boundary,kind", [
    (boundary, kind) for boundary in ("check", "validation", "context")
    for kind in ("http_url", "secret_str", "secret_bytes")
] + [("check", "generic_secret"), ("context", "kernel_secret"),
     ("validation", "core_url"), ("check", "multi_host_url"), ("context", "any_url")])
def test_typed_config_keys_refuse_known_url_and_secret_holders(monkeypatch, tmp_path, boundary, kind):
    """Precaution F1 recheck: reuse holder classification on keys at real config boundaries."""
    from pydantic import AnyUrl, Secret as PydanticSecret
    from pydantic_core import MultiHostUrl, Url
    from agentogami.contracts import Secret, SpecRejected
    from agentogami.kernel.compose.capabilities import CapabilityBuildContext, check_capabilities
    from compose_harness import DictSecrets

    factories = {
        "http_url": lambda: HttpUrl("https://db.invalid/private"),
        "secret_str": lambda: SecretStr("fake-hidden-0402"),
        "secret_bytes": lambda: SecretBytes(b"fake-hidden-0402"),
        "generic_secret": lambda: PydanticSecret("fake-hidden-0402"),
        "kernel_secret": lambda: Secret("fake-hidden-0402"),
        "core_url": lambda: Url("https://db.invalid/private"),
        "multi_host_url": lambda: MultiHostUrl("postgresql://db.invalid/private"),
        "any_url": lambda: AnyUrl("https://db.invalid/private"),
    }
    key = factories[kind]()
    payload = {key: "safe"}
    # Avoid Pydantic's default deepcopy rehashing secret keys before the scanner runs.
    model = create_model("TypedKeys", payload=(dict, Field(default_factory=lambda: payload)))
    config = model.model_validate({})
    # Checkers must classify known holders without secret extraction or representation.
    def forbidden(self):
        pytest.fail("config key checks must not reveal or represent holder contents")
    monkeypatch.setattr(Secret, "reveal", forbidden)
    for holder in (PydanticSecret, SecretStr, SecretBytes):
        monkeypatch.setattr(holder, "get_secret_value", forbidden)
    _, catalog = probe(monkeypatch, config_model=model)
    if boundary == "check":
        checked, failed = check_capabilities(catalog, {"probe": {}})
        assert failed == {}
        assert "config holds a secret or environment binding" in checked["probe"].problems
        text = " ".join(checked["probe"].problems)
    elif boundary == "validation":
        report = validate(spec(), deploy(), catalog=catalog)
        assert "secret or environment binding" in messages(report)
        text = str(report.as_report())
    else:
        with pytest.raises(SpecRejected) as refused:
            CapabilityBuildContext(config=config, binding={}, env="dev", models={}, secrets=DictSecrets({}), root=tmp_path)
        text = str(refused.value.report)
    assert "fake-hidden-0402" not in text and "db.invalid" not in text


@pytest.mark.parametrize("boundary", ["check", "validation", "context"])
def test_typed_config_key_check_preserves_legitimate_keys(monkeypatch, tmp_path, boundary):
    """Precaution F1 recheck: relative paths, integer and ordinary safe keys remain accepted."""
    from agentogami.kernel.compose.capabilities import CapabilityBuildContext, check_capabilities
    from compose_harness import DictSecrets

    payload = {1: "safe", Path("data/config.json"): "safe", PurePosixPath("data/other.json"): "safe",
               "cache_key": "safe"}
    model = create_model("SafeKeys", payload=(dict, payload))
    config = model.model_validate({})
    _, catalog = probe(monkeypatch, config_model=model)
    if boundary == "check":
        checked, failed = check_capabilities(catalog, {"probe": {}})
        assert failed == {} and checked["probe"].problems == ()
    elif boundary == "validation":
        report = validate(spec(), deploy(), catalog=catalog)
        assert report.ok and report.refusals == ()
    else:
        ctx = CapabilityBuildContext(config=config, binding={}, env="dev", models={}, secrets=DictSecrets({}), root=tmp_path)
        assert ctx.config.payload == payload
