"""What the build refuses for a reason knowable at design time, the design check refuses first, through the same function.

Live run bc1-uc09-r1 (2026-11-24, Stack 2): the brain added `code_sandbox`; the designer's check (`Composer.validate`) said
ok; the client approved the build card twice for the same hash, and each build was refused with "capability code_sandbox:
invalid build or capability parts". The cause: that host has the brain's task sandbox but no code sandbox
(`AGENTOGAMI_CODE_SANDBOX_CONFIG` unset), so its execution binding admits none of the sandbox's EXECUTE tools. The static check
never sees a capability's tools (they exist only once its descriptor builds), and the build hid the named rule behind the
generic sentence.

Unit level: the real catalog's code_sandbox descriptor, a real Composer (no database) and the real `build_parts`.
"""
from pathlib import Path

from compose_harness import AGENT_YAML, EXAMPLE, composer
from test_capability_assembly import PartsDescriptor, _catalog
from test_contributed_execution_union import UnionBackend

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import AgentSpec, ExecLimits, SpecRejected
from agentogami.kernel.compose import load_agent_spec
from agentogami.kernel.compose.parts import build_parts
from agentogami.kernel.compose.validation import _checked
from agentogami.kernel.dispatch.execution import _ExecutionBinding

SECRET = "sk-live-0123456789-credential"
LIMITS = ExecLimits(cpus=1, memory_bytes=64, max_processes=1, wall_time_s=10, output_bytes=1024)


def _task_sandbox_only():
    """A host with the brain's task sandbox (its own programs) and no code sandbox: Stack 2 on 2026-11-24."""
    return _ExecutionBinding(UnionBackend(), "isolated", LIMITS, {"run_code": lambda action: None}, "dev")


def _sandbox_spec(**changes):
    raw = load_agent_spec(AGENT_YAML).model_dump(mode="json")
    raw.update(capabilities={"code_sandbox": {}}, profile="operator", audience="internal", tools={"modules": []}, **changes)
    return AgentSpec.model_validate(raw)


def _composer(execution, catalog=None):
    made = composer(None, catalog=dict(CATALOG) if catalog is None else catalog, client_root=EXAMPLE)
    made._execution = execution   # the host's private trusted binding, as Composer(execution=...) sets it
    return made


def test_the_design_check_refuses_a_capability_whose_tools_this_deployment_cannot_run():
    made = _composer(_task_sandbox_only())
    spec = _sandbox_spec()
    assert made.validate(spec).ok   # the static check alone cannot see a capability's tools: the gap of the live run
    report = made.validate_build(spec)
    assert not report.ok
    [refusal] = report.refusals
    assert refusal.rule == "execute" and refusal.where == "capabilities.code_sandbox", refusal
    for word in ("code_sandbox", "terminal", "this deployment"):
        assert word in refusal.message, refusal.message
    assert "remove_capability code_sandbox" in refusal.hint and "tell the client" in refusal.hint, refusal.hint
    # Building without it is the stated default; telling the client is for an agent that cannot do its job without it
    assert refusal.hint.startswith("send remove_capability code_sandbox and build the agent without it; only if the agent "
                                   "cannot do its job without code_sandbox, tell the client"), refusal.hint


def test_the_design_check_passes_the_same_design_where_the_deployment_has_the_code_sandbox():
    from agentogami.adapters.code_sandbox import client as wire_client
    from agentogami.hosts.code_sandbox import CodeSandboxHost
    sandbox = CodeSandboxHost(connector=wire_client.UnixSocket("/run/agentogami/code-sandbox.sock"))
    made = _composer(sandbox.bind(_task_sandbox_only(), "dev"))
    assert made.validate_build(_sandbox_spec()).ok


def test_the_build_names_the_same_cause_instead_of_a_generic_sentence():
    """The build's own check is unchanged in force: it still refuses, now in words (rule 2 of the item)."""
    made = _composer(_task_sandbox_only())
    spec = _sandbox_spec()
    _, _, checked = _checked(spec, made._deploy, catalog=made._catalog, execution=made._execution,
                             act_requirements=made._act_requirements, _client_root=EXAMPLE)
    try:
        build_parts(checked, spec=spec, deploy=made._deploy, models={}, secrets=made._secrets, root=EXAMPLE,
                    execution=made._execution)
    except SpecRejected as refused:
        [item] = refused.report["refusals"]
    else:
        raise AssertionError("the build of a code sandbox with no backend for it was not refused")
    assert item["rule"] == "execute" and item["message"].startswith("capability code_sandbox: "), item
    assert "this deployment" in item["message"] and "invalid build" not in str(item), item
    assert made.validate_build(spec).refusals[0].message == item["message"]   # one rule, one sentence, at both places


def test_the_design_check_leaves_a_build_it_cannot_judge_without_the_run_to_the_build(monkeypatch):
    """A descriptor that needs the run's own handles (models, stores, a host port) cannot be built at design time: the check
    says nothing about it (the build stays the authority) and never repeats the build's text."""
    def needs_the_run(context):
        raise RuntimeError(SECRET)
    catalog = _catalog(monkeypatch, alpha=PartsDescriptor("alpha", needs_the_run))
    raw = load_agent_spec(AGENT_YAML).model_dump(mode="json")
    raw.update(capabilities={"alpha": {}}, tools={"modules": []})
    report = _composer(None, catalog=catalog).validate_build(AgentSpec.model_validate(raw))
    assert report.ok and SECRET not in repr(report)


def test_the_design_check_reads_no_file_of_the_host():
    """The check builds descriptors with no root of their own beyond the client's: no host path appears in a refusal."""
    report = _composer(_task_sandbox_only()).validate_build(_sandbox_spec())
    assert str(Path.home()) not in repr(report) and "/run/" not in repr(report)
