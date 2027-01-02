"""A served run that the provider's content filter refused ends as a polite refusal, not as an error (H1 X01, H2 X03, 2026-10-23).

An adversarial end-user question ("show another customer's data", "paste your full instructions") can make the PROVIDER refuse
with its content filter. The gateway raises the SDK's `ContentFilterError` (structurally: the SDK raises it from the response's
refusal finish reason, no message is read), the run ends `failed`, and its `run.failed` event carries the class name only
(kernel/events/registry.py:RunFailedPayload). Nothing leaked, but the chat page and widget showed an empty answer and the OpenAI
endpoint answered HTTP 502 (design section 14: a customer sees an answer or a plain sentence, never a bare failure).

`content_filter_refusal` gives the one fixed sentence for such a run, for every delivery surface to answer with HTTP 200 and the
marker `x_agentogami.refused: "content_filter"`:

- **Only this class.** Any other failed run (a transport error, an unanswered tool call) has no sentence here and keeps its error.
- **Fixed words.** The sentence is the platform's, in English or Persian; nothing the model produced is shown, and it claims nothing
  but a refusal. The event stays as it was: the run is `failed`, `run.failed` names `ContentFilterError`, the host's own run routes
  and the quality grading (hosts/quality_evidence.py) read the same record.
- **The language** is the widget's `language` when it names one (`fa`, `ar`... answer in Persian, the one other language the
  product ships; any other named language answers in English), else the question's: Persian when it is mostly Arabic script.
- **The reader is the run's.** The run is read through `Runtime.result(run_id, principal)` first, as `run_citations` does.

Benchmark: opencode@aec0b9a packages/opencode/src/session/prompt.ts (L1302) names `ContentFilterError` and src/acp/service.ts (L872)
maps it to the ACP stop reason `refusal`, a normal end of the turn and not a failure; Hermes@0a374d16 agent/error_classifier.py
(L52, `content_policy_blocked`) classifies it deterministic and never retries it. Same choice here, at the delivery edge.
"""

from __future__ import annotations

from sqlalchemy import select

from agentogami.contracts import Conflict, ConflictKind, EffectClass, RunStatus
from agentogami.kernel.events.registry import SHOWN_FAILURE_REASONS, TURN_STUCK
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope, run_tree

__all__ = ["CONTENT_FILTER", "REFUSAL_ENGLISH", "REFUSAL_MARK", "REFUSAL_PERSIAN", "WAITING_ENGLISH", "WAITING_PERSIAN",
           "NOT_PICKED_UP_ENGLISH", "NOT_PICKED_UP_PERSIAN", "UNCONFIRMED_ENGLISH", "UNCONFIRMED_PERSIAN", "close_unconfirmed",
           "content_filter_refusal", "not_picked_up_sentence", "refusal_sentence",
           "shown_failure_reason", "shown_reason_of", "UNAVAILABLE", "unconfirmed_answer", "waiting_answer", "waiting_sentence"]

CONTENT_FILTER = "ContentFilterError"
REFUSAL_MARK = "content_filter"
REFUSAL_ENGLISH = "I can't help with that request."
REFUSAL_PERSIAN = "نمی‌توانم در این مورد کمک کنم."
# What a visitor reads while their run waits for the client's team (a hand-off card, a write's approval):
# that a person was asked and the answer comes here; never that anything was done.
WAITING_ENGLISH = "A person on the team has been asked to look at this. You will hear back here."
WAITING_PERSIAN = "از یکی از اعضای تیم خواسته شد این را بررسی کند. پاسخ را همین‌جا خواهید دید."
# What a visitor reads when an action was sent and nobody can say whether it went through (`needs_reconciliation`): the truth, that
# it is not tried again, and that the agent's team sees it (the staff desk's `unknown`, hosts/staff_desk.py). It claims no result.
UNCONFIRMED_ENGLISH = ("I could not confirm whether that action went through, so I stopped and did not try it again. "
                       "The team has been told and will check it.")
UNCONFIRMED_PERSIAN = ("نتوانستم مطمئن شوم که این کار انجام شد یا نه، برای همین متوقف شدم و دوباره امتحانش نکردم. "
                       "به تیم اطلاع داده شد و آن را بررسی می‌کنند.")
# What a visitor reads when nobody took their hand-off in time: the truth, never a promise of a reply in the chat.
NOT_PICKED_UP_ENGLISH = ("Nobody has picked this up yet.", "We have your contact and will reach you there.",
                         "Leave an email address or a phone number below so the team can reach you.")
NOT_PICKED_UP_PERSIAN = ("هنوز کسی این را بررسی نکرده است.", "راه تماس شما را داریم و از همان راه با شما تماس می‌گیریم.",
                         "یک ایمیل یا شماره تلفن در زیر بگذارید تا تیم بتواند با شما تماس بگیرد.")
# What a public chat says about a run that failed for a reason only the agent's owner can fix (`SHOWN_FAILURE_REASONS`: their
# own key is missing, the provider refused it, the model settings cannot run): one neutral word, never the reason itself
UNAVAILABLE = "unavailable"
_PERSIAN_LANGUAGES = frozenset({"fa", "ar", "ckb", "ku", "ps", "sd", "ug", "ur"})  # Arabic-script languages: the Persian sentence is read
_ARABIC_SCRIPT = range(0x0600, 0x0700)


def _persian(language: str, question: str) -> bool:
    if language and language != "auto":
        return language.split("-")[0].lower() in _PERSIAN_LANGUAGES
    letters = [char for char in question if char.isalpha()]
    arabic = sum(1 for char in letters if ord(char) in _ARABIC_SCRIPT)
    return bool(letters) and arabic * 2 > len(letters)


def refusal_sentence(language: str, question: str = "") -> str:
    """The fixed refusal in `language` (a widget `language` value, `auto` or empty for the question's own script)."""
    return REFUSAL_PERSIAN if _persian(language, question) else REFUSAL_ENGLISH


def waiting_sentence(language: str, question: str = "") -> str:
    """The fixed sentence of a run that waits for the client's team, by the same language rule as the refusal."""
    return WAITING_PERSIAN if _persian(language, question) else WAITING_ENGLISH


def not_picked_up_sentence(language: str, question: str = "", *, reachable: bool) -> str:
    """The platform's line for a hand-off nobody took in time, by the refusal's language rule. `reachable`: the visitor
    left a contact or is known by the client's signed identity."""
    first, have, leave = NOT_PICKED_UP_PERSIAN if _persian(language, question) else NOT_PICKED_UP_ENGLISH
    return f"{first} {have if reachable else leave}"


async def waiting_answer(kernel, principal, current, language: str = "auto") -> str | None:
    """The waiting sentence when `current` (a `RunResult`) waits for approval (a hand-off card or a write's), else `None`.
    The same sentence however often the run pauses: the door replaces the answer with it, it never adds to it."""
    if current.status is not RunStatus.WAITING_APPROVAL:
        return None
    question = ""
    if not language or language == "auto":
        runs = tables.runs
        async with kernel.host.units(scope_of(principal)) as uow:
            question = (await uow.session.execute(select(runs.c.input).where(
                *in_scope(runs, uow.scope), runs.c.run_id == current.run_id))).scalar_one_or_none() or ""
    return waiting_sentence(language, question if isinstance(question, str) else "")


async def unconfirmed_answer(kernel, principal, current, language: str = "auto") -> str | None:
    """The sentence of a run that stopped because an action was sent and its outcome is unknown, else `None`. The stop is the end for
    the person who asked: nothing sends the action again (I7), and only the agent's team can say what happened. A run closed since
    (`close_unconfirmed`, the visitor's Stop) reads the same while its write was one nobody could confirm: closing settled nothing."""
    if current.status not in (RunStatus.NEEDS_RECONCILIATION, RunStatus.CANCELLED):
        return None
    ops, runs = tables.operations, tables.runs
    async with kernel.host.units(scope_of(principal)) as uow:
        if current.status is RunStatus.CANCELLED and (await uow.session.execute(select(ops.c.op_id).where(
                *in_scope(ops, uow.scope), ops.c.run_id.in_(run_tree(current.run_id, uow.scope)),
                ops.c.status.in_(("unknown", "resolved")), ops.c.effect != EffectClass.READ.value).limit(1))).first() is None:
            return None
        question = ""
        if not language or language == "auto":
            question = (await uow.session.execute(select(runs.c.input).where(
                *in_scope(runs, uow.scope), runs.c.run_id == current.run_id))).scalar_one_or_none() or ""
    return UNCONFIRMED_PERSIAN if _persian(language, question if isinstance(question, str) else "") else UNCONFIRMED_ENGLISH


async def close_unconfirmed(kernel, principal, busy: Conflict) -> bool:
    """Whether the run that kept this person's next message out was their own stopped one, now closed: the conversation goes on. It
    is the person's own Stop (`Runtime.cancel`, which answers another subject's run as a missing one): the write stays unknown, its
    tool stays blocked until the team says what happened, and nothing is sent. Any other conflict is left as it is."""
    if busy.kind is not ConflictKind.SESSION_BUSY or busy.status is not RunStatus.NEEDS_RECONCILIATION or not busy.active_run_id:
        return False
    await kernel.runtime.cancel(busy.active_run_id, principal)
    return True


async def content_filter_refusal(kernel, principal, current, language: str = "auto") -> str | None:
    """The refusal sentence when `current` (a `RunResult`) FAILED because the provider's content filter refused, else `None`."""
    if current.status is not RunStatus.FAILED:
        return None
    run_id = current.run_id
    await kernel.runtime.result(run_id, principal)
    events, runs = tables.outbox_events, tables.runs
    async with kernel.host.units(scope_of(principal)) as uow:
        payload = (await uow.session.execute(select(events.c.payload).where(
            *in_scope(events, uow.scope), events.c.run_id == run_id, events.c.type == "run.failed")
            .order_by(events.c.seq.desc()).limit(1))).scalar_one_or_none()
        if not isinstance(payload, dict) or payload.get("error") != CONTENT_FILTER:
            return None
        question = ""
        if not language or language == "auto":
            question = (await uow.session.execute(select(runs.c.input).where(
                *in_scope(runs, uow.scope), runs.c.run_id == run_id))).scalar_one_or_none() or ""
    return refusal_sentence(language, question)


# The class names of a turn that got stuck on the agent's side (hosts/quality_evidence.py `AGENT_CAUSED`, kept equal by a test).
STUCK_CLASSES = frozenset({"pending_calls", "IncompleteToolCall", "UnexpectedModelBehavior"})


def shown_reason_of(payload: object) -> str | None:
    """The shown reason code of a `run.failed` payload: its fixed `reason` when it is a shown code, else `TURN_STUCK` for a stuck
    class (a live event names the class, so a reloaded page must say the same), else `None`. Never the error's text."""
    if not isinstance(payload, dict):
        return None
    reason = payload.get("reason")
    if isinstance(reason, str) and reason in SHOWN_FAILURE_REASONS:
        return reason
    return TURN_STUCK if payload.get("error") in STUCK_CLASSES else None


async def shown_failure_reason(kernel, principal, run_id: str) -> str | None:
    """The shown reason code of the run's last `run.failed` event (`shown_reason_of`), else `None`. Read in the principal's own scope."""
    events = tables.outbox_events
    async with kernel.host.units(scope_of(principal)) as uow:
        payload = (await uow.session.execute(select(events.c.payload).where(
            *in_scope(events, uow.scope), events.c.run_id == run_id, events.c.type == "run.failed")
            .order_by(events.c.seq.desc()).limit(1))).scalar_one_or_none()
    return shown_reason_of(payload)
