"""The Brain is told when its agent went live and was stopped, and by whom, from what the platform recorded.

The Brain said after a self-test that the agent was live, which was true. The person then stopped it, started it and stopped it again;
Studio showed those lines, but the Brain's facts said only "the client stopped the agent", with no time. Its next report took back a
statement that had been right. The fact is read from the ledger's verified clicks, the recorded receipts and the deployer's state; no
word of the Brain, and no event written past the host's route, makes a change in it.
"""
from datetime import datetime, timedelta, timezone

import pytest
from pydantic_ai.messages import ModelRequest, UserPromptPart
from test_brain_phases import full

from agentogami.hosts.golive import StartBody, StopBody
from agentogami.hosts.live_changes import LIVE_CHANGES_SHOWN, live_changes
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, SERVING_SUBJECT, record_spec_decision
from agentogami.hosts.workspace_transcripts import _wire_transcript, ledger_records
from brain.phases import evaluate, live_changes_fact, render_facts_block, render_phase_block
from tests.hosts.test_golive import click, golive_of, owned, run, serve_with_deployer  # noqa: F401
from tests.hosts.test_golive_deployer import SPEC, SPEC2, Docker, NthDocker
from tests.hosts.test_quality_named_risk import principal

V1, V2 = (ref.model_copy(update={'version': version}) for ref, version in ((SPEC, 'v1'), (SPEC2, 'v2')))
SAYS = "Live state, from the platform's records (times in UTC): "
WENT = 'the client pressed Go live for v1 at 2026-03-04 09:00 (live from 2026-03-04 09:02)'
T0 = datetime(2026, 3, 4, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def clock(monkeypatch):
    """clock(minutes): what the ledger, the app's spool and the deployer write as the time from now on."""
    def at(minutes):
        now = T0 + timedelta(minutes=minutes, seconds=20)
        monkeypatch.setattr('brain.ext.workspace._now', lambda: now.strftime('%Y-%m-%dT%H:%M:%SZ'))
        for module in ('golive', 'golive_deployer'):
            monkeypatch.setattr(f'agentogami.hosts.{module}.utc_now', lambda: now.isoformat(timespec='microseconds'))
    at(0)
    return at


def said(golive, owned, actor=None):
    products, store, wid, alice = owned
    found = live_changes(store, wid, actor or alice, golive)
    return None if found is None else live_changes_fact(found)


def served(tmp_path, golive, owned, **deployer):
    """The deployer takes up the newest request, and the app reads it back (which records the receipt)."""
    serve_with_deployer(tmp_path, **{'provider_label': 'gateway', **deployer})
    return run(golive.view(owned[3], owned[2]))


def stop(tmp_path, golive, owned, clock, minute):
    clock(minute)
    run(golive.stop(owned[3], owned[2], StopBody(request_id=f's{minute}')))
    served(tmp_path, golive, owned)


def start(tmp_path, golive, owned, clock, minute):
    """Start again pressed at `minute`, serving a minute later."""
    clock(minute)
    run(golive.start(owned[3], owned[2], StartBody(request_id=f'a{minute}', origins=[])))
    clock(minute + 1)
    served(tmp_path, golive, owned)


@pytest.fixture
def live(tmp_path, owned, clock):  # noqa: F811
    """Go live pressed at 09:00, serving from 09:02."""
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, ref=V1)
    click(store, wid, alice, V1)
    run(golive.after_deliver(alice, wid))
    clock(2)
    assert served(tmp_path, golive, owned).status == 'live'
    return golive


def test_an_agent_that_was_live_and_was_stopped_by_the_person_says_both_times_and_who(tmp_path, owned, clock, live):  # noqa: F811
    products, store, wid, alice = owned
    assert said(live, owned) == f'{SAYS}v1 is live. All changes: {WENT}.'
    clock(65)
    run(live.stop(alice, wid, StopBody(request_id='s1')))
    served(tmp_path, live, owned)
    assert said(live, owned) == f'{SAYS}v1 is stopped. All changes: {WENT}; the client pressed Stop for v1 at 2026-03-04 10:05.'


def test_stop_start_and_stop_again_show_every_change_oldest_first(tmp_path, owned, clock, live):  # noqa: F811
    """The conversation the defect was seen in: what the Brain said between the changes reads as older than the newest one."""
    products, store, wid, alice = owned
    stop(tmp_path, live, owned, clock, 10)
    clock(20)
    run(live.start(alice, wid, StartBody(request_id='a1', origins=[])))
    assert said(live, owned).startswith(f'{SAYS}v1 is being started. '), 'the old state file is about the Stop'
    clock(21)
    served(tmp_path, live, owned)
    stop(tmp_path, live, owned, clock, 30)
    assert LIVE_CHANGES_SHOWN == 3
    assert said(live, owned) == (f'{SAYS}v1 is stopped. All changes: {WENT}; the client pressed Stop for v1 at 2026-03-04 09:10; the client '
                                 'pressed Start again for v1 at 2026-03-04 09:20 (live from 2026-03-04 09:21); the client pressed Stop for '
                                 'v1 at 2026-03-04 09:30.'), 'the first and the newest three are the whole history: nothing lies between'


def test_a_longer_history_says_how_many_changes_there_were_and_where_the_unlisted_ones_lie(tmp_path, owned, clock, live):  # noqa: F811
    """The Brain joined the first Go live with the newest Stops as if the agent had been live all the time between them."""
    stop(tmp_path, live, owned, clock, 4)
    start(tmp_path, live, owned, clock, 4)
    stop(tmp_path, live, owned, clock, 5)
    start(tmp_path, live, owned, clock, 111)
    stop(tmp_path, live, owned, clock, 113)
    assert said(live, owned) == (
        f'{SAYS}v1 is stopped. 6 changes in all. First: {WENT}. Next, not listed here: 1 Stop, 1 Start again. Newest 3: the client pressed Stop for v1 at '
        '2026-03-04 09:05; the client pressed Start again for v1 at 2026-03-04 10:51 (live from 2026-03-04 10:52); the client pressed Stop '
        'for v1 at 2026-03-04 10:53. The client sees every one, with its time, in the Talk to Brain conversation.')


def test_the_conversation_shows_a_line_for_every_change_also_after_it_continued_in_a_fresh_one(tmp_path, owned, clock, live):  # noqa: F811
    """What the fact above says of the page: the lines come from the whole ledger, not from the messages the conversation still holds."""
    stop(tmp_path, live, owned, clock, 4)
    start(tmp_path, live, owned, clock, 4)
    stop(tmp_path, live, owned, clock, 5)
    start(tmp_path, live, owned, clock, 111)
    stop(tmp_path, live, owned, clock, 113)
    fresh = [('run_b', 0, ModelRequest(parts=[UserPromptPart(content='And now?', timestamp=T0 + timedelta(hours=5))]))]
    shown = _wire_transcript(fresh, records=ledger_records(owned[1], owned[2], owned[3]))
    lines = [part['record'] for message in shown for part in message['parts'] if part['kind'] == 'record']
    assert lines == ['go_live', 'stop', 'start', 'stop', 'start', 'stop']


def test_a_go_live_stopped_before_the_agent_answered_does_not_borrow_the_later_starts_time(tmp_path, owned, clock):  # noqa: F811
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, ref=V1)
    click(store, wid, alice, V1)
    run(golive.after_deliver(alice, wid))
    clock(1)
    run(golive.stop(alice, wid, StopBody(request_id='s1')))
    clock(5)
    run(golive.start(alice, wid, StartBody(request_id='a1', origins=[])))
    clock(6)
    served(tmp_path, golive, owned)
    assert said(golive, owned) == (f'{SAYS}v1 is live. All changes: the client pressed Go live for v1 at 2026-03-04 09:00; the client pressed '
                                   'Stop for v1 at 2026-03-04 09:01; the client pressed Start again for v1 at 2026-03-04 09:05 '
                                   '(live from 2026-03-04 09:06).')


def test_an_agent_that_was_never_put_live_says_nothing(tmp_path, owned):  # noqa: F811
    products, store, wid, alice = owned
    assert live_changes(store, wid, alice, golive_of(tmp_path, products, alice, ref=V1)) is None
    assert live_changes(store, wid, alice, None) is None


def test_a_start_the_platform_could_not_finish_is_the_platforms_with_its_time_and_why(tmp_path, owned, clock, live):  # noqa: F811
    """A newer version that failed to start: the person pressed, the platform failed, and the version before still serves."""
    products, store, wid, alice = owned
    live.committed = [V2, 'customer']
    clock(40)
    click(store, wid, alice, V2, key='d2')
    run(live.after_deliver(alice, wid))
    clock(43)
    assert served(tmp_path, live, owned, docker=NthDocker({('knowledge', 1): 1})).status == 'failed'
    line = said(live, owned)
    assert line.startswith(f'{SAYS}v2 is not live; v1 is still live. '), line
    pressed = 'the client pressed Go live for v2 at 2026-03-04 09:40 (the platform could not start it, 2026-03-04 09:43'
    assert f'{pressed}: ' in line and 'documents could not be read' in line, line
    found = live_changes(store, wid, alice, live)
    assert f'{pressed})' in live_changes_fact(found, refused=True), 'the refusal line beside it says why already'


def test_a_stop_the_platform_could_not_carry_out_and_a_refresh_of_a_live_agent_do_not_say_stopped(tmp_path, owned, clock, live):  # noqa: F811
    products, store, wid, alice = owned
    clock(15)
    run(live.start(alice, wid, StartBody(request_id='r1', origins=[], refresh=True)))
    assert said(live, owned).startswith(f'{SAYS}v1 is live. '), 'it serves on while the same version is started again'
    clock(16)
    served(tmp_path, live, owned)
    clock(20)
    run(live.stop(alice, wid, StopBody(request_id='s1')))
    clock(21)

    class NoDown(Docker):
        def __call__(self, args, *rest, **kwargs):
            return (1, 'the daemon does not answer') if 'down' in args else super().__call__(args, *rest, **kwargs)
    served(tmp_path, live, owned, docker=NoDown())
    line = said(live, owned)
    assert line.startswith(f'{SAYS}v1 could not be stopped by the platform. '), line
    assert 'the client pressed Stop for v1 at 2026-03-04 09:20 (the platform could not stop it, 2026-03-04 09:21: The agent could not be stopped' in line


def test_no_claim_no_forged_event_and_no_other_person_makes_a_change(tmp_path, owned, clock, live):  # noqa: F811
    """Attack: an event appended past the host's route (what a tool or a model could at most leave) and another person's read."""
    products, store, wid, alice = owned
    before = said(live, owned)
    clock(50)
    for subject, kind, request in ((SERVING_SUBJECT, 'user_rejected', 'golive-stop:forged'), (DELIVER_SUBJECT, 'user_confirmed', 'forged')):
        store.record_event(wid, kind, {'subject_ref': 'sha256:forged', 'request_id': request}, subject=subject, _internal=True)
    assert said(live, owned) == before
    assert live_changes(store, wid, principal('bob'), live) is None


def test_a_local_test_is_not_called_live_and_a_server_that_serves_no_agents_claims_no_state(tmp_path, owned, clock):  # noqa: F811
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice, ref=V1)
    click(store, wid, alice, V1)
    run(golive.after_deliver(alice, wid))
    clock(2)
    served(tmp_path, golive, owned, provider_label='offline-smoke')
    pressed = 'the client pressed Go live for v1 at 2026-03-04 09:00'
    assert said(golive, owned) == f'{SAYS}v1 runs as a local test only. All changes: {pressed}.'
    nowhere = golive_of(tmp_path, products, alice, root=False)
    assert said(nowhere, owned) == f'{SAYS}All changes: {pressed}.'


@pytest.mark.parametrize('render', [render_phase_block, render_facts_block])
def test_both_status_blocks_carry_the_fact_and_say_nothing_without_a_change(render, tmp_path, owned, live):  # noqa: F811
    report, found = evaluate(full()), live_changes(owned[1], owned[2], owned[3], live)
    assert live_changes_fact(found) in render(report, live_changes=found)
    assert 'Live state' not in render(report) and render(report, live_changes=None) == render(report)


def test_a_going_back_and_an_unknown_version_number_read_plainly(tmp_path, owned, clock):  # noqa: F811
    products, store, wid, alice = owned
    odd = V2.model_copy(update={'version': 'f' * 64})
    click(store, wid, alice, odd)
    clock(5)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='golive-restore:r1', subject=SERVING_SUBJECT)
    assert said(None, owned) == (f'{SAYS}All changes: the client pressed Go live for the agent at 2026-03-04 09:00; '
                                 'the client went back to v1 at 2026-03-04 09:05.')


def test_what_did_not_go_through_stays_in_the_history_and_in_the_conversation(tmp_path, owned, clock, live):  # noqa: F811
    """The conversation listed the presses and never that one had failed, and the Brain lost the failure with the next press: the
    deployer's state is about the newest request only."""
    products, store, wid, alice = owned
    clock(15)
    run(live.start(alice, wid, StartBody(request_id='r1', origins=[], refresh=True)))
    clock(16)
    assert served(tmp_path, live, owned, docker=NthDocker({('knowledge', 1): 1})).again
    live.committed = [V2, 'customer']
    clock(40)
    click(store, wid, alice, V2, key='d2')
    run(live.after_deliver(alice, wid))
    clock(43)
    served(tmp_path, live, owned, docker=NthDocker({('knowledge', 1): 1}))
    clock(50)
    run(live.start(alice, wid, StartBody(request_id='a2', origins=[])))
    clock(51)
    served(tmp_path, live, owned)
    line = said(live, owned)
    assert line.startswith(f'{SAYS}v2 is live. '), line
    assert 'the client pressed Refresh for v1 at 2026-03-04 09:15 (the platform could not start it, 2026-03-04 09:16: ' in line, line
    assert 'the client pressed Go live for v2 at 2026-03-04 09:40 (the platform could not start it, 2026-03-04 09:43: ' in line, line
    assert 'the client pressed Start again for v2 at 2026-03-04 09:50 (live from 2026-03-04 09:51)' in line, line
    shown = sorted(ledger_records(store, wid, alice, live), key=lambda item: item['at'])
    assert [(item['record'], item['version'], item.get('serving')) for item in shown] == [
        ('go_live', 1, None), ('refresh', 1, None), ('refresh_failed', 1, 1), ('go_live', 2, None), ('live_failed', 2, 1), ('start', 2, None)]
    assert len({item['id'] for item in shown}) == 6
    assert not any(item['record'].endswith('_failed') for item in ledger_records(store, wid, alice)), 'a server that serves no agents knows of none'
