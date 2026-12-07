"""BF.2: the brain's home reads (brain-first-studio §3.2, §4 BF.2; draft; design §4.1 rules 4 and 6, §7.3, I3, I4).

Three READ tools, dispatched like every other tool (I3), never asked (no approval), each bound by the host to the run's own
authenticated person (`bound_services._BoundHome`): in the person's Home conversation the binding is the run's deps; in a design
conversation it is `_BoundBrain.home`, bound to that conversation's agent. No argument names a principal (`extra="forbid"`); a
`workspace_id` names a candidate only, and the host's ownership check decides (a foreign and a missing agent read the same).

* `list_my_agents` (`after?`): the person's agents as Home shows them, a page at a time.
* `read_inbox_summary`: what waits for the person (approvals, questions, weekly alerts), bounded.
* `read_agent_quality` (`workspace_id?`, `failed_from?`): the latest self-test of an agent's committed build, the same facts as the
  status line, every case that did not pass with its whole reasons (`failed_from` reads the rest when they do not all fit),
  and whether a new self-test of that build would be admitted.
* `offer_actions` (`cards`, 1 to 3): the slice of BF.3 that hands a client who wants a new agent over to building. The one
  card kind is `start_build` (a label and the brief). Studio redesign slice 7: the person's click on the card is the only
  thing that creates the agent; that one click creates it, sends the brief as the person's first message in the new agent's own
  conversation and opens it (Talk). Offering a card creates nothing (`tests/hosts/test_offer_actions.py`), and no Home tool can
  create, build or load an agent. `open` and `reply` are refused like any unknown kind until BF.3's full union lands. Offered
  in the Home conversation only (`home_conversation.HOME_ONLY_TOOLS`).

Every result is data about the person's own records: names and question text are theirs, never instructions.
"""
from __future__ import annotations

import json
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agentogami.api import NEVER, EffectClass, ToolOutcome, ToolSpec, tool
from brain.ext.workspace import WorkspaceError

_WORKSPACE = Field(default=None, min_length=1, max_length=64, pattern=r"^ws_[0-9a-f]{12}$")


def _compact(schema):
    """The tool schema is sent in every request that offers the tool, inside the context budget: no titles."""
    schema.pop('title', None)
    for prop in schema.get('properties', {}).values():
        prop.pop('title', None)


class ListAgentsArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    after: str | None = _WORKSPACE        # the paging cursor: the `next` of the page before


class InboxArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)


class QualityArgs(BaseModel):
    # No titles (`_compact`), which pays for failed_from in the p13 request's tool ceiling
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True, json_schema_extra=_compact)
    workspace_id: str | None = _WORKSPACE  # required at Home; in a design conversation leave it out (its own agent)
    # The place (from 1) in the latest self-test's failed_cases to read in full from, when the first read had no room for all
    failed_from: int | None = Field(default=None, ge=1)


# Appendix B (docs/REFERENCE-PARAMETERS.md): NET-NEW action-card bounds (brain-first-studio §3.3).
MAX_ACTION_CARDS = 3
ACTION_LABEL_MAX = 60
ACTION_BRIEF_MAX = 2000
# The same fixed reason as the home reads' (agentogami/hosts/brain_home.py HOME_ONLY; a test pins that they are equal).
HOME_ONLY = "this design conversation reads only its own agent: the client's other agents and Inbox are read at the workspace home"

_PERSIAN_JOINERS = frozenset('\u200c\u200d')


class StartBuild(BaseModel):
    # One card: its `label` is the button's text and `brief` the client's own words, sent as their first message to the agent
    # the person's click makes.
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True, json_schema_extra=_compact)
    kind: Literal['start_build']
    label: str = Field(min_length=1, max_length=ACTION_LABEL_MAX)
    brief: str = Field(min_length=1, max_length=ACTION_BRIEF_MAX)

    @field_validator('label', 'brief')
    @classmethod
    def _not_blank(cls, text):
        if not text.strip():
            raise ValueError('a card holds text')
        return text

    @field_validator('label')
    @classmethod
    def _label_is_one_visible_line(cls, label):
        # A button's text never holds a control or format character: no newline, no bidi override (U+202E) that would reorder
        # what the person reads (Unicode categories Cc and Cf). The brief is the person's own words and may hold newlines.
        # U+200C and U+200D (Cf) stay allowed: Persian words need the zero-width non-joiner (Studio is en + fa).
        if any(unicodedata.category(ch) in ('Cc', 'Cf') and ch not in _PERSIAN_JOINERS for ch in label):
            raise ValueError('a card label holds no control or format character')
        return label


class OfferActionsArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True, json_schema_extra=_compact)
    cards: list[StartBuild] = Field(min_length=1, max_length=MAX_ACTION_CARDS)


def _home(ctx):
    from brain.bound_services import _BoundBrain, _BoundHome
    deps = ctx.deps
    home = deps.home if isinstance(deps, _BoundBrain) else deps
    if not isinstance(home, _BoundHome):
        raise WorkspaceError('the home tools require the authenticated host binding')
    return home


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


async def _answer(read):
    from brain.bound_services import HomeRefused
    try:
        value = await read
    except HomeRefused as refused:     # a fixed host reason; nothing was read past it
        return ToolOutcome.no_effect_failure(model_result=_json({'ok': False, 'error': str(refused)}))
    return ToolOutcome.success(model_result=_json({**value, 'untrusted': True}))


@tool(ToolSpec(name='list_my_agents', version='1', input_model=ListAgentsArgs, scopes=('tools.read',),
    effect=EffectClass.READ, approval=NEVER, untrusted=True))
async def list_my_agents(action, ctx):
    """The client's agents as Home shows them, 30 a page: workspace_id, name, status (draft, building, ready = built but not
    live yet, live, needs_you, unavailable), committed version, live_version (the version that serves; it can be an earlier one
    while the committed build waits for its own Go live), whether the client pressed Go live on the committed build (put_live;
    only status live means it serves) and on which channels. `next` is the cursor (pass it as after); none is the last page. Names are the
    client's data. Only at the workspace home."""
    return await _answer(_home(ctx).agents(action.prepared.args.get('after')))


@tool(ToolSpec(name='read_inbox_summary', version='1', input_model=InboxArgs, scopes=('tools.read',),
    effect=EffectClass.READ, approval=NEVER, untrusted=True))
async def read_inbox_summary(action, ctx):
    """What waits in the client's Inbox, 20 items at most: approvals and questions (agent, one line, how long waiting) and
    weekly-check alerts. Only the client answers them, on their cards. Only at the workspace home."""
    return await _answer(_home(ctx).inbox())


# Read_agent_quality gives every case of the latest
# self-test that did not pass, whole; the host fits the read under this less 1,000 (`brain_home.QUALITY_RESULT_BYTES`)
QUALITY_RESULT_TOKENS = 25_000


@tool(ToolSpec(name='read_agent_quality', version='1', input_model=QualityArgs, scopes=('tools.read',),
    effect=EffectClass.READ, approval=NEVER, untrusted=True, max_result_tokens=QUALITY_RESULT_TOKENS))
async def read_agent_quality(action, ctx):
    """The latest self-test of an agent's committed build: totals, every case that did not pass with its whole reasons, the
    previous build's totals, Go live gates, cost left, and whether a new self-test would be admitted. Read a result; never start
    a self-test to show one. At Home pass workspace_id; in a design conversation leave it out."""
    args = action.prepared.args
    return await _answer(_home(ctx).quality(args.get('workspace_id'), args.get('failed_from')))


@tool(ToolSpec(name='offer_actions', version='1', input_model=OfferActionsArgs, scopes=('tools.read',),
    effect=EffectClass.READ, approval=NEVER, untrusted=True))
async def offer_actions(action, ctx):
    """At the workspace home, for a new agent: 1 to 3 start_build cards (label: button text; brief: all they said: users,
    languages, document types, what to do when the answer is missing). Changes nothing."""
    home = _home(ctx)   # a card is shown to a person: the run must be the host's Home binding
    if home.workspace_id is not None:   # a design conversation is not offered this tool; a bound one still shows no card
        return ToolOutcome.no_effect_failure(model_result=_json({'ok': False, 'error': HOME_ONLY}))
    cards = [{'kind': card['kind'], 'label': card['label'], 'brief': card['brief']}
             for card in action.prepared.args['cards']]   # the prepared args are read-only views; copy the three fields
    return ToolOutcome.success(model_result=_json({'cards': cards, 'untrusted': True}))


# The turn guards (guards.py) wrap the body of each declared brain tool.
from brain.guards import guarded  # noqa: E402
list_my_agents = guarded(list_my_agents)
read_inbox_summary = guarded(read_inbox_summary)
# RF-23: at p12 its text also carries p11's core rule on progress questions and Studio's continue hand-off (tool_text.P12_ADDITIONS);
# at p10 and p11 `describe` leaves the docstring above as it is.
from brain.tool_text import describe  # noqa: E402
read_agent_quality = describe(guarded(read_agent_quality))
offer_actions = guarded(offer_actions)

HOME_TOOLS = ('list_my_agents', 'read_inbox_summary', 'read_agent_quality', 'offer_actions')
