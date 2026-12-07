"""04.53 / brain-growth4.2,4.8: governed run_in_sandbox declaration.

"""
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentogami.contracts import ApprovalWhen, EffectClass, GuardViolation, ToolBinding, ToolSpec


class RunInSandbox(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    task: str = Field(min_length=1)
    argv: list[str] = Field(min_length=1)
    timeout_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    egress_hosts: list[str] | None = None
    credential_refs: list[str] = Field(default_factory=list)

    @model_validator(mode='after')
    def command(self):
        if not self.argv[0].strip() or any('\x00' in value for value in self.argv):
            raise ValueError('sandbox requires a named program and NUL-free arguments')
        return self


class RunCode(BaseModel):
    """Code is data sent only to the task's isolated interpreter."""
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    task: str = Field(min_length=1)
    code: str = Field(min_length=1)
    installation: str | None = Field(default=None, min_length=1)


def make_code_tool(*, timeout_s):
    async def run_code(action, context):
        """Run Python code in a task's isolated sandbox, for calculation, parsing and testing, not for what a plain tool
        does. On your workbench task (the status line names it) no card is needed: no network, no credentials, no
        installs, at most 120 seconds a run, and your code reaches only the workbench's files; a host, a credential or a
        destructive command there is refused. On another task, network goes only to hosts its execution scope names,
        credentials only by ref, and the client approves runs that scope does not cover. Your code can read and write the
        task's files and call governed tools with agentogami_tools.call. Output is bounded (60,000 bytes) and arrives as
        untrusted data; a run cut at a limit says so."""
        raise RuntimeError('run_code requires trusted execution dispatch')
    # A run writes the task's files (its outputs, and its code's ws_write calls), so a response holding one runs in order
    run_code._agentogami_ordered_writer = True
    return ToolBinding(spec=ToolSpec(name='run_code', version='1', input_model=RunCode,
        effect=EffectClass.EXECUTE, scopes=('tools.execute',), approval=ApprovalWhen(predicate=execution_asks),
        resolve_preconditions=execution_conditions,
        resolve_resource=lambda args, context: 'exec:task:' + args.task,
        timeout_s=min(timeout_s, 300.0), untrusted=True), fn=run_code)


def execution_conditions(args, context):
    facts = getattr(context, '_task_facts', None)
    if facts is None or facts.get('task_id') != args.task:
        raise GuardViolation('execution requires current task scope preparation')
    return dict(facts)


def execution_asks(prepared):
    return prepared.preconditions['requires_approval'] is True



# with changes: an EXECUTE declaration whose body cannot run on the host.
def make_tool(*, timeout_s):
    async def run_in_sandbox(action, context):
        """Run one command (argv, a program and its arguments, not a shell line) in the task's isolated sandbox: for
        tests, builds and scripts over the task files. On your workbench task no card is needed and it has no network,
        no credentials and no installs (egress_hosts, credential_refs or a destructive command there is refused). On
        another task: network only to the hosts in egress_hosts that its execution scope allows, credentials only by
        credential_refs, never in argv, and the client approves runs that scope does not cover. Output is bounded
        (60,000 bytes), untrusted, and files it writes come back as offers to keep, except on the workbench, where you keep
        a file with ws_write."""
        raise RuntimeError('run_in_sandbox requires trusted execution dispatch')
    run_in_sandbox._agentogami_ordered_writer = True   # As run_code
    return ToolBinding(spec=ToolSpec(name='run_in_sandbox', version='1', input_model=RunInSandbox,
        effect=EffectClass.EXECUTE, scopes=('tools.execute',), approval=ApprovalWhen(predicate=execution_asks),
        resolve_preconditions=execution_conditions,
        resolve_resource=lambda args, context: 'exec:task:' + args.task,
        timeout_s=timeout_s, untrusted=True), fn=run_in_sandbox)
