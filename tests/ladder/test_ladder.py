"""05.39 the ladder gate: one scripted design session per rung, then the delivery chain on what it designed.

Per rung, in order: designed through the conversation (typed operations, the 04.98 self-test with the safety pack, the spec
review card, the client's approval and the Deliver click); `agentogami check --json` clean; `agentogami test` green; exported
(05.44); packaged (05.52); booted with Docker Compose under this run's own project name on 127.0.0.1; one smoke chat
through the OpenAI-compatible API (05.53) answering exactly the rung's expected answer.

Only model transports are scripted. A step that fails is red unless it matches an open product defect listed in
`ladder_report.KNOWN_DEFECTS` (and never export, package, boot or smoke); a listed defect whose step now passes is red too, so
the list cannot go stale. `AGENTOGAMI_LADDER_STRICT=1` makes every defect red. The live-model variant is the owner's e2e run and
is never part of this file.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401  (fixture)

import ladder_design
import ladder_report
import ladder_steps
from agentogami.testing.db import run_async
from rungs import RUNG1, RUNG2, RUNG3, RUNG4, Rung

pytestmark = [pytest.mark.ladder, pytest.mark.postgres]
RUNGS = (RUNG1, RUNG2, RUNG3)


@pytest.fixture(scope='session')
def assets(tmp_path_factory):
    """The release wheel of this checkout and the built chat page: built once, used by every rung."""
    folder = tmp_path_factory.mktemp('ladder-assets')
    return ladder_steps.build_wheel(folder), ladder_steps.build_ui()


def report_dir() -> Path:
    return Path(os.environ.get('LADDER_REPORT_DIR') or os.environ.get('RUNNER_TEMP') or '/tmp') / 'ladder'


def run_rung(rung: Rung, brain_api_db, brain_client, tmp_path, monkeypatch, assets, through: str = 'smoke') -> ladder_report.Run:
    run = ladder_report.Run(rung.number)
    failed: list[ladder_report.Result] = []        # the failures that stop a later step from starting

    def step(name: str, ok: bool, detail: str, causes: tuple[str, ...] = ()) -> bool:
        recorded = run.record(name, ok, detail, causes)
        if not ok:
            failed.append(recorded)
        return recorded.ok

    def not_run(name: str, because: ladder_report.Result) -> None:
        run.record(name, False, f'not run: {because.step} failed', blocked_by=because)

    # 1. designed through the conversation
    outcome = None
    try:
        outcome = run_async(ladder_design.Session(rung, brain_api_db, brain_client, tmp_path).run())
    except ladder_design.DesignStopped as stopped:
        step('design', False, 'the design session stopped: ' + '; '.join(stopped.causes), stopped.causes)
        run.notes.update(stopped.notes)
    except Exception as error:      # a broken design session is a red row with its reason, not a hidden traceback
        step('design', False, f'{type(error).__name__}: {str(error)[:500]}')
    if outcome is not None:
        report, card = outcome.report, outcome.card
        step('design', bool(outcome.notes.get('draft_spec_hash')) and bool(card.get('spec')),
             f"typed draft {outcome.notes.get('draft_spec_hash', '')[:12]} built as {outcome.spec_hash[:12]}; "
             f"evidence rows {len(outcome.notes.get('evidence', []))}")
        client_cases = [c for c in report['cases'] if c['source'] != 'safety']
        passed = [c for c in client_cases if c['result'] == 'passed']
        step('selftest', report['phase'] == 'completed' and len(passed) == len(client_cases) == len(rung.cases),
             f"04.98 {report['phase']}: {report['totals']}; approved cases passed {len(passed)}/{len(rung.cases)}; "
             f"safety pack {[c['result'] for c in report['cases'] if c['source'] == 'safety']}")
        delivered = bool(card.get('deliver', {}).get('clicked'))
        unmet = tuple(c['name'] for c in report['cases'] if c['result'] != 'passed') or tuple(card.get('blockers') or ['not delivered'])
        step('deliver', delivered, 'the client approved the exact spec and clicked Deliver' if delivered else
             f"not delivered: gates {card.get('gates', {}).get('gates')}; cases not passed {list(unmet)}", unmet)
        if 'improve' in rung.attempts:
            # A candidate never changes knowledge (instructions and model role only) and a missing page is a
            # brain/client proposal: the critic's finding becomes "ingest this page into the agent's index" once the client
            # approves it. The first half is checked on the real tool; the second needs a brain tool that does not exist yet.
            answer = outcome.notes.get('improve_result') or ''
            run.notes['improve_result'] = answer
            names = outcome.notes.get('brain_tools') or []
            causes = []
            if not (answer.startswith('run completed') and re.search(r'union_tag_invalid|does not match', answer)):
                causes.append('improve: edit_candidate did not refuse a knowledge operation (candidates edit '
                              'instructions and model role only)')
            if not [name for name in names if re.search(r'critic|improve|ingest_proposal', name)]:
                causes.append('improve: the brain has no tool that runs the critic or turns its knowledge_gap proposal into '
                              'a page-ingest proposal for the client to approve')
            step('improve', not causes, 'the critic finding reaches the client as an ingest proposal; candidates refuse knowledge'
                 if not causes else '; '.join(causes), tuple(causes))
        run.notes['card_blockers'] = card.get('blockers')
        run.notes['report'] = report
    if through == 'deliver':
        return run
    if outcome is None or outcome.export is None:
        if outcome is not None:
            step('export', False, f"export refused (HTTP {outcome.notes.get('export_status')}): {outcome.notes.get('export_refusal')}")
        because = failed[0] if failed else run.results[0]
        for name in (*(['export'] if outcome is None else []), 'check', 'test', 'package', 'boot', 'smoke'):
            not_run(name, because)
        run.notes['leftover_containers'] = ''
        return run

    # 2-3. on the exported project, as an operator would configure it
    project = ladder_design.unpack(outcome.export, tmp_path / 'project')
    step('export', (project / 'agent.yaml').is_file() and (project / 'export-report.json').is_file(),
         f'05.44 project of {len(outcome.export)} bytes unpacked')
    ladder_steps.configure_like_an_operator(project)
    step('check', *ladder_steps.check_json(project))
    step('test', *ladder_steps.agentogami_test(project))

    # 5-7. package, boot with Compose, smoke through the API
    seen: dict = {}
    stack = ladder_steps.Stack(rung, tmp_path / 'stack')
    before = (lambda: ladder_steps.load_knowledge(stack)) if rung.pages else None
    wheel, ui = assets
    try:
        packaged, result = ladder_steps.package_and_boot(project, wheel, ui, stack, ladder_steps.make_smoke(rung, seen, before), monkeypatch)
        step('package', (packaged.out / 'Dockerfile').is_file() and (packaged.out / 'compose.yaml').is_file(),
             f'05.52 package {packaged.image}')
        if result.ok:
            receipt = result.receipt
            step('boot', receipt['steps']['booted'] and receipt['health']['status'] == 'healthy',
                 f"project {stack.name} healthy, image {receipt['image']['digest'][:19]}, ui 127.0.0.1:{stack.port}")
            step('smoke', receipt['steps']['smoke_passed'], result.reason)
        else:
            booted = result.reason.startswith('smoke chat failed')
            step('boot', booted, 'stack healthy' if booted else result.reason)
            step('smoke', False, result.reason)
    except Exception as error:
        step('package', False, f'{type(error).__name__}: {str(error)[:400]}')
        for name in ('boot', 'smoke'):
            not_run(name, failed[-1])
    finally:
        stack.teardown()
    run.notes['smoke'] = seen
    run.notes['leftover_containers'] = stack.leftovers()
    return run


NAMES = {1: 'faq', 2: 'knowledge', 3: 'support', 4: 'self'}   # T05.39a-d: test_ladder_rung[faq|knowledge|support|self]


@pytest.mark.parametrize('rung', RUNGS, ids=[NAMES[r.number] for r in RUNGS])
def test_ladder_rung(rung, ladder_on, brain_api_db, brain_client, tmp_path, monkeypatch, assets):
    run = run_rung(rung, brain_api_db, brain_client, tmp_path, monkeypatch, assets)
    ladder_report.write_report(run, report_dir())
    print('\n' + run.table())
    assert not run.unexpected(), 'the rung has failing steps:\n' + run.table()
    assert not run.fixed_defects(), 'a known defect is fixed; remove it from KNOWN_DEFECTS: ' + \
        ', '.join(d.id for d in run.fixed_defects())
    assert not run.notes['leftover_containers'], 'the rung left containers behind: ' + run.notes['leftover_containers']




@pytest.mark.ladder
def test_plant_a_booted_stack_that_answers_wrong_fails_the_smoke_step(ladder_on, tmp_path, monkeypatch, assets):
    """The plant of the whole chain: a real project, a real Compose boot, and a gateway that answers the smoke question
    with the wrong words. `agentogami package --up` must refuse its receipt and the rung's smoke row must be red, not waived."""
    from agentogami.hosts.cli import main
    project = tmp_path / 'plant-agent'
    assert main(['new', 'plant-agent', '--dir', str(project)]) == 0
    ladder_steps.configure_like_an_operator(project)
    question = 'What is the capital of France?'
    rung = Rung(number=9, name='planted wrong answer', client='plant-agent', audience='customer', needs='', purpose='',
                instructions='', ops=(), cases=(), rules=({'if': {'user_has': question}, 'say': 'Rome.'},),
                smoke_question=question, smoke_answer='Paris.')
    stack = ladder_steps.Stack(rung, tmp_path / 'stack')
    seen: dict = {}
    try:
        packaged, result = ladder_steps.package_and_boot(project, *assets, stack, ladder_steps.make_smoke(rung, seen), monkeypatch)
    finally:
        stack.teardown()
    assert not result.ok and result.receipt is None and not (packaged.out / 'receipt.json').exists()
    assert "answered 'Rome.', expected 'Paris.'" in result.reason and seen['answer'] == 'Rome.'
    run = ladder_report.Run(9)
    run.record('smoke', False, result.reason)
    assert run.unexpected() and not run.waived()
    assert not stack.leftovers()


# ---- the plants of T05.39: a failing check stops the rung ---------------------------------------------------------------


def test_plant_an_unknown_card_stops_the_rung_at_design(ladder_on, brain_api_db, brain_client, tmp_path, monkeypatch, assets):
    """An operation naming a capability the catalog does not have is refused by the real compose.validate: no draft, no rung."""
    bad = {'op': 'add_capability', 'capability': 'telepathy', 'config': {},
           'evidence': {'kind': 'client_words', 'text': 'keep asking the same questions'}}
    rung = Rung(**{**RUNG1.__dict__, 'ops': (*RUNG1.ops, bad)})
    run = run_rung(rung, brain_api_db, brain_client, tmp_path, monkeypatch, assets, through='deliver')
    [design] = [r for r in run.results if r.step == 'design']
    assert not design.ok and design.defect is None and 'refused' in design.detail
    assert run.unexpected() and not any(r.step == 'selftest' for r in run.results)


def test_plant_a_failing_eval_stops_the_rung_at_selftest(ladder_on, brain_api_db, brain_client, tmp_path, monkeypatch, assets):
    """The delivered agent answers one approved question wrongly: 04.98 reports it failed and the rung is red, whatever
    the defect list says (a failing client case is nobody's known defect)."""
    wrong = tuple({'if': {'user_has': RUNG1.cases[0]['input']}, 'say': 'We open at noon.'} if n == 0 else rule
                  for n, rule in enumerate(RUNG1.rules))
    rung = Rung(**{**RUNG1.__dict__, 'rules': wrong})
    run = run_rung(rung, brain_api_db, brain_client, tmp_path, monkeypatch, assets, through='deliver')
    [selftest] = [r for r in run.results if r.step == 'selftest']
    assert not selftest.ok and selftest.defect is None and 'passed 2/3' in selftest.detail
    assert selftest in run.unexpected()


def test_plant_a_container_that_fails_its_health_check_fails_the_boot_row(ladder_on, tmp_path, monkeypatch, assets):
    """`up` reads the app's health back; an unhealthy container writes no receipt and the boot row is red (a fake Docker
    CLI answers, so nothing is started; the real boot is the rungs')."""
    from test_package import FakeDocker
    from agentogami.hosts.cli import main
    project = tmp_path / 'sick-agent'
    assert main(['new', 'sick-agent', '--dir', str(project)]) == 0
    ladder_steps.configure_like_an_operator(project)
    rung = Rung(number=9, name='planted unhealthy container', client='sick-agent', audience='customer', needs='', purpose='',
                instructions='', ops=(), cases=(), rules=(), smoke_question='Hello?', smoke_answer='Hi.')
    stack = ladder_steps.Stack(rung, tmp_path / 'stack')
    sick = FakeDocker(health='unhealthy')
    stack.docker = lambda args, *, timeout=900: sick(args, timeout=timeout)
    packaged, result = ladder_steps.package_and_boot(project, *assets, stack, ladder_steps.make_smoke(rung, {}), monkeypatch)
    assert not result.ok and 'health' in result.reason and not (packaged.out / 'receipt.json').exists()
    run = ladder_report.Run(9)
    run.record('boot', False, result.reason)
    assert run.unexpected()
