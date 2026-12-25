"""What the Brain's guidance says is the platform's and never a rule in an agent's instructions.

Who may ask an agent for what is the platform's (the grant decides which tools a person is offered), never a rule in its instructions.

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
    assert ("Who may ask what, and what waits for approval, the platform decides: it offers tools by person and tells the agent who asks."
            in _flat("advice/designing-agent-instructions"))


def test_a_customer_agent_is_kept_to_the_business_it_answers_for():
    """A visitor of a business's website asked its assistant for a story and got one: its instructions never said what is not its job."""
    text = _flat("designing-agent-instructions")
    assert "A customer agent speaks for the client's business: say what that business is and that the agent answers for it." in text
    assert "it does not carry out: in one friendly sentence it says what it can help with" in text
    assert "Greetings and small talk stay natural; a wider agent only on the client's word." in text
    assert "A customer agent answers for the client's business, not unrelated requests." in _flat("advice/designing-agent-instructions")


def test_an_approval_is_the_platforms_and_no_instruction_collects_one():
    """The instructions said a change waits for the owner's yes, so the agent answered "pending approval" and called nothing: no card came."""
    text = _flat("designing-agent-instructions")
    assert "what needs approval" not in text and "I have asked staff to approve" not in text
    assert ("Asked for one, the agent calls the tool; whether that needs somebody's approval is the platform's to decide and ask for, "
            "and the result says what happened. Never have the agent collect, wait for or judge an approval") in text
    assert "what waits for approval" not in _flat("writing-agent-skills")


@pytest.mark.parametrize("path", ["named-queries", "p13l/named-queries"])
def test_a_fixed_querys_columns_say_what_their_values_mean(path):
    """A yes/no returned as the number 1 was read to visitors as a quantity of one."""
    assert ("Name each returned column for what its value means, a quantity with its unit; a yes/no comes back as true or false (as words on "
            "MySQL), never 0 or 1.") in _flat(path)
