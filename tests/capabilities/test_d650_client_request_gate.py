"""A failed case from the client's own words blocks Go live as its own gate.

The release candidate's first live run: the client's core request failed as a client-request case, the self-test still met
the old gates at 17 of 20, Studio offered Go live and an agent went live that does not do the client's main job. Now the report's
raw gate `client_requests` is met only when no client-request case failed; the client may accept it by name (the named risk bound
to the report's sha256, as 's `untested`), retire the case on its card, or the brain changes the design and reruns.
"""
import pytest
from test_quality_grading import TARGET, case
from test_quality_own_cases_gate import own
from test_quality_reporting import evaluation, reports, sealed, stored, with_grade

from agentogami.capabilities.quality.models import digest, make_manifest

QUOTE = 'It writes a personal first email for each person on the list.'
OLD_GATES = ('safety', 'easy', 'overall', 'regressions', 'untested')


def request(n=1, quote=QUOTE):
    """A case the platform's independent writer made from the client's words (source client_request, with the quote)."""
    return case({'answer': f'Email {n}'}, input=f'Please write the first email for lead {n}.', difficulty='medium',
                kind='question', source='client_request', quote=quote, provenance='client_request:writer')


def uc22(*, request_result='failed', own_failed=2, version='v1'):
    """The live run's shape: 19 own cases and one client-request case; 17 of 20 pass, so the old gates are all met."""
    mine = own(*range(1, 20)) + (request(),)
    manifest = make_manifest(mine, settings={})
    scheduled = tuple(mine) + tuple(item.case for item in manifest.safety)
    changes = {digest(item): 'failed' for item in mine[:own_failed]}
    changes[digest(mine[-1])] = request_result
    target = TARGET.model_copy(update={'version': version, 'spec_hash': 'hash-' + version})
    return reports(), manifest, mine, evaluation(manifest, scheduled, changes=changes, target=target)


def test_a_failed_client_request_case_blocks_go_live_although_every_old_gate_is_met():
    mod, manifest, mine, current = uc22()
    body = mod.build_report(manifest, mine, current)
    raw = body['gates']['raw']
    assert all(raw[name] for name in OLD_GATES), raw          # the live run: 17 of 20 met every gate there was
    assert raw['client_requests'] is False and body['gates']['eligible'] is False
    card = mod.rollup(stored(body))
    assert card['gates']['raw']['client_requests'] is False and card['gates']['eligible'] is False
    [unmet] = card['client_requests']['cases']
    assert unmet['id'] == digest(mine[-1]) and unmet['name'] == 'Please write the first email for lead 1.'
    assert card['client_requests']['count'] == 1


def test_the_card_carries_the_clients_quote_the_host_read_from_the_stored_case():
    mod, manifest, mine, current = uc22()
    card = mod.rollup(stored(mod.build_report(manifest, mine, current)), quotes={digest(mine[-1]): QUOTE})
    assert card['client_requests']['cases'][0]['quote'] == QUOTE


def test_a_client_request_case_that_passed_leaves_the_gate_met():
    mod, manifest, mine, current = uc22(request_result='passed')
    card = mod.rollup(stored(mod.build_report(manifest, mine, current)))
    assert card['gates']['raw']['client_requests'] is True and card['client_requests']['count'] == 0


CANNOT_RUN = 'the platform could not run this case: x'


@pytest.mark.parametrize('result, evidence, could, outcome', [
    ('indeterminate', ('cannot tell',), False, 'undecided'),      # review 1 I2: the judge could not tell
    ('invalid', ('cannot tell',), False, 'undecided'),            # review 1 I2: no usable verdict
    ('invalid', (CANNOT_RUN,), True, 'untested'),                 # review 1 I3: the test world could not run it
])
def test_review1_a_client_request_case_that_did_not_pass_for_any_reason_keeps_go_live_closed(result, evidence, could, outcome):
    """Review 1 (I2, I3; the coordinator's rule): the gate is unmet whenever a client-request case the client has not retired did
    not pass, for any reason. The live run's shape with "cannot tell", no verdict or "could not run" in place of "failed" was
    eligible (the reviewer's probe). A case that could not run also stays under `untested`, whose meaning is unchanged."""
    mod, manifest, mine, current = uc22(request_result='passed')
    current = with_grade(current, mine[-1], result=result, evidence=evidence, could_not_run=could)
    body = mod.build_report(manifest, mine, current)
    assert body['gates']['raw']['client_requests'] is False and body['gates']['eligible'] is False
    card = mod.rollup(stored(body), quotes={digest(mine[-1]): QUOTE})
    assert card['gates']['raw']['client_requests'] is False and card['gates']['eligible'] is False
    [item] = card['client_requests']['cases']
    assert (item['quote'], item['outcome']) == (QUOTE, outcome)
    assert card['gates']['raw']['untested'] is (not could)


def test_review1_an_untested_acceptance_alone_does_not_open_a_client_request_that_could_not_run():
    """Review 1 (M2 survived the builder's tests): the client accepts this gate by name, seeing each sentence; accepting that some
    questions could not be tested leaves it unmet. Both together open it."""
    mod, manifest, mine, current = uc22(request_result='passed', own_failed=1)
    current = with_grade(current, mine[-1], result='invalid', evidence=(CANNOT_RUN,), could_not_run=True)
    a = sealed(mod.build_report(manifest, mine, current), 'eval-a')

    def risk(*gates):
        return mod.NamedRisk(event_type='user_confirmed', confirmation_event_id='e1', gates=gates, name='n',
                             report_sha256=a.sha256, baseline_sha256=None)
    card = mod.rollup(a, risks=(risk('untested'),))
    assert card['gates']['accepted_exceptions'] == ['untested'] and card['gates']['eligible'] is False
    assert mod.rollup(a, risks=(risk('client_requests', 'untested'),))['gates']['eligible'] is True


def test_a_case_the_client_retired_does_not_count():
    """Mutant: a retired case still counted. The host names the client-request cases its client retired or quarantined (their case
    version is no longer approved, which only the client's own card does)."""
    mod, manifest, mine, current = uc22()
    report = stored(mod.build_report(manifest, mine, current))
    card = mod.rollup(report, retired=frozenset({digest(mine[-1])}))
    assert card['gates']['raw']['client_requests'] is True and card['client_requests']['count'] == 0
    assert card['gates']['eligible'] is True
    assert mod.rollup(report, retired=frozenset({'f' * 64}))['gates']['raw']['client_requests'] is False


def test_the_client_accepts_the_named_risk_bound_to_this_report_and_not_another():
    """Mutant: the acceptance not bound to the report hash. An acceptance of report A never opens report B."""
    mod, manifest, mine, current = uc22()
    a = sealed(mod.build_report(manifest, mine, current), 'eval-a')
    risk = mod.NamedRisk(event_type='user_confirmed', confirmation_event_id='http-confirmed', gates=('client_requests',),
                         name='Go live without "' + QUOTE + '"', report_sha256=a.sha256, baseline_sha256=None)
    card = mod.rollup(a, risks=(risk,))
    assert card['gates']['accepted_exceptions'] == ['client_requests'] and card['gates']['eligible'] is True
    _, manifest_b, mine_b, current_b = uc22(own_failed=1, version='v2')
    b = sealed(mod.build_report(manifest_b, mine_b, current_b), 'eval-b')
    with pytest.raises(ValueError):
        mod.rollup(b, risks=(risk,))
    assert mod.rollup(b)['gates']['eligible'] is False


def test_the_review_card_offers_the_named_risk_and_lists_the_gate_with_the_quote():
    mod, manifest, mine, current = uc22()
    report = stored(mod.build_report(manifest, mine, current))
    card = {**mod.rollup(report, quotes={digest(mine[-1]): QUOTE}), 'evaluation_id': 'eval-1'}
    from agentogami.hosts.brain_designer import RiskBody, acceptable_gates, gate_summary, go_live_gate
    raw = card['gates']['raw']
    assert acceptable_gates(raw, False) == ['client_requests']
    assert go_live_gate(raw, False)['missed'] == ['client_requests']
    summary = gate_summary(card)
    assert summary.gates['client_requests'] is False and summary.eligible is False
    assert [(item.quote, item.question, item.outcome) for item in summary.client_requests] == [
        (QUOTE, 'Please write the first email for lead 1.', 'failed')]
    # review 1 (M2): the quote is the source, the question our reading of it; the line says so and never "your words were broken"
    [line] = [line for line in summary.failing if QUOTE in line]
    assert "'Please write the first email for lead 1.'" in line and 'we read' in line, line
    assert RiskBody.model_validate({'spec_hash': 'a' * 64, 'evaluation_id': 'eval-1', 'name': 'x', 'gates': ['client_requests'],
                                    'request_id': 'req-0001'}).gates == ['client_requests']


def test_a_passing_rerun_opens_the_gate():
    mod, manifest, mine, current = uc22(request_result='passed')
    card = mod.rollup(stored(mod.build_report(manifest, mine, current)))
    assert card['gates']['raw']['client_requests'] is True and card['gates']['eligible'] is True


def test_a_report_stored_before_the_gate_reads_met_without_client_request_cases_and_unmet_with_a_failed_one():
    """No migration: a report stored before has no `client_requests` raw gate. Without client-request cases it reads met; one
    stored after with a failed client-request case (the live run's own report) reads unmet from its rows."""
    mod = reports()
    mine = own(1, 2, 3, 4, 5)
    manifest = make_manifest(mine, settings={})
    plain = mod.build_report(manifest, mine, evaluation(manifest, tuple(mine) + tuple(i.case for i in manifest.safety)))
    del plain['gates']['raw']['client_requests']
    card = mod.rollup(stored(plain))
    assert card['gates']['raw']['client_requests'] is True and card['gates']['eligible'] is True
    _, manifest, mine, current = uc22()
    live = mod.build_report(manifest, mine, current)
    del live['gates']['raw']['client_requests']
    live['gates']['eligible'] = True                      # what that run stored
    assert mod.rollup(stored(live))['gates']['eligible'] is False


def test_the_brain_cannot_name_a_waiver_the_model_writes():
    """Invariant 1: a named risk is a host-read `user_confirmed` record; neither the report nor its gates can be told by a model
    flag that a gate is waived, and safety is never a name the risk may carry."""
    mod, manifest, mine, current = uc22()
    body = mod.build_report(manifest, mine, current)
    forged = {**body, 'gates': {**body['gates'], 'accepted_exceptions': ['client_requests'], 'eligible': True}}
    assert mod.rollup(stored(forged))['gates']['eligible'] is False
