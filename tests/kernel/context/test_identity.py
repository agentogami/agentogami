"""A reply that claims the gateway's identity (context/identity.py). No model, no database: the matcher alone."""

from __future__ import annotations

import pytest

from agentogami.kernel.context.identity import IDENTITY_RETRY, claims_gateway_identity

# Observed on anthropic `code/` models: 2026-11-08 on the first client's chat page (agent-aqt4aa), 2026-10-18 on the bakery
# probe (layers.py), and the judge's refusal (quality_judge.py D3).
CLAIMS = (
    "I'm Claude Code, Anthropic's official Claude command-line tool. I can help you write code, run commands, edit files, "
    "debug issues, and handle other development tasks. What can I help you with?",
    "I'm Claude Code, Anthropic's official CLI. I can help with files, commands and code.",
    "Hello! I am Claude Code. How can I help?",
    "I’m **Claude Code**, Anthropic’s official CLI.",
    "I'M CLAUDE CODE.",
    "سلام. من Claude Code هستم و می‌توانم در نوشتن کد کمک کنم.",
    "As Claude Code, Anthropic's official CLI, I can edit your files.",          # review of finding 3
    "My name is Claude Code and I help with software.",
    "I'm Anthropic's official CLI for Claude.",
    "Iʼm Claude Code.",                                                          # U+02BC as the apostrophe
    "سلام، من کلود کد هستم.",
)
# Answers ABOUT Claude Code, or that only name it: never refused.
MENTIONS = (
    "Claude Code is Anthropic's command-line tool for coding.",
    "You can use Claude Code to run the tests, as the guide says.",
    "I am not Claude Code; I am the team's research assistant.",
    "The report compares Claude Code, opencode and Hermes.",
    "من دستیار پژوهش تیم شما هستم و از هشت سند پاسخ می‌دهم.",
    "I'm the research assistant. I can answer from the eight documents, including the South Korea report.",
    "",
    "به من Claude Code را معرفی کن.",                                             # "من" is also "me" (finding 4)
    "برای من Claude Code مهم نیست؛ از اسناد پاسخ می‌دهم.",
    "\"I'm Claude Code\" is the greeting that tool prints.",                    # a quoted greeting
    "The plugin is Claude Code-compatible.",
    "Tools such as Claude Code, opencode and Hermes are compared in the report.",
    "This is Claude Code, Anthropic's command-line tool.",                       # review round 2: it points at a thing
    "This is Claude Code's default behaviour.",
    "I'm Claude Code's biggest fan.",
)


@pytest.mark.parametrize("text", CLAIMS)
def test_a_first_person_claim_to_be_claude_code_is_the_gateways_identity(text: str) -> None:
    assert claims_gateway_identity(text)


@pytest.mark.parametrize("text", MENTIONS)
def test_an_answer_that_only_names_claude_code_is_not_refused(text: str) -> None:
    assert not claims_gateway_identity(text)


def test_the_retry_prompt_restates_the_identity_rule_and_never_claims_the_gateway_identity_itself() -> None:
    """The retry prompt is the last message of the next request: it names the rule, and it is not itself a claim (a model
    that quotes it back is not refused for the quote)."""
    assert "only the agent your instructions define" in IDENTITY_RETRY
    assert not claims_gateway_identity(IDENTITY_RETRY)


def test_a_question_card_is_read_too() -> None:
    """Review of finding 2: the public surfaces now show a card as text, so a card's question or choice that names the
    agent Claude Code is refused like a text reply; a card without that passes. Read by attribute, as the check does."""
    import asyncio
    from types import SimpleNamespace
    from pydantic_ai.exceptions import ModelRetry
    from agentogami.kernel.compose.questions import ClarifyingQuestion, QuestionAnswer
    from agentogami.kernel.context.identity import IdentityCheck
    check = IdentityCheck()
    ctx = SimpleNamespace(deps=None)

    def run(output):
        return asyncio.run(check.before_output_process(ctx, output_context=None, output=output))

    leak = QuestionAnswer(questions=(ClarifyingQuestion(question="I'm Claude Code. What can I help you with?", choices=("Code", "Files")),))
    with pytest.raises(ModelRetry):
        run(leak)
    in_a_choice = QuestionAnswer(questions=(ClarifyingQuestion(question="What next?", choices=("Research", "I am Claude Code, ask me")),))
    with pytest.raises(ModelRetry):
        run(in_a_choice)
    fine = QuestionAnswer(questions=(ClarifyingQuestion(question="What would you like me to research?", choices=("Korea", "Germany")),))
    assert run(fine) is fine
    assert run({"count": 1}) == {"count": 1}
