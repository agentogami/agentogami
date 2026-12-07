"""04.90 SQL-free publication; namespace fence rechecks the authoritative facts."""
from agentogami.contracts import ApprovalNever, EffectClass, GuardViolation, ToolBinding, ToolOutcome, ToolSpec
from agentogami.capabilities.tasks.adapter import TaskRef, fingerprint, plain


def conditions(args,context):
    facts = getattr(context,'_verification_facts',None)
    if facts is None or facts['task_id'] != args.task:
        raise GuardViolation('verification requires trusted task evidence')
    return plain(facts)


def result_key(facts):
    # The evidence digest is part of the key: a new evidence state (the client approved, an evaluation completed)
    # is a new immutable result, while the identical state still replays its row. `result` follows from evidence.
    return fingerprint([facts['task_id'],facts['files_revision'],facts['criteria_hash'],fingerprint(plain(facts['evidence']))])


def make_tool(store,*,idempotency_window_s):
    def replay(prior,facts):
        if prior['task_id'] != facts['task_id'] or prior['criteria_hash'] != facts['criteria_hash']:
            raise GuardViolation('verification receipt binding changed')
        if (plain(prior['evidence']) != facts['evidence']
                or (prior['gate']=='deterministic' and prior['result']!=facts['result'])
                or (prior['gate']=='judge' and facts['result']!='passed')):
            raise GuardViolation('verification receipt no longer matches current evidence')
        if store.judge_enabled and facts['result']=='passed' and prior['gate']!='judge':
            raise GuardViolation('verification receipt predates the configured judge')
        return plain(prior['receipt'])

    async def verify_task(action,context):
        """Check current task evidence without executing code or accepting claimed results."""
        facts = plain(action.prepared.preconditions)
        key = result_key(facts)
        status,judge_attempt = facts['result'],None
        gate = 'deterministic'
        if store.judge_enabled and status=='passed':
            # Replays never spend again, and model I/O holds no publication locks.
            async with store.transaction() as tx:
                prior = await tx.get('results',key)
                if prior is not None:
                    receipt = replay(prior,facts)
                    return ToolOutcome.success(receipt=receipt,model_result=receipt)
            status,judge_attempt = await store.judge(facts)
            gate = 'judge'
        async with store.transaction() as tx:
            prior = await tx.get('results',key)
            if prior is not None:
                receipt = replay(prior,facts)
            else:
                receipt = {'task_id':facts['task_id'],'files_revision':facts['files_revision'],
                    'criteria_hash':facts['criteria_hash'],'verification_status':status,
                    'passed':sum(g['result']=='passed' for g in facts['evidence']),
                    'total':len(facts['evidence']),'evidence':facts['evidence']}
                if gate=='judge':
                    receipt['judge_attempt'] = judge_attempt
                await tx.insert('results',{'result_id':key,'task_id':facts['task_id'],
                    'run_id':store.current.run_id,'op_id':action.prepared.op_id,
                    'task_revision':facts['task_revision'],'files_revision':facts['files_revision'],
                    'criteria_hash':facts['criteria_hash'],'members':facts['members'],
                    'gate':gate,'result':status,'evidence':facts['evidence'],
                    'receipt':receipt,'judge_attempt':judge_attempt})
        return ToolOutcome.success(receipt=receipt,model_result=receipt)
    from agentogami.capabilities.ver.fixture import VerificationLostResponseFixture
    spec = ToolSpec(name='verify_task',version='1',input_model=TaskRef,
        effect=EffectClass.WRITE_IDEMPOTENT,scopes=('tasks.write',),approval=ApprovalNever(),
        resolve_resource=lambda args,ctx:'ver:task:'+args.task,resolve_preconditions=conditions,
        idempotency_window_s=idempotency_window_s)
    return ToolBinding(spec=spec,fn=verify_task,
        fixtures=(VerificationLostResponseFixture(spec,verify_task,store),))
