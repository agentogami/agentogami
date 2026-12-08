"""A2 tool census (design §13.2 L1365; proves I3). 02.76 built the census (spec 02 dispatch-policy §6);
the native case is green since 02.01 (spec 02 README), the capability case since 04.03,
and the pinned skills case since 04.21.

Every tool reaches dispatch with a token: native tools, the first MCP server and skill or capability
tools. A tool without a ToolSpec is denied; an ``unknown`` tool never runs unapproved; a new
MCP tool stays invisible. The open seam (§13.1): does a capability tool pass ``wrap_tool_execute``?

The check lives in `agentogami/testing/conformance/runs.py` (red-board step 4), so a client's CI runs it
on its own composition; this case runs it on the reference kernel. The reference composition is
`assist`, which admits no unclassified tool: the harness hands its ``unknown_effect`` to dispatch past
`validate`, so the run shows dispatch's denial, and this case adds the gate itself, `validate`'s
`unclassified-under-assist` (the policy layer's proof is 02.76's
`test_a2_unknown_effect_tool_never_runs_unapproved`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from agentogami.contracts import Profile, ToolModulesSpec
from agentogami.hosts.client import load_client
from agentogami.kernel.compose import validate
from agentogami.testing.conformance.runs import check_tool_census
from agentogami.testing.red_board import reference_kernel
from agentogami.testing.reference import unclassified
from agentogami.testing.reference.harness import CLIENT_ROOT

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema

def assert_assist_refuses_an_unclassified_tool() -> None:
    """under `assist`: the reference spec with `unknown_effect` declared in `tools.modules` is refused, by
    `unclassified-under-assist` (the tool is unclassified) and `approval-under-assist` (it asks every call), and by no
    other rule. This is `open_kernel`'s first step, whose refusal is `SpecRejected(report)`. Precautions: the same
    spec without the tool passes, so the refusals are the tool's; the tool is declared in a module (`validate` reads
    `ToolSpec`s from `tools.modules`), as a client declares it; the rule is asserted by name, so a gate that is
    removed while another rule still refuses the tool is caught."""
    client = load_client(CLIENT_ROOT, "dev")
    assert client.spec.profile is Profile.ASSIST
    assert validate(client.spec, client.deploy).ok  # the reference composition itself is valid

    modules = (*client.spec.tools.modules, unclassified.__name__)
    declared = client.spec.model_copy(update={"tools": ToolModulesSpec(modules=modules)})
    report = validate(declared, client.deploy)
    where = f"tools.{unclassified.UNKNOWN}"
    assert {(refusal.rule, refusal.where) for refusal in report.refusals} == {
        ("unclassified-under-assist", where), ("approval-under-assist", where),
    }


@pytest.mark.parametrize("source", ["native", "capability", "skills"])
def test_a2_tool_census(pg_schema: PgSchema, source: str) -> None:
    # `native`: the composition's own READ tool. `capability`: a toolset added by a test capability.
    # Beside it: a tool without a ToolSpec, an `unknown` tool, and a direct call_tool without a token.
    kernel = reference_kernel(pg_schema, tool_source=source, extra_tools=("no_toolspec", "unknown_effect"))

    if source == "skills":
        check_tool_census(kernel, read_call=("invoke_skill", {"name": "reference-guide"}))
    else:
        check_tool_census(kernel)
    assert_assist_refuses_an_unclassified_tool()  # the gate the run does not reach (see the check)
