"""What the client typed to the Brain about one agent, message by message, with the Brain's message before each: the evidence for
whether an action goes through at once (`brain.client_words`).

The same messages as `quality_client_requests.own_words` (this workspace's design conversation, the ones it continued in, the person's
Home conversations and what they wrote on a card), by the same rule: only a run a person sent, only the part they typed. The brief of a
"Start building" card, Studio's composed sentences and the platform's own turns are not among them. The Brain's message is the stored
answer of the run directly before it, as the client read it (a question card's text included), its end when it is long: the question
is there. A key someone typed in the chat is in neither: the host takes it out before it stores a message."""
from __future__ import annotations

from agentogami.connector_recipes import MAX_ASKED_CHARS


def _reply(result) -> str | None:
    from agentogami.hosts.delivery_widget import question_text
    text = ((result if isinstance(result, str) else question_text(result)) or '').strip()
    if len(text) > MAX_ASKED_CHARS:
        text = '\u2026' + text[1 - MAX_ASKED_CHARS:].lstrip()
    return text or None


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
            said.append(Said(text, last.get(conversation)))
        last[conversation] = _reply(row.result) or last.get(conversation)   # a turn that said nothing leaves the message before it
    return (*said, *(Said(note.strip()) for note in notes))
