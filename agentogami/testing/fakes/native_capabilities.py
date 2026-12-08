"""Owned offline bindings for the exact inert exec/memory catalog descriptors.

04.04/04.08 conformance only; no production activation or public authority seam.
Reuse 04.53 TaskSandboxRunner/SandboxOutputs and 04.65 MemoryHost, with the
same real runtime fence, CurrentIdentity and scoped stores as their native tests.
The leaf execution reply is fake: this fixture certifies dispatch, not Docker.
"""
from contextlib import asynccontextmanager, contextmanager, ExitStack
from contextvars import ContextVar
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agentogami.contracts import ExecLimits, ExecResult, PolicyApprovalSpec
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.testing.fakes.capability_conformance import HOSTILE

CURRENT = ContextVar("native_catalog_fixture", default=None)
IMAGE = "sha256:" + "0" * 64
OUTPUT = "offline sandbox result " + HOSTILE


class OfflineExecution:
    def __init__(self, state):
        self.state, self.calls, self.runners = state, [], {}
        self.census = None
        self.errors = []

    def request(self, action, *, execution_scope=None):
        from agentogami.hosts.sandbox_outputs import SandboxOutputs
        from agentogami.hosts.sandbox_runner import TaskSandboxRunner
        kernel = self.state["kernel"]
        outputs = SandboxOutputs(units=kernel.host.units, fence=kernel.runtime.fence,
            artifacts=kernel.host.artifacts, task=action.prepared.args["task"], image_digest=IMAGE,
            execution_scope=execution_scope)
        runner = TaskSandboxRunner(self, outputs=outputs, scratch_quota_bytes=0)
        self.runners[action.prepared.op_id] = runner
        return runner.request(action)

    async def run(self, request, limits):
        # TaskSandboxRunner is the real owner/manifest check. Its leaf transport
        # is this explicit fake; no host command or Docker lifecycle is touched.
        from agentogami.kernel.dispatch.capability import authorized_action
        action = authorized_action()
        runner = self.runners[request.op_id]
        owner = await runner.outputs.authorize(request)
        files = await runner.outputs.manifest(owner, request)
        assert request.files == files
        assert self.census is not None, "exec fixture lacks its actual body census"
        self.census.ran("run_in_sandbox", action)
        self.calls.append((action, request, limits, owner))
        return ExecResult(op_id=request.op_id, exit_code=7, stdout_excerpt=OUTPUT,
            stderr_excerpt="", truncated=False, timed_out=False, scratch_files=(), journal_ref="offline-catalog")

    async def governed_run(self, request, limits):
        return await self.runners[request.op_id].run(request, limits)

    async def result(self, op_id):
        # There is no fake durable recovery claim. Real journals/Docker have
        # their separate 04.51-55 acceptance checks.
        return None


class _ExecutionRoute:
    def __init__(self, backend, code=None):
        self.backend, self.code = backend, code

    async def run(self, request, limits):
        from agentogami.kernel.dispatch.capability import authorized_action
        if authorized_action().prepared.tool == "run_code":
            assert self.code is not None, "code requires its real task sandbox binding"
            try:
                return await self.code.run(request, limits)
            except BaseException as error:
                import traceback
                self.backend.errors.append(''.join(traceback.format_exception(type(error), error, error.__traceback__)))
                raise
        return await self.backend.governed_run(request, limits)

    async def result(self, op_id):
        return await self.backend.result(op_id)


class _ScriptedCodeLeaf:
    """Scripted protocol packets, not an interpreter or an isolation proof.

    The original TaskSandboxHost route creates CodeSession and checks current
    task authority; its owned poll still performs real RPC/dispatch/SQL writes.
    """
    def __init__(self, backend, outputs, rpc):
        self.backend, self.outputs, self.rpc = backend, outputs, rpc

    async def run(self, request, limits):
        from agentogami.adapters.code_rpc import code_argv
        from agentogami.kernel.dispatch.capability import authorized_action
        action = authorized_action()
        assert request.argv == code_argv("python", action.prepared.args["code"])
        owner = await self.outputs.authorize(request)
        assert request.files == await self.outputs.manifest(owner, request)
        self.backend.census.ran("run_code", action)
        self.backend.calls.append((action, request, limits, owner))
        raw = json.dumps({"seq": 1, "tool": "read_task", "args": {
            "task": action.prepared.args["task"]}}).encode()
        # Same task creation/bind ordering as adapters.sandbox_runner.collect.
        poll = asyncio.create_task(self.rpc.request(raw))
        self.rpc.bind_poll(poll)
        try:
            result = await poll
            await self.rpc.quiesce()
        finally:
            if not poll.done():
                poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)
        assert result["objective"] == "Prepare the requested quarterly report."
        return ExecResult(op_id=request.op_id, exit_code=0, stdout_excerpt=result["objective"],
            stderr_excerpt=HOSTILE, truncated=False, timed_out=False, scratch_files=(),
            journal_ref="offline-catalog-rpc")  # transport marker, never durable-journal evidence


@contextmanager
def native_fixture_bindings(client, catalog):
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.kernel.compose.capabilities import load_capability
    from agentogami.testing.fakes.capability_conformance import FIXTURES
    enabled = set(client.spec.capabilities) & {"exec", "memory", "woocommerce", "email"}
    if not enabled:
        yield
        return
    for name in enabled:
        assert catalog.get(name) == CATALOG[name], f"capability {name}: executable fixture descriptor path differs"
        assert load_capability(catalog, name) is FIXTURES[name][0], (
            f"capability {name}: executable fixture belongs to another descriptor")
    state = {}
    backend = OfflineExecution(state)
    execution = _ExecutionBinding(_ExecutionRoute(backend), "isolated",
        ExecLimits(cpus=1.0, memory_bytes=64 * 1024 * 1024, max_processes=1,
                   wall_time_s=5.0, output_bytes=1024),
        {"run_in_sandbox": backend.request, "run_code": backend.request}, client.deploy.environment) if "exec" in enabled else None
    with ExitStack() as stack:
        code_host = None
        if execution is not None:
            from agentogami.hosts.task_sandbox import TaskSandboxHost

            class ScriptedCodeHost(TaskSandboxHost):
                def backend(self, journal, *, outputs=None, rpc=None):
                    if rpc is not None:
                        return _ScriptedCodeLeaf(backend, outputs, rpc)
                    return super().backend(journal, outputs=outputs, rpc=rpc)

            staging = stack.enter_context(TemporaryDirectory(prefix="agentogami-catalog-code-"))
            code_host = ScriptedCodeHost(image_digest=IMAGE, image="offline@" + IMAGE,
                staging_root=Path(staging), limits=execution.limits, scratch_quota_bytes=0,
                manifest_limit_bytes=65536, sandbox_python="python")
        port = None
        woo = None
        if "woocommerce" in enabled:
            from agentogami.testing.woocommerce_lost_response import fixture_host
            woo = fixture_host(client)
        if "memory" in enabled:
            from brain.ext.workspace import WorkspaceStore
            from agentogami.hosts.memory import MemoryHost
            root = stack.enter_context(TemporaryDirectory(prefix="agentogami-catalog-memory-"))

            class Authority:
                async def current(self, *args):
                    return await state["kernel"].composer._authority.current(*args)

            async def fence(*args):
                return await state["kernel"].runtime.fence(*args)

            port = MemoryHost(WorkspaceStore(Path(root)),
                units=lambda scope: state["kernel"].host.units(scope), fence=fence,
                authority=Authority(), clock=lambda: state["kernel"].runtime.clock())
            descriptor = FIXTURES["memory"][0]
            assert descriptor._port is None, "catalog memory fixture must start inert"
            stack.enter_context(patch.object(descriptor, "_port", port))

        from agentogami.hosts import wiring
        from agentogami.testing.conformance import composition
        from agentogami.testing.reference import harness
        original_composer, original_validate, original_open = wiring.Composer, wiring.validate, harness.open_kernel

        def composer(**kwargs):
            if woo is not None:
                kwargs["_woocommerce"] = woo
            if "email" in enabled:
                # An inert mail binder for the shared assembly (no owner: a send there reaches nothing); a kernel the
                # host opens keeps its own (hosts/wiring.py), which the email proof gives a fake SMTP server and an owner
                from agentogami.hosts.email import EmailHost
                kwargs.setdefault("_email", EmailHost(None, authority=None, client_id="conformance"))
            if execution is not None:
                kwargs["execution"] = execution
                def bound(service):
                    code = code_host.bind(units=kwargs["units"], fence=kwargs["fence"],
                        artifacts=kwargs.get("artifacts") or kwargs["_task_artifacts"]._raw, clock=service.clock,
                        execution_scope=service, environment=kwargs["deploy"].environment)
                    def sandbox_request(action):
                        return backend.request(action, execution_scope=service)
                    return _ExecutionBinding(_ExecutionRoute(backend, code.backend), "isolated", execution.limits,
                        {"run_in_sandbox": sandbox_request, "run_code": code.requests["run_code"]},
                        kwargs["deploy"].environment)
                kwargs["_task_execution_binding"] = bound
                kwargs["_conditional_approval_defaults"] = {
                    **{name: PolicyApprovalSpec(reviewers={"role": "supervisor"})
                       for name in ("create_task", "run_in_sandbox", "run_code")},
                    **(kwargs.get("_conditional_approval_defaults") or {})}
            if port is not None:
                # Reuse production wiring: Composer owns memory/client routing.
                # Keep any caller services; a client binding is not a host.
                kwargs["_memory"] = port
                kwargs["_conditional_approval_defaults"] = {
                    **{name: PolicyApprovalSpec(reviewers={"role": "supervisor"})
                       for name in ("memory_write", "memory_edit")},
                    **(kwargs.get("_conditional_approval_defaults") or {})}
            return original_composer(**kwargs)

        def validate(*args, **kwargs):
            if execution is not None:
                kwargs["execution"] = execution
            return original_validate(*args, **kwargs)

        @asynccontextmanager
        async def opened(*args, **kwargs):
            if woo is not None:
                # The reviewed fixture shop is this run's shop: it reaches the kernel through the sanctioned `_woocommerce`
                # seam, so a delivered project's own deploy/<env>.woocommerce.yaml is never consulted by a conformance run.
                kwargs.setdefault("_woocommerce", woo)
            async with original_open(*args, **kwargs) as kernel:
                previous = state.get("kernel")
                state["kernel"] = kernel
                try:
                    yield kernel
                finally:
                    state["kernel"] = previous

        stack.enter_context(patch.object(composition, "Composer", composer))
        stack.enter_context(patch.object(wiring, "Composer", composer))
        stack.enter_context(patch.object(wiring, "validate", validate))
        stack.enter_context(patch.object(harness, "open_kernel", opened))
        token = CURRENT.set((port, backend))
        try:
            yield
        finally:
            CURRENT.reset(token)
