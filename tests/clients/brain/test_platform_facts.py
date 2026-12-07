"""Every brain profile from p12 on gets the host's facts
block (`brain.phases.render_facts_block`) and no scripted move. A fact is a statement of state; a line that cannot be written
without "now", "next", "first", "then", "before the build", "do not" or "ask" is advice and is not in the block.

Unit level: the block over the host states the old Next move was derived from (the phase report from `phases.evaluate`, the
evaluation as `hosts/brain._latest_evaluation` builds it), in the words of each pack. The host test that the request carries it is
tests/hosts/test_brain_p13_request.py (p13 and p12), tests/hosts/test_p13l_lazy_tools.py and tests/hosts/test_brain_p14_request.py.
"""
from __future__ import annotations

import re

import pytest

from clients.brain.host_states import (AGENT_FAILED, BUILT, FAILED, JUDGE_PROBLEM, NO_RESULT, P1, PASSED, RUNNING, SERVICE_FAILED,
                                       TESTED, WORLD_UNPINNED, finished, gate, phases, report)
from brain.phases import PhaseFacts, SelfTestFact, SourceFact, evaluate, render_facts_block

# the words of 's test: a line holding one of them steers the brain, it does not state a fact
ADVICE = re.compile(r"\b(?:now|next|first|then|do not|ask)\b|before the build", re.IGNORECASE)

STATES = {
    "nothing described": dict(report=evaluate(PhaseFacts())),
    "purpose described, not confirmed": dict(report=evaluate(PhaseFacts(purpose=P1))),
    "built, no self-test": dict(report=phases(**BUILT)["report"], committed=(1, "a" * 64)),
    "self-test running": dict(report=phases(**BUILT)["report"], committed=(1, "a" * 64), evaluation=RUNNING),
    "finished, a case failed, the gate acceptable": dict(
        report=phases(gates_eligible=False, **TESTED)["report"], committed=(2, "b" * 64),
        evaluation=finished(PASSED, FAILED, go_live=gate("easy")), cost={"left": 1_500_000, "of": 2_000_000, "currency": "USD"}),
    "finished, cases without a result": dict(
        report=phases(selftest=SelfTestFact("spec-1", False, True, no_result=2), gates_eligible=False, **TESTED)["report"],
        committed=(2, "b" * 64), evaluation=finished(PASSED, NO_RESULT, SERVICE_FAILED, AGENT_FAILED, WORLD_UNPINNED)),
    "finished, a judge problem, the gate not acceptable": dict(
        report=phases(gates_eligible=False, **TESTED)["report"], committed=(2, "b" * 64),
        evaluation=finished(PASSED, JUDGE_PROBLEM, go_live=gate("safety"))),
    "gate met, not live": dict(report=report(live_hash=None), committed=(3, "c" * 64),
                               evaluation=finished(PASSED, go_live=gate()), serves_agents=False),
    "live": dict(report=report(), committed=(3, "c" * 64), evaluation=finished(PASSED, go_live=gate()), serves_agents=True),
    # An open connection card no part of the design uses (it holds back nothing), and one it uses that holds Go live back
    "an open card the design does not use": dict(
        report=report(live_hash=None, delivered_hash=None, sources=(SourceFact("mail_key", "connection", "pending", service="mail",
                                                                              in_use=False),)),
        committed=(3, "c" * 64), evaluation=finished(PASSED, go_live=gate())),
    # A card opened before any draft exists holds nothing back either
    "an open card before any draft": dict(report=evaluate(PhaseFacts(purpose=P1, purpose_confirmed=True, sources=(
        SourceFact("mail_key", "connection", "pending", service="mail", in_use=False),)))),
    "gate met, Go live held back by an open card": dict(
        report=report(live_hash=None, delivered_hash=None, sources=(SourceFact("mail_key", "connection", "pending", service="mail"),)),
        committed=(3, "c" * 64), evaluation=finished(PASSED, go_live={
            **gate(), "held_by": ['source not yet added or skipped by the client: the connection card "mail" (mail_key)']})),
    "a self-test the host could not start": dict(
        report=phases(**BUILT)["report"], committed=(1, "a" * 64),
        self_test=(("ev9", "admitted", "the task budget is used up", True),)),
    # A running self-test whose next attempt waits for a free task-run slot (hosts/quality_scan.SLOT_WAIT)
    "a self-test waiting for a free test slot": dict(
        report=phases(**BUILT)["report"], committed=(1, "a" * 64),
        self_test=(("ev9", "waiting", "waiting for a free test slot", False),)),
    "raised answers and open needs": dict(report=phases(**BUILT)["report"], committed=(1, "a" * 64), raised=2,
                                          open_needs=("S3", "S4")),
    "an autopilot window and an improvement task": dict(
        report=phases(gates_eligible=False, **TESTED)["report"], committed=(2, "b" * 64),
        evaluation=finished(PASSED, FAILED, go_live=gate("overall")), improvement=("imp-1", 1, 3),
        autopilot="Autopilot window: open; rounds used 1 of 3. You get a turn by yourself when a self-test of this build ends.",
        safety_probes="strict"),   # Only a deployment that withholds the client's own probe-like cases says so
    "rebuilt: the set of an earlier build, its result, the build choices": dict(
        report=phases(**BUILT)["report"], committed=(3, "c" * 64),
        earlier={"evaluation_id": "e" * 32, "passed": 7, "of": 9},
        published={"set": ("v" * 12, "a" * 64, 2, 3), "fixture": ("w" * 12, "b" * 64, 3, 3)},
        profile={"profile": "assist", "revision": 0}, audience={"audience": "customer", "revision": 1}),
    # The page list waits on the client's screen (the host's page-choice read: no selection since the newest ticks)
    "a page list open on the client's screen": dict(report=evaluate(PhaseFacts(purpose=P1)), open_pages=("cafe.example", 18, 52)),
    "a page list open with nothing ticked": dict(report=evaluate(PhaseFacts(purpose=P1)), open_pages=("cafe.example", 0, 52)),
}
NOUNS = {"p12": "self-test", "p13": "self-test", "p13l": "self-test", "p14": "exam"}


@pytest.mark.parametrize("pack", sorted(NOUNS))
@pytest.mark.parametrize("name", sorted(STATES))
def test_the_facts_block_holds_no_advice_in_any_pack(pack, name):
    state = dict(STATES[name])
    if pack == "p14":   # the lean pack offers no build-choice tools and no safety-probe switch (hosts/brain.py); it states
        state = {key: value for key, value in state.items()      # the autopilot window, which the wake's text reads
                 if key not in ("safety_probes", "profile", "audience")}
    text = render_facts_block(state.pop("report"), noun=NOUNS[pack], **state)
    advice = [line for line in text.splitlines() if ADVICE.search(line)]
    assert not advice, (pack, name, advice)


def test_each_fact_is_true_to_the_host_state_it_is_built_from():
    text = render_facts_block(**{**STATES["finished, a case failed, the gate acceptable"], "noun": "self-test"})
    lines = text.splitlines()
    assert "Committed build: v2 (spec sha256 bbbbbbbbbbbbbbbb)." in lines, lines
    [last] = [line for line in lines if line.startswith("Last self-test: ")]
    assert last.startswith("Last self-test: evaluation ev1, completed; passed 1, failed 1, undecided 0, no result 0 of 2 cases."), last
    assert '"the price": failed: wrong price' in last and "Test gates: not met (" in last, last
    assert "a report, Go live stays the client's choice" in last and "accept this risk" not in last, last   
    assert "Self-test spend for this build: $0.50 of $2.00." in lines, lines

    running = render_facts_block(**{**STATES["self-test running"], "noun": "self-test"}).splitlines()
    assert "Self-test: evaluation ev1 is running." in running, running
    assert "Last self-test of the committed build: none." in render_facts_block(
        **{**STATES["built, no self-test"], "noun": "self-test"}).splitlines()
    stopped = render_facts_block(**{**STATES["a self-test the host could not start"], "noun": "self-test"}).splitlines()
    assert "Self-test not started: the task budget is used up; the host stopped retrying it." in stopped, stopped

    extra = render_facts_block(**{**STATES["an autopilot window and an improvement task"], "noun": "self-test"}).splitlines()
    assert "Improvement task: imp-1; rounds used 1 of 3." in extra, extra
    assert STATES["an autopilot window and an improvement task"]["autopilot"] in extra, extra
    assert ("Safety cases of the client's own set that read like an attack: withheld on this server, not sent to the model."
            in extra), extra
    assert not [line for line in render_facts_block(**{**STATES["an autopilot window and an improvement task"], "noun": "self-test",
                                                         "safety_probes": "tasks"}).splitlines() if "Safety cases" in line], \
        "the default costs no word"

    rebuilt = render_facts_block(**{**STATES["rebuilt: the set of an earlier build, its result, the build choices"],
                                    "noun": "self-test"}).splitlines()
    assert "Not the current build's result; earlier build: 7 of 9 passed (evaluation eeeeeeee)." in rebuilt, rebuilt
    assert (f"Self-test set: version {'v' * 12} (sha256 {'a' * 64}) published for build v2; the committed build is v3; test world: "
            f"version {'w' * 12} (sha256 {'b' * 64}) published for build v3.") in rebuilt, rebuilt
    assert ("Build choices: profile assist (the default, not chosen by the client); audience customer (chosen by the client, "
            "revision 1).") in rebuilt, rebuilt
    assert "Go live on this server: not available yet (agents are not served here)." in render_facts_block(
        **{**STATES["gate met, not live"], "noun": "self-test"}).splitlines()
    assert "Purpose: awaiting the client's confirmation." in render_facts_block(
        **STATES["purpose described, not confirmed"]).splitlines()


def test_the_lean_pack_keeps_its_own_words():
    """p14's block is byte for byte what made it: the default noun is its "exam"."""
    state = STATES["finished, a case failed, the gate acceptable"]
    assert render_facts_block(**state) == render_facts_block(**state, noun="exam")
    assert "Last exam: evaluation ev1, completed;" in render_facts_block(**state)


def test_the_open_page_list_is_one_fact_line_only_while_it_waits():
    """The designer cannot see the client's screen, which is how "reload the page and look for
    the card" happened. While the page list waits for the client's click, the block says so in one line: what is open and its state,
    no step. The host passes `open_pages` only then; without it the block has no such line."""
    lines = render_facts_block(**STATES["a page list open on the client's screen"]).splitlines()
    assert ('Open on the client\'s screen: the page list for cafe.example, 18 of 52 pages ticked, its button "Read 18 pages" not '
            'pressed yet.') in lines, lines
    one = render_facts_block(report=evaluate(PhaseFacts(purpose=P1)), open_pages=("cafe.example", 1, 1)).splitlines()
    assert 'Open on the client\'s screen: the page list for cafe.example, 1 of 1 page ticked, its button "Read 1 page" not pressed yet.' \
        in one, one
    none = render_facts_block(**STATES["a page list open with nothing ticked"]).splitlines()
    assert "Open on the client's screen: the page list for cafe.example, none of its 52 pages ticked yet." in none, none
    assert not [line for line in render_facts_block(report=evaluate(PhaseFacts(purpose=P1))).splitlines() if "client's screen" in line]
