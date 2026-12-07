"""review 1: the weekly check's ledger events, on the real WorkspaceStore (no database).

The approval authorizes recurring spend without a click, so its one writer is a guard (invariant 1): the store refuses the weekly
event types through a generic `record_event`, the typed methods write them, and only the Quality tab route's handler calls the
approval's writer. The newest approval decides, and a malformed newest one is off. A week at or below one already started for
the same approval is never started again (a clock step back).
"""
import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from brain.ext.workspace import WorkspaceError, WorkspaceStore
from agentogami.hosts import quality_weekly_start as weekly

ROOT = Path(__file__).resolve().parents[2]
CAP = {'amount': 8_000_000, 'currency': 'USD'}


def _store(tmp_path):
    store = WorkspaceStore(tmp_path / 'ws')
    return store, store.create('u1')


def _payload(request_id, on, cap, *, by='u1', at=None):
    return {'request_id': request_id, 'on': on, 'cap': cap, 'by': by,
            'at': at or datetime.now(timezone.utc).isoformat(), 'approval_sha256': weekly.approval_sha256(on, cap)}


def test_a_generic_record_event_cannot_write_the_weekly_approval_or_a_weekly_start(tmp_path):
    """Review probe P4: an `on` event for the owner with a huge cap, written through the generic writer, was trusted."""
    store, wid = _store(tmp_path)
    forged = _payload('forged', True, {'amount': 10 ** 12, 'currency': 'USD'})
    with pytest.raises(WorkspaceError):
        store.record_event(wid, weekly.APPROVAL_EVENT, forged, subject=weekly.SUBJECT)
    with pytest.raises(WorkspaceError):
        store.record_event(wid, weekly.START_EVENT, {'slot': 'ev:1', 'refused': 'x', 'code': 'x'}, subject=weekly.SUBJECT)
    assert weekly.approval_of(store, wid) is None and weekly.starts_of(store, wid) == []
    # the typed writers are the way in
    assert weekly.record_approval(store, wid, _payload('real', True, CAP))['on'] is True
    assert weekly.approval_of(store, wid)['request_id'] == 'real'


def test_only_the_quality_tab_routes_handler_calls_the_approval_writer():
    callers = []

    class Calls(ast.NodeVisitor):
        def __init__(self, where):
            self.where, self.stack = where, ['<module>']

        def visit_FunctionDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()
        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Attribute(self, node):
            if node.attr in ('record_approval', 'record_weekly_approval'):
                callers.append((self.where, self.stack[-1]))   # the innermost function that names it
            self.generic_visit(node)
    for path in [*(ROOT / 'agentogami').rglob('*.py'), *(ROOT / 'clients').rglob('*.py')]:
        Calls(path.relative_to(ROOT).as_posix()).visit(ast.parse(path.read_text(encoding='utf-8')))
    assert sorted(set(callers)) == [('agentogami/hosts/quality_evaluation_routes.py', 'weekly_switch'),
                                    ('agentogami/hosts/quality_weekly_start.py', 'record_approval')], callers


def test_a_malformed_newest_approval_is_off_not_the_older_on(tmp_path):
    """Review probe P2: an `on`, then an `off` whose `at` is not a string, read as on."""
    store, wid = _store(tmp_path)
    weekly.record_approval(store, wid, _payload('on', True, CAP))
    store.record_weekly_approval(wid, {**_payload('off', False, None), 'at': 5})
    assert weekly.approval_of(store, wid) is None


def test_a_week_at_or_below_one_already_started_is_not_started_again():
    """Review probe P3: week 3, then the clock steps back into week 2: a second slot."""
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    approval = {'on': True, 'at': start.isoformat(), 'event_id': 'ev_x'}
    assert weekly.due_slot(approval, start + timedelta(days=22)) == 'ev_x:3'
    started = [{'slot': 'ev_x:3'}]
    assert weekly.due_slot(approval, start + timedelta(days=15), started) is None
    assert weekly.due_slot(approval, start + timedelta(days=22), started) is None
    assert weekly.due_slot(approval, start + timedelta(days=29), started) == 'ev_x:4'
    assert weekly.due_slot({**approval, 'event_id': 'ev_y'}, start + timedelta(days=15), started) == 'ev_y:2'
