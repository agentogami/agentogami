"""Q9: ONE client approval of the exact spec, shared by 04.93, 05.37 spec review and 04.99.

Adapted from Hermes hermes_cli/kanban_pr_acceptance.py:collect_acceptance (L107): an approval counts only for
the exact SHA it names, so a new commit needs a new approval. Here the "SHA" is the exact SpecRef (client, name,
version, spec hash): the reference below is its sha256, so ANY change of the spec is a different reference and
the old approval simply does not apply (it is never "carried over" or "updated").

No new store. The approval is an ordinary `user_confirmed` / `user_rejected` record in the workspace ledger
(WorkspaceStore stays the only producer), read like hosts/purpose_confirmation._proof and the named-risk proof
(quality_evaluation.confirmed_risks): the LATEST decision for that reference wins (a later rejection
withdraws), and the event, the finished request-ledger entry and the exact owner binding must all agree.
The subject is its own (`spec-approval`), so the build step's `spec` confirmation and its workspace gates are
never touched; approving changes no gate and promotes nothing.

Readers and producers for other items: `spec_approval_state` / `record_spec_decision` (synchronous, store level)
and `SpecApprovals.state` / `.decide` (current human workspace owner only).

05.37 reuses the same mechanism, unchanged, for the person's other exact-spec clicks: the Deliver click
(`DELIVER_SUBJECT`, a person's click, the brain never deploys) and a source waiver. A decision of one subject is
never read as another's: every reader and producer filters by its own subject, and the default is `spec-approval`.
"""
import asyncio

from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality.models import digest
from agentogami.contracts import PrincipalKind, SpecRef
from brain.ext.workspace import WorkspaceBusy, WorkspaceError
from agentogami.hosts.product import principal_binding

SPEC_SUBJECT = 'spec-approval'
DELIVER_SUBJECT = 'deliver'   # 05.37: the Deliver click on one exact approved spec (a person's click)
WAIVER_SUBJECT = 'source-waiver'   # 05.37: the client chose to skip a source they had named (never the brain's choice)
CARRIED_SUBJECT = 'carried-report'   # The recipient's one click that lets a report carried with a copy count on this exact report
COPY_SELF_TEST_SUBJECT = 'copy-self-test'   # phase 2 (spec copy-agent section 6): the recipient's click that lets them self-test a copy that carried no report, on this exact SpecRef
SERVING_SUBJECT = 'serving'   # Serve (confirm) or stop (reject) this exact version on this server; a person's click
PUBLIC_LINK_SUBJECT = 'public-link'   # The person's consent, with their Go live click, to the public link notice the card showed
_TYPES = {'confirm': 'user_confirmed', 'reject': 'user_rejected'}


class SpecApprovalState(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    subject_ref: str
    approved: bool
    rejected: bool
    event_id: str | None


def spec_subject_ref(spec_ref):
    """The ledger reference of an exact spec: sha256 over its whole SpecRef (a content address already)."""
    return 'sha256:' + digest(spec_ref.model_dump(mode='json'))


def waiver_ref(actor, key):
    """A pseudo SpecRef that names one source of one client, so a waiver reuses the exact-reference ledger unchanged."""
    import hashlib
    return SpecRef(client_id=actor.client_id, name='source', version=key,
        spec_hash=hashlib.sha256(key.encode('utf-8')).hexdigest())


def carried_ref(actor, report_sha256):
    """The pseudo SpecRef of one carried report of one client, its version the report's own digest, so
    another report needs another click (as `waiver_ref`)."""
    import hashlib
    return SpecRef(client_id=actor.client_id, name='carried-report', version=report_sha256,
        spec_hash=hashlib.sha256(report_sha256.encode('utf-8')).hexdigest())


def public_link_ref(actor, spec_ref, notice_sha256):
    """The pseudo SpecRef of one consent to the public link: the exact build it went live with and the digest of the notice the
    person was shown, so another build or another notice is another reference (as `carried_ref`)."""
    return SpecRef(client_id=actor.client_id, name='public-link', version=spec_subject_ref(spec_ref), spec_hash=notice_sha256)


def _intent(actor, spec_ref):
    return {'owner': principal_binding(actor), 'spec_ref': spec_ref.model_dump(mode='json'),
            'subject_ref': spec_subject_ref(spec_ref)}


def _decisions(store, wid, subject=SPEC_SUBJECT):
    return [event for event in store._events(wid) if event.get('subject') == subject
            and event.get('type') in _TYPES.values()]


def spec_approval_state(store, wid, actor, spec_ref, *, subject=SPEC_SUBJECT):
    """What the ledger says about THIS exact spec for THIS person. Anything forged or unfinished is not a decision."""
    ref = spec_subject_ref(spec_ref)
    intent = _intent(actor, spec_ref)
    with store.writer(wid):
        latest = None
        for event in _decisions(store, wid, subject):
            if (event.get('payload') or {}).get('subject_ref') == ref:
                latest = event
        if latest is not None:
            decision = 'confirm' if latest['type'] == 'user_confirmed' else 'reject'
            kept = store.recall_result(wid, (latest.get('payload') or {}).get('request_id', ''))
            if (kept and kept.get('_pending') is False and kept.get('subject') == subject
                    and kept.get('decision') == decision and kept.get('event_id') == latest.get('event_id')
                    and kept.get('_spec') == intent):
                return SpecApprovalState(subject_ref=ref, approved=decision == 'confirm',
                    rejected=decision == 'reject', event_id=latest['event_id'])
    return SpecApprovalState(subject_ref=ref, approved=False, rejected=False, event_id=None)


def version_approval(store, wid, actor, spec_ref):
    """`spec_approval_state` of the version `spec_ref` is. A return commits a version again under a reference of its own
    (`committed_build.deployments_of`): with no decision about that one, the person's newest about the same version and source stands,
    which its build card's approval is. Go live keeps its own click (`delivery_receipt`)."""
    from agentogami.hosts.committed_build import deployments_of
    refs = deployments_of(store.status(wid), spec_ref)
    said = [spec_approval_state(store, wid, actor, ref) for ref in (spec_ref, *reversed(refs[1:]))]
    return next((state for state in said if state.approved or state.rejected), said[0])


def record_spec_decision(store, wid, actor, spec_ref, *, decision, request_id, subject=SPEC_SUBJECT):
    """Append the owner's decision on the exact spec through the ledger's one producer.

    Idempotent per request_id (a retried click is the same event) and a request_id never changes content.
    The caller establishes current human ownership first.
    """
    if decision not in _TYPES or not isinstance(request_id, str) or not request_id or type(spec_ref) is not SpecRef:
        raise ValueError('a spec decision needs confirm or reject, a request id and an exact SpecRef')
    intent = _intent(actor, spec_ref)
    with store.writer(wid):
        prior = store.recall_result(wid, request_id)
        events = [event for event in store._events(wid)
                  if (event.get('payload') or {}).get('request_id') == request_id
                  and event.get('type') in _TYPES.values()]
        if ((prior is not None and (prior.get('subject') != subject or prior.get('decision') != decision
                    or prior.get('_spec', intent) != intent))
                or any(event.get('subject') != subject or event['type'] != _TYPES[decision]
                       or event['payload'].get('subject_ref') != intent['subject_ref'] for event in events)):
            raise ValueError('this request already belongs to another decision')
        result = store.record_user_confirmation(wid, subject=subject, subject_ref=intent['subject_ref'],
            decision=decision, request_id=request_id)
        store.remember_result(wid, request_id, {**result, '_pending': False, '_spec': intent})
        return {'event_id': result['event_id'], 'subject': subject, 'decision': decision}


class SpecApprovals:
    """The host entry: current human workspace owner only (as the purpose confirmation and the report card)."""

    def __init__(self, products, authority, *, subject=SPEC_SUBJECT):
        self.products, self.authority, self.subject = products, authority, subject

    async def human(self, actor, wid, spec_ref):
        await asyncio.to_thread(self.products.owned, actor, wid)
        current = await self.authority.current(actor.client_id, actor.tenant_id, actor.subject_id)
        if (actor.kind is not PrincipalKind.USER or current is None
                or current.principal.kind is not PrincipalKind.USER or current.principal != actor):
            raise HTTPException(403, 'Approving the specification requires the current human workspace owner.')
        if spec_ref.client_id != actor.client_id:
            raise HTTPException(404, 'The specification is unavailable.')

    def _state(self, actor, wid, spec_ref):
        return spec_approval_state(self.products.owned(actor, wid), wid, actor, spec_ref, subject=self.subject)

    def _version_state(self, actor, wid, spec_ref):
        return version_approval(self.products.owned(actor, wid), wid, actor, spec_ref)

    async def version_state(self, actor, wid, spec_ref):
        return await self.state(actor, wid, spec_ref, read=self._version_state)

    async def state(self, actor, wid, spec_ref, *, read=None):
        await self.human(actor, wid, spec_ref)
        try:
            result = await asyncio.to_thread(read or self._state, actor, wid, spec_ref)
        except WorkspaceBusy:
            raise   # the app answers it 503 "busy": nothing was read, so nothing is said about the approval
        except (WorkspaceError, OSError, ValueError, KeyError, TypeError):
            raise HTTPException(409, 'The approval is unavailable. Try again.') from None
        await self.human(actor, wid, spec_ref)
        return result

    def _decide(self, actor, wid, spec_ref, decision, request_id):
        store = self.products.owned(actor, wid)
        with store.writer(wid):
            self.products.owned(actor, wid)   # the writer may have waited: owner and retirement fences again
            return record_spec_decision(store, wid, actor, spec_ref, decision=decision, request_id=request_id,
                subject=self.subject)

    async def decide(self, actor, wid, spec_ref, *, decision, request_id):
        await self.human(actor, wid, spec_ref)
        try:
            await asyncio.to_thread(self._decide, actor, wid, spec_ref, decision, request_id)
        except WorkspaceBusy:
            raise   # a ValueError too, but no reused request id: the app answers it 503 "busy"
        except ValueError:
            raise HTTPException(409, 'This request already belongs to another decision.') from None
        except (WorkspaceError, KeyError, TypeError, OSError):
            raise HTTPException(409, 'The decision could not be recorded. Read the current state and retry.') from None
        await self.human(actor, wid, spec_ref)
        return await self.state(actor, wid, spec_ref)
