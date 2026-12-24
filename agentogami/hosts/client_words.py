"""What the client typed to the Brain about one agent, message by message, with the Brain's message before each: the evidence for
whether an action goes through at once (`brain.client_words`).

The same messages as `quality_client_requests.own_words` (this workspace's design conversation, the ones it continued in, the person's
Home conversations and what they wrote on a card), by the same rule: only a run a person sent, only the part they typed. The brief of a
"Start building" card, Studio's composed sentences and the platform's own turns are not among them. The Brain's message is the stored
answer of the run directly before it, as the client read it (a question card's text included); which part of it is the question,
`brain.client_words.question_in` reads. What he picked on that card is his answer, and is marked as picked (`picked`): the platform's
own records say so, never the Brain. A key someone typed in the chat is in neither: the host takes it out before it stores a message."""
from __future__ import annotations

import re


def _reply(result) -> str | None:
    from agentogami.hosts.delivery_widget import question_text
    return ((result if isinstance(result, str) else question_text(result)) or '').strip() or None


# = ui TerminalQuestions.tsx bareChoice: the mark Studio shows at the first option is never part of the reply
_RECOMMENDED = re.compile(r'\s*\(recommended\)\s*$', re.I)


def picked(text, card) -> bool:
    """Whether `text` is exactly what Studio sends for a click on the question card `card` (a run's stored result): for each question one of its
    options, for a question that takes several any of them with ", " between, each question on its own line. One typed word makes it typed."""
    from pydantic import ValidationError
    from agentogami.kernel.compose.questions import QuestionAnswer
    try:
        questions = QuestionAnswer.model_validate(card).questions if text and isinstance(card, dict) else ()
    except ValidationError:
        return False
    ends = {-1}      # where the part before may end, with the line break after it
    for item in questions:
        options = {_RECOMMENDED.sub('', choice.strip()).strip() for choice in item.choices or ()} - {''}
        starts, after = {end + 1 for end in ends if end < 0 or text[end:end + 1] == '\n'}, set()
        while starts:
            found = {start + len(option) for start in starts for option in options if text.startswith(option, start)} - after
            after |= found
            starts = {end + 2 for end in found if item.multi_select and text.startswith(', ', end)}
        ends = after
    return bool(questions) and len(text) in ends


async def client_said(units, principal, workspace_id, marks):
    """tuple[brain.client_words.Said], oldest first, then what they wrote on cards. `marks`: `quality_client_requests.platform_marks`, which
    takes the workspace's writer lock, so a caller that holds it reads them itself."""
    from sqlalchemy import and_, select
    from agentogami.hosts.brain_designer_tools import person_sent
    from agentogami.hosts.quality_client_requests import _typed, own_conversations
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.decisions import person_notes
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    from brain.client_words import Said
    runs, events = tables.runs, tables.outbox_events
    scope = scope_of(principal)
    mine = (*in_scope(runs, scope), runs.c.principal['subject_id'].astext == principal.subject_id)
    async with units(scope) as uow:
        rows = (await uow.session.execute(select(runs.c.run_id, runs.c.session_id, runs.c.input, runs.c.result, events.c.payload)
            .join(events, and_(events.c.client_id == runs.c.client_id, events.c.tenant_id == runs.c.tenant_id,
                               events.c.run_id == runs.c.run_id))
            .where(*mine, own_conversations(principal, workspace_id), runs.c.parent_run_id.is_(None), events.c.type == 'run.admitted')
            .order_by(runs.c.created_at, runs.c.run_id))).all()
        notes = await person_notes(uow, runs.c.run_id.in_([row.run_id for row in rows])) if rows else []
    said, last = [], {}
    for row in rows:
        # a design conversation that was full goes on in a new session: one conversation still
        conversation = row.session_id if row.session_id.startswith('home:') else workspace_id
        text = _typed(row.input, row.payload, marks.get(row.run_id, (0, 0))).strip() if person_sent(row.payload) else ''
        if text:
            asked, card = last.get(conversation, (None, None))
            said.append(Said(text, asked, chose=picked(text, card), card=isinstance(card, dict)))
        if (reply := _reply(row.result)) is not None:   # a turn that said nothing leaves the message before it
            last[conversation] = reply, row.result
    return (*said, *(Said(note.strip()) for note in notes))
