"""04.61 partial: immutable helper/config inputs, without enabling spawning."""
from pathlib import Path

import pytest
from pydantic import ValidationError


def test_delegation_compiled_helper_rows_are_detached_and_immutable():
    import agentogami
    module = Path(agentogami.__file__).parent / "capabilities/delegation/config.py"
    assert module.is_file(), "04.61 requires typed immutable delegation configuration"
    from agentogami.capabilities.delegation.config import HelperConfig
    source = {"name": "checker", "description": "Check totals.", "system_prompt": "Check only.",
              "tools": ["notes.read"]}
    helper = HelperConfig.model_validate(source)
    source["tools"].append("notes.write")
    assert helper.tools == ("notes.read",)
    assert helper.model_dump(mode="json") == {"name": "checker", "description": "Check totals.",
        "system_prompt": "Check only.", "tools": ["notes.read"]}
    with pytest.raises(ValidationError):
        helper.name = "different"
    with pytest.raises(ValidationError):
        HelperConfig.model_validate({**source, "max_depth": 2})


def _pin(**changes):
    from agentogami.contracts import SpecRef
    return SpecRef(**{"client_id": "client", "name": "checker", "version": "1", "spec_hash": "a" * 64,
                      **changes})


def _limits(**changes):
    from agentogami.contracts import Limits
    return Limits(**{"model_requests": 4, "tool_calls": 5, "active_time_s": 6.0,
                     "policy_denials": 2, "spend": 30, **changes})


def _config(**changes):
    from agentogami.capabilities.delegation import config
    assert hasattr(config, "DelegationConfig"), "04.61 requires exact pins and explicit child allocation caps"
    return config.DelegationConfig.model_validate({"allowed_specs": [_pin()], "max_concurrent": 2,
        "sublimit": _limits(), "timeout_s": 30.0, **changes})


def test_delegation_enabled_configuration_requires_exact_pins_and_explicit_caps():
    from agentogami.capabilities.delegation import config
    enabled = _config()
    assert enabled.allowed_specs == (_pin(),) and enabled.max_concurrent == 2
    assert enabled.sublimit == _limits() and enabled.timeout_s == 30.0
    assert config.PARENT_RESERVE_PERCENT == 10  # spec4.3; ledger enforces it later
    disabled = config.DelegationConfig()
    assert disabled.allowed_specs == () and disabled.max_concurrent is None and disabled.sublimit is None
    for missing in ("max_concurrent", "sublimit"):
        with pytest.raises(ValidationError):
            _config(**{missing: None})
    with pytest.raises(ValidationError):
        _config(allowed_specs=[{"client_id": "client", "name": "checker"}])
    with pytest.raises(ValidationError):
        _config(allowed_specs=[_pin(), _pin(spec_hash="b" * 64)])
    with pytest.raises(ValidationError):
        enabled.max_concurrent = 3


@pytest.mark.parametrize("field,value", [("max_concurrent", True), ("max_concurrent", "2"),
    ("max_concurrent", 0), ("timeout_s", True), ("timeout_s", "30"), ("timeout_s", float("nan")),
    ("timeout_s", float("inf")), ("timeout_s", 0), ("sublimit", {"spend": -1})])
def test_delegation_config_rejects_invalid_caps_instead_of_reference_fallback(field, value):
    with pytest.raises(ValidationError):
        _config(**{field: value})


def test_delegation_config_detaches_nested_sources_and_revalidates_unchecked_limits():
    from agentogami.capabilities.delegation import config
    pins = [_pin()]
    helpers = [{"name": "checker", "tools": ["notes.read"]}]
    enabled = _config(allowed_specs=pins, helpers=helpers)
    pins.clear()
    helpers[0]["tools"].append("notes.write")
    assert enabled.allowed_specs == (_pin(),) and enabled.helpers[0].tools == ("notes.read",)
    with pytest.raises(ValidationError):
        _config(sublimit=_limits().model_copy(update={"spend": -1}))
    with pytest.raises(ValidationError):
        config.DelegationConfig.model_validate(enabled.model_copy(update={"max_concurrent": True}))


def test_delegation_typed_config_accepts_actual_compiler_helpers():
    from agentogami.buildspec_compile import BuildSpecCompileError, CompileMeta, to_agentspec
    from agentogami.capabilities.delegation.config import DelegationConfig
    helper = {"name": "checker", "description": "Check notes.", "system_prompt": "Read notes only.",
              "tools": ["notes.read"]}
    source = {"v": 1, "system_prompt": "Help with notes.", "toggles": {"subagents": True},
              "registered_tools": [{"name": "notes.read", "version": 1}], "subagents": [helper]}
    meta = CompileMeta(name="probe", version="1", model="anthropic:claude-sonnet-5-5", max_output_tokens=4000,
                       tool_modules={("notes.read", 1): "compose_probe_tools"})
    # Typed helper data is usable without claiming compiler/runtime activation.
    from copy import deepcopy
    before = deepcopy(source)
    parsed = DelegationConfig.model_validate({"helpers": source["subagents"]})
    assert [row.model_dump(mode="json") for row in parsed.helpers] == [helper]
    assert parsed.allowed_specs == () and parsed.max_concurrent is None
    # 05.18: the helpers compile into the capability's rows beside the deployment's own configuration; without that
    # configuration nothing is invented.
    with pytest.raises(BuildSpecCompileError, match="subagents.*trusted deployment configuration"):
        to_agentspec(source, meta)
    from dataclasses import replace
    spec, _ = to_agentspec(source, replace(meta, capability_configs={"delegation": {}}))
    compiled = DelegationConfig.model_validate(spec.capabilities["delegation"])
    assert [row.model_dump(mode="json") for row in compiled.helpers] == [helper]
    assert source == before
