"""05.58 / (d), T05.58c, the promotion half: an imported conversation becomes a client-confirmed case, and nothing else.

The Studio route's own half (`test_studio_conversations.py::test_import_makes_one_staff_flag_with_its_origin_and_is_refused_twice`)
proves what the import writes: one staff `flag` row with its run and workspace, no comment, and a second import refused. This
file drives the real native path (04.95's own staging, the client's approval, `feedback_rows.settle_draft` inside those
transactions; the harness is `test_quality_feedback_native.py`'s) with an item written by the import's own function, and proves:

- `test_an_imported_item_becomes_a_confirmed_case_only_through_the_clients_approval`: `new`, then `drafted` by the staging,
  then `promoted` with the case's version id by the approval; the case is a sensitive `feedback` case in the set's manifest and
  the review set no longer holds the item. Nothing enters the set at the import.
- `test_a_second_import_of_the_same_answer_is_refused_by_the_database`: the unique key decides, whatever the state.
- `test_a_case_cannot_cite_an_item_it_may_not`: an imported item of another workspace or tenant is refused at staging.
"""
import pytest
from test_quality_feedback_native import Probe, case  # the harness

from agentogami.capabilities.quality import feedback_rows as rows
from agentogami.contracts import GuardViolation
from agentogami.capabilities.quality.models import digest, normalize_case
from agentogami.testing.quality import native_quality_case

pytestmark = pytest.mark.postgres
COMMENT = 'It said five days but I waited three weeks.'


class ImportedProbe(Probe):
    """Seeds what `POST .../conversations/test/{session}/import` writes (a staff flag of the run, with its origin pair, no comment)."""

    def __init__(self, mode):
        super().__init__(mode)
        self.again = None

    async def seed(self, kernel, harness, wid):
        tenant, owner = harness.principal.tenant_id, harness.principal.subject_id
        record = lambda **more: rows.record(conn, client_id=harness.client_id, tenant_id=tenant, run_id='run-imported', spec_hash='a' * 64,
                                            subject_id=owner, giver_kind='staff', rating='flag', comment=None, workspace_id=wid,
                                            workspace_owner_subject_id=owner, once=True, **more)
        async with kernel.host.engine.begin() as conn:
            made = await record()
        async with kernel.host.engine.begin() as conn:
            try:
                await record()
            except rows.AlreadyInReview as refused:
                self.again = refused
        async with kernel.host.engine.begin() as conn:
            other = await rows.record(conn, client_id=harness.client_id, tenant_id='another-tenant', run_id='run-foreign', spec_hash='a' * 64,
                                      subject_id='someone', giver_kind='staff', rating='flag', comment=None, once=True)
        self.ids = {'imported': made['feedback_id'], 'foreign': other['feedback_id']}
        self.seen['made'] = made
        cited = {'ok': made['feedback_id'], 'foreign': other['feedback_id']}[self.mode if self.mode in ('ok', 'foreign') else 'ok']
        if self.mode in ('live', 'live_hostile'):
            # What the import of a LIVE answer writes (`FeedbackService.import_live`): the customer's thumbs down with its quoted
            # comment, named `live:<run>`, the one exchange in `origin`, and the importing person as the subject.
            async with kernel.host.engine.begin() as conn:
                live = await rows.record(conn, client_id=harness.client_id, tenant_id=tenant, run_id='live:run-x', spec_hash='a' * 64,
                    subject_id=owner, giver_kind='end_user', rating='down', comment=COMMENT, workspace_id=wid,
                    workspace_owner_subject_id=owner, once=True,
                    origin={'source': 'live', 'session': 'cv_' + 'a' * 32, 'run': 'run-x', 'question': 'How long do refunds take?',
                            'answer': 'Three weeks.'})
            try:
                async with kernel.host.engine.begin() as conn:     # an origin is an import's alone: no upsert path can carry one
                    await rows.record(conn, client_id=harness.client_id, tenant_id=tenant, run_id='run-plain', spec_hash='a' * 64,
                                      subject_id=owner, giver_kind='staff', rating='flag', comment=None, origin={'source': 'live'})
            except GuardViolation as refused:
                self.seen['origin_refused'] = refused
            self.ids['live'] = live['feedback_id']
            self.seen['live'] = live
            answer = COMMENT if self.mode == 'live_hostile' else 'Refunds take 5 days.'
            return {'cases': [case(live['feedback_id'], answer=answer)], 'settings': {}}
        return {'cases': [case(cited)], 'settings': {}}


def test_an_imported_item_becomes_a_confirmed_case_only_through_the_clients_approval(pg_schema, tmp_path, monkeypatch):
    probe = ImportedProbe('ok')
    native_quality_case(pg_schema, tmp_path, monkeypatch, case='feedback', feedback=probe)
    item = probe.ids['imported']
    made = probe.seen['made']
    assert (made['state'], made['rating'], made['giver_kind'], made['comment'], made['case_ref']) == ('new', 'flag', 'staff', None, None), \
        'the import itself puts nothing into any set'
    assert probe.seen['stage_refusal'] is None
    staged = probe.seen['staged'][item]
    assert (staged['state'], staged['draft_id'], staged['case_ref']) == ('drafted', 'proof', None)
    promoted = probe.seen['approved'][item]
    version_id = digest(normalize_case(case(item)))
    assert (promoted['state'], promoted['draft_id'], promoted['case_ref']) == ('promoted', 'proof', version_id)
    [stored] = [row for row in probe.seen['versions'] if row['kind'] == 'case']
    assert stored['version_id'] == version_id and stored['state'] == 'approved'
    assert stored['payload']['source'] == 'feedback' and stored['payload']['privacy'] == 'sensitive'
    assert stored['payload']['expected'] == {'answer': 'Refunds take 5 days.'}, 'the expected answer is the one the client confirmed'
    [manifest] = [row for row in probe.seen['versions'] if row['kind'] == 'set']
    assert version_id in {pin['version_id'] for pin in manifest['payload']['cases']}
    assert probe.seen['review_count'] == 0, 'the promoted item left the review set'


def test_a_second_import_of_the_same_answer_is_refused_by_the_database(pg_schema, tmp_path, monkeypatch):
    probe = ImportedProbe('ok')
    native_quality_case(pg_schema, tmp_path, monkeypatch, case='feedback', feedback=probe)
    assert isinstance(probe.again, rows.AlreadyInReview), 'the unique key refused the second import'


def test_a_case_cannot_cite_an_item_it_may_not(pg_schema, tmp_path, monkeypatch):
    """Another tenant's imported item is not in this tenant's review set: the staging is refused, nothing is written."""
    probe = ImportedProbe('foreign')
    native_quality_case(pg_schema, tmp_path, monkeypatch, case='feedback', feedback=probe)
    assert probe.seen['stage_refusal'] is not None and probe.seen['drafts'] == []
    assert probe.seen['staged'][probe.ids['foreign']]['state'] == 'new' and 'approved' not in probe.seen


def test_a_live_thumbs_down_becomes_a_confirmed_case_only_through_the_clients_approval(pg_schema, tmp_path, monkeypatch):
    """The customer's rating, comment and exchange are the item; the case is the client's confirmed expectation (T05.58c)."""
    probe = ImportedProbe('live')
    native_quality_case(pg_schema, tmp_path, monkeypatch, case='feedback', feedback=probe)
    item = probe.ids['live']
    made = probe.seen['live']
    assert (made['state'], made['rating'], made['giver_kind'], made['comment'], made['run_id']) == (
        'new', 'down', 'end_user', COMMENT, 'live:run-x')
    assert made['origin']['session'] == 'cv_' + 'a' * 32 and made['case_ref'] is None
    assert isinstance(probe.seen['origin_refused'], GuardViolation), 'only an import may carry an origin'
    assert probe.seen['stage_refusal'] is None
    assert probe.seen['staged'][item]['state'] == 'drafted'
    version_id = digest(normalize_case(case(item)))
    promoted = probe.seen['approved'][item]
    assert (promoted['state'], promoted['case_ref']) == ('promoted', version_id)
    [stored] = [row for row in probe.seen['versions'] if row['kind'] == 'case']
    assert stored['payload']['source'] == 'feedback' and stored['payload']['privacy'] == 'sensitive'
    assert stored['payload']['expected'] == {'answer': 'Refunds take 5 days.'}, 'the expectation is the one the client confirmed'


def test_a_live_comment_cannot_set_the_expected_answer(pg_schema, tmp_path, monkeypatch):
    """A case whose expected answer repeats the customer's comment is refused at staging; nothing is written (T05.58c)."""
    probe = ImportedProbe('live_hostile')
    native_quality_case(pg_schema, tmp_path, monkeypatch, case='feedback', feedback=probe)
    assert probe.seen['stage_refusal'] is not None and probe.seen['drafts'] == []
    assert probe.seen['staged'][probe.ids['live']]['state'] == 'new' and 'approved' not in probe.seen
