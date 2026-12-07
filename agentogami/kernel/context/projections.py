"""Context's scoped projection ledger (04.70; design 8.1, 10.1; brain-growth 4.5).

Adapted from WindowContextManager._compact's tail pointer; source ranges resolve
to immutable original message rows. reference stored_content_service.py:get_owned
(bc909070 L538-553) supplies the ownership precaution: every read binds its owner.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter, ModelRequest, ModelResponse, RetryPromptPart, ToolReturnPart
from sqlalchemy import insert, null, or_, select

from agentogami.contracts import GovernanceBypass, NotFound, RunIdentity, Scope, StaleGeneration
from agentogami.kernel.events.stated import merged_requests
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.repositories import in_scope


def identity_scope(identity: RunIdentity) -> Scope:
    return Scope(client_id=identity.principal.client_id, tenant_id=identity.principal.tenant_id)


# Ported from pydantic-ai@1.107.1 pydantic_ai/_agent_graph.py:_clean_message_history
# (L2220-2268), with changes: only the adjacent source pair used by this ledger.
def _merge_source_pair(previous: ModelMessage, message: ModelMessage, *, records: bool = True) -> ModelMessage | None:
    """`records` merges two requests as the runtime does before a run (`events/stated.merged_requests`: their metadata
    and records of what they stated kept); False as the SDK does (`_clean_message_history`: no metadata), which is what a run
    the runtime did not start (a direct `Agent.run`) hands its processors."""
    if isinstance(previous, ModelRequest) and isinstance(message, ModelRequest):
        if (not previous.instructions or not message.instructions or previous.instructions == message.instructions):
            if records:
                [merged] = merged_requests([previous, message])
                return merged
            parts = [*previous.parts, *message.parts]
            parts.sort(key=lambda part: 0 if isinstance(part, (ToolReturnPart, RetryPromptPart)) else 1)
            return ModelRequest(parts=parts, instructions=previous.instructions or message.instructions,
                                timestamp=message.timestamp or previous.timestamp)
    elif isinstance(previous, ModelResponse) and isinstance(message, ModelResponse):
        # Real provider responses retain their own identity. Synthetic responses
        # merge parts but retain the first response's metadata, exactly as on the
        # supported public Agent path. Never change either original message.
        if (previous.provider_response_id is None and previous.provider_name is None and previous.model_name is None
                and message.provider_response_id is None and message.provider_name is None and message.model_name is None):
            return replace(previous, parts=[*previous.parts, *message.parts])
    return None


def _source_rows(identity: RunIdentity, scope: Scope):
    """The conversation's stored messages a projection may cover, in history order: the run's own and its completed
    runs', of its subject."""
    messages, runs = tables.messages, tables.runs
    return (select(messages).join(runs, messages.c.run_id == runs.c.run_id)
            .where(*in_scope(messages, scope), *in_scope(runs, scope),
                   messages.c.session_id == identity.session_id,
                   or_(runs.c.run_id == identity.run_id, runs.c.status == "completed"),
                   runs.c.principal["subject_id"].astext == identity.principal.subject_id)
            .order_by(runs.c.created_at, runs.c.run_id, messages.c.idx))


class ProjectionStore:
    """The only writer of history_projections; no message, budget or approval writes."""

    def __init__(self, units: SqlUnitOfWorkFactory, *,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.units = units
        self.clock = clock

    async def sources(self, identity: RunIdentity, prefix: Sequence[ModelMessage]) -> tuple[list[dict], str]:
        scope = identity_scope(identity)
        payloads = ModelMessagesTypeAdapter.dump_python(list(prefix), mode="json")
        if not payloads:
            raise GovernanceBypass("compaction source must be nonempty")
        cleaned: list[ModelMessage] = []
        sdk: list[ModelMessage] = []   # the same walk, merged as the SDK merges (see `_merge_source_pair`)
        ends: list[int] = []
        rows: list[Any] = []
        # H3-02: no size cap here. A fixed 200,000-character cap refused every prefix of a window of about 100K or
        # more; the rows read are the session's own history, which runtime already loads for every run (`_history`).
        async with self.units(scope) as uow:
            run = await uow.runs.get(identity.run_id)
            if (run.session_id != identity.session_id or
                    run.principal.subject_id != identity.principal.subject_id):
                raise NotFound("projection source not found")
            result = await uow.session.stream(_source_rows(identity, scope))
            try:
                # The pinned SDK cleans adjacent requests before wrap_model_request.
                # Use that cleanup while retaining original-row endpoints; stop at
                # the prefix's next group. Never guess from prose or altered parts.
                async for row in result.mappings():
                    rows.append(row)
                    [message] = ModelMessagesTypeAdapter.validate_python([row["payload"]])
                    merged = _merge_source_pair(cleaned[-1], message) if cleaned else None
                    if merged is not None:
                        cleaned[-1] = merged
                        sdk[-1] = _merge_source_pair(sdk[-1], message, records=False) or merged
                        ends[-1] = len(rows)
                    else:
                        cleaned.append(message)
                        sdk.append(message)
                        ends.append(len(rows))
                    if len(cleaned) > len(prefix):
                        break
            finally:
                await result.close()
        if payloads not in (ModelMessagesTypeAdapter.dump_python(cleaned[:len(prefix)], mode="json"),
                            ModelMessagesTypeAdapter.dump_python(sdk[:len(prefix)], mode="json")):
            raise GovernanceBypass("compaction source differs from scoped original messages")
        rows = rows[:ends[len(prefix) - 1]]
        ranges: list[dict] = []
        for row in rows:
            if ranges and ranges[-1]["run_id"] == row["run_id"] and ranges[-1]["end"] == row["idx"]:
                ranges[-1]["end"] += 1
            else:
                ranges.append({"run_id": row["run_id"], "start": row["idx"], "end": row["idx"] + 1})
        originals = ModelMessagesTypeAdapter.validate_python([row["payload"] for row in rows])
        return ranges, hashlib.sha256(ModelMessagesTypeAdapter.dump_json(originals)).hexdigest()

    async def exists(self, identity: RunIdentity) -> bool:
        """Whether this person's conversation has a stored summary (so a plan re-shown after a compaction, is
        shown on every request from then on and stated again when it changes)."""
        scope = identity_scope(identity)
        table = tables.history_projections
        async with self.units(scope) as uow:
            return (await uow.session.execute(select(table.c.projection_id).where(
                *in_scope(table, scope), table.c.subject_id == identity.principal.subject_id,
                table.c.session_id == identity.session_id).limit(1))).first() is not None

    async def latest(self, identity: RunIdentity,
                     messages: Sequence[ModelMessage]) -> tuple[str, str, int, dict | None] | None:
        """H3-03: the conversation's newest summary while the rows it covers are still the first of `messages`: its
        projection ID, its summary, how many of `messages` it covers and what it states again (`stated`: its record, `events/stated.py`; None for an
        older row). None when there is none, or when its rows
        are no longer the history's first (erased, or another order): a new summary is made then.

        The same walk as `sources`, in reverse: the stored rows the projection names, cleaned as the SDK cleans
        them, must equal the first messages of the request, and their hash the projection's. Pattern from
        pi@6c384aa packages/coding-agent/src/core/session-manager.ts:appendCompaction (a compaction is a session entry
        later requests start from) and opencode@aec0b9a packages/opencode/src/session/compaction.ts (the summary
        message is persisted and reused), with changes: the entry is the owner-scoped projection row and is reused
        only after the provenance check above, never trusted by its ID alone."""
        scope = identity_scope(identity)
        table = tables.history_projections
        async with self.units(scope) as uow:
            row = (await uow.session.execute(select(
                table.c.projection_id, table.c.summary, table.c.source_ranges, table.c.source_hash, table.c.stated,
            ).where(
                *in_scope(table, scope), table.c.subject_id == identity.principal.subject_id,
                table.c.session_id == identity.session_id,
            ).order_by(table.c.created_at.desc(), table.c.projection_id.desc()).limit(1))).first()
            if row is None:
                return None
            try:
                wanted = [(span["run_id"], index) for span in row.source_ranges
                          for index in range(span["start"], span["end"])]
            except (KeyError, TypeError):
                return None
            cleaned: list[ModelMessage] = []
            sdk: list[ModelMessage] = []
            rows: list[Any] = []
            result = await uow.session.stream(_source_rows(identity, scope))
            try:
                async for found in result.mappings():
                    if len(rows) == len(wanted):
                        break
                    if (found["run_id"], found["idx"]) != wanted[len(rows)]:
                        return None
                    rows.append(found)
                    [message] = ModelMessagesTypeAdapter.validate_python([found["payload"]])
                    merged = _merge_source_pair(cleaned[-1], message) if cleaned else None
                    if merged is not None:
                        cleaned[-1] = merged
                        sdk[-1] = _merge_source_pair(sdk[-1], message, records=False) or merged
                    else:
                        cleaned.append(message)
                        sdk.append(message)
            finally:
                await result.close()
        if not wanted or len(rows) != len(wanted) or len(cleaned) >= len(messages):
            return None
        if (ModelMessagesTypeAdapter.dump_python(list(messages[:len(cleaned)]), mode="json")
                not in (ModelMessagesTypeAdapter.dump_python(cleaned, mode="json"),
                        ModelMessagesTypeAdapter.dump_python(sdk, mode="json"))):
            return None
        originals = ModelMessagesTypeAdapter.validate_python([found["payload"] for found in rows])
        if hashlib.sha256(ModelMessagesTypeAdapter.dump_json(originals)).hexdigest() != row.source_hash:
            return None
        stated = row.stated if isinstance(row.stated, dict) and all(
            isinstance(item, list) and len(item) == 2 and all(isinstance(value, str) for value in item)
            for item in row.stated.get("items", None) or [None]) else None
        return row.projection_id, row.summary, len(cleaned), stated

    async def save(self, identity: RunIdentity, *, ranges: list[dict], source_hash: str,
                   attempt_id: str, summary: str, stated: dict | None = None) -> str:
        scope = identity_scope(identity)
        reservation = tables.reservations
        async with self.units(scope) as uow:
            # I9: lock/check the run first, before this derived write; a summary
            # can finish after another worker has reclaimed its generation.
            runs = tables.runs
            current = (await uow.session.execute(select(runs.c.generation, runs.c.lease_expires_at,
                                                        runs.c.lease_owner).where(
                *in_scope(runs, scope), runs.c.run_id == identity.run_id,
                runs.c.session_id == identity.session_id,
                runs.c.principal["subject_id"].astext == identity.principal.subject_id,
            ).with_for_update())).first()
            if (current is None or current.generation != identity.generation or current.lease_owner is None
                    or current.lease_expires_at is None or current.lease_expires_at <= self.clock()):
                raise StaleGeneration("projection writer no longer owns the run generation")
            attempt = (await uow.session.execute(select(reservation.c.attempt_id).where(
                *in_scope(reservation, scope), reservation.c.attempt_id == attempt_id,
                reservation.c.run_id == identity.run_id, reservation.c.segment_id == identity.segment_id,
                reservation.c.generation == identity.generation, reservation.c.role == "summarizer",
            ))).first()
            if attempt is None:
                raise GovernanceBypass("projection has no scoped summarizer attempt")
            projection_id = uuid4().hex
            await uow.session.execute(insert(tables.history_projections).values(
                client_id=scope.client_id, tenant_id=scope.tenant_id, subject_id=identity.principal.subject_id,
                projection_id=projection_id, session_id=identity.session_id, run_id=identity.run_id,
                segment_id=identity.segment_id, generation=identity.generation, source_ranges=ranges,
                source_hash=source_hash, summarizer_attempt_id=attempt_id, summary=summary,
                stated=null() if stated is None else stated,   # the record of what it states again; NULL: nothing
            ))
        return projection_id

    async def get(self, identity: RunIdentity, projection_id: str) -> dict[str, Any]:
        scope = identity_scope(identity)
        table = tables.history_projections
        async with self.units(scope) as uow:
            row = (await uow.session.execute(select(table).where(
                *in_scope(table, scope), table.c.subject_id == identity.principal.subject_id,
                table.c.session_id == identity.session_id, table.c.projection_id == projection_id,
            ))).mappings().first()
        if row is None:
            raise NotFound("projection not found")
        return dict(row)
