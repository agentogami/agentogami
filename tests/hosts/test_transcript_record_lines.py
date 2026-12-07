"""Studio redesign slice 6: the conversation keeps a record line for each thing the platform recorded, made by the host from its
own records and never from what anyone wrote.

The person's Go live, a switch to another version, Stop, Start again and going back to a version are read from the workspace ledger's
verified decisions (the one producer `record_spec_decision`, through the host's routes); a reading of pages or a document from the
ingest results. Each line sits in the thread where it happened, by its record's time. Attacks: a confirmation written to the ledger
without the host's route (forged, or left unfinished) makes no line, and a designer's message that claims Go live makes none.
"""
from datetime import datetime, timedelta, timezone

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from agentogami.hosts.spec_approval import DELIVER_SUBJECT, SERVING_SUBJECT, record_spec_decision
from agentogami.hosts.workspace_transcripts import _wire_transcript, ledger_records, reading_records
from tests.capabilities.test_quality_report_rollup import V1, V2
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401

T0 = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)


def _lines(records):
    return [(item['record'], item.get('version'), item.get('count')) for item in records]


def test_go_live_a_switch_stop_start_and_restore_each_make_one_line_from_the_ledger(owned):
    products, store, wid, alice = owned
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='deliver-1', subject=DELIVER_SUBJECT)
    record_spec_decision(store, wid, alice, V2, decision='confirm', request_id='deliver-2', subject=DELIVER_SUBJECT)
    record_spec_decision(store, wid, alice, V2, decision='reject', request_id='golive-stop:s1', subject=SERVING_SUBJECT)
    record_spec_decision(store, wid, alice, V2, decision='confirm', request_id='golive-start:s2', subject=SERVING_SUBJECT)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='golive-restore:r1', subject=SERVING_SUBJECT)
    records = ledger_records(store, wid, alice)
    assert _lines(records) == [('go_live', 1, None), ('switch', 2, None), ('stop', 2, None), ('start', 2, None), ('restore', 1, None)]
    assert all(item['kind'] == 'record' and item['id'].startswith('record:ev_') and item['at'] for item in records)
    assert len({item['id'] for item in records}) == 5


def test_a_confirmation_the_host_route_did_not_finish_or_another_person_made_records_no_line(owned):
    """Invariant 1: only the ledger's verified decision counts. An event appended past the producer (no kept result) is not a Go live,
    and a decision bound to another owner is not this person's."""
    products, store, wid, alice = owned
    store.record_event(wid, 'user_confirmed', {'subject_ref': 'sha256:forged', 'request_id': 'forged-1'}, subject=DELIVER_SUBJECT,
                       _internal=True)   # what a bypass of record_spec_decision would leave: an event with no verified result
    assert ledger_records(store, wid, alice) == []
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='deliver-1', subject=DELIVER_SUBJECT)
    assert ledger_records(store, wid, principal('bob')) == [], "another person's read shows none of alice's decisions"


def test_readings_make_a_line_only_when_the_engine_read_something():
    rows = [{'job_id': 'j3', 'state': 'running', 'pages_read': 0, 'selection': {'kind': 'pages'}, 'created_at': T0},
            {'job_id': 'j2', 'state': 'partial', 'pages_read': 4, 'selection': {'kind': 'document'}, 'created_at': T0},
            {'job_id': 'j1', 'state': 'complete', 'pages_read': 18, 'selection': {'kind': 'pages'}, 'created_at': T0},
            {'job_id': 'j0', 'state': 'failed', 'pages_read': 0, 'selection': {'kind': 'pages'}, 'created_at': T0}]
    assert _lines(reading_records(rows)) == [('document_read', None, 4), ('pages_read', None, 18)]


def test_each_line_sits_in_the_thread_where_its_record_happened_and_words_make_none():
    rows = [('run_a', 0, ModelRequest(parts=[UserPromptPart(content='Build my shop agent', timestamp=T0)])),
            ('run_a', 1, ModelResponse(parts=[TextPart(content='I put version 1 live for you.')], timestamp=T0 + timedelta(minutes=1))),
            ('run_b', 0, ModelRequest(parts=[UserPromptPart(content='Thanks', timestamp=T0 + timedelta(minutes=10))])),
            ('run_b', 1, ModelResponse(parts=[TextPart(content='Glad to help.')], timestamp=T0 + timedelta(minutes=11)))]
    assert not [part for message in _wire_transcript(rows) for part in message['parts'] if part['kind'] == 'record'], \
        "the designer's claim makes no line"
    went = {'kind': 'record', 'id': 'record:ev_1', 'record': 'go_live', 'version': 1, 'count': None,
            'at': (T0 + timedelta(minutes=5)).isoformat()}
    late = {'kind': 'record', 'id': 'record:ev_2', 'record': 'stop', 'version': 1, 'count': None,
            'at': (T0 + timedelta(minutes=30)).isoformat()}
    shown = _wire_transcript(rows, records=[late, went])
    kinds = [part.get('record') or part.get('text') for message in shown for part in message['parts']]
    assert kinds == ['Build my shop agent', 'I put version 1 live for you.', 'go_live', 'Thanks', 'Glad to help.', 'stop']
    assert [message['role'] for message in shown if message['parts'][0]['kind'] == 'record'] == ['assistant', 'assistant']
