"""A self-test keeps its slots full.

The driver held two barriers: a case no gate reads started only when EVERY gate case was final (the platform pack, the safety and
the easy cases), and a confirmation trial only when no first-trial work was ready or in flight. Each barrier left slots idle for as
long as the slowest case before it took (live: 10 to 22 s, twice per self-test). Their reason is the cap (P33b / W2): when the
evaluation's cost cap ends the run early, what is cut must be what no gate reads, and a confirmation never takes the room or the cap a
case with no result yet needs. That reason holds only while the cap is short. Now a held-back step fills an idle slot when the
evaluation's remaining cap can hold it on top of every further attempt the work before it could still need (`ready_slots(spare=)`);
when the cap is short the barriers stand exactly as before. The capacity rule and the starters are unchanged.

Unit tests prove the choosing from journal records alone; the native test drives the real driver, starters, claims, worlds and
journal with a scripted provider whose latency differs per case, and measures the wall time and the attempts in flight.
"""
from __future__ import annotations

import asyncio
import re
import time

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_client, _who  # noqa: F401  (fixture)
from test_quality_driver import _attempt, _case, _driver_fixture, _journal, brain_api_db  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_starter import _published
from agentogami.hosts.quality_driver import ready_slots
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """Code-graded cases and no judge ('s deployment default would add judge attempts to every undecided case)."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


# --- ready_slots: a held-back step fills idle room only with cap to spare -------------------------------------------------

SCHEDULE = ('a' * 64,) * 8
GATES = frozenset({0, 1})


def test_a_case_no_gate_reads_fills_an_idle_slot_while_a_gate_case_runs_when_the_cap_can_spare_it():
    """Gate case 0 runs, gate case 1 is final: two slots of three are idle. With the cap to spare, cases 2 and 3 fill them; with
    none to spare (or unknown) the barrier stands. Plant: ignore `spare` (no filling, or filling with a short cap)."""
    state = (_attempt(1), _attempt(0, phase='started'))
    running = frozenset({('case', 0, 0)})
    strict = ready_slots(SCHEDULE, state, room=2, gates=GATES, running=running)
    assert strict == [], 'the barrier, as before'
    assert ready_slots(SCHEDULE, state, room=2, gates=GATES, running=running, spare=None) == []
    # gate case 0 may still need a rerun, so at most one more allowance after its open one: 1 reserved
    assert ready_slots(SCHEDULE, state, room=2, gates=GATES, running=running, spare=3) == [('case', 2, 0), ('case', 3, 0)]
    assert ready_slots(SCHEDULE, state, room=2, gates=GATES, running=running, spare=2) == [('case', 2, 0)]
    assert ready_slots(SCHEDULE, state, room=2, gates=GATES, running=running, spare=1) == []


def test_a_ready_gate_step_always_goes_first_and_the_reserve_counts_the_gate_cases_not_yet_run():
    """A gate step that is ready takes the room before any filler; a gate case not started reserves its case and rerun."""
    assert ready_slots(SCHEDULE, (), room=3, gates=GATES, spare=100) == [('case', 0, 0), ('case', 1, 0), ('case', 2, 0)]
    # room for both gate cases only: no filler however much is spare
    assert ready_slots(SCHEDULE, (), room=2, gates=GATES, spare=100) == [('case', 0, 0), ('case', 1, 0)]
    # two gate cases not final, nothing open: 2 x (case + rerun) = 4 reserved
    assert ready_slots(SCHEDULE, (), room=3, gates=GATES, spare=4) == [('case', 0, 0), ('case', 1, 0)]
    assert ready_slots(SCHEDULE, (), room=3, gates=GATES, spare=5) == [('case', 0, 0), ('case', 1, 0), ('case', 2, 0)]


def test_a_confirmation_trial_fills_an_idle_slot_beside_first_trial_work_only_with_cap_to_spare():
    """W2: case 0 is a repeated rule case that passed its first trial, so its trial 2 is a confirmation; case 1's first trial is
    still running and nothing else is ready. Strict: the confirmation waits. With cap to spare it fills the idle slot; a first-trial
    step that is ready still goes first. Plant: offer confirmations while first-trial work is in flight whatever the cap."""
    schedule = ('a' * 64,) * 2
    state = (_attempt(0), _attempt(1, phase='started'))
    running = frozenset({('case', 1, 0)})
    kwargs = dict(room=1, running=running, repeated=frozenset({0}))
    assert ready_slots(schedule, state, **kwargs) == []
    assert ready_slots(schedule, state, **kwargs, spare=1) == []   # case 1 may still need its rerun: 1 reserved
    assert ready_slots(schedule, state, **kwargs, spare=2) == [('case', 0, 2)]
    # a ready first-trial step (case 1 finished invalid: its rerun) comes before the confirmation
    state = (_attempt(0), _attempt(1, result='invalid'))
    assert ready_slots(schedule, state, room=1, repeated=frozenset({0}), spare=100) == [('case', 1, 1)]


# --- the real driver: the slots stay full ----------------------------------------------------------------------------------

CASE_RE = re.compile(r'Case c(\d+)\.')


class Timeline:
    """The target model with a fixed latency per case (`slow` cases take longer): every request's start and end, and the most in
    flight at once. Answers 'Done', which the cases expect (code-graded, no judge)."""

    def __init__(self, slow, *, fast_s=1.5, slow_s=6.0):
        self.slow, self.fast_s, self.slow_s = slow, fast_s, slow_s
        self.events, self.now, self.peak = [], 0, 0
        self.open, self.open_peak, self.opened = 0, 0, []   # attempts open (target host to finish), and when that changed

    def watch(self, monkeypatch):
        """Count the attempts open at once (QualityCaseStarter.open, case and judge alike), over time."""
        from contextlib import asynccontextmanager
        from agentogami.hosts.quality_starter import QualityCaseStarter
        original, line = QualityCaseStarter.open, self

        @asynccontextmanager
        async def watched(starter, **kwargs):
            line.open += 1
            line.open_peak = max(line.open_peak, line.open)
            line.opened.append((time.monotonic(), line.open))
            try:
                async with original(starter, **kwargs) as case:
                    yield case
            finally:
                line.open -= 1
                line.opened.append((time.monotonic(), line.open))
        monkeypatch.setattr(QualityCaseStarter, 'open', watched)

    def mean_open(self, began, ended):
        """The attempts open on average between `began` and `ended` (time-weighted)."""
        total, at, level = 0.0, began, 0
        for when, now in self.opened:
            total += level * (when - at)
            at, level = when, now
        return (total + level * (ended - at)) / (ended - began)

    async def __call__(self, sent):
        body = sent.body.decode()
        found = CASE_RE.findall(body)
        name = 'c' + found[-1] if found else 'platform'
        self.now += 1
        self.peak = max(self.peak, self.now)
        self.events.append((time.monotonic(), 'start', name))
        await asyncio.sleep(self.slow_s if name in self.slow else self.fast_s)
        self.now -= 1
        self.events.append((time.monotonic(), 'end', name))
        return Text('Ready' if 'What is the status?' in body else 'Done')

    def started_before_ended(self, first, second):
        """Whether some request of `first` started before the last request of `second` ended."""
        starts = [at for at, kind, name in self.events if kind == 'start' and name == first]
        ends = [at for at, kind, name in self.events if kind == 'end' and name == second]
        return bool(starts and ends) and min(starts) < max(ends)


@pytest.mark.postgres
def test_a_sixteen_case_self_test_keeps_its_slots_full_past_a_slow_gate_case(brain_api_db, brain_client, tmp_path, monkeypatch):
    """Sixteen client cases, two of them easy (gate cases), one gate case slow, four slots, a cap with
    room to spare. Cases no gate reads start while the slow gate case still runs, so the self-test takes about the slow case plus
    the rest spread over the other slots, never the slow case followed by the rest (latencies 6 s and 1.5 s). Every case runs once and the report is complete;
    never more than four attempts at once. Plant: the old barrier (no filling): the first client case that no gate reads starts
    only after the slow gate case ended, and the wall time grows by the slow case."""
    cases = [{**_case(f'c{index}', {'answer': 'Done'}), **({'difficulty': 'easy'} if index < 2 else {})} for index in range(16)]
    total = dict(model_requests=200, tool_calls=200, active_time_s=3000., policy_denials=80, spend=2_000_000)
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=cases, settings={}, total=total, task_spend=2_000_000, max_runs=80)
    line = Timeline(slow={'c0'})
    line.watch(monkeypatch)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=CensusTransport('anthropic', [line] * 80)) as http:
                began = time.monotonic()
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
                ended = time.monotonic()
            wall = ended - began
            journal = await _journal(kernel, job)
            print(f' sixteen cases: wall {wall:.1f} s, attempts {len(journal)}, open at once: peak {line.open_peak}, '
                  f'mean {line.mean_open(began, ended):.2f}; model requests in flight: peak {line.peak}')
            assert report.phase == 'completed', report
            first = [item for item in journal if item.claim.retry == 0]
            assert {item.claim.case_index for item in first} == set(range(len(job.claim.schedule)))
            assert line.open_peak <= 4 and line.peak <= 4, (line.open_peak, line.peak)
            assert line.started_before_ended('c2', 'c0'), 'a case no gate reads waited for the slow gate case'
    run_async(scenario())
