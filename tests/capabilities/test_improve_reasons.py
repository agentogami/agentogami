"""Live ra1 (2026-11-23): after a self-test the Quality tab said "The client asked to improve this agent." to a client who had
asked nothing, in English on the Persian page. The Improve decision's reasons say what is true now, never who asked, and Studio
shows each of them in the page's language."""
import json
import re
from pathlib import Path

from agentogami.capabilities.quality.triggers import NOTHING_GRADED, PART_GRADED, READY, STALE, UNTESTED, TriggerFacts, decide

ROOT = Path(__file__).resolve().parents[2]
SET = 'a' * 64


def _reasons():
    """Every reason `decide('improve', ...)` can give, from facts alone."""
    facts = [TriggerFacts(has_committed_build=False, current_set_sha256=SET, baseline_set_sha256=SET),
             TriggerFacts(has_committed_build=True, current_set_sha256=None, baseline_set_sha256=None),
             TriggerFacts(has_committed_build=True, current_set_sha256=SET, baseline_set_sha256=SET, improvement_running=True),
             TriggerFacts(has_committed_build=True, current_set_sha256=SET, baseline_set_sha256=None),
             TriggerFacts(has_committed_build=True, current_set_sha256=SET, baseline_set_sha256=None, tested_set_sha256=SET),
             TriggerFacts(has_committed_build=True, current_set_sha256=SET, baseline_set_sha256='b' * 64),
             TriggerFacts(has_committed_build=True, current_set_sha256=SET, baseline_set_sha256=SET, baseline_graded=False),
             TriggerFacts(has_committed_build=True, current_set_sha256=SET, baseline_set_sha256=SET)]
    return [decide('improve', item) for item in facts]


def test_the_improve_decision_never_says_the_client_asked():
    ready = _reasons()[-1]
    assert ready.action == 'start_improvement' and ready.reason == READY
    for decision in _reasons():
        assert 'asked' not in decision.reason and 'client' not in decision.reason.lower(), decision


def test_studio_shows_every_improve_reason_in_the_pages_language():
    panel = (ROOT / 'ui/src/components/ImprovementPanel.tsx').read_text(encoding='utf-8')
    mapped = dict(re.findall(r"\['([^']+)', '(quality\.improve\.reason\.\w+)'\]", panel))
    en = json.loads((ROOT / 'ui/src/i18n/messages/agent.en.json').read_text(encoding='utf-8'))
    fa = json.loads((ROOT / 'ui/src/i18n/messages/agent.fa.json').read_text(encoding='utf-8'))
    for decision in _reasons():
        key = mapped.get(decision.reason)
        assert key is not None, f'no Studio wording for the host reason {decision.reason!r}'
        assert en[key] == decision.reason
        assert fa[key] and fa[key] != en[key] and re.search('[؀-ۿ]', fa[key]), key


def test_a_self_test_that_graded_nothing_offers_no_improvement():
    """Final pass S1-X3: every answer of the latest self-test was left without a verdict (the checker's model account refused), and
    the panel still offered "Start improving" because the test had run on the current set. An improvement learns from graded
    answers: with none, nothing can start and the panel says there is nothing to improve from yet."""
    decision = decide('improve', TriggerFacts(has_committed_build=True, current_set_sha256=SET, baseline_set_sha256=SET,
                                              baseline_graded=False))
    assert (decision.action, decision.reason) == ('nothing', NOTHING_GRADED)


def test_a_self_test_that_left_a_question_ungraded_is_never_said_to_be_missing_or_on_other_questions():
    """Such a report is no baseline (`latest_evaluation` takes finished ones), so right after the self-test the page said "The baseline
    is not on the current approved set." and offered "Test my agent first"."""
    def improve(**facts):
        decision = decide('improve', TriggerFacts(has_committed_build=True, current_set_sha256=SET, **facts))
        return decision.action, decision.reason
    assert improve(baseline_set_sha256=None, tested_set_sha256=SET) == ('nothing', PART_GRADED)
    assert improve(baseline_set_sha256='b' * 64, tested_set_sha256=SET) == ('nothing', PART_GRADED), 'the newest test is on it'
    # and what the offer is for, each in its own words: never tested, or tested before the questions changed
    assert improve(baseline_set_sha256=None) == ('evaluate_baseline', UNTESTED)
    assert improve(baseline_set_sha256='b' * 64, tested_set_sha256='b' * 64) == ('evaluate_baseline', STALE)
    assert improve(baseline_set_sha256=None, tested_set_sha256='b' * 64) == ('evaluate_baseline', STALE)
    for reason in (PART_GRADED, UNTESTED, STALE):
        assert 'baseline' not in reason and 'approved set' not in reason, reason
