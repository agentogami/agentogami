"""The kernel's core contracts: enums, identity and scope, `Limits`, `RunScope.narrow`, `RunDeps`
and the errors (work item 01.02; spec 01 §4.1, §4.2; design §5 L374–513, I4).

`agentogami/contracts.py` carries no behaviour except `RunScope.narrow` (spec 01 §4.1), so these are
unit tests on the records themselves. Expected values are literals copied from spec 01 §4.1 and the
design's `agent.yaml` example (§12.2 L1202–1206), never recomputed from the module.
"""

from __future__ import annotations

import datetime as dt
import pickle

import pytest
from pydantic import ValidationError

from agentogami import contracts as c

# A Work-mode scope in the shape 02.84 tests Chat on: one tool of each kind (dispatch-policy.md,
# row 02.84). `RunScope.allowed_tools` holds tool names only; which tools Chat drops is policy's
# call (`policy.root_scope(principal, spec, mode)`, 02.84), never contracts' (spec 01 §4.1: no
# policy logic here). It is not an effect-class filter: `ws_read` is READ and Chat still drops it.
READ_TOOL = "web_search"  # READ; one of Chat's tools (spec 04 brain-growth §4.8)
WRITE_TOOL = "add_note"  # WRITE_RECONCILABLE (design §12.2); Chat keeps it, with its approvals
EXECUTE_TOOL = "run_in_sandbox"  # EXECUTE (brain-growth §4.8)
WORKSPACE_TOOL = "ws_read"  # READ, but a task-workspace tool (brain-growth §4.1, §4.8)
TASK_TOOL = "create_task"  # WRITE_IDEMPOTENT, a task tool (brain-growth §4.1)
WORK_TOOLS = frozenset({READ_TOOL, WRITE_TOOL, EXECUTE_TOOL, WORKSPACE_TOOL, TASK_TOOL})

LIMIT_FIELDS = ("model_requests", "tool_calls", "active_time_s", "policy_denials", "spend")

# Design §12.2 L1202–1206: per_run 40 model requests, 80 tool calls, 600 s active time,
# max_policy_denials 3, a $2.00 budget; money is integer micro-units (design §9.1 L919).
WORK_LIMITS = {"model_requests": 40, "tool_calls": 80, "active_time_s": 600.0, "policy_denials": 3, "spend": 2_000_000}
DEADLINE = dt.datetime(2026, 10, 15, 12, 0, tzinfo=dt.timezone.utc)


def _limits(**changes: object) -> c.Limits:
    return c.Limits(**{**WORK_LIMITS, **changes})


def _work_scope() -> c.RunScope:
    return c.RunScope(allowed_tools=WORK_TOOLS, limits=_limits(), depth=0, deadline=DEADLINE)


# Each case: (tools passed to narrow, or None; limit changes, or None; does it widen?)
NARROWINGS = [
    pytest.param(None, None, False, id="nothing-changes"),
    pytest.param({READ_TOOL}, None, False, id="a-tool-subset"),
    pytest.param(set(), None, False, id="no-tools-at-all"),
    pytest.param(None, {}, False, id="equal-limits"),
    pytest.param(None, {"spend": 500_000, "active_time_s": 60.0}, False, id="smaller-limits"),
    pytest.param({READ_TOOL, WRITE_TOOL}, {"tool_calls": 10}, False, id="subset-and-smaller-limits"),
    pytest.param(WORK_TOOLS | {"send_payment"}, None, True, id="a-tool-outside-the-scope"),
    pytest.param({"send_payment"}, {"spend": 0}, True, id="a-new-tool-with-smaller-limits"),
    pytest.param(None, {"model_requests": 41}, True, id="more-model_requests"),
    pytest.param(None, {"tool_calls": 81}, True, id="more-tool_calls"),
    pytest.param(None, {"active_time_s": 600.5}, True, id="more-active_time_s"),
    pytest.param(None, {"policy_denials": 4}, True, id="more-policy_denials"),
    pytest.param(None, {"spend": 2_000_001}, True, id="more-spend"),
    pytest.param(None, {"model_requests": 39, "tool_calls": 81}, True, id="one-limit-less-another-more"),
]


@pytest.mark.parametrize(("tools", "limit_changes", "widens"), NARROWINGS)
def test_runscope_narrow_only_subsets(tools, limit_changes, widens):
    """T01.02 (spec 01 §4.1 "Narrowing"; design §5 L420–423, I4): `narrow` raises
    `AuthorityWidening` unless the tools are a subset and no limit grows. It never filters a
    widening silently (the adaptation of Hermes's `_resolve_child_toolsets`, which intersects).
    A subset, or equal limits, gives a new frozen scope with the same depth and deadline."""
    work = _work_scope()
    limits = None if limit_changes is None else _limits(**limit_changes)
    if widens:
        with pytest.raises(c.AuthorityWidening):
            work.narrow(tools=tools, limits=limits)
        assert work == _work_scope()  # the scope it was called on is untouched
        return
    narrowed = work.narrow(tools=tools, limits=limits)
    assert narrowed.allowed_tools == (WORK_TOOLS if tools is None else frozenset(tools))
    assert narrowed.limits == (work.limits if limits is None else limits)
    assert (narrowed.depth, narrowed.deadline) == (work.depth, work.deadline)
    assert narrowed is not work
    with pytest.raises(ValidationError):
        narrowed.allowed_tools = WORK_TOOLS  # frozen: a scope never changes after admission


def test_chat_narrowing_drops_execute_workspace_and_task_tools():
    """Chat is a `narrow` at run start without EXECUTE, task-workspace and
    task tools; reads and writes stay. Policy computes the subset (`policy.root_scope(principal,
    spec, mode)`, 02.84); contracts only guarantees it is a narrowing."""
    chat = _work_scope().narrow(tools=WORK_TOOLS - {EXECUTE_TOOL, WORKSPACE_TOOL, TASK_TOOL})
    assert chat.allowed_tools == {READ_TOOL, WRITE_TOOL}
    assert chat.limits == _limits()


def test_runscope_narrow_restricts_depth_and_deadline_for_children():
    """04.60 shared seam / I4: increment depth, shorten deadline; never regain authority."""
    parent = _work_scope().model_copy(update={"depth": 2})
    earlier = DEADLINE - dt.timedelta(seconds=1)
    child = parent.narrow(depth=3, deadline=earlier, tools={READ_TOOL})
    assert child.depth == 3 and child.deadline == earlier and child.allowed_tools == {READ_TOOL}
    assert parent.narrow(depth=2, deadline=DEADLINE) == parent
    for change in ({"depth":1}, {"deadline": DEADLINE+dt.timedelta(seconds=1)}):
        with pytest.raises(c.AuthorityWidening): parent.narrow(**change)
    for depth in (True, "3", -1, 1.5):
        with pytest.raises(ValidationError): parent.narrow(depth=depth)
    with pytest.raises(ValidationError): parent.narrow(deadline=DEADLINE.replace(tzinfo=None))
    for change in ({"depth": True}, {"depth": -1}, {"deadline": DEADLINE.replace(tzinfo=None)}):
        poisoned = parent.model_copy(update=change)
        with pytest.raises(ValidationError): poisoned.narrow()


@pytest.mark.parametrize("dropped", [EXECUTE_TOOL, WORKSPACE_TOOL, TASK_TOOL])
def test_a_chat_scope_cannot_regain_a_dropped_tool(dropped):
    """Routing may only narrow (spec 01 §4.1): from a Chat scope, adding back the sandbox,
    a task-workspace tool or a task tool is a widening, so it needs a user action and a new run."""
    chat = _work_scope().narrow(tools={READ_TOOL, WRITE_TOOL})
    with pytest.raises(c.AuthorityWidening):
        chat.narrow(tools={READ_TOOL, WRITE_TOOL, dropped})


# Spec 01 §4.1, Enums row, value for value (design §5 L380–476 for the ones it sketches; adds
# `no_progress`, and add `unknown`, stacks the profiles).
ENUM_VALUES = [
    pytest.param("RunStatus", (
        "admitted", "running", "waiting_approval", "interrupted", "needs_reconciliation",
        "completed", "failed", "cancelled", "limit_reached",
    ), id="RunStatus"),
    pytest.param("OperationStatus", (
        "awaiting_approval", "admitted", "succeeded", "failed", "unknown", "resolved", "rejected",
    ), id="OperationStatus"),
    pytest.param("ApprovalStatus", (
        "pending", "approved", "denied", "expired", "superseded", "consumed",
    ), id="ApprovalStatus"),
    pytest.param("EffectClass", (
        "read", "write_idempotent", "write_reconcilable", "write_unsafe", "execute", "unknown",
    ), id="EffectClass"),
    pytest.param("LimitReason", (
        "budget", "model_requests", "tool_calls", "active_time", "deadline", "depth", "context", "denials",
        "no_progress",
    ), id="LimitReason"),
    pytest.param("OutcomeKind", ("success", "no_effect_failure", "uncertain"), id="OutcomeKind"),
    pytest.param("VerificationStatus", ("not_requested", "unverified", "passed", "failed"), id="VerificationStatus"),
    pytest.param("PrincipalKind", ("user", "service", "trigger"), id="PrincipalKind"),
    pytest.param("Profile", ("assist", "act", "research", "operator"), id="Profile"),
    pytest.param("BudgetMode", ("brake",), id="BudgetMode"),
    pytest.param("AuditMode", ("batched", "before_call"), id="AuditMode"),
]


@pytest.mark.parametrize(("name", "values"), ENUM_VALUES)
def test_enum_is_the_closed_set_in_the_spec(name, values):
    """Each enum holds exactly spec 01 §4.1's values, named in upper case (design §5:
    `READ = "read"`). A value outside the set does not parse. Members are plain strings that
    print as their value on every Python in the CI matrix (3.10 has no `enum.StrEnum`)."""
    enum = getattr(c, name)
    assert {member.value for member in enum} == set(values)
    assert [member.name for member in enum] == [member.value.upper() for member in enum]
    with pytest.raises(ValueError):
        enum("not_a_member")
    first = enum(values[0])
    assert isinstance(first, str) and first == values[0]
    assert (str(first), f"{first}") == (values[0], values[0])


def test_terminal_run_statuses_are_the_four_in_the_spec():
    """Spec 01 §4.1: terminal are completed, failed, cancelled, limit_reached (design §5 L465–468)."""
    assert c.TERMINAL_RUN_STATUSES == {"completed", "failed", "cancelled", "limit_reached"}
    assert all(isinstance(status, c.RunStatus) for status in c.TERMINAL_RUN_STATUSES)


def test_profiles_stack_in_order():
    """Each profile adds to the one before, assist -> act -> research -> operator."""
    assert [profile.value for profile in c.Profile] == ["assist", "act", "research", "operator"]


def _with(field: str, value: object) -> c.Limits | c.RunScope:
    """The Work limits with one field set to `value`, or the Work scope with that depth."""
    if field == "depth":
        return c.RunScope(allowed_tools=WORK_TOOLS, limits=_limits(), depth=value, deadline=DEADLINE)
    return _limits(**{field: value})


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), -1], ids=["inf", "nan", "negative"])
@pytest.mark.parametrize("field", [*LIMIT_FIELDS, "depth"])
def test_limits_and_depth_are_finite_and_not_negative(field, bad):
    """Spec 01 §4.1: `Limits` are all finite (design I8: production compositions have finite
    limits; only `dev` may say `unlimited`, explicitly, §9.1 L921). A limit is never NaN or
    negative either: NaN compares false with everything, so `narrow` could not see it grow.
    `RunScope.depth` counts delegation levels (design §10.4 L1062), so it is never negative."""
    with pytest.raises(ValidationError):
        _with(field, bad)


# Lax Pydantic reads 2.0, "2.00" and True as the ints 2, 2 and 1. The realistic bug is a budget in
# decimal USD where integer micro-units belong (design §9.1 L919; agent.yaml `per_run: 2.00`,
# §12.2 L1206): 2 micro-dollars, so every run would end `limit_reached(budget)` at once.
LAX_NUMBERS = [
    *(pytest.param(field, value, id=f"{field}-{value!r}")
      for field in ("model_requests", "tool_calls", "policy_denials", "spend", "depth")
      for value in (2.0, "2.00", True)),
    *(pytest.param("active_time_s", value, id=f"active_time_s-{value!r}") for value in ("600", True)),
]


@pytest.mark.parametrize(("field", "value"), LAX_NUMBERS)
def test_limits_and_depth_refuse_lax_numbers(field, value):
    """Review 01.02 M-1, M-2: limits and depth are strict numbers. A float, a string or a bool is
    refused where an int belongs, and a string or a bool where a float belongs."""
    with pytest.raises(ValidationError):
        _with(field, value)


def test_scope_round_trips_through_dict_and_json():
    """Strict numbers still parse from the forms a stored scope takes (spec 02 state-events §4:
    `runs.scope` holds a `RunScope`), and an int is a valid active time in JSON."""
    work = _work_scope()
    assert c.RunScope.model_validate(work.model_dump()) == work
    assert c.RunScope.model_validate_json(work.model_dump_json()) == work
    stored = '{"model_requests": 40, "tool_calls": 80, "active_time_s": 600, "policy_denials": 3, "spend": 2000000}'
    assert c.Limits.model_validate_json(stored) == work.limits


NAN = float("nan")


def _skipping_validation(field: str, value: object) -> c.Limits:
    """Work limits changed the way that skips validation: `model_copy(update=…)`."""
    return _limits().model_copy(update={field: value})


# Each case: limits handed to narrow that never went through validation.
UNVALIDATED_LIMITS = [
    *(pytest.param(lambda field=field: _skipping_validation(field, NAN), id=f"model_copy-{field}-nan")
      for field in LIMIT_FIELDS),
    pytest.param(lambda: c.Limits.model_construct(**{**WORK_LIMITS, "model_requests": NAN}), id="model_construct-nan"),
    pytest.param(lambda: _skipping_validation("spend", -5), id="model_copy-negative-spend"),
]


@pytest.mark.parametrize("unvalidated", UNVALIDATED_LIMITS)
def test_narrow_refuses_limits_that_skipped_validation(unvalidated):
    """Review 01.02 I-1 (the ratchet): Pydantic does not re-check an instance it is handed, and
    `model_copy(update=…)` and `model_construct` skip validation, while `NaN > old` is False. A task
    starter that narrows `spend` to a remaining allowance that came out NaN would get a run
    with no spend limit. `narrow` refuses such limits, and the scope stays as it was. A lowered
    limit made the same way still narrows."""
    work = _work_scope()
    lowered = work.narrow(limits=_skipping_validation("spend", 500_000))
    assert lowered.limits.spend == 500_000
    with pytest.raises((ValidationError, c.AuthorityWidening)):
        work.narrow(limits=unvalidated())
    assert work == _work_scope()


def test_narrow_counts_nan_in_the_current_scope_as_growth():
    """Review 01.02 I-1: a scope whose own limits hold NaN (copied in without validation) can be
    narrowed to nothing, because every comparison with NaN is false: NaN on either side is growth."""
    poisoned = _work_scope().model_copy(update={"limits": _skipping_validation("spend", NAN)})
    with pytest.raises(c.AuthorityWidening):
        poisoned.narrow(limits=_limits())


class _StopFlag:
    """Stands in for runtime's stop signal: the `StopSignal` port (spec 01 §4.1 ports table)."""

    def __init__(self) -> None:
        self._reason: str | None = None

    def is_set(self) -> bool:
        return self._reason is not None

    def reason(self) -> str | None:
        return self._reason

    def set(self, reason: str) -> None:
        self._reason = reason


def _principal() -> c.Principal:
    return c.Principal(client_id="acme", tenant_id="acme", subject_id="user-1", kind="user", scopes={"crm.read"})


def _identity() -> c.RunIdentity:
    return c.RunIdentity(
        principal=_principal(), acting_as=None, session_id="session-1", run_id="run-1", segment_id="segment-1",
        root_run_id="run-1", parent_run_id=None, policy_revision=1, generation=0,
    )


def _deps() -> c.RunDeps:
    return c.RunDeps(identity=_identity(), scope=_work_scope(), stop=_StopFlag())


RECORDS = [
    pytest.param(_principal, id="Principal"),
    pytest.param(_identity, id="RunIdentity"),
    pytest.param(_limits, id="Limits"),
    pytest.param(_work_scope, id="RunScope"),
    pytest.param(_deps, id="RunDeps"),
]


@pytest.mark.parametrize("build", RECORDS)
def test_records_are_frozen_and_reject_unknown_fields(build):
    """Spec 01 §4.1: Pydantic v2 models, frozen, `extra='forbid'`. An unknown key is refused,
    never dropped (Hermes `tui_gateway/contracts/base.py:Params`), and no field changes after
    construction (a run's scope is fixed at admission)."""
    record = build()
    first = next(iter(type(record).model_fields))
    with pytest.raises(ValidationError):
        setattr(record, first, getattr(record, first))
    with pytest.raises(ValidationError):
        type(record).model_validate({**dict(record), "unexpected": 1})


def test_rundeps_carries_identity_scope_and_stop():
    """Spec 01 §4.1: `RunDeps`, the SDK deps, hold the run's identity, its scope and the stop
    signal runtime places there (design §7.1 L574). A `stop` without the port's methods is refused."""
    stop = _StopFlag()
    deps = c.RunDeps(identity=_identity(), scope=_work_scope(), stop=stop)
    assert (deps.identity, deps.scope, deps.stop) == (_identity(), _work_scope(), stop)
    assert deps.stop is stop
    with pytest.raises(ValidationError):
        c.RunDeps(identity=_identity(), scope=_work_scope(), stop=object())


def test_runscope_deadline_is_absolute():
    """Design §7.1 L550, §9.1 L918: the deadline is absolute and spans approval waits, so a
    deadline without a time zone is refused."""
    with pytest.raises(ValidationError):
        c.RunScope(allowed_tools=WORK_TOOLS, limits=_limits(), depth=0, deadline=dt.datetime(2026, 10, 15, 12, 0))


def test_kernel_stops_carry_their_reason():
    """Spec 01 §4.1: `KernelStop`, with `LimitReached(reason)` and `Cancelled`. A refused
    admission raises a kernel stop, never a provider error the SDK might retry (design §7.2 step 2),
    and its reason is one of `LimitReason`'s."""
    stop = c.LimitReached("budget")
    assert isinstance(stop, c.KernelStop) and stop.reason is c.LimitReason.BUDGET
    assert isinstance(c.Cancelled(), c.KernelStop)
    with pytest.raises(ValueError):
        c.LimitReached("tokens")


def test_errors_carry_their_fields():
    """Spec 01 §4.1, Errors row: each error the kernel raises, with the fields the row names."""
    busy = c.Conflict("session_busy", "the session has a run", "run-7", "running")
    assert (busy.kind, busy.active_run_id, busy.status) == (c.ConflictKind.SESSION_BUSY, "run-7", c.RunStatus.RUNNING)
    assert c.StateUnavailable(commit_unknown=True).commit_unknown is True
    report = {"rejected": ["a WRITE_* tool under assist"]}
    assert c.SpecRejected(report).report is report
    incompatible = c.IncompatibleContract(found="1.0.0", expected="2.0.0")
    assert (incompatible.found, incompatible.expected) == ("1.0.0", "2.0.0")
    for error in (c.AuthorityWidening, c.Conflict, c.StaleGeneration, c.StateUnavailable, c.NotFound,
                  c.GuardViolation, c.GovernanceBypass, c.SpecRejected, c.IncompatibleContract):
        assert issubclass(error, Exception) and not issubclass(error, c.KernelStop)


ERRORS = [
    pytest.param(lambda: c.LimitReached("budget"), id="LimitReached"),
    pytest.param(lambda: c.Cancelled(), id="Cancelled"),
    pytest.param(lambda: c.AuthorityWidening("narrow would widen the scope"), id="AuthorityWidening"),
    pytest.param(lambda: c.Conflict("session_busy", "the session has a run", "run-7", "running"), id="Conflict-busy"),
    pytest.param(lambda: c.Conflict("request_key_reused", "the key was used with another body"), id="Conflict-key"),
    pytest.param(lambda: c.StaleGeneration(), id="StaleGeneration"),
    pytest.param(lambda: c.StateUnavailable(True), id="StateUnavailable"),
    pytest.param(lambda: c.NotFound(), id="NotFound"),
    pytest.param(lambda: c.GuardViolation(), id="GuardViolation"),
    pytest.param(lambda: c.GovernanceBypass(), id="GovernanceBypass"),
    pytest.param(lambda: c.SpecRejected({"rejected": ["a WRITE_* tool under assist"]}), id="SpecRejected"),
    pytest.param(lambda: c.IncompatibleContract(found="1.0.0", expected="2.0.0"), id="IncompatibleContract"),
]


@pytest.mark.parametrize("make", ERRORS)
def test_errors_survive_pickling(make):
    """Review 01.02 M-5: each error keeps its raw args, so a pickle round trip rebuilds it with its
    fields (an error built from a formatted message alone cannot be rebuilt)."""
    error = make()
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is type(error)
    assert (copy.args, vars(copy), str(copy)) == (error.args, vars(error), str(error))


def test_stage_two_contracts_have_a_stable_semantic_version():
    """Spec 01 §4.2 requires the stage-2 cut to reach 1.0.0. Later releases advance
    through the existing surface snapshot's semantic-version bump checks."""
    major, minor, patch = (int(part) for part in c.CONTRACTS_VERSION.split("."))
    assert (major, minor, patch) >= (1, 0, 0)
