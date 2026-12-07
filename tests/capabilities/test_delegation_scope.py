"""04.61 pure T04.61 slice; durable child allocation is tested by its owner."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from agentogami.contracts import ApprovalNever, AuthorityWidening, EffectClass, GuardViolation, Limits, RunScope, SpecRef, ToolSpec

NOW = datetime(2026, 10, 14, tzinfo=timezone.utc)


class Args(BaseModel):
    pass


def _pin(**changes):
    return SpecRef(**{"client_id": "client", "name": "checker", "version": "1", "spec_hash": "a" * 64, **changes})


def _limits(**changes):
    return Limits(**{"model_requests": 10, "tool_calls": 20, "active_time_s": 90.0,
                     "policy_denials": 3, "spend": 100, **changes})


def _scope(**changes):
    return RunScope(**{"allowed_tools": {"notes.read", "notes.write"}, "limits": _limits(), "depth": 0,
                       "deadline": NOW + timedelta(seconds=120), **changes})


def _tool(name="notes.read", **changes):
    return ToolSpec(**{"name": name, "version": "1", "input_model": Args, "effect": EffectClass.READ,
                       "scopes": frozenset(), "approval": ApprovalNever(), **changes})


def _derive(**changes):
    import agentogami
    assert (Path(agentogami.__file__).parent / "capabilities/delegation/scope.py").is_file(), (
        "04.61 requires a pinned child scope and final-resolved tool policy")
    from agentogami.capabilities.delegation.config import DelegationConfig
    from agentogami.capabilities.delegation.scope import child_scope
    config = DelegationConfig(allowed_specs=(_pin(),), max_concurrent=2,
        sublimit=_limits(model_requests=4, tool_calls=5, active_time_s=30.0, spend=40), timeout_s=45.0)
    args = {"config": config, "parent": _scope(),
        "requested": _scope(allowed_tools={"notes.read"}, depth=1, deadline=NOW + timedelta(seconds=500)),
        "spec_ref": _pin(), "client_id": "client", "max_depth": 1, "child_max_depth": 0,
        "final_tools": (_tool(),), "blocked_keys": frozenset(), "inherited_denies": frozenset(), "now": NOW}
    args.update(changes)
    return child_scope(**args)


def test_child_scope_budget_deadline_depth_pure_configuration_slice():
    result = _derive()
    assert result.allowed_tools == frozenset({"notes.read"}) and result.depth == 1
    assert result.limits == _limits(model_requests=4, tool_calls=5, active_time_s=30.0, spend=40)
    assert result.deadline == NOW + timedelta(seconds=45)
    earlier = _derive(requested=_scope(allowed_tools={"notes.read"}, depth=1, deadline=NOW+timedelta(seconds=20)))
    assert earlier.deadline == NOW + timedelta(seconds=20)
    assert _scope().depth == 0 and _scope().limits.spend == 100


@pytest.mark.parametrize("changes", [{"name": "other"}, {"version": "2"}, {"spec_hash": "b" * 64},
                                     {"client_id": "foreign"}])
def test_delegation_scope_rejects_changed_pin_instead_of_resolving_latest(changes):
    with pytest.raises(GuardViolation):
        _derive(spec_ref=_pin(**changes))


@pytest.mark.parametrize("bad", ["missing", "disabled", "client", "maxdepth", "deeper_spec", "same_depth", "skip_depth", "grant"])
def test_delegation_scope_refuses_disabled_depth_widening_and_session_grants(bad):
    from agentogami.capabilities.delegation.config import DelegationConfig
    changes = {"missing": {"config": None}, "disabled": {"config": DelegationConfig()},
        "client": {"client_id": "foreign"}, "maxdepth": {"max_depth": 0},
        "deeper_spec": {"child_max_depth": 2}, "same_depth": {"requested": _scope(depth=0)},
        "skip_depth": {"requested": _scope(depth=2)}, "grant": {"grant_id": "live-parent-session-grant"}}[bad]
    with pytest.raises(GuardViolation):
        _derive(**changes)


@pytest.mark.parametrize("limit", list(Limits.model_fields))
def test_delegation_scope_never_hides_requested_parent_limit_widening(limit):
    value = getattr(_limits(), limit) + 1
    with pytest.raises(AuthorityWidening):
        _derive(requested=_scope(allowed_tools={"notes.read"}, limits=_limits(**{limit: value}), depth=1))


def test_delegation_scope_refuses_requested_tool_widening_instead_of_filtering():
    with pytest.raises(AuthorityWidening):
        _derive(requested=_scope(allowed_tools={"notes.read", "outside"}, depth=1),
                final_tools=(_tool(), _tool("outside")))


@pytest.mark.parametrize("name", ["create_schedule", "set_auto_resume", "memory_write", "memory_edit"])
def test_delegation_scope_blocks_forbidden_tool_after_mixed_collection_resolution(name):
    # Even a READ/misclassified declaration in an unselected mixed bundle is refused.
    with pytest.raises(GuardViolation):
        _derive(parent=_scope(allowed_tools={"notes.read", name}), final_tools=(_tool(), _tool(name)))


@pytest.mark.parametrize("source", ["blocked_keys", "inherited_denies"])
def test_delegation_scope_preserves_authoritative_alias_and_parent_deny_keys(source):
    alias = "mcp__custom__ordinary_name"
    with pytest.raises(GuardViolation):
        _derive(parent=_scope(allowed_tools={"notes.read", alias}), final_tools=(_tool(), _tool(alias)),
                **{source: frozenset({alias})})


@pytest.mark.parametrize("bad", ["missing_tool", "wider_collection", "duplicate", "untyped", "string_denies"])
def test_delegation_scope_requires_complete_typed_unique_final_collection(bad):
    changes = {"missing_tool": {"final_tools": ()}, "wider_collection": {"final_tools": (_tool(), _tool("outside"))},
        "duplicate": {"final_tools": (_tool(), _tool())}, "untyped": {"final_tools": ({"name": "notes.read"},)},
        "string_denies": {"inherited_denies": "notes.read"}}[bad]
    with pytest.raises((GuardViolation, TypeError)):
        _derive(**changes)


def test_delegation_scope_revalidates_unchecked_inputs_and_expired_deadlines():
    for changes in ({"max_depth": True}, {"child_max_depth": "1"}, {"now": NOW.replace(tzinfo=None)},
        {"requested": _scope().model_copy(update={"depth": True})},
        {"parent": _scope().model_copy(update={"limits": _limits().model_copy(update={"spend": -1})})}):
        with pytest.raises((ValidationError, TypeError, ValueError)):
            _derive(**changes)
    with pytest.raises(GuardViolation):
        _derive(parent=_scope(deadline=NOW))


def test_delegation_scope_clamps_to_parent_without_timeout_and_preserves_empty_scope():
    from agentogami.capabilities.delegation.config import DelegationConfig
    config = DelegationConfig(allowed_specs=(_pin(),), max_concurrent=1, sublimit=_limits())
    result = _derive(config=config)
    assert result.deadline == _scope().deadline
    empty = _derive(config=config, requested=_scope(allowed_tools=set(), depth=1), final_tools=())
    assert empty.allowed_tools == frozenset(), "empty never means inherit the parent's tools"
    huge = config.model_copy(update={"timeout_s": 1e300})
    assert _derive(config=huge).deadline == _scope().deadline
    assert _derive(max_depth=2, child_max_depth=2).depth == 1, "private fixtures can test positive caps"


def test_shipped_delegation_remains_disabled_by_default_and_packaged_brain_unchanged():
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.capabilities.delegation.config import DelegationConfig
    from agentogami.contracts import Profile
    from brain.kernel import brain_agentspec
    from agentogami.hosts.client import load_client
    from agentogami.kernel.compose import load_profile
    from agentogami.testing.reference.harness import CLIENT_ROOT, ENV

    assert CATALOG["delegation"] == "agentogami.capabilities.delegation.descriptor:descriptor"
    defaults = DelegationConfig()
    assert defaults.allowed_specs == () and defaults.max_concurrent is None and defaults.sublimit is None
    reference = load_client(CLIENT_ROOT, ENV).spec
    assert "delegation" not in reference.capabilities
    assert load_profile(Profile.ACT).run_limits(reference).max_depth == 0
    assert load_profile(Profile.RESEARCH).run_limits(reference).max_depth == 0
    assert load_profile(Profile.RESEARCH).verified is True
    brain = brain_agentspec()
    assert brain.profile is Profile.OPERATOR and "delegation" not in brain.capabilities
    assert brain.limits.max_depth == 0
    assert brain.tools.modules == ("brain.kernel",)
