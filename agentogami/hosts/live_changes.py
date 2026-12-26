"""When the agent went live and was stopped, and by whom: the designer's fact of it (`brain.phases.live_changes_fact`).

The designer's other facts state only what is true now, so a sentence it said while the agent was live looked wrong to it once the
person had pressed Stop. Every part is a record of what ran: the person's verified clicks (`serving_decisions`), the receipts the
platform recorded once it read the served agent back, the deployer's state and the refusal markers. Nothing a model wrote is read.
"""
from collections import Counter
from datetime import datetime, timezone

from agentogami.contracts import SpecRef

__all__ = ['LIVE_CHANGES_SHOWN', 'live_changes']

LIVE_CHANGES_SHOWN = 3


def _time(stamp) -> datetime | None:
    """A recorded ISO 8601 stamp in UTC, or None when it is none."""
    try:
        at = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _minute(at: datetime | None) -> str | None:
    return None if at is None else at.strftime('%Y-%m-%d %H:%M')


def _receipts(store, wid, actor) -> list[tuple[str, datetime]]:
    """(subject ref, created_at) of every recorded receipt of the person's that is no local test, verified as `receipt_state` does."""
    from agentogami.hosts.delivery_receipt import RECEIPT_SUBJECT
    from agentogami.hosts.product import principal_binding
    owner, found = principal_binding(actor), []
    with store.writer(wid):
        for event in store._events(wid):
            if event.get('subject') != RECEIPT_SUBJECT or event.get('type') != 'user_confirmed':
                continue
            payload = event.get('payload') or {}
            kept = store.recall_result(wid, payload.get('request_id', '')) or {}
            spec, receipt = kept.get('_spec'), kept.get('receipt')
            if (kept.get('_pending') is False and kept.get('event_id') == event.get('event_id') and isinstance(spec, dict)
                    and kept.get('subject') == RECEIPT_SUBJECT and kept.get('decision') == 'confirm' and spec.get('owner') == owner
                    and spec.get('subject_ref') == payload.get('subject_ref') and isinstance(receipt, dict)
                    and receipt.get('local') is False and _time(receipt.get('created_at')) is not None):
                found.append((spec['subject_ref'], _time(receipt['created_at'])))
    return found


def live_changes(store, wid, actor, golive) -> dict | None:
    """{state, version, serving, changes, between} or None when the person never put the agent live. `state` is `live_fact`'s of the
    version the newest click names (`stop_failed`: the platform could not carry out a Stop), None on a server that serves no agents;
    `serving` is {version} of an earlier version that still serves meanwhile, else None. `changes` are the first click and the newest
    `LIVE_CHANGES_SHOWN`, oldest first: {record, version, at, live_at, failed, failed_at, why}, the times to the minute in UTC.
    `between` counts the clicks left out after the first, by record; empty when `changes` is the whole history. Blocking."""
    from agentogami.hosts.delivery_receipt import receipt_ref
    from agentogami.hosts.golive_spool import request_id_for
    from agentogami.hosts.live_fact import earlier_live, live_fact, serving_of
    from agentogami.hosts.spec_approval import spec_subject_ref
    from agentogami.hosts.start_refusal import for_model
    from agentogami.hosts.workspace_transcripts import _version_number, serving_decisions
    clicks = serving_decisions(store, wid, actor)
    if not clicks:
        return None
    here = golive is not None and golive.configured
    state = serving_of(golive, wid)
    receipts, changes = _receipts(store, wid, actor), []
    newest = max(len(clicks) - LIVE_CHANGES_SHOWN, 1)
    for index in (0, *range(newest, len(clicks))):
        click = clicks[index]
        ref, rid = SpecRef.model_validate(click['ref']), request_id_for(wid, click['event_id'])
        change = {'record': click['record'], 'version': click['version'], 'at': _minute(_time(click['at']))}
        refusal = golive.refusal_at(rid) if here else None
        if refusal is None and state is not None and state.request_id == rid and state.status == 'failed':
            refusal = (state.reason, state.updated_at)
        if refusal is not None:
            change.update(why=for_model(refusal[0] or ''), failed=True, failed_at=_minute(_time(refusal[1])))
        elif click['record'] != 'stop':
            # the receipt of this start: the first of its version made from the click on and before the next one
            until = _time(clicks[index + 1]['at']) if index + 1 < len(clicks) else None
            named = spec_subject_ref(receipt_ref(ref))
            change['live_at'] = _minute(min((at for subject, at in receipts if subject == named and _time(click['at']) <= at
                                             and (until is None or at <= until)), default=None))
        changes.append(change)
    found = {'state': None, 'version': clicks[-1]['version'], 'serving': None, 'changes': changes,
             'between': Counter(click['record'] for click in clicks[1:newest])}
    if here:
        now = live_fact(store, wid, actor, ref, serving=state, served_here=True).state
        stop = clicks[-1]['record'] == 'stop'
        # the state file is about this click, or this version serves on while it is started again
        about = state is not None and (state.request_id == rid or (state.kind == 'serve' and state.serving == ref))
        if refusal is not None:
            now = 'stop_failed' if stop else 'failed' if now in ('pending', 'starting') else now
        elif not stop and not about:
            now = 'starting'
        found['state'] = now
        earlier = None if now == 'live' else earlier_live(store, wid, actor, ref, state)
        if earlier is not None:
            found['serving'] = {'version': _version_number({'spec_ref': earlier.model_dump(mode='json')}, store.status(wid))}
    return found
