"""04.80 / brain-growth4.6; design8.1: SQL-free schedule callbacks.

Hermes cronjob_tools.py:cronjob supplies create/list/narrow controls; our
scoped namespace, admission and durable approval own every effect.
"""
from collections.abc import Mapping
from datetime import datetime
import hashlib
import json
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pydantic import BaseModel, ConfigDict, Field, model_validator
from agentogami.contracts import (ApprovalAlways, ApprovalNever, CapabilityParts, EffectClass,
    GuardViolation, PrincipalKind, ToolBinding, ToolOutcome, ToolSpec)
from agentogami.capabilities.trg.fixture import ScheduleLostResponseFixture



def plain(value):
    if isinstance(value, Mapping):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(item) for item in value]
    return value


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
        ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def instant(value):
    parsed = datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
    if parsed.utcoffset() is None:
        raise ValueError('schedule expiry must include a timezone')
    return parsed


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)


class Cadence(Input):
    
    # with changes: reject nonfinite times; reuse its interval/one-time forms.
    interval_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    at_ts: float | None = Field(default=None, allow_inf_nan=False)
    anchor_ts: float = Field(default=0.0, allow_inf_nan=False)

    @model_validator(mode='after')
    def one_form(self):
        if (self.interval_s is None) == (self.at_ts is None):
            raise ValueError('set exactly one of interval_s / at_ts')
        return self


class ScheduleRef(Input):
    schedule_id: str = Field(min_length=1)


class CreateSchedule(ScheduleRef):
    cadence: Cadence
    timezone: str
    task: str | None = None
    prompt: str | None = None
    scope: list[str] | None = None
    missed_policy: Literal['skip', 'run_once']
    expires_at: str

    @model_validator(mode='after')
    def bounded(self):
        if (self.task is None) == (self.prompt is None) or not (self.task or self.prompt or '').strip():
            raise ValueError('set exactly one nonblank task or prompt')
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError:
            raise ValueError('unknown schedule timezone') from None
        instant(self.expires_at)
        return self


class NarrowSchedule(ScheduleRef):
    expected_revision: int = Field(ge=0)


class ListSchedules(Input):
    # Same bounded page as existing Tasks list and NamespaceStore ceiling.
    limit: int = Field(default=25, ge=1, le=100)


def receipt_key(schedule_id, tool, key):
    return fingerprint([schedule_id, tool, key])


def action_fingerprint(prepared):
    return fingerprint({'tool': prepared.tool, 'args': plain(prepared.args),
                        'preconditions': plain(prepared.preconditions)})


def make_tools(store, *, idempotency_window_s):
    if store is None:
        raise ValueError('triggers require the trusted scoped namespace store')

    def conditions(args, context):
        current = store.current
        if current.principal.kind is not PrincipalKind.USER or current.scope.depth != 0:
            raise GuardViolation('only a root human may create schedules')
        tools = current.scope.allowed_tools if args.scope is None else frozenset(args.scope)
        if not tools <= current.scope.allowed_tools:
            raise GuardViolation('schedule scope cannot widen its creator')
        # Ported from openclaw@c074824a27c96d3983043f9eeb33823cd1772d8c
        # src/agents/tools/cron-tool-creator-cap.ts:captureFinalEffectiveCronCreatorToolAllowlist,
        # with changes: exact admitted tools and a frozen, host-derived Principal;
        # the host intersects live authority before every future start.
        trigger = current.principal.model_copy(update={'kind': PrincipalKind.TRIGGER})
        return {'creator': current.principal.model_dump(mode='json'),
                'trigger_principal': trigger.model_dump(mode='json'), 'allowed_tools': sorted(tools)}

    async def create(action, context):
        current = store.current
        if current.principal.kind is not PrincipalKind.USER or current.scope.depth != 0:
            raise GuardViolation('only a root human may create schedules')
        args = CreateSchedule.model_validate(plain(action.prepared.args))
        captured = plain(action.prepared.preconditions)
        key = receipt_key(args.schedule_id, action.prepared.tool, action.idempotency_key)
        digest = action_fingerprint(action.prepared)
        async with store.transaction() as tx:
            prior = await tx.get('receipts', key)
            if prior is not None:
                if prior['fingerprint'] != digest:
                    raise GuardViolation('schedule key changed')
                result = plain(prior['result'])
            else:
                if await tx.get('schedules', args.schedule_id) is not None:
                    raise GuardViolation('schedule already exists')
                values = args.model_dump(mode='json', exclude={'scope'})
                await tx.insert('schedules', dict(values, **captured, state='active',
                    creation_key=action.idempotency_key, fingerprint=digest))
                result = {'schedule_id': args.schedule_id, 'revision': 0, 'state': 'active'}
                await tx.insert('receipts', {'receipt_id': key, 'schedule_id': args.schedule_id,
                    'tool': action.prepared.tool, 'mutation_key': action.idempotency_key,
                    'fingerprint': digest, 'result': result})
        return ToolOutcome.success(model_result=result, receipt=result)

    async def narrow(action, context):
        args = NarrowSchedule.model_validate(plain(action.prepared.args))
        key = receipt_key(args.schedule_id, action.prepared.tool, action.idempotency_key)
        digest = action_fingerprint(action.prepared)
        async with store.transaction() as tx:
            row = await tx.get('schedules', args.schedule_id)
            if row is None:
                raise GuardViolation('schedule not found')
            prior = await tx.get('receipts', key)
            if prior is not None:
                if prior['fingerprint'] != digest:
                    raise GuardViolation('schedule narrowing key changed')
                result = plain(prior['result'])
            else:
                state = 'cancelled' if action.prepared.tool == 'cancel_schedule' else 'paused'
                if row['state'] == 'cancelled':
                    state = 'cancelled'
                changed = row['state'] != state
                if row['revision'] != args.expected_revision or (changed and await tx.compare_and_set(
                        'schedules', args.schedule_id, expected_revision=args.expected_revision,
                        values={'state': state}) is None):
                    raise GuardViolation('schedule revision changed')
                result = {'schedule_id': args.schedule_id, 'revision': row['revision'] + int(changed), 'state': state}
                await tx.insert('receipts', {'receipt_id': key, 'schedule_id': args.schedule_id,
                    'tool': action.prepared.tool, 'mutation_key': action.idempotency_key,
                    'fingerprint': digest, 'result': result})
        return ToolOutcome.success(model_result=result, receipt=result)

    async def listing(action, context):
        async with store.transaction() as tx:
            rows = await tx.list('schedules', equal={}, limit=action.prepared.args.get('limit', 25))
        return ToolOutcome.success(model_result=plain(rows))

    bindings = []
    for name, model, callback, approval in (
        ('create_schedule', CreateSchedule, create, ApprovalAlways()),
        ('pause_schedule', NarrowSchedule, narrow, ApprovalNever()),
        ('cancel_schedule', NarrowSchedule, narrow, ApprovalNever()),
    ):
        declaration = ToolSpec(name=name, version='1', effect=EffectClass.WRITE_IDEMPOTENT,
            scopes={'schedules.write'}, input_model=model, approval=approval,
            resolve_resource=lambda args, ctx: 'trg:schedule:' + args.schedule_id,
            resolve_preconditions=conditions if name == 'create_schedule' else None,
            idempotency_window_s=idempotency_window_s)
        bindings.append(ToolBinding(spec=declaration, fn=callback,
            fixtures=(ScheduleLostResponseFixture(declaration, callback, store),)))
    bindings.append(ToolBinding(spec=ToolSpec(name='list_schedules', version='1', effect=EffectClass.READ,
        scopes={'schedules.read'}, input_model=ListSchedules, approval=ApprovalNever()), fn=listing))
    return CapabilityParts(tools=tuple(bindings))
