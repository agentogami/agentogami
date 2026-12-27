"""05.26 / 05.52: the person records the delivery receipt, and "live" is a fact of the ledger.

`agentogami package --up` writes `receipt.json` only after it read back the image digest and the health check and passed a smoke
chat (hosts/package.py). The packaging runs outside this host, so the receipt reaches the workspace only as a person's act: the
owner gives it here. It counts only when (1) the exact spec was delivered by the person's Deliver click (hosts/brain_designer,
subject `deliver`), (2) the receipt is a complete `smoke_passed` receipt of this agent, and (3) it is recorded through the
ledger's one producer like every other decision. The record is bound to the exact SpecRef, so a new version has no receipt.

The model has no tool for any of this. The Live step of the blueprint reads `receipt_state`; nothing else makes an agent live.
"""
import hashlib
import json
import re

from agentogami.contracts import SpecRef
from agentogami.hosts.spec_approval import (DELIVER_SUBJECT, SERVING_SUBJECT, record_spec_decision, spec_approval_state,
                                          spec_subject_ref)

RECEIPT_SUBJECT = 'delivery-receipt'
MAX_RECEIPT_BYTES = 8192
_DIGEST = re.compile(r'^sha256:[0-9a-f]{64}$')
_STEPS = {'built', 'booted', 'smoke_passed'}
# `agentogami package --up` writes `provider: offline-smoke` ("A local try with a stand-in model gateway. It is not a deployment.").
# A receipt from a stand-in proves the package boots; it does not prove the agent is deployed. Whether a local test should count as
# Live is the owner's call (open question); until they answer, only a receipt from another provider makes an agent Live.
LOCAL_PROVIDERS = frozenset({'offline-smoke'})


def check_receipt(receipt, spec_ref: SpecRef) -> dict:
    """The few facts of a complete package receipt that the page shows, or ValueError saying what is missing."""
    # P65: the real UTF-8 size (the default escaping counts a Persian character as six bytes, not two).
    if not isinstance(receipt, dict) or len(json.dumps(receipt, sort_keys=True, ensure_ascii=False).encode('utf-8')) > MAX_RECEIPT_BYTES:
        raise ValueError('The receipt is missing or too large.')
    steps, image, health = receipt.get('steps'), receipt.get('image'), receipt.get('health')
    if receipt.get('schema') != 1 or receipt.get('status') != 'smoke_passed':
        raise ValueError('This is not a passed delivery receipt.')
    if not (isinstance(steps, dict) and set(steps) == _STEPS and all(value is True for value in steps.values())):
        raise ValueError('The receipt does not show that the agent was built, started and passed its smoke chat.')
    if not (isinstance(image, dict) and isinstance(image.get('digest'), str) and _DIGEST.match(image['digest'])):
        raise ValueError('The receipt has no image digest read back from the build.')
    if not (isinstance(health, dict) and health.get('service') == 'app' and health.get('status') == 'healthy'):
        raise ValueError('The receipt does not show a healthy app.')
    if receipt.get('client') != spec_ref.name:
        raise ValueError('This receipt is for another agent.')
    provider, created = receipt.get('provider'), receipt.get('created_at')
    provider = provider if isinstance(provider, str) else ''
    return {'image_digest': image['digest'], 'provider': provider, 'created_at': created if isinstance(created, str) else '',
            # the ONE place that decides whether a receipt is a local test (a missing provider is not trusted as a deployment)
            'local': provider == '' or provider in LOCAL_PROVIDERS}


def receipt_ref(spec_ref: SpecRef) -> SpecRef:
    """A pseudo SpecRef naming "the delivery of THIS exact spec", so the receipt reuses the exact-reference ledger unchanged."""
    return SpecRef(client_id=spec_ref.client_id, name=spec_ref.name, version='delivery:' + spec_ref.version,
                   spec_hash=spec_subject_ref(spec_ref)[len('sha256:'):])


def delivered(store, wid, actor, spec_ref) -> bool:
    """The person put THIS exact version live: the Go live click, or a serving record of their own, which a
    restore of a serving workspace or a Start makes (golive.py). Neither is ever the brain's. A version they returned to counts as
    put live when they had put it live before (`live_before`)."""
    return (spec_approval_state(store, wid, actor, spec_ref, subject=DELIVER_SUBJECT).approved
            or spec_approval_state(store, wid, actor, spec_ref, subject=SERVING_SUBJECT).approved
            or live_before(store, wid, actor, spec_ref) is not None)


def live_before(store, wid, actor, spec_ref):
    """The earlier SpecRef of a version the person returned to (`committed_build.deployments_of`) that carries their own Go live
    click, or None. It starts nothing: only a serving record about `spec_ref` itself makes the server serve it."""
    from agentogami.hosts.committed_build import deployments_of
    with store.writer(wid):
        earlier = deployments_of(store.status(wid), spec_ref)[1:]
    return next((ref for ref in earlier if spec_approval_state(store, wid, actor, ref, subject=DELIVER_SUBJECT).approved), None)


def record_receipt(store, wid, actor, spec_ref, receipt) -> dict:
    """Append the person's receipt for the delivered spec. The same receipt twice is one record."""
    if not delivered(store, wid, actor, spec_ref):
        raise ValueError('Put this version live first; a receipt only counts for a version that is live.')
    summary = check_receipt(receipt, spec_ref)
    sha = hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
    request_id = 'receipt-' + sha[:40]
    result = record_spec_decision(store, wid, actor, receipt_ref(spec_ref), decision='confirm', request_id=request_id,
                                  subject=RECEIPT_SUBJECT)
    with store.writer(wid):
        kept = store.recall_result(wid, request_id) or {}
        store.remember_result(wid, request_id, {**kept, 'receipt': summary})
    return {**result, **summary}


def went_live(store, wid, actor, spec_ref) -> bool:
    """Whether a receipt that is no local test shows that exactly this deployment served, whatever became of it since."""
    found = _recorded(store, wid, actor, spec_ref)
    return found is not None and not found.get('local', True)


def receipt_state(store, wid, actor, spec_ref) -> dict | None:
    """The recorded receipt of exactly this delivered spec (its few facts), or None. A forged event is not a receipt."""
    return _recorded(store, wid, actor, spec_ref) if delivered(store, wid, actor, spec_ref) else None


def _recorded(store, wid, actor, spec_ref) -> dict | None:
    state = spec_approval_state(store, wid, actor, receipt_ref(spec_ref), subject=RECEIPT_SUBJECT)
    if not state.approved:
        return None
    with store.writer(wid):
        event = next((item for item in store._events(wid) if item.get('event_id') == state.event_id), None)
        kept = store.recall_result(wid, ((event or {}).get('payload') or {}).get('request_id', '')) or {}
    summary = kept.get('receipt')
    return summary if isinstance(summary, dict) else {'image_digest': '', 'provider': '', 'created_at': '', 'local': True}
