"""An action that goes through on the client's own word, inside admission.

The client connects his system and says, in the design conversation, how an action that changes something runs: at once, or he
confirms each call. His answer and his exact words are in the connection's declaration (`runs`, `agentogami/connector_recipes.py` and
`agentogami/client_mcp.py`), whose hash the build card's approval binds, so neither can change without a new card. Compose reads the
actions he let through (`kernel/compose/words.py`) and hands them to `Admission`; the model, a tool result and a visitor reach none
of this.

**At admission** (`dispatch/admission.py`, check 4, where a new call would otherwise return its `Ask` for a card), as a staff rule does
(`by_rule.py`): the policy already said that this caller may make the call and that somebody must approve it. `choose` answers with the
client's word when the call is one of his actions in the exact version he approved, made in a run of his own account, while he still
has access there, and there is room under the limits. `by_rule.record` then writes the approval in the same transaction, after the
operation row: decided by the word, bound to this exact call, consumed at once, with the client's words in its note. The resource, the
budget and the committed intent follow unchanged, and a rollback takes the approval with it.

**The limits** (`docs/REFERENCE-PARAMETERS.md`) are for people from outside: `limited` is the host's test of who that is (a website
visitor), and the client's team is neither limited nor counted. They are counted from the approvals the word decided in the last
`WINDOW_S`, so they hold across processes and a restart, one transaction at a time per action (an advisory lock). Past one, the call
is not refused: it gets the ordinary card and waits for the client's team.

**Never by word** (fail closed): an effect that is not a write, a run nobody is driving (a webhook's or a schedule's start: text a
stranger wrote may be its input; a staff rule with its daily limit is the way to automate those), a child's run, the owner's own
try-out of his agent in Studio (`own_trial`: the call is really sent, so he answers his own card), an approval for no-progress, a
reviewers' rule for a named person or more than one.

**In a self-test** the call goes through as it does live, so its question can be graded, and never further than the test's stand-in: the
trusted self-test host's `self_test` hook vouches that this is its own case's run and that the write reaches only the stand-in, and names
the actor (`self-test:build-approval:<id>`). It is not a visitor's call, so it takes no place under the limits above. Without the hook's
word the call gets the ordinary card, and nothing is sent."""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from agentogami.contracts import Ask, PreparedAction, Principal, PrincipalKind, Run, SpecRef, ToolSpec
from agentogami.kernel.policy.approval_rules import RULE_ACTOR_PREFIX
from agentogami.kernel.policy.authority import CurrentAuthority
from agentogami.kernel.policy.by_rule import WRITE_EFFECTS, current_identity
from agentogami.kernel.state import tables
from agentogami.kernel.state.advisory import advisory_key, bounded_xact_lock
from agentogami.kernel.state.repositories import in_scope

__all__ = ["CALLS_PER_AGENT", "CALLS_PER_VISITOR", "ClientWord", "TEAM_ACTOR", "VISITOR_ACTOR", "WINDOW_S", "WordChoice", "choose"]

WINDOW_S = 3_600            # PROPOSED: the limits' hour, rolling
CALLS_PER_AGENT = 30        # PROPOSED: calls of one action that go through in the hour, all website visitors together
CALLS_PER_VISITOR = 5       # PROPOSED: of these, one visitor's
TEAM_ACTOR = RULE_ACTOR_PREFIX + "client-word"                    # who decided: the client's word, for his own team...
VISITOR_ACTOR = RULE_ACTOR_PREFIX + "client-word:visitor"         # ...or for a website visitor (these are counted)


@dataclass(frozen=True)
class ClientWord:
    """One action the client lets through: the tool version he approved, whose word it is (client, tenant, subject), his words, and the
    approved build that carries them."""
    tool_version: str
    owner: tuple[str, str, str]
    said: str
    build: SpecRef


@dataclass(frozen=True)
class WordChoice:
    """What `by_rule.record` writes for a call the word approves."""
    word: ClientWord
    approval_id: str
    actor: str
    stand_in: bool = False   # a self-test's call: only its stand-in got it
    status_reason = "client_word"

    @property
    def note(self) -> str:
        build = self.word.build
        test = 'In a self-test, sent to a stand-in only. ' if self.stand_in else ''
        return (f'{test}The client ({self.word.owner[2]}) let this action go through, in the build {build.name} {build.version} '
                f'({build.spec_hash}): "{self.word.said}"')[:500]

    @property
    def facts(self) -> dict[str, Any]:
        return {"spec_ref": self.word.build.model_dump(mode="json"), "said_by": self.word.owner[2]}


async def _used(uow, run: Run, tool: str, now: datetime) -> tuple[int, int]:
    """(calls of `tool` the word let through for website visitors in the window, those of this run's visitor)."""
    table = tables.approvals
    mine = table.c.requested_by == run.principal.subject_id
    row = (await uow.session.execute(select(func.count(), func.count().filter(mine)).select_from(table).where(
        *in_scope(table, uow.scope), table.c.tool == tool, table.c.decided_by == VISITOR_ACTOR,
        table.c.decided_at > now - timedelta(seconds=WINDOW_S)))).one()
    return row[0], row[1]


async def choose(uow, run: Run, prepared: PreparedAction, tool: ToolSpec, ask: Ask, word: ClientWord, *,
                 authority: CurrentAuthority | None, limited: Callable[[Principal], bool] | None, now: datetime,
                 self_test: Callable[[PreparedAction, Run], Awaitable[str | None]] | None = None) -> WordChoice | None:
    """The client's word for this call, or None (the call then gets the ordinary card). The caller holds the run lock and the shared
    policy lock, and commits or rolls back. Without a host's `limited` everybody is limited. `self_test`: the self-test host's hook,
    given only in a self-test world; it answers with the actor to record, or None."""
    reviewers = ask.reviewers
    if (tool.effect not in WRITE_EFFECTS or prepared.effect is not tool.effect or prepared.tool_version != word.tool_version
            or tool.version != word.tool_version or run.parent_run_id is not None or ask.reason == "no_progress"
            or run.principal.kind is PrincipalKind.TRIGGER
            or reviewers.subject_id is not None or reviewers.count != 1
            or (run.principal.client_id, run.principal.tenant_id) != word.owner[:2]
            or await current_identity(authority, *word.owner) is None):
        return None
    if self_test is not None:
        actor = await self_test(prepared, run)
        return None if actor is None else WordChoice(word, uuid.uuid4().hex, actor, stand_in=True)
    asking = await current_identity(authority, run.principal.client_id, run.principal.tenant_id, run.principal.subject_id)
    if asking is None or asking.own_trial is True:
        return None   # his own try-out in Studio really sends the call, so he sees the card that says so
    if limited is not None and not limited(run.principal):
        return WordChoice(word, uuid.uuid4().hex, TEAM_ACTOR)
    # one count at a time per action, held to the end of the transaction (lock_order 1b): two calls cannot both take the last place
    await bounded_xact_lock(uow.session, advisory_key("agentogami.client_word:" + json.dumps(
        [run.client_id, run.tenant_id, tool.name])), lock="client_word")
    everyone, mine = await _used(uow, run, tool.name, now)
    if everyone >= CALLS_PER_AGENT or mine >= CALLS_PER_VISITOR:
        return None
    return WordChoice(word, uuid.uuid4().hex, VISITOR_ACTOR)
