"""04.59 / design7.3/7.4: task scope is consumed approval evidence.

No grant writer or secret resolver. The task writer owns the current operation
reference. This reader checks its immutable digest, receipt and current staff.
Lock order is run -> policy -> task; caller owns admission/output COMMIT.
"""
from datetime import datetime
from types import SimpleNamespace
from sqlalchemy import select

from agentogami.contracts import (Allow, Ask, ApprovalStatus, EffectClass, GuardViolation,
    OperationStatus, PolicySpec, PrincipalKind)
from agentogami.capabilities.tasks.execution_scope import TaskExecutionScope
from agentogami.capabilities.tasks.execution_danger import dangerous
from agentogami.capabilities.tasks.adapter import plain
from agentogami.hosts.task_schema import tasks, links
from agentogami.kernel.dispatch.prepare import action_digest
from agentogami.kernel.dispatch.receipt import receipt_parts
from agentogami.kernel.policy.consume import current_requester
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import ApprovalRepository, OperationRepository, in_scope


def _without_revision(facts):
    # RF-19 review round 2, R1: the workbench's `grant` (its decision and the policy revision in force at preparation) is audit
    # evidence in the recorded preconditions, never an authority compared after admission: an operator's publication during a
    # run must not turn the finished run uncertain (PolicyPublication: no interruption of admitted calls). The current policy
    # is still evaluated in check().
    return {key: value for key, value in facts.items() if key not in ('task_revision', 'grant')}


class ExecutionRefused(GuardViolation):
    """A sandbox call refused for a rule the model can act on. Dispatch shows the model its `model_reason`
    (kernel/dispatch/capability.py:_named_reason) in place of "This call could not be authorized." (G3 run 6 F4': the brain
    called test_scaffold three times on tasks created without an execution_scope and never learned why). The reason holds
    only host words: the tool's fixed name, the task's state and the deployment's sandbox image digest, never call data."""

    def __init__(self, message, model_reason):
        super().__init__(message)
        self.model_reason = model_reason


def _scope_recipe(tool, image_digest):
    if image_digest is None:
        return 'This deployment has no sandbox image, so no task can run it here; tell the client.'
    return (f'Sandbox runs need a task whose execution scope the client approved: when the client asks for the work, call '
            f'create_task with the client\'s own sentence as objective and execution_scope {{"goal": the same objective, '
            f'"image_digest": "{image_digest}", "egress_hosts": [], "credential_refs": [], "package_index": null, '
            f'"expires_at": a future ISO time with a timezone}}; the client approves its card, then call {tool} with that '
            f'task_id.')


class TaskExecutionAuthority:
    def __init__(self, *, units, authority, clock):
        self.units, self.authority, self.clock = units, authority, clock
        self.registry, self.defaults = None, {}
        self.image_digest = None
        self.skill_files = {}
        self.installer = None
        self.scaffold = None

    async def task(self, uow, run, task_id, *, lock=False, tool='run_in_sandbox'):
        query = select(tasks).where(*in_scope(tasks, uow.scope), tasks.c.task_id == task_id)
        if lock:
            query = query.with_for_update()
        task = (await uow.session.execute(query)).mappings().first()
        if task is None or run.principal.subject_id not in {task['owner_subject_id'], *task['members']}:
            raise ExecutionRefused('execution task is unavailable', f'{tool} refused: no task with this id is yours. '
                'Use the task_id that create_task returned, or list_tasks.')
        if task['state'] not in {'open', 'active', 'verifying'}:
            raise ExecutionRefused('execution task is unavailable', f'{tool} refused: the task is {task["state"]}, and '
                'sandbox runs need an open, active or verifying task. ' + _scope_recipe(tool, self.image_digest))
        from agentogami.capabilities.tasks.workbench import is_workbench
        workbench = is_workbench(dict(task))
        # The workbench runs test_scaffold for a pure tool only; whether it is pure is decided in facts(), on the exact
        # files, so a workbench made before this change (its stored tools do not name test_scaffold) runs it too
        if tool not in task['scope_snapshot']['allowed_tools'] and not (workbench and tool == 'test_scaffold'):
            why = ('it was created without an execution_scope, so it allows no sandbox run'
                   if task['execution_scope_operation'] is None else 'its approved tools do not include it')
            raise ExecutionRefused('execution task is unavailable',
                f'{tool} refused: this task cannot run {tool}: {why}. ' + _scope_recipe(tool, self.image_digest))
        if workbench:
            # RF-19 review I2: the workbench is bound to its own workspace's design conversations from trusted state on every
            # call, never by a conversation link (hosts/workbench.check_bound).
            from agentogami.hosts.workbench import check_bound
            await check_bound(uow, run, task, tool, authority=self.authority)
            return task
        if run.session_id != task['task_session_id'] and not (await uow.session.execute(select(links.c.link_id).where(
                *in_scope(links, uow.scope), links.c.task_id == task_id,
                links.c.kind == 'conversation', links.c.target == run.session_id))).first():
            # Descendants retain the root's exact session through the run row.
            root = await uow.runs.get(run.root_run_id)
            if root.session_id != task['task_session_id']:
                raise GuardViolation('execution conversation is not linked to the task')
        return task

    async def scope(self, uow, task):
        op_id = task['execution_scope_operation']
        if op_id is None:
            return None
        op = await OperationRepository(uow.session, uow.scope).get(op_id)
        args, conditions = plain(op.args), plain(op.preconditions)
        destination = None if op.receipt is None else receipt_parts(plain(op.receipt))[0]
        if (op.status is not OperationStatus.SUCCEEDED or op.tool not in {'create_task', 'revise_task'}
                or op.approval_id is None or op.grant_id is not None or args.get('execution_scope') is None
                or not isinstance(destination, dict) or destination.get('task_id') != task['task_id']
                or (op.tool == 'create_task' and op.op_id != task['creation_key'])
                or (op.tool == 'revise_task' and args.get('task') != task['task_id'])):
            raise GuardViolation('execution scope lacks its exact task operation')
        source = await uow.runs.get(op.run_id)
        origin = (await uow.session.execute(select(tables.outbox_events.c.payload).where(
            *in_scope(tables.outbox_events, uow.scope), tables.outbox_events.c.run_id == source.run_id,
            tables.outbox_events.c.type == 'run.admitted'))).scalars().all()
        if (source.principal.kind is not PrincipalKind.USER or source.parent_run_id is not None
                or source.principal.subject_id not in {task['owner_subject_id'], *task['members']}
                or len(origin) != 1 or origin[0].get('origin') != 'authenticated_human'
                or op.digest != action_digest(source.principal, tool=op.tool, version=op.tool_version,
                    args=args, resource=op.resource_key, preconditions=conditions)):
            raise GuardViolation('execution scope source or digest changed')
        approval = await ApprovalRepository(uow.session, uow.scope).get(op.approval_id)
        await self.approval(uow, source, op, approval)
        scope = TaskExecutionScope.model_validate(args['execution_scope'])
        if scope.goal != task['objective']:
            raise GuardViolation('execution scope objective changed')
        return scope

    async def approval(self, uow, run, operation, approval):
        reviewer = await self.authority.current(run.client_id, run.tenant_id, approval.decided_by)
        revision = await current_revision(uow)
        configured = None if revision is None else revision.content.get('approvals', {}).get(operation.tool)
        if configured is None and operation.tool in self.defaults:
            configured = self.defaults[operation.tool].model_dump(mode='json')
        if (approval.status is not ApprovalStatus.CONSUMED or approval.op_id != operation.op_id
                or approval.digest != operation.digest or approval.tool_version != operation.tool_version
                or approval.requested_by != run.principal.subject_id
                or reviewer is None or reviewer.client_staff is not True
                or reviewer.principal.kind is not PrincipalKind.USER
                or (reviewer.principal.client_id, reviewer.principal.tenant_id, reviewer.principal.subject_id)
                    != (run.client_id, run.tenant_id, approval.decided_by)
                or not reviewer.roles & approval.reviewers.roles
                or approval.reviewers.not_requester and approval.decided_by == approval.requested_by
                or configured is None
                or configured is not None and (approval.reviewers.roles != {configured['reviewers']['role']}
                    or approval.reviewers.not_requester != configured['reviewers'].get('not_requester', False))):
            raise GuardViolation('execution approval is no longer current')

    async def facts(self, uow, run, args, *, lock=False, _scaffold_snapshot=None):
        if 'packages' in args and self.installer is None:
            raise GuardViolation('package installer is unavailable')
        policy = await current_revision(uow)  # policy lock before task lock
        scaffolding = 'name' in args and 'version' in args
        tool = 'test_scaffold' if scaffolding else 'install_packages' if 'packages' in args else 'run_code' if 'code' in args else 'run_in_sandbox'
        from agentogami.capabilities.tasks.workbench import is_workbench
        task = await self.task(uow, run, args['task'], lock=lock, tool=tool)   # a workbench is bound there (check_bound)
        if is_workbench(dict(task)):
            if policy is None:
                raise GuardViolation('execution policy is unavailable')
            facts = self.workbench_facts(run, task, args, tool, policy_revision=policy.revision,
                                         approvals=policy.content.get('approvals') or {})
            if scaffolding:
                # A pure tool's tests run on the workbench, under its fixed scope, with no card
                snapshot = await self._scaffold_snapshot(uow, run, args, _scaffold_snapshot)
                from agentogami.hosts.pure_tools import snapshot_impurity
                why = snapshot_impurity(snapshot)
                if why is not None:
                    raise ExecutionRefused('workbench scaffold is not pure', f'test_scaffold refused on the workbench: the '
                        f'workbench runs the tests of a pure tool only, and this one is not pure: {why}. Make it pure (no '
                        'host, key or file; calculation modules only; plain type annotations), or: ' + _scope_recipe(
                            'test_scaffold', self.image_digest))
                facts = {'scaffold': snapshot, 'scaffold_task': plain(dict(task)), 'pure': True, **facts}
            return facts
        scope = await self.scope(uow, task)
        extra = {}
        if scaffolding:
            snapshot = await self._scaffold_snapshot(uow, run, args, _scaffold_snapshot)
            extra = {'scaffold':snapshot,'scaffold_task':plain(dict(task))}
        hosts = args.get('egress_hosts')
        if hosts is None:
            hosts = snapshot['egress_hosts'] if scaffolding else [] if scope is None else scope.egress_hosts
        installing = 'packages' in args
        if installing or args.get('installation') is not None:
            hosts = []  # host byte acquisition is separate; sandbox installation/import is offline
        sql_tools = getattr(self, '_sql_tools', None)
        if scope is not None:
            if sql_tools is not None:
                hosts = await sql_tools.sandbox_hosts(uow, run, scope, hosts)
            elif scope.credential_refs:
                raise GuardViolation('trusted SQL destination classification is unavailable')
        inside = (scope is not None and self.clock() < datetime.fromisoformat(scope.expires_at.replace('Z', '+00:00'))
                  and scope.image_digest == self.image_digest
                  and set(hosts) <= set(scope.egress_hosts) and not args.get('credential_refs')
                  and (scaffolding or installing or not dangerous([args['code']] if 'code' in args else args['argv'])))
        if scaffolding and not inside:
            if scope is None:
                why = 'the task has no approved execution scope'
            elif self.clock() >= datetime.fromisoformat(scope.expires_at.replace('Z', '+00:00')):
                why = 'the task\'s approved execution scope has expired'
            elif scope.image_digest != self.image_digest:
                why = 'the task\'s approved execution scope names another sandbox image than this deployment\'s'
            else:
                why = 'the tool needs network hosts or credentials beyond the task\'s approved execution scope'
            raise ExecutionRefused('scaffold execution requires its current approved task/image/egress/expiry',
                f'test_scaffold refused: {why}. ' + _scope_recipe('test_scaffold', self.image_digest))
        if installing or args.get('installation') is not None:
            if (self.installer is None or scope is None or not inside
                    or self.clock() >= datetime.fromisoformat(scope.expires_at.replace('Z', '+00:00'))):
                raise GuardViolation('package installation requires its current approved task/image/scope')
            if installing:
                extra['package_plan'] = self.installer.plan(args, scope)
            else:
                from agentogami.hosts.package_install import installation_facts
                extra['installation'] = await installation_facts(uow, args, task, scope, self.installer)
        return {**extra, 'task_id': task['task_id'], 'task_revision': task['revision'],
            'scope_operation': task['execution_scope_operation'],
            'image_digest': self.image_digest,
            'execution_scope': None if scope is None else scope.model_dump(mode='json'),
            'egress_hosts': list(hosts), 'requires_approval': scaffolding or not inside, 'requires_client_staff': True}

    async def _scaffold_snapshot(self, uow, run, args, witness):
        """The exact scaffold files test_scaffold runs (captured, statically checked), for an authenticated client staff member."""
        if self.scaffold is None:
            raise GuardViolation('scaffold execution is not configured')
        requester = await current_requester(self.authority,run.principal,self.registry.resolve('test_scaffold'))
        if requester.client_staff is not True:
            raise GuardViolation('scaffold execution requires authenticated client staff')
        return (await self.scaffold.facts(uow,run,args) if witness is None else
            self.scaffold.publication_snapshot(witness,run,args))

    def workbench_facts(self, run, task, args, tool, *, policy_revision, approvals=None):
        """RF-19 (amends (2) for this one scope): the designer's workbench runs inside the platform's fixed scope, with
        no card: no egress host, no credential ref, no package, the deployment's own image, and the current run's deadline as
        its expiry (capabilities/tasks/workbench.py). Anything outside that scope is REFUSED with a reason the model can act
        on, never turned into a card: a card would bring back the click the owner removed, and nothing in a throwaway,
        network-less folder needs a dangerous command."""
        from agentogami.capabilities.tasks.execution_danger import TOO_LONG, danger_reason
        from agentogami.capabilities.tasks.workbench import GRANT_DECISION, GRANT_KEY

        def refused(why):
            return ExecutionRefused('workbench execution outside its fixed scope', f'{tool} refused on the workbench: {why}')
        if tool not in ('run_code', 'run_in_sandbox', 'test_scaffold'):
            raise refused('it runs only run_code, run_in_sandbox and the tests of a pure custom tool. Installing packages '
                          'needs a task whose execution scope the client approved.')
        if self.image_digest is None:
            raise refused('this deployment has no sandbox image, so nothing can run here; tell the client.')
        if args.get('egress_hosts') or args.get('credential_refs'):
            raise refused('it has no network and no credentials. Work that needs a host or a credential belongs in a task '
                          'whose execution scope the client approves (create_task with execution_scope).')
        if (approvals or {}).get(tool) is not None:
            # RF-19b (final review M1): this deployment's policy asks a card for every call of this tool. The workbench is the
            # cardless path by definition, so such a call is not a workbench call: refused here, at preparation and again at
            # admission (check() recomputes these facts), never asked and then refused after it ran (`running` admits no card).
            raise refused(f"this deployment asks the client to approve every {tool}, and the workbench has no card, so it "
                          'does not run here. Work that needs a card belongs in a task whose execution scope the client '
                          'approves (create_task with execution_scope).')
        if args.get('installation') is not None:
            raise refused('it installs no packages; use what the sandbox image already has.')
        # test_scaffold runs the platform's own driver over files the pure-tool check read (facts()), never a command
        label = None if tool == 'test_scaffold' else danger_reason([args['code']] if tool == 'run_code' else args['argv'])
        if label == TOO_LONG:
            # Review M6: past the parser limits nothing was matched; say so, with the limits (Hermes's, ported verbatim).
            from agentogami.capabilities.tasks import execution_danger as limits
            raise refused(f'the code is too long to check for destructive patterns (over '
                          f'{limits._MAX_DETECTION_COMMAND_CHARS:,} characters, over {limits._MAX_SEPARATOR_FREE_COMMAND_CHARS:,} '
                          f'on one line, or {limits._MAX_DETECTION_SEGMENTS:,} lines and separators), so it does not run. '
                          'Split the work into smaller runs.')
        # The patterns ignore case (Hermes's, verbatim), so prose in code can match: a comment "# truncate the names" reads as
        # SQL TRUNCATE. Kept as is (review M6): a refusal names the pattern, and the brain rewords or drops the line.
        if label is not None:
            raise refused(f'the command matches a destructive pattern ({label}), and the workbench does not run it. '
                          'Nothing in it needs deleting or force-killing: write to a new file under work/ instead.')
        scope = TaskExecutionScope(goal=task['objective'], image_digest=self.image_digest, egress_hosts=[],
            credential_refs=[], package_index=None, expires_at=run.scope.model_dump(mode='json')['deadline'])
        return {'task_id': task['task_id'], 'task_revision': task['revision'], 'scope_operation': None,
            'image_digest': self.image_digest, 'execution_scope': scope.model_dump(mode='json'), 'egress_hosts': [],
            'requires_approval': False, 'requires_client_staff': True, 'workbench': True,
            # Review M1 (design 5.2 (3)): the grant, never a person: the decision and the policy revision in force, bound into
            # the operation's digest, so an auditor sees what allowed this cardless EXECUTE. A new revision before admission
            # refuses the call (check() compares these facts again).
            'grant': {'key': GRANT_KEY, 'decision': GRANT_DECISION, 'policy_revision': policy_revision}}

    @staticmethod
    async def room(uow, facts, tool):
        """RF-19 review I3 and round 2 R1: a workbench run is admitted only when the folder has room for the most a run saves of
        its output (SPILL_BYTES under .execution/). Checked at preparation (hosts/tasks.py) and at admission (`admitted`) only,
        never in `check()`, which the staging and promotion proof (hosts/sandbox_outputs.py) reuses after the run's output is
        saved: a finished run is never refused there."""
        if facts.get('workbench') is True:
            from agentogami.adapters.sandbox_runner import SPILL_BYTES
            from agentogami.hosts.workbench import check_room
            await check_room(uow, facts['task_id'], tool, adding=SPILL_BYTES)

    async def check(self, uow, run, prepared, tool, operation=None, *, _scaffold_snapshot=None):
        if tool.name not in {'run_in_sandbox', 'run_code', 'install_packages', 'test_scaffold'} or tool.effect is not EffectClass.EXECUTE:
            return
        # Resolve the requester before reading the scope's live approving staff:
        # an awaited identity lookup must not leave an older scope proof usable.
        current = await current_requester(self.authority, run.principal, tool)
        facts = await self.facts(uow, run, plain(prepared.args), lock=True, _scaffold_snapshot=_scaffold_snapshot)
        if facts.get('workbench') is True and current.client_staff is not True:
            # RF-19 review I5: no card means no staff reviewer, so the requester themself must be client staff now (facts()
            # checked it at preparation through hosts/workbench.check_person; this is the admission's own current identity).
            from agentogami.hosts.workbench import NOT_STAFF
            raise ExecutionRefused('workbench execution requires client staff',
                                   f'{tool.name} refused on the workbench: {NOT_STAFF}')
        # The task's `revision` moves for reasons that carry no execution authority: the scanner starting its first run
        # (open -> active), a revised constraint, a paused-and-resumed task. It stays in the preconditions as the version
        # the call was prepared (and approved) against, but it is not compared: the scope, the image, the egress hosts and
        # the approving staff are (full-stack run, test 6.2: a task started while its run_code ran refused the recheck after
        # the container had finished, so a finished execution became an uncertain operation and its run stopped).
        if _without_revision(facts) != _without_revision(plain(prepared.preconditions)):
            raise GuardViolation('execution task scope changed after preparation')
        revision = await current_revision(uow)
        if revision is None:
            raise GuardViolation('execution policy is unavailable')
        decision = _evaluate(SimpleNamespace(principal=current.principal), prepared, scope=run.scope,
            tool=tool, policy=PolicySpec.model_validate(revision.content), conditional_default=self.defaults.get(tool.name))
        if not isinstance(decision, (Allow, Ask)):
            raise GuardViolation('current execution policy refused')
        if operation is None:
            operation = await OperationRepository(uow.session, uow.scope).get(prepared.op_id)
        if operation.status is not OperationStatus.ADMITTED or operation.grant_id is not None:
            raise GuardViolation('execution lacks its admitted operation')
        if operation.approval_id is not None and facts.get('workbench') is True:
            # RF-19b (final review M1): a workbench operation never carries a card (the staging proof, `running`, admits none),
            # so one that does is refused here, before launch, by name.
            raise ExecutionRefused('workbench execution carries an approval', f'{tool.name} refused on the workbench: it '
                                   'runs without a card, and this call carries one. Run it again without the card, or use '
                                   'a task whose execution scope the client approved.')
        if operation.approval_id is not None:
            approval = await ApprovalRepository(uow.session, uow.scope).get(operation.approval_id)
            await self.approval(uow, run, operation, approval)
            if approval.expires_at <= self.clock():
                raise GuardViolation('execution call approval expired')
        elif isinstance(decision, Ask):
            raise GuardViolation('execution requires exact call approval')
        elif (facts['execution_scope'] is None or self.clock() >= datetime.fromisoformat(
                facts['execution_scope']['expires_at'].replace('Z', '+00:00'))):
            # Database and authority reads above can cross the scope deadline.
            raise GuardViolation('execution task scope expired')
        if tool.name == 'test_scaffold' and (facts['execution_scope'] is None
                or self.clock() >= datetime.fromisoformat(
                    facts['execution_scope']['expires_at'].replace('Z', '+00:00'))):
            # Scaffold publication always needs its live task scope, including
            # after the exact call approval's final awaited reviewer lookup.
            raise GuardViolation('execution task scope expired')
        if prepared.args.get('credential_refs'):
            raise GuardViolation('database credentials belong exclusively to the trusted helper')
        return facts

    async def running(self, uow, run, prepared, tool):
        """The recheck SandboxOutputs._proof makes while an admitted run stages its files and saves its output (RF-19 review
        round 2, R2). Any other task: `check()`, as before. A workbench run: only what can change after admission is read again,
        each in constant work: the person's staff record, the workbench task's state, the current policy's decision, the
        operation's admitted row and the scope's expiry (the run's deadline). The workspace binding is not proved again: its
        inputs are immutable (the run's admission rows and the workbench's own source, which no tool revises), and _proof
        re-fences the same run, generation and digest-bound operation. The folder cap belongs to admission (R1)."""
        if prepared.preconditions.get('workbench') is not True:
            return await self.check(uow, run, prepared, tool)
        from agentogami.capabilities.tasks.workbench import is_workbench
        from agentogami.hosts.workbench import NOT_STAFF
        current = await current_requester(self.authority, run.principal, tool)
        if current.client_staff is not True:
            raise ExecutionRefused('workbench execution requires client staff', f'{tool.name} refused on the workbench: {NOT_STAFF}')
        facts = plain(prepared.preconditions)
        task = (await uow.session.execute(select(tasks).where(*in_scope(tasks, uow.scope),
            tasks.c.task_id == facts['task_id']).with_for_update())).mappings().first()
        if (task is None or not is_workbench(dict(task)) or task['task_id'] != prepared.args.get('task')
                or task['state'] not in {'open', 'active', 'verifying'}):
            raise GuardViolation('workbench task changed during its run')
        revision = await current_revision(uow)
        if revision is None:
            raise GuardViolation('execution policy is unavailable')
        decision = _evaluate(SimpleNamespace(principal=current.principal), prepared, scope=run.scope,
            tool=tool, policy=PolicySpec.model_validate(revision.content), conditional_default=self.defaults.get(tool.name))
        if not isinstance(decision, Allow):
            raise GuardViolation('current execution policy refused')
        operation = await OperationRepository(uow.session, uow.scope).get(prepared.op_id)
        if (operation.status is not OperationStatus.ADMITTED or operation.grant_id is not None
                or operation.approval_id is not None):
            raise GuardViolation('execution lacks its admitted operation')
        if self.clock() >= datetime.fromisoformat(facts['execution_scope']['expires_at'].replace('Z', '+00:00')):
            raise GuardViolation('execution task scope expired')
        return facts

    async def admitted(self, uow, run, prepared, tool, operation):
        if prepared is None and tool is None:
            # 04.57: the same host callback also fences successful package
            # result admission. Reconstruct only the immutable admitted data;
            # no capability callback or model argument is rerun here.
            from agentogami.contracts import PreparedAction
            stored = operation.model_dump(mode='json')
            prepared = PreparedAction(call_key=(operation.run_id, operation.tool_call_id), **{
                name: stored[name] for name in PreparedAction.model_fields if name != 'call_key'})
            tool = self.registry.resolve(operation.tool)
            if tool is None:
                raise GuardViolation('package result tool is no longer registered')
        if tool.name not in {'run_in_sandbox', 'run_code', 'install_packages', 'test_scaffold'}:
            return
        facts = await self.check(uow, run, prepared, tool, operation)
        await self.room(uow, facts or {}, tool.name)   # admission only (round 2 R1)
        async def recheck():
            await self.check(uow, run, prepared, tool, operation)
        uow.before_commit(recheck)
