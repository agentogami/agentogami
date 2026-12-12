"""Live ra1 (2026-11-23): after a self-test the Quality tab said "The client asked to improve this agent." to a client who had
asked nothing, in English on the Persian page. The Improve decision's reasons say what is true now, never who asked, and Studio
shows each of them in the page's language."""
import json
import re
from pathlib import Path

from agentogami.capabilities.quality.triggers import NOTHING_GRADED, READY, TriggerFacts, decide

ROOT = Path(__file__).resolve().parents[2]
SET = 'a' * 64


def _reasons():
    """Every reason `decide('improve', ...)` can give, from facts alone."""
    facts = [TriggerFacts(has_committed_build=False, current_set_sha256=SET, baseline_set_sha256=SET),
             TriggerFacts(has_committed_build=True, current_set_sha256=None, baseline_set_sha256=None),
             TriggerFacts(has_committed_build=True, current_set_sha256=SET, baseline_set_sha256=SET, improvement_running=True),
             TriggerFacts(has_committed_build=True, current_set_sha256=SET, baseline_set_sha256=None),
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
