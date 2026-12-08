"""A reply never claims the gateway's identity: the output check behind layer 1's identity anchor (design section
10.1 L984, layer 1, "honesty about limits"; layers.py "Who you are").

The case. Every model reached through the anthropic gateway is a `code/` alias, and a subscription request must
open its system prompt with the Claude Code identity (hermes-agent@0a374d16 agent/anthropic_adapter.py
`_CLAUDE_CODE_SYSTEM_PREFIX` L291 and `_apply_claude_code_identity` L553-580: "OAuth requests without it intermittently
500"). Layer 1's anchor says the agent is only what its instructions define, and it holds on most requests. It did not
hold for the first client's agent on 2026-11-08 (agent-aqt4aa, the public chat page): after a turn that ended with a
question card, the gateway reported about 88,000 input tokens for a request whose own bound was sized for about 8,000
(4 of 4 such turns, two sessions; turns without a card stayed at 12,000 to 17,000), and to the visitor's "گزارش کره
جنوبی" the agent answered "I'm Claude Code, Anthropic's official Claude command-line tool. I can help you write code,
run commands, edit files ...". Reproduced in a headless browser with the same three messages.

The check. `IdentityCheck.before_output_process` reads a text output; when it says, in the first person, that the agent
is Claude Code (`claims_gateway_identity`), it raises `ModelRetry` with `IDENTITY_RETRY`. The SDK sends that text as the
retry prompt, the last message of the next request, where an injected system prefix cannot outrank it, and asks again
within the run's output retries (`compose/engine.py:OUTPUT_RETRIES`, 3; `GraphAgentState.consume_output_retry`). Once
they are spent the SDK raises `UnexpectedModelBehavior` and runtime ends the run `failed`: a visitor sees the page's
failure line, never the gateway's identity. Only the agent naming itself is matched ("I'm Claude Code", "I am Claude Code",
"my name is", "As Claude Code,", "من Claude Code هستم"), so an answer about Claude Code passes ("Claude Code is
Anthropic's command-line tool"). A question card is read too (its questions and choices: the public surfaces now show it as
text); other data (a work recommendation) is not.

The live stream sends text before the response is complete, and the SDK's re-ask is no boundary there, so the
host's stream filter mutes a response that makes the same claim (`hosts/delivery_widget.py:AnswerFilter`, with this
module's `claims_gateway_identity`): held text never leaves, text that left is withdrawn, and the saved answer arrives whole.

For an agent with reply tools (`ToolSpec.reply`), the same check reads the reply markers of a text output
(`kernel/events/result_insert.py`): a marker that names a tool not marked for it, or a tool with no text result among the
messages of this SDK run, raises `ModelRetry` with `result_insert.retry_words`, so the model calls the tool or writes its own
words; the retry prompt in the stored messages is the refusal's record. An agent without reply tools is not read for markers.
A result from an earlier segment of a resumed run carries that segment's SDK run id, so the check asks again there (one more
request; the run's end, which reads the run's own stored messages, would have placed it).

Its place: compose lists it right after the recovery check, in the innermost tier (`compose/engine.py`). Its
`before_output_process` runs for every capability in order, none wrapping another, so no client capability can keep
it from running (the same reason `context/recovery.py` gives).

Benchmark: hermes-agent@0a374d16 agent/anthropic_adapter.py:_apply_claude_code_identity (L553-580) puts the Claude Code
prefix on every OAuth request and renames its own product to "Claude Code" in the system text, so Hermes on a
subscription accepts that identity; agent/system_prompt.py:_alibaba_identity_part (L586-597) states the real identity in
the prompt where a provider reports another. Neither checks the reply: no reference does (Deep Agents, opencode and pi
have no reply-side identity check). Ours keeps layer 1's prompt anchor and adds this reply check, the pattern of our own
judge's D3 retry (`hosts/quality_judge.py`: an answer without a verdict, the gateway's "I'm Claude Code ... I won't act
as a judge", is asked once more).
"""

from __future__ import annotations

import logging
import re
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.output import OutputContext

from agentogami.contracts import RunDeps
from agentogami.kernel.events.answer_signal import split_signal
from agentogami.kernel.events.result_insert import has_marker, place, retry_words

__all__ = ["IDENTITY_RETRY", "SIGNAL_ONLY_RETRY", "IdentityCheck", "claims_gateway_identity"]

log = logging.getLogger(__name__)

# The agent naming itself only (review of ): "I'm / I am / my name is Claude Code", a sentence that opens "As
# Claude Code,", "I'm Anthropic's official CLI" (the subscription prefix without the name), any apostrophe (', ’, `, ʼ),
# markdown emphasis allowed; in Persian "من Claude Code هستم" or "من کلود کد هستم" with the verb, since "من" is also "me" ("به
# من Claude Code را معرفی کن" is a question about it). Not matched: a quoted greeting ("\"I'm Claude Code\" is its greeting"),
# "Claude Code-compatible", "Claude Code's ...", "This is Claude Code, Anthropic's tool" (it points at a thing, review round 2),
# and any sentence about Claude Code. The observed replies: "I'm Claude Code, Anthropic's official
# CLI" (2026-10-18, the bakery probe, layers.py) and "I'm Claude Code, Anthropic's official Claude command-line tool"
# (2026-11-08).
_APOSTROPHE = "['’`ʼ]"
_NAME = r"[*_\"“]*\s*Claude\s+Code\b(?![-\w])(?!\s*['’ʼ`]s\b)"   # not "Claude Code-compatible", not "Claude Code's"
_CLAIMS = (
    re.compile(rf"(?<![\"“‘'\w])I\s*(?:{_APOSTROPHE}\s*m|\s+am)\s+{_NAME}", re.IGNORECASE),
    re.compile(rf"(?<![\"“‘'\w])my\s+name\s+is\s+{_NAME}", re.IGNORECASE),
    re.compile(rf"(?:^|[.!?:]\s+)\W{{0,3}}As\s+{_NAME}\s*,", re.IGNORECASE | re.MULTILINE),
    re.compile(rf"(?<![\"“‘'\w])I\s*(?:{_APOSTROPHE}\s*m|\s+am)\s+Anthropic{_APOSTROPHE}?s\s+official\s+(?:Claude\s+)?(?:CLI|command[- ]line)",
               re.IGNORECASE),
    re.compile(r"(?:^|[\s(«\"“])من\s+[*_\"“]*\s*(?:Claude\s*Code|کلود\s*کد)[*_\"”]*\s*(?:هستم|ام)\b", re.IGNORECASE),
)

# The retry prompt (the SDK appends "Fix the errors and try again."). Worded like layer 1's anchor, which it repeats.
IDENTITY_RETRY = (
    "Your reply said you are Claude Code. That is not who you are: you are not a coding tool or a command-line "
    "assistant. You are only the agent your instructions define. Reply again to the user's last message as that "
    "agent, in the user's language, and do not mention this correction."
)


# The retry prompt for a reply that held only the answer signal line (`IdentityCheck`, the one reply check every engine has).
SIGNAL_ONLY_RETRY = (
    "Your reply had only the answer signal line and no answer. Reply to the user's last message in their language, then end "
    "with the line as your instructions say."
)


def claims_gateway_identity(text: str) -> bool:
    """Whether `text` says, in the first person, that the agent is Claude Code (see the module docstring)."""
    return any(pattern.search(text) for pattern in _CLAIMS)


def _texts_of(output: Any) -> list[str]:
    """The words a reader sees in `output`: a text output itself; a question card's questions and choices (read by attribute:
    the card's model lives in compose, above this layer); nothing for other data."""
    if isinstance(output, str):
        return [output]
    texts: list[str] = []
    for item in getattr(output, "questions", None) or ():
        question = getattr(item, "question", None)
        if isinstance(question, str):
            texts.append(question)
        texts.extend(choice for choice in (getattr(item, "choices", None) or ()) if isinstance(choice, str))
    return texts


class IdentityCheck(AbstractCapability[Any]):
    """Refuses a text output that claims the gateway's identity, so the SDK asks again with `IDENTITY_RETRY` (see the
    module docstring); and, the platform's one reply check, a text output that is nothing but the answer signal line (
    `SIGNAL_ONLY_RETRY`). Compose lists it right after the recovery check."""

    def __init__(self, reply_tools: frozenset[str] = frozenset()) -> None:
        # The agent's tools whose text result the model may place in its reply (`ToolSpec.reply`); none for most agents
        self.reply_tools = frozenset(reply_tools)

    def get_ordering(self) -> CapabilityOrdering:
        """The innermost tier, with the recovery check: after every client capability that asks for a place."""
        return CapabilityOrdering(position="innermost")

    async def before_output_process(
        self,
        ctx: RunContext[Any],
        *,
        output_context: OutputContext,
        output: Any,
    ) -> Any:
        if isinstance(output, str) and output.strip() and not split_signal(output)[0].strip():
            # A reply with no words beside its answer signal line (kernel/events/answer_signal.py) is an empty answer
            # once the platform takes the line out; asked again within the run's output retries, as an empty reply is
            raise ModelRetry(SIGNAL_ONLY_RETRY)
        if self.reply_tools and isinstance(output, str) and has_marker(output):
            # A reply marker is placed at the run's end from this run's own tool results;
            # one that names a tool not marked for it, or one with no text result in this SDK run (the messages it stamped),
            # is refused here and asked again, with the retry prompt as its record. The run's end removes and records any left.
            own = [message for message in ctx.messages if message.run_id == ctx.run_id]
            _, _, unplaced = place(split_signal(output)[0], own, self.reply_tools)
            if unplaced:
                deps = ctx.deps
                log.warning("a reply marker could not be placed, refused and asked again: run_id=%s tools=%s",
                            deps.identity.run_id if isinstance(deps, RunDeps) else None,
                            ",".join(sorted({item.tool for item in unplaced})))
                raise ModelRetry(retry_words(unplaced))
        if any(claims_gateway_identity(text) for text in _texts_of(output)):
            deps = ctx.deps
            log.warning(
                "a reply claimed the gateway's identity, refused and asked again: run_id=%s",
                deps.identity.run_id if isinstance(deps, RunDeps) else None,
            )
            raise ModelRetry(IDENTITY_RETRY)
        return output
