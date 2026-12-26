"""04.99 triggers (T04.99e): the weekly check's alert for the Inbox, and the facts a trigger decision reads.

The weekly job (an 04.80 schedule the client approved once) captures a fresh sample through trusted scoped READ
adapters, evaluates the committed build against scratch/replay adapters (04.98) and, when a case that is not
already alerted did not pass, asks the read-only critic (99-F) why. The alert is an ordinary workspace-ledger event
(`quality_weekly_alert`, subject `quality-weekly`) carrying the failing cases and the checked findings, written
through the ledger's one producer and idempotent per evaluation; the Inbox reads it with `weekly_alerts`.
Nothing here evaluates, edits a candidate or touches the live agent.
"""
import asyncio

from agentogami.capabilities.quality.models import canonical
from agentogami.capabilities.quality.triggers import TriggerFacts, WeeklyAlert, WeeklyCheck, new_failures
from agentogami.hosts.build_task import current_set_pin
from agentogami.hosts.quality_improvement import latest_evaluation, tested_set
from agentogami.kernel.policy import scope_of

ALERT_EVENT = 'quality_weekly_alert'
ALERT_SUBJECT = 'quality-weekly'


def alerts_of(store, workspace_id):
    """The workspace's weekly alerts, oldest first; a malformed event is skipped, never trusted."""
    found = []
    with store.writer(workspace_id):
        for event in store._events(workspace_id):
            if event.get('type') != ALERT_EVENT or event.get('subject') != ALERT_SUBJECT:
                continue
            try:
                found.append(WeeklyAlert.model_validate_json(canonical(event['payload'])))
            except (ValueError, TypeError, KeyError):
                continue
    return tuple(found)


def record_alert(store, workspace_id, alert):
    """Append the alert once per evaluation (a replay returns the existing event id)."""
    payload = alert.model_dump(mode='json')
    with store.writer(workspace_id):
        for event in store._events(workspace_id):
            if (event.get('type') == ALERT_EVENT and event.get('subject') == ALERT_SUBJECT
                    and (event.get('payload') or {}).get('evaluation_id') == alert.evaluation_id):
                if event['payload'] != payload:
                    raise ValueError('this evaluation already has another alert')
                return event['event_id']
        return store.record_event(workspace_id, ALERT_EVENT, payload, subject=ALERT_SUBJECT)


CHECK_EVENT = 'quality_weekly_check'


def _events(store, workspace_id, kind, model):
    found = []
    for event in store._events(workspace_id):
        if event.get('type') != kind or event.get('subject') != ALERT_SUBJECT:
            continue
        try:
            found.append(model.model_validate_json(canonical(event['payload'])))
        except (ValueError, TypeError, KeyError):
            continue
    return found


def previous_failing(store, workspace_id, evaluation_id):
    """The failing questions of the weekly check BEFORE this evaluation's own (ledger order), or none."""
    with store.writer(workspace_id):
        checks = _events(store, workspace_id, CHECK_EVENT, WeeklyCheck)
    before = []
    for check in checks:
        if check.evaluation_id == evaluation_id:
            break
        before.append(check)
    return set(before[-1].failing) if before else set()


def latest_failing(store, workspace_id):
    """The failing questions of the newest weekly check, or None when no check was recorded."""
    with store.writer(workspace_id):
        checks = _events(store, workspace_id, CHECK_EVENT, WeeklyCheck)
    return set(checks[-1].failing) if checks else None


def record_check(store, workspace_id, check):
    """Append this evaluation's check once (a replay returns the existing event id)."""
    payload = check.model_dump(mode='json')
    with store.writer(workspace_id):
        for event in store._events(workspace_id):
            if (event.get('type') == CHECK_EVENT and event.get('subject') == ALERT_SUBJECT
                    and (event.get('payload') or {}).get('evaluation_id') == check.evaluation_id):
                if event['payload'] != payload:
                    raise ValueError('this evaluation already has another weekly check')
                return event['event_id']
        return store.record_event(workspace_id, CHECK_EVENT, payload, subject=ALERT_SUBJECT)


async def weekly_alert(evaluation, actor, workspace_id, evaluation_id, critique):
    """Record the weekly check and its alert for a finished evaluation; the alert, or None when nothing is new.

    New means: not failing in the PREVIOUS weekly check (a case that failed, passed and failed again alerts
    again). `critique` is the checked 99-F result (or None when the critic could not run: the failure is still
    alerted, with no findings). The failing cases come from the stored report card, never from the caller.
    A replay returns the same alert and writes nothing more.
    """
    store = await evaluation._human(actor, workspace_id)
    card = await evaluation.report_card(actor, workspace_id, evaluation_id)
    prior = await asyncio.to_thread(previous_failing, store, workspace_id, evaluation_id)
    await asyncio.to_thread(record_check, store, workspace_id, WeeklyCheck(
        evaluation_id=evaluation_id, report_sha256=card['report_sha256'],
        failing=tuple(sorted({row['name'] for row in card['failures']}))))
    # A failure the filter hides (a withheld platform class, the client's own safety probe by mark or by its
    # words) never becomes an alert: the alert's names reach the brain (record_weekly_check, read_inbox_summary). The weekly check
    # itself withholds such cases at admission; this keeps an old report's rows out too. A must-refuse client case marked only by
    # `refuses` is not recognised here (a failure row carries no `expected`), but its words passed the content test, so they are no
    # probe text to hide.
    from agentogami.capabilities.quality.safety import hidden_row
    from agentogami.hosts.quality_evaluation import probe_mode
    mode = probe_mode()
    fresh = tuple(item for item in new_failures(card, prior)
                  if hidden_row(next(row for row in card['failures'] if row['id'] == item.id), mode=mode) is None)
    if not fresh:
        return None
    findings = {'findings': []} if critique is None else critique.findings.model_dump(mode='json')
    alert = WeeklyAlert(evaluation_id=evaluation_id, report_sha256=card['report_sha256'], new_failures=fresh,
                        findings=findings)
    await asyncio.to_thread(record_alert, store, workspace_id, alert)
    return alert


async def trigger_facts(evaluation, improvement, actor, workspace_id, *, improvement_task_id=None,
                        baseline_evaluation_id=None, weekly_schedule_approved=False):
    """The stored facts `triggers.decide` reads. Nothing comes from a model."""
    await evaluation._human(actor, workspace_id)
    scope = improvement._scope(actor, workspace_id)
    build = await asyncio.to_thread(evaluation._build_ref, actor, workspace_id)
    from agentogami.hosts.build_approval import returned_builds
    builds = await asyncio.to_thread(returned_builds, evaluation.products, actor, workspace_id)
    async with improvement.units(scope_of(actor)) as uow:
        pin = await current_set_pin(uow.session, scope, builds)
        baseline = baseline_evaluation_id
        if baseline is None and build is not None:
            baseline = await latest_evaluation(uow.session, scope, build)
        tested = None if build is None else await tested_set(uow.session, scope, build)
    baseline_set, graded = None, True
    if baseline is not None:
        card = await evaluation.report_card(actor, workspace_id, baseline)
        baseline_set = card['pins']['set_sha256']
        graded = int(card['totals'].get('passed') or 0) + int(card['totals'].get('failed') or 0) > 0
    running = False
    if improvement_task_id is not None and baseline is not None:
        running = (await improvement.step(actor, workspace_id, improvement_task_id, baseline)).kind != 'stop'
    return TriggerFacts(has_committed_build=build is not None, current_set_sha256=None if pin is None else pin.sha256,
                        baseline_set_sha256=baseline_set, tested_set_sha256=tested, baseline_graded=graded, improvement_running=running,
                        weekly_schedule_approved=weekly_schedule_approved)
