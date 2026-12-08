"""The trusted host services a client's profile requires, supplied to the conformance suite the way the real host
supplies them (work item 05.49; the act-requirement rule of design section 10.3 is not relaxed).

`hosts.wiring.open_kernel` hands `validate` two things a bare `validate(spec, deploy)` does not have:

- the execution binding, `TaskSandboxHost.bind(...)` of the operator's pinned sandbox configuration
  (`AGENTOGAMI_TASK_SANDBOX_CONFIG`), when the profile requires `execution-backend`; and
- the pin review of the client's skills (`review_skill_pins` then `verified_skill_report`) against the client's own
  folder.

A client whose profile requires them (the operator profile: the brain) is refused without them, so the suite
constructs both here, from the same classes: a `TaskSandboxHost` pinned to a fixture image digest that nothing is ever
launched from (its construction allocates no directory, container or journal, as the operator file's does), and the
same skill review on the client's folder with placeholder secrets. A client whose profile requires neither gets
neither, and a requirement the suite cannot supply is still refused by `validate`.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.client import ClientFiles
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.kernel.compose import ValidationReport

# A pinned digest the fixture sandbox accepts (`ExecRequest` wants `sha256:` and 64 hex digits). It names no image
# that exists: the suite builds the binding and never runs a command in it.
IMAGE = "sha256:" + "a" * 64


def profile_requires(spec: AgentSpec, requirement: str) -> bool:
    """Whether `spec`'s profile lists `requirement` in its `requires` (a profile that does not load requires nothing
    here: `validate` keeps its own refusal for it)."""
    from agentogami.kernel.compose.profiles import ProfileError, load_profile

    try:
        return requirement in load_profile(spec.profile).requires
    except ProfileError:
        return False


def fixture_task_sandbox(staging_root: Path) -> TaskSandboxHost:
    """A `TaskSandboxHost` as the operator's file builds one (`task_sandbox.configured_task_sandbox`), pinned to the
    fixture image and staging in `staging_root`. Constructing it launches nothing."""
    from agentogami.contracts import ExecLimits
    from agentogami.hosts.task_sandbox import TaskSandboxHost

    return TaskSandboxHost(
        image_digest=IMAGE, image="python@" + IMAGE, staging_root=staging_root,
        limits=ExecLimits(cpus=1.0, memory_bytes=64 * 1024 * 1024, max_processes=24, wall_time_s=20.0,
                          output_bytes=4096),
        scratch_quota_bytes=5 * 1024 * 1024, manifest_limit_bytes=65536, sandbox_python="python")


@contextmanager
def trusted_task_sandbox(client: ClientFiles) -> Iterator[TaskSandboxHost | None]:
    """The sandbox host for `open_kernel(_task_sandbox=...)` when `client`'s profile requires `execution-backend`,
    else None; its staging folder lasts as long as the block."""
    if not profile_requires(client.spec, "execution-backend"):
        yield None
        return
    with TemporaryDirectory(prefix="agentogami-conformance-sandbox-") as staging:
        yield fixture_task_sandbox(Path(staging))


@contextmanager
def trusted_execution(client: ClientFiles) -> Iterator[Any]:
    """The execution binding `validate(execution=...)` and `Composer(execution=...)` take, built as `open_kernel`
    builds its preflight one (`sandbox.bind` with no authority and no process), or None when the profile does not
    require `execution-backend`."""
    with trusted_task_sandbox(client) as sandbox:
        yield None if sandbox is None else sandbox.bind(
            units=None, fence=None, artifacts=None, clock=None, execution_scope=None,
            environment=client.deploy.environment)


def host_validation(client: ClientFiles, *, catalog: Mapping[str, str]) -> ValidationReport:
    """`validate`'s report on the client as the kernel host asks it (`open_kernel`): the profile's act services,
    the execution binding and the verified skill pins the profile requires, with the client's folder as the trusted
    root. The same report `open_kernel` raises `SpecRejected` with when it is not ok. `catalog` is the capability
    catalog: the composition case passes its own `CATALOG`, which the fixture-catalog plugin may patch."""
    from agentogami.hosts.requirements import profile_requirements
    from agentogami.kernel.compose import validate
    from agentogami.kernel.compose.skill_pins import review_skill_pins, verified_skill_report
    from agentogami.testing.conformance.composition import PlaceholderSecrets

    CATALOG = catalog  # tests/capabilities/test_catalog_hosts.py reads every validate call for `catalog=CATALOG`
    spec, deploy = client.spec, client.deploy
    with trusted_execution(client) as execution:
        report = validate(spec, deploy, catalog=CATALOG, act_requirements=profile_requirements(spec.profile),
                          execution=execution, _client_root=client.root)
    if spec.skills:
        reviews = review_skill_pins(spec, root=client.root, env=deploy.environment, secrets=PlaceholderSecrets())
        report = verified_skill_report(report, reviews)
    return report
