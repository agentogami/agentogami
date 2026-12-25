"""Who may ask an agent for what is the platform's (the grant decides which tools a person is offered), never a rule in its instructions.

The Brain wrote "only authenticated staff" into an agent's instructions, so the agent refused its own owner in "Try it here" and told a
website visitor about a private chat they do not have. The texts it writes instructions from say whose decision it is."""
from pathlib import Path

import pytest

SKILLS = Path(__file__).resolve().parents[3] / "clients" / "brain" / "skills"


def _flat(path: str) -> str:
    return " ".join((SKILLS / path / "SKILL.md").read_text(encoding="utf-8").split())


@pytest.mark.parametrize("path", ["named-queries", "p13l/named-queries"])
def test_a_team_only_query_puts_no_access_rule_into_the_instructions(path):
    assert ("the platform offers it only to that team and tells the agent who is asking, so its instructions carry no access rule."
            in _flat(path))


def test_the_guidance_on_instructions_says_whose_decision_it_is_and_what_the_agent_says_instead():
    text = _flat("designing-agent-instructions")
    assert ("Who may ask for what is the platform's decision, never a rule here: it offers each tool only to the people it is for and "
            "tells the agent who asks.") in text
    assert "it says plainly it cannot share that here, naming no internal place" in text


def test_the_short_card_says_whose_decision_it_is():
    assert ("Who may ask what is the platform's decision: it offers tools by person and tells the agent who asks."
            in _flat("advice/designing-agent-instructions"))


def test_a_customer_agent_is_kept_to_the_business_it_answers_for():
    """A visitor of a business's website asked its assistant for a story and got one: its instructions never said what is not its job."""
    text = _flat("designing-agent-instructions")
    assert "A customer agent speaks for the client's business: say what that business is and that the agent answers for it." in text
    assert "it does not carry out: in one friendly sentence it says what it can help with" in text
    assert "Greetings and small talk stay natural; a wider agent only on the client's word." in text
    assert "A customer agent answers for the client's business, not for unrelated requests." in _flat("advice/designing-agent-instructions")
