"""The red board's "not built yet", its stub and its manifest (spec 00 §4 `tests/conformance/`,
§6 T00.5; work item 00.9).

The red board is one test module per acceptance ID of design §13.2–13.3 (A1–A7, B1–B9) plus I13
and I14, in ``tests/conformance/``. Every case there is marked::

    pytest.mark.xfail(strict=True, raises=NotBuilt, reason="spec <NN> not built")

and drives the kernel through the stub below. `NotBuilt` is raised only by an unbuilt kernel
stub, so a case is an expected failure only while the kernel piece it needs is missing. Anything
else fails the run: an import, fixture or database error is not `NotBuilt`, a wrong answer is an
``AssertionError``, and a case that passes is an XPASS, which ``strict`` turns into a failure.
B6 alone is a ``skip`` marked deferred: ceiling mode is not built in v1 (design §13.3 L1384).

`MANIFEST` lists each ID's required cases, named as the specs that close them name them.
``tests/test_red_board.py`` (T00.5) checks the modules, their marks and progress.md's count against
it.

Turning a case green (the work item that closes it; ``test-first`` skill):

1. Build the entry point the case calls, replacing the stub here. A kernel piece that is still
   missing raises `NotBuilt` naming its item, never a wrong answer, so every case the item does
   not close keeps failing for the right reason.
2. Remove the case's ``@NOT_BUILT`` mark, watch it fail with `NotBuilt`, then make it pass. Keep
   each case's name; an assertion that contradicts the design is corrected in the closing item's
   commit, citing the design §, and reviewed.
3. Add the case to its ID's ``green`` set below. When every case of an ID is green, move the ID
   from "red" to "green" in progress.md's Red board count (T00.5 checks both).
4. Move the case's reusable check into ``agentogami/testing/conformance/``, so a client's CI runs
   it against its own composition (spec 00 §4; design §13.4).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema
    from agentogami.testing.reference.harness import ReferenceKernel


# Pattern from hermes-agent@0a374d167 tests/e2e/core/_pending_fixes.py:known_failure: an expected
# failure counts only when it fails the expected way, and any other failure propagates. Hermes keys
# a run-time xfail on the gap's message and lets a fixed gap pass; ours keys pytest's own
# ``xfail(raises=NotBuilt)`` on this type and stays strict, so a built case that still
# carries its mark fails the run until its item claims it.
class NotBuilt(BaseException):
    """A kernel entry point a red-board case needs is not built yet.

    It derives from ``BaseException``, as pytest's own outcome exceptions do, so it passes through
    an ``except Exception`` on its way out: the kernel fails closed on any exception (a policy
    error denies, design §7.3), and that must not turn "not built" into a denial that fails the
    case for the wrong reason.
    """

    def __init__(self, item: str, what: str) -> None:
        super().__init__(item, what)
        self.item = item
        self.what = what

    def __str__(self) -> str:
        return f"not built yet: {self.what} (work item {self.item})"


@dataclass(frozen=True)
class BoardItem:
    """One red-board ID and its required cases."""

    id: str
    spec: str  # the spec that closes it; the xfail reason names it
    proves: str  # the invariants (design §6) or section it proves
    closed_by: str  # the work items that close it (progress.md, Red board)
    source: str  # where the case names come from
    cases: tuple[str, ...]  # pytest test names, with the parameter id where there is one
    green: frozenset[str] = field(default_factory=frozenset)  # cases their items have claimed
    deferred: str | None = None  # the skip reason, for an ID that is deferred, not red


LIMIT_REASONS = ("budget", "model_requests", "tool_calls", "active_time", "deadline", "context", "denials", "no_progress")
B2_BINDINGS = ("args", "version", "expiry", "requester", "reviewer", "double", "resumes")
CRASH_POINTS = ("F1", "F2", "F3", "F4", "F5", "F6")  # design §8.4
WRITE_PATH_CLASSES = ("READ", "WRITE_IDEMPOTENT", "WRITE_RECONCILABLE", "WRITE_UNSAFE")  # §8.4's columns
B6_DEFERRED = "deferred: ceiling mode is not built in v1; B6 is its release test (design sec. 13.3 L1384)"

MANIFEST: tuple[BoardItem, ...] = (
    BoardItem(
        "A1", "02", "I2", "02.56; the flip 02.01", "spec 02 gateway-budget §6",
        ("test_a1_model_census",),
        green=frozenset({"test_a1_model_census"}),
    ),
    BoardItem(
        "A2", "02", "I3", "02.76; native 02.01; capability 04.03; skills 04.21", "spec 02 dispatch-policy §6; README 02.01; spec 04 04.03/04.21",
        ("test_a2_tool_census[native]", "test_a2_tool_census[capability]", "test_a2_tool_census[skills]"),
        green=frozenset({"test_a2_tool_census[native]", "test_a2_tool_census[capability]", "test_a2_tool_census[skills]"}),
    ),
    BoardItem(
        "A3", "02", "I1", "02.93", "spec 02 compose-context §6",
        ("test_a3_construction",),
        green=frozenset({"test_a3_construction"}),
    ),
    BoardItem(
        "A4", "02", "I8 (brake), I12", "02.66, with 02.14, 02.23, 02.34",
        "spec 02 gateway-budget §6 (limits, hold, model admission); runtime-hosts §6 (cancel); "
        "state-events §6 (database down, exporter down)",
        (
            *(f"test_limit_stops_with_reason_and_partial[{reason}]" for reason in LIMIT_REASONS),
            "test_cancel_holds_inflight_model_usage",
            "test_db_down_blocks_model_admission",
            "test_a4_cancel_stops_new_admissions",
            "test_a4_db_down_blocks_run_start_and_tool_calls",
            "test_a4_exporter_down_changes_nothing",
        ),
        green=frozenset({
            *(f"test_limit_stops_with_reason_and_partial[{reason}]" for reason in LIMIT_REASONS),
            "test_cancel_holds_inflight_model_usage",
            "test_db_down_blocks_model_admission",
            "test_a4_cancel_stops_new_admissions",
            "test_a4_db_down_blocks_run_start_and_tool_calls",
            "test_a4_exporter_down_changes_nothing",
        }),
    ),
    BoardItem(
        "A5", "02", "I9, I10", "02.30, 02.31", "spec 02 runtime-hosts §6",
        (
            "test_a5_duplicate_start_returns_same_run",
            "test_a5_changed_body_same_key_is_conflict",
            "test_a5_stale_worker_cannot_admit_or_transition",
        ),
        green=frozenset({
            "test_a5_duplicate_start_returns_same_run",
            "test_a5_changed_body_same_key_is_conflict",
            "test_a5_stale_worker_cannot_admit_or_transition",
        }),
    ),
    BoardItem(
        "A6", "02", "I6 (reads), §4.6", "02.01", "spec 02 runtime-hosts §6",
        (
            "test_a6_kill_mid_run_interrupted_then_resumed",
            "test_a6_frontier_and_count_before_tools_survive_kill",
            "test_a6_no_read_result_before_its_audit_commits",
        ),
        green=frozenset({
            "test_a6_kill_mid_run_interrupted_then_resumed",
            "test_a6_frontier_and_count_before_tools_survive_kill",
            "test_a6_no_read_result_before_its_audit_commits",
        }),
    ),
    BoardItem(
        "A7", "02", "I4, I11", "02.82, with 02.42", "spec 02 dispatch-policy §6 (I4); runtime-hosts §6 (I11)",
        (
            "test_other_tenant_id_in_args_grants_nothing",
            "test_out_of_scope_tool_hidden_and_denied",
            "test_a7_caller_history_and_tool_results_ignored",
        ),
        green=frozenset({
            "test_other_tenant_id_in_args_grants_nothing",
            "test_out_of_scope_tool_hidden_and_denied",
            "test_a7_caller_history_and_tool_results_ignored",
        }),
    ),
    BoardItem(
        "B1", "03", "I5", "03.07", "spec 03 §6 T03.07",
        ("test_b1_pause_kill_restart_approve_executes_once",),
        green=frozenset({"test_b1_pause_kill_restart_approve_executes_once"}),
    ),
    BoardItem(
        "B2", "03", "I5", "03.10", "spec 03 §6 T03.10",
        tuple(f"test_b2_binding[{binding}]" for binding in B2_BINDINGS),
        green=frozenset(f"test_b2_binding[{binding}]" for binding in B2_BINDINGS),
    ),
    BoardItem(
        "B3", "03", "I7", "03.14", "spec 03 §6 T03.14",
        ("test_b3_lost_response_per_class",),
        green=frozenset({"test_b3_lost_response_per_class"}),
    ),
    BoardItem(
        "B4", "03", "I6, I7, I9", "03.18", "spec 03 §6 T03.18 (24 cells: F1–F6 by design §8.4's columns)",
        tuple(f"test_b4_crash_points[{point}-{effect}]" for point in CRASH_POINTS for effect in WRITE_PATH_CLASSES),
        green=frozenset(f"test_b4_crash_points[{point}-{effect}]" for point in CRASH_POINTS for effect in WRITE_PATH_CLASSES),
    ),
    BoardItem(
        "B5", "03", "I6", "03.19", "spec 03 §6 T03.19",
        ("test_b5_present_failure_never_reexecutes",),
        green=frozenset({"test_b5_present_failure_never_reexecutes"}),
    ),
    BoardItem(
        "B6", "03", "I8 (ceiling)", "none in v1", "design §13.3 B6 (no spec names its cases)",
        (
            "test_b6_concurrent_admissions_never_exceed_the_allowance",
            "test_b6_duplicate_settlement_is_harmless",
        ),
        deferred=B6_DEFERRED,
    ),
    BoardItem(
        "B7", "03", "§12.6", "03.27", "spec 03 §6 T03.27",
        ("test_b7_release_n_work_resumes_on_n_plus_1",),
        green=frozenset({"test_b7_release_n_work_resumes_on_n_plus_1"}),
    ),
    BoardItem(
        "B8", "03", "I7", "03.20", "spec 03 §6 T03.20",
        ("test_b8_stopping_around_writes", "test_no_summary_while_operation_unknown"),
        green=frozenset({"test_b8_stopping_around_writes", "test_no_summary_while_operation_unknown"}),
    ),
    BoardItem(
        "B9", "03", "I5, I7", "03.21", "spec 03 §6 T03.21",
        ("test_b9_approved_read_closes",),
        green=frozenset({"test_b9_approved_read_closes"}),
    ),
    BoardItem(
        "I13", "02", "I13", "02.98", "spec 02 compose-context §6",
        ("test_i13_context_integrity",),
        green=frozenset({"test_i13_context_integrity"}),
    ),
    BoardItem(
        "I14", "03", "I14", "03.22", "spec 03 §6 T03.22",
        ("test_i14_execute_only_in_isolated_backend",),
        green=frozenset({"test_i14_execute_only_in_isolated_backend"}),
    ),
)

# Who builds the reference kernel for each profile: 02.01 joins the walking skeleton into a
# reference composition in `agentogami/testing/` (fake model, one READ tool; spec 02 README), and
# spec 03 adds the `act` path a write needs (B1's path is 03.01–03.07).
_REFERENCE_KERNEL_OWNER = {"assist": "02.01", "act": "03.07"}
_BUILT_PROFILES = frozenset({"assist", "act"})


def reference_kernel(schema: PgSchema, *, profile: str = "assist", **options: Any) -> ReferenceKernel:
    """The kernel under test: the reference composition on the real kernel, on ``schema``.

    ``assist`` is built (02.01 part 1): `agentogami.testing.reference.harness.ReferenceKernel`, the
    reference composition (one READ tool, ``lookup_order``) entered as a host enters it
    (``bootstrap``, then ``open_kernel``), its model the census transport and nothing else faked.
    ``act`` drives B1's durable approval in real worker processes (03.07).

    The harness is synchronous for the tests and drives the async kernel itself
    (`agentogami.testing.db.run_async`). Each one isolates its own store, because
    ``pg_schema`` is one schema per session, shared by every case: one migrated sibling schema
    per process, and a fresh client ID per harness. A lone `NotBuilt` raised inside a task group is
    unwrapped from its ``BaseExceptionGroup`` (``asyncio.TaskGroup`` and anyio wrap it), or the
    strict xfail would fail for the wrong reason.

    Built options select native/capability tool sources, A2 extra tools, A3's client ordering
    attack, and optional client/catalog composition. The reusable checks in
    ``agentogami.testing.conformance.assistant`` drive the real A1-A7/I13 scenarios (02.01b).
    The act profile remains strict `NotBuilt` until spec 03 builds it.
    """
    owner = _REFERENCE_KERNEL_OWNER[profile]  # a profile no red-board case uses is a KeyError: it fails
    if profile not in _BUILT_PROFILES:
        raise NotBuilt(owner, f"the reference kernel under the {profile!r} profile")
    # Imported here: the harness imports the kernel, the hosts and this module, and the red board's
    # checker (T00.5) imports this module without them.
    from agentogami.testing.reference.harness import ReferenceKernel

    if profile == "act":
        from agentogami.testing.reference.act import ActReferenceKernel
        return ActReferenceKernel(schema, **options)
    return ReferenceKernel(schema, **options)
