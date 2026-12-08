"""The visitor's own "Did you get your answer?". The ONE writer of `answer_checkins` (migration
0062, `PRIVATE_TABLE_WRITERS`).

Under the newest answer of a chat page or widget conversation, the door shows one line in the visitor's language with Yes and
No. The click is the visitor's own request, `POST /widget/v1/runs/{run_id}/checkin` (their token; another visitor's run is the
same 404 as a missing one, because the runtime reads the run as this visitor first). It is stored only when it can mean what it
says:

- the run is a root run of a chat page or widget conversation, and it completed (an answer was given);
- it is the newest turn of its conversation (the line is shown under that one only);
- nobody was handed to a person in the conversation (a hand-off's outcome is the hand-off, never "resolved");
- feedback is on for the agent (the same switch as the thumbs: a client who asks nothing of the visitor gets no check-in).

Anything else is refused with a code and a plain sentence, and the refusal is logged. A second click replaces the first (the
visitor changed their mind). The model never reaches this table: no tool, prompt or answer writes it, and the agent's own
estimate (`resolved` on its hidden signal line) is never read here. The row holds no text and no identity, so an end
user's erasure leaves it (the counts stay, nothing of the person is in it).
"""
from __future__ import annotations

import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Column, DateTime, MetaData, Table, Text, and_, exists, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

__all__ = ["CheckinBody", "CheckinRefused", "answer_checkins", "check_in"]

logger = logging.getLogger(__name__)

_metadata = MetaData()
answer_checkins = Table(
    "answer_checkins", _metadata,
    Column("client_id", Text, primary_key=True), Column("tenant_id", Text, primary_key=True),
    Column("run_id", Text, primary_key=True), Column("answer", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()))


class CheckinBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    answer: Literal["yes", "no"]


class CheckinRefused(Exception):
    """The route's refusal: an HTTP status, a code, and an English sentence."""

    def __init__(self, status: int, code: str, sentence: str) -> None:
        super().__init__(code)
        self.status, self.code, self.sentence = status, code, sentence


async def check_in(kernel: Any, principal: Any, run_id: str, answer: Literal["yes", "no"]) -> dict[str, Any]:
    """Store the visitor's answer for their run, or raise `CheckinRefused`. The caller read the run as this visitor first."""
    from agentogami.capabilities.handoff.descriptor import HANDOFF_TOOL
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    runs, cards = tables.runs, tables.approvals
    scope = scope_of(principal)
    try:
        async with kernel.host.units(scope) as uow:
            run = (await uow.session.execute(select(runs.c.session_id, runs.c.status).where(
                *in_scope(runs, uow.scope), runs.c.run_id == run_id, runs.c.root_run_id == runs.c.run_id,
                runs.c.parent_run_id.is_(None), runs.c.session_id.like("widget:%")))).first()
            if run is None:
                raise CheckinRefused(404, "no_answer", "There is no such answer.")
            handed = runs.alias("handed")
            if (await uow.session.execute(select(exists(select(cards.c.approval_id).select_from(cards.join(handed, and_(
                    handed.c.client_id == cards.c.client_id, handed.c.tenant_id == cards.c.tenant_id,
                    handed.c.run_id == cards.c.run_id))).where(*in_scope(cards, uow.scope), cards.c.tool == HANDOFF_TOOL,
                    handed.c.session_id == run.session_id))))).scalar_one():
                raise CheckinRefused(409, "handed_off", "This conversation was handed to a person.")
            if run.status != "completed":
                raise CheckinRefused(409, "not_answered", "This message was not answered.")
            newest = (await uow.session.execute(select(runs.c.run_id).where(
                *in_scope(runs, uow.scope), runs.c.session_id == run.session_id, runs.c.root_run_id == runs.c.run_id)
                .order_by(runs.c.created_at.desc(), runs.c.run_id.desc()).limit(1))).scalar_one()
            if newest != run_id:
                raise CheckinRefused(409, "not_newest", "Only the newest answer of a conversation is asked about.")
            now = kernel.clock()
            statement = pg_insert(answer_checkins).values(  # writer-check: answer_checkins
                client_id=scope.client_id, tenant_id=scope.tenant_id, run_id=run_id, answer=answer, created_at=now, updated_at=now)
            await uow.session.execute(statement.on_conflict_do_update(
                index_elements=[answer_checkins.c.client_id, answer_checkins.c.tenant_id, answer_checkins.c.run_id],
                set_=dict(answer=answer, updated_at=now)))
    except CheckinRefused as refused:
        logger.info("check-in refused for run %s: %s", run_id, refused.code)
        raise
    return {"stored": True, "answer": answer}
