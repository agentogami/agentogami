"""05.15 / bounded data-only terminal questions (design 4.1, 7.1).

The SDK validates this answer as output, never as an executable tool. Choice
decoration and stable q<index> identities belong to the renderer; the persisted
answer retains the model's actual question and choice text.
"""
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints


def _persistable_text(value: str) -> str:
    """Accept only text that survives UTF-8/JSONB persistence unchanged."""
    if "\x00" in value:
        raise ValueError("question text cannot contain NUL")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("question text must be valid UTF-8") from None
    return value

# Adapted from hermes-agent@0a374d167 tools/clarify_tool.py:_normalize_questions
# (50-84), MAX_QUESTIONS/MAX_CHOICES/MAX_CHOICE_CHARS (9-14). Reject overflow or
# blank labels rather than silently hiding choices present in the stored answer.
QuestionText = Annotated[str, StringConstraints(strict=True, pattern=r"\S"), AfterValidator(_persistable_text)]
ChoiceText = Annotated[str, StringConstraints(strict=True, pattern=r"\S", max_length=8000), AfterValidator(_persistable_text)]


class ClarifyingQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    question: QuestionText
    choices: tuple[ChoiceText, ...] | None = Field(default=None, min_length=1, max_length=4)
    multi_select: bool = Field(default=False, strict=True)


class QuestionAnswer(BaseModel):
    """Ask only what the user alone can decide; put the recommended choice first.

    This completes the turn. The user's answer starts a new ordinary run.
    Omit choices for free text. Studio always offers Something else.
    """
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    questions: tuple[ClarifyingQuestion, ...] = Field(min_length=1, max_length=5)
