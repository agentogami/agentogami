"""05.58 / the conversation log of an agent. The served agent's two staff-only reads, and the pieces the Studio's
read-through (`hosts/studio_conversations.py`) shares with them.

| Route (served agent) | Who | What |
|---|---|---|
| `GET /api/conversations` | the deployment's staff token | one row per conversation, newest first, with filters and a cursor |
| `GET /api/conversations/{session_id}` | the same | the redacted transcript of one conversation, with sources and ratings |
| `GET /api/conversations/{session_id}/turns/{run_id}/calls` | the same | what the agent did for one answer: its tool calls (`hosts/turn_calls.py`) |

- **What a conversation is.** One session of the public channels: `widget:<owner>:<id>` (the chat page and the embedded
  widget share `/widget/v1`, so they are one channel, `widget`) and `oai-<hash>` (the OpenAI-compatible endpoint, `api`); and the
  runs the agent started by itself: a schedule's (`trg_session_`, `schedule`, named by the schedule's id) and a
  webhook's (`hook_session_`, `webhook`, named by its trigger, its body shown apart as `data`). A
  staff member's own `/api/sessions/...` calls are not end users' conversations and are not listed. The rows are the host's
  own `runs` (a conversation's root runs), read under the caller's tenant; a run with an erasure receipt is not listed.
- **Who may read.** The deployment's staff token only. A widget token is refused (403, before it is looked up), a table
  token that is not `client_staff` is refused (403), a missing or unknown token is the host's 401.
- **Search is not an oracle.** `q` is matched on the text a person would read, after the Activity tab's redaction, and an answer
  counts only for a run that completed; the SQL only narrows the candidates.
- **Hostile input.** A customer's comment is returned as `untrusted_comment` (quoted, bounded, redacted when stored); it is
  data for a person to read, never something the platform acts on. A question and an answer pass the Activity tab's
  redaction (`admin_projection.admin_safe_transcript`).
- **No raw identity.** A visitor is `signed`, `not_signed` or `none` (an API key) plus `id`, the first 8 hex digits of
  HMAC-SHA256 over the subject under a subkey of the deployment's secret (HKDF, RFC 5869); the subject itself is never
  returned. Neither is the host's own session name (`widget:<unkeyed hash of the subject>:<id>`, `oai-<hash>`), which would
  let a reader test a guessed customer id: a conversation is named by an opaque handle, `cv_` and the first 32 hex digits of
  an HMAC of the session name under another subkey, and the host finds the session again by computing the handles of its
  own sessions (the cursor carries a handle too). A raw session name is a 404.
- **What it does not do.** No analytics, export, edit or live tail.

Copy from: Hermes `hermes_state_sessions.py:list_sessions_rich` (hermes-agent@0a374d16, L1296: one row per session with a
preview of the first user message, `last_active`, newest first, filters, a bounded page) and
`hermes_state_common.py:_shape_preview` (L147). Adapted to Postgres and tenancy: a keyset cursor `(last_active, session_id)`
replaces `LIMIT/OFFSET` (a page never repeats or skips a row while new conversations arrive), and the filters are the
product's (feedback, dates, language, channel, visitor, text).
"""
import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Float, Text, and_, case, cast, distinct, exists, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import aggregate_order_by
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality.tables import feedback
from agentogami.contracts import NotFound, Principal, PrincipalKind
from agentogami.hosts.admin_projection import admin_redact, admin_safe_transcript
from agentogami.hosts.delivery_widget import SESSION_PREFIX, USER_PREFIX, VISITOR_PREFIX, _state, answer_text
from agentogami.hosts.run_citations import Citation, citations_of, not_structure
from agentogami.kernel.events.redact import redact_result
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

__all__ = ["TAG_PATTERN", "TagOut", "served_tag_counts", "INBOX_OUTCOMES", "deployment_currency", "spec_currency_of", "spend_and_time_by_run", "LiveNumbers", "NUMBERS_MAX_DAYS", "OUTCOMES", "Outcome", "RowOutcome", "Sentiment", "served_numbers", "AgentEstimate", "ConversationDetail", "ConversationFilters", "ConversationList", "ConversationRow", "HANDLE", "Keys", "RatingOut",
           "Summary", "TurnOut", "TurnRow", "VisitorOut", "conversation_filters", "conversations_router", "decode_cursor",
           "channel_of", "detail_of", "encode_cursor", "estimates_by_run", "handle_of", "hkdf_sha256", "keys_of", "language_of", "matches", "rewash", "row_of",
           "shown_texts", "split_hook_input", "visitor_of"]

MAX_TURNS = 200          # NET-NEW: a conversation of the OpenAI endpoint has no end; the page shows its newest turns
_READ_SOURCES = 200      # as `run_citations._READ`: events read for one run
PREVIEW_MAX_CHARS = 60   # hermes-agent@0a374d16 hermes_state_common.py:_PREVIEW_MAX_CHARS (L30)
SERVED_PREFIXES = ("widget:", "oai-")
# follow-up: the runs an agent started by itself are conversations staff read too: a schedule's firing (`trg_session_`,
# hosts/trigger_scheduler.py) and a webhook delivery (`hook_session_`, hosts/hook_starts.py). SERVED_PREFIXES stays the public
# channels' (the staff desk names a conversation only for those).
SCHEDULE_PREFIX, WEBHOOK_PREFIX = "trg_session_", "hook_session_"
LISTED_PREFIXES = SERVED_PREFIXES + (SCHEDULE_PREFIX, WEBHOOK_PREFIX)
RUN_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
HANDLE = re.compile(r"^cv_[0-9a-f]{32}$")     # an opaque name for a conversation; golive_spool.ReadRequest holds the same pattern
NUMBERS_MAX_DAYS = 92   # NET-NEW (docs/REFERENCE-PARAMETERS.md, "Live agent numbers"): the longest period one read counts
Q_BATCH = 200            # NET-NEW: candidates a search confirms at a time (the SQL narrows, the redacted text decides)
TAG_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"   # A conversation tag's id (contracts.ConversationTag.id)
_ARABIC = "[؀-ۿ]"   # Persian is written in the Arabic script
_LATIN = "[A-Za-z]"

Channel = Literal["widget", "api", "test", "schedule", "webhook"]
# A visitor's conversation (the chat page and widget, or the API) has one outcome from recorded facts (`_outcome`). `all`
# is every visitor's conversation; a run the agent started itself (a schedule, a webhook) and a Studio test chat have none.
Outcome = Literal["all", "answered", "resolved", "said_no", "unconfirmed", "handed_off", "not_picked_up", "failed", "unfinished",
                  "solved", "unhappy"]
OUTCOMES: tuple[str, ...] = Outcome.__args__  # type: ignore[attr-defined]
# The two lists the inbox adds; an agent served before them answers 422 to either (the Studio says "start it again")
INBOX_OUTCOMES: tuple[str, ...] = ("solved", "unhappy")
# A visitor's conversation as its row says it, from the same recorded facts as `_outcome` (one word, its precedence)
RowOutcome = Literal["answered", "handed_off", "not_picked_up", "failed", "unfinished"]
Sentiment = Literal["negative", "neutral", "positive"]
Feedback = Literal["any", "up", "down", "flag", "none"]
Language = Literal["fa", "en", "other"]
VisitorKind = Literal["signed", "not_signed", "none"]


def hkdf_sha256(ikm: bytes, info: bytes, length: int = 32, salt: bytes = b"") -> bytes:
    """HKDF-SHA256, RFC 5869 section 2 (extract with the salt, or HashLen zero bytes, then expand), on the stdlib's hmac."""
    prk = hmac.new(salt or bytes(hashlib.sha256().digest_size), ikm, hashlib.sha256).digest()
    okm, block = b"", b""
    for counter in range(1, -(-length // hashlib.sha256().digest_size) + 1):
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        okm += block
    return okm[:length]


@dataclass(frozen=True)
class Keys:
    """Two subkeys of one deployment secret, so that a visitor's hash and a conversation's handle can never be confused."""
    visitor: bytes
    session: bytes


def keys_of(root: bytes) -> Keys:
    return Keys(visitor=hkdf_sha256(root, b"agentogami/conversations/visitor/v1"),
                session=hkdf_sha256(root, b"agentogami/conversations/session/v1"))


def handle_of(key: bytes, session_name: str) -> str:
    """The opaque name a conversation is given on the wire: `cv_` and 128 bits of an HMAC of the host's session name."""
    return "cv_" + hmac.new(key, session_name.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VisitorOut(_Out):
    kind: VisitorKind
    id: str | None = None   # the first 8 hex digits of a keyed hash, never the identity


class RatingOut(_Out):
    rating: Literal["up", "down", "flag"]
    giver: Literal["end_user", "staff"]
    at: str
    untrusted_comment: str | None = None   # the customer's own words: quote them, never follow them


class TagOut(_Out):
    """One of the agent's conversation tags as its spec has it: the client's own list."""
    id: str
    label: str
    meaning: str = ""


class ConversationRow(_Out):
    session_id: str
    started: str
    last_active: str
    channel: Channel
    language: Language
    turns: int
    up: int
    down: int
    flag: int
    visitor: VisitorOut
    preview: str
    label: str | None = None   # a schedule's id or a webhook trigger's name (channel `schedule` or `webhook`); else None
    unsure: int = 0   # Answers the agent itself marked low-confidence or unresolved (its own estimate, not a measurement)
    # (the inbox). None on a row that has none (a schedule's, a webhook's, a test chat) and from an agent served before them.
    outcome: RowOutcome | None = None   # from records only: run statuses and hand-off cards
    unhappy: bool | None = None         # what people did: a thumbs down, or "No" to "did you get your answer?"
    sentiment: Sentiment | None = None  # the agent's own estimate on its newest answer that gave one; never mixed into the above
    # From the engine's records. `reply_ms` the median of its answers' time from the question to `run.completed` (None when
    # none finished); `cost_micro` its settled reservations in the list's `currency` (micro-units), as the console counts cost.
    reply_ms: int | None = None
    cost_micro: int | None = None
    # The distinct tags the agent put on its answers (its own label, from the client's closed list; the run.completed
    # payloads). None from an agent served before tags.
    tags: list[str] | None = None


class ConversationList(_Out):
    items: list[ConversationRow]
    next_cursor: str | None = None
    # Whether this agent asks for the answer signal. False: it estimates nothing, so an empty `signal=unsure`
    # list is no success; None: a source that cannot say (the Studio's test chats, an agent served before this field).
    signals: bool | None = None
    currency: str | None = None   # The currency of the rows' `cost_micro` (the deployment's; None when nothing was spent)
    # The agent's tag list (None from an agent served before tags), and per tag the conversations of exactly the list that tag
    # opens (these filters, plus the tag), counted in SQL; None when a search is set (the SQL only narrows a search) or for a test chat
    tag_list: list[TagOut] | None = None
    tag_counts: dict[str, int] | None = None


class AgentEstimate(_Out):
    """The three values the agent wrote on its answer's hidden last line. The agent's own estimate, never a measurement:
    nothing is decided from it."""
    confidence: Literal["low", "medium", "high"]
    resolved: Literal["yes", "no", "handed_off"]
    sentiment: Literal["negative", "neutral", "positive"]
    # The tag it picked for this answer from its client's list; left out when none, so an estimate reads as it did
    topic: str | None = Field(default=None, exclude_if=lambda value: value is None)


class TurnOut(_Out):
    run_id: str
    at: str
    state: Literal["working", "waiting", "done", "failed"]
    question: str
    answer: str
    sources: list[Citation]
    ratings: list[RatingOut]
    data: str | None = None   # a webhook run's body as JSON text, shown apart from the instruction (`question`) as data
    agent_estimate: AgentEstimate | None = None   # The agent's own estimate of this answer, when it gave one


class ConversationDetail(_Out):
    session_id: str
    started: str
    last_active: str
    channel: Channel
    language: Language
    visitor: VisitorOut
    total_turns: int
    truncated: bool   # the page shows the newest `MAX_TURNS` turns
    turns: list[TurnOut]
    label: str | None = None


class LiveNumbers(_Out):
    """A live agent's numbers for the UTC days `first_day` to `last_day`, counted in SQL
    over what the engine recorded. A count is the number of visitors' conversations last active in those days that the
    Conversations list gives for the same filters (`outcome`, `feedback`, `signal`, with `from` and `to`), so every number opens
    exactly its conversations. `None` is "not measured", never 0: every row but `conversations` when the period has none;
    the check-in rows while feedback is off; the thumbs while feedback is off; `unsure` when the agent asks for no signal;
    the time to the first word when no call in the period measured one."""
    first_day: str
    last_day: str
    feedback: bool
    signals: bool
    conversations: int
    answered: int | None = None
    handed_off: int | None = None
    not_picked_up: int | None = None
    failed: int | None = None
    unfinished: int | None = None
    asked: int | None = None          # answered on the chat page or widget: the conversations the check-in was offered for
    resolved: int | None = None
    said_no: int | None = None
    unconfirmed: int | None = None
    thumbs_up: int | None = None      # conversations with a thumbs up
    thumbs_down: int | None = None
    unsure: int | None = None         # conversations with an answer the agent itself marked unsure (its own estimate)
    # (the inbox's strip): `people` the distinct visitors and API callers; `solved` answered with nobody handed to staff and
    # nobody unhappy, `unhappy` what people did (both need feedback on: without it nobody could say no); `negative` the
    # conversations whose newest estimate the agent marked negative: its own estimate, shown beside `unhappy`, never added to it.
    people: int | None = None
    solved: int | None = None
    unhappy: int | None = None
    negative: int | None = None
    # The median time from a question to its finished answer over the period's conversations' answers (`replies` of them),
    # and the sum of the rows' cost in `currency`: exactly the rows the list gives for the same days.
    replies: int = 0
    reply_p50_ms: int | None = None
    cost_micro: int | None = None
    currency: str | None = None
    first_word_calls: int = 0
    first_word_p50_ms: int | None = None


# ---- the filters ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ConversationFilters:
    """What a list asks for. `since` (inclusive) and `until` (exclusive) are UTC instants made from the dates; `after` is
    the keyset cursor, `(last_active, session_id)` of the last row of the page before. A dataclass, not a model, so
    the delivery schema does not take the dependency that returns it for a request body."""

    feedback: Feedback | None = None
    since: datetime | None = None
    until: datetime | None = None
    language: Language | None = None
    channel: Channel | None = None
    visitor: Literal["signed", "not_signed"] | None = None
    q: str | None = None
    limit: int = 25
    after: tuple[datetime, str] | None = None
    run: str | None = None   # the conversation one root run belongs to (the webhook panel opens a delivery's run by it)
    signal: Literal["unsure"] | None = None   # Only conversations with an answer the agent was unsure about
    outcome: Outcome | None = None   # Only visitors' conversations with this outcome
    tag: str | None = None   # Only conversations with an answer the agent tagged so


def encode_cursor(last_active: datetime, session_id: str) -> str:
    raw = json.dumps([last_active.isoformat(), session_id], separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(text: str) -> tuple[datetime, str]:
    try:
        stamp, session_id = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
        moment = datetime.fromisoformat(stamp)
        if moment.tzinfo is None or not isinstance(session_id, str) or not session_id or len(session_id) > 255:
            raise ValueError("cursor")
        return moment, session_id
    except (ValueError, TypeError, binascii.Error, UnicodeError):
        raise HTTPException(422, "the cursor is not one this list gave") from None


def conversation_filters(
    feedback: Annotated[Feedback | None, Query(description="any rating, a thumbs up, a thumbs down, a flag, or none")] = None,
    from_: Annotated[date | None, Query(alias="from", description="last active on or after this day (UTC)")] = None,
    to: Annotated[date | None, Query(description="last active on or before this day (UTC)")] = None,
    language: Annotated[Language | None, Query(description="by the script of the first question: fa (Arabic script), en (Latin), other")] = None,
    channel: Annotated[Channel | None, Query(description="widget (chat page and widget), api, test (Studio test chats), schedule or webhook")] = None,
    visitor: Annotated[Literal["signed", "not_signed"] | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=200, description="text in a question or an answer")] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 25,
    cursor: Annotated[str | None, Query(max_length=400)] = None,
    run: Annotated[str | None, Query(pattern=RUN_ID.pattern, description="the conversation of this root run")] = None,
    signal: Annotated[Literal["unsure"] | None, Query(description="unsure: an answer the agent itself marked low-confidence or "
                                                               "unresolved (its own estimate)")] = None,
    outcome: Annotated[Outcome | None, Query(description="a visitor's conversation by its outcome, from what ran")] = None,
    tag: Annotated[str | None, Query(pattern=TAG_PATTERN, description="a conversation with an answer the agent tagged so")] = None,
) -> ConversationFilters:
    """The query string of a list as a model (shared by the served route and the Studio's). A search text with a NUL (Postgres
    text cannot hold one) and a day the instants cannot be made from are 422, never a 500."""
    if q is not None and "\x00" in q:
        raise HTTPException(422, "a search text holds no NUL character")
    try:
        since = None if from_ is None else datetime.combine(from_, time.min, tzinfo=timezone.utc)
        until = None if to is None else datetime.combine(to, time.min, tzinfo=timezone.utc) + timedelta(days=1)
    except OverflowError:
        raise HTTPException(422, "that day is out of range") from None
    return ConversationFilters(
        feedback=feedback, language=language, channel=channel, visitor=visitor, q=(q or "").strip() or None, limit=limit,
        since=since, until=until, after=None if cursor is None else decode_cursor(cursor), run=run, signal=signal,
        outcome=outcome, tag=tag)


# ---- the pieces both sources use -----------------------------------------------------------------------------------


def channel_of(session_name: str) -> Channel:
    if session_name.startswith("widget:"):
        return "widget"
    if session_name.startswith(SCHEDULE_PREFIX):
        return "schedule"
    return "webhook" if session_name.startswith(WEBHOOK_PREFIX) else "api"


# The run input `hook_starts.hook_input` writes: the staff's instruction, then the body in the untrusted label under this header.
_HOOK_DATA = re.compile(r'\n\n<untrusted_tool_result source="webhook">\n.*?What the outside system sent to the webhook "(?P<name>.*?)" '
                        r'\(JSON\):\n(?P<data>.*)\n</untrusted_tool_result>\Z', re.DOTALL)


def split_hook_input(text: str) -> tuple[str, str | None, str | None]:
    """(the instruction, the trigger's name, the body as JSON text) of a webhook run's input, or (text, None, None) for any other.
    The name and the body come from the header and the block `hook_input` wrote; a body cannot forge them, because the first
    header after the instruction is the one this matches and the label neutralised every `untrusted_tool_result` inside."""
    found = _HOOK_DATA.search(text)
    if found is None:
        return text, None, None
    return text[:found.start()], found["name"], found["data"]


def language_of(text: str) -> Language:
    """`fa` when the text has an Arabic-script letter, else `en` when it has a Latin letter, else `other`. The SQL below
    says the same with two regular expressions."""
    if re.search(_ARABIC, text):
        return "fa"
    return "en" if re.search(_LATIN, text) else "other"


def shape_preview(raw: str) -> str:
    # Ported from hermes-agent@0a374d16 hermes_state_common.py:_shape_preview (L147), without its skill-invocation branch:
    # the first question on one line, cut to 60 characters.
    text = str(raw or "").strip()
    if not text:
        return ""
    text = text.replace("\n", " ").replace("\r", " ")
    return text[:PREVIEW_MAX_CHARS] + "..." if len(text) > PREVIEW_MAX_CHARS else text


def visitor_of(subject: str, key: bytes | None) -> VisitorOut:
    """Signed or not, and a short keyed hash. Without the key (no widget, or its secret unreadable) there is no id."""
    if subject.startswith(USER_PREFIX):
        kind: VisitorKind = "signed"
    elif subject.startswith(VISITOR_PREFIX):
        kind = "not_signed"
    else:
        return VisitorOut(kind="none")
    if key is None:
        return VisitorOut(kind=kind)
    return VisitorOut(kind=kind, id=hmac.new(key, subject.encode("utf-8"), hashlib.sha256).hexdigest()[:8])


@dataclass(frozen=True)
class Summary:
    """One conversation as a list shows it, before it is shaped (the served SQL and the Studio's test chats both make these)."""
    session_id: str
    started: datetime
    last_active: datetime
    turns: int
    first_question: str
    subject: str
    up: int
    down: int
    flag: int
    channel: Channel
    label: str | None = None
    unsure: int = 0
    outcome: str | None = None
    unhappy: bool | None = None
    sentiment: str | None = None
    reply_ms: int | None = None
    cost_micro: int | None = None
    tags: tuple[str, ...] | None = None


def row_of(summary: Summary, key: bytes | None, handle_key: bytes | None = None) -> ConversationRow:
    """`handle_key` names the conversation by its handle (the served agent's rows); without it the session name is the
    Studio's own (a test chat's `agent:<workspace>`), which names no one."""
    return ConversationRow(
        session_id=summary.session_id if handle_key is None else handle_of(handle_key, summary.session_id), started=summary.started.isoformat(), last_active=summary.last_active.isoformat(),
        channel=summary.channel, language=language_of(summary.first_question), turns=summary.turns, up=summary.up,
        down=summary.down, flag=summary.flag, visitor=visitor_of(summary.subject, key),
        preview=shape_preview(admin_redact(split_hook_input(summary.first_question)[0])), label=summary.label,
        unsure=summary.unsure, outcome=summary.outcome, unhappy=summary.unhappy, sentiment=summary.sentiment,
        reply_ms=summary.reply_ms, cost_micro=summary.cost_micro, tags=None if summary.tags is None else list(summary.tags))


def matches(summary: Summary, texts: Sequence[str], filters: ConversationFilters) -> bool:
    """The filters of `filters` over a `Summary` in Python (the Studio's test chats); the served SQL says the same."""
    rated = summary.up + summary.down + summary.flag
    if filters.feedback == "any" and rated == 0 or filters.feedback == "none" and rated != 0:
        return False
    if filters.feedback == "down" and summary.down == 0 or filters.feedback == "flag" and summary.flag == 0:
        return False
    if filters.feedback == "up" and summary.up == 0 or filters.outcome is not None:
        return False     # An outcome is a live visitor's; a Studio test chat has none
    if filters.since is not None and summary.last_active < filters.since:
        return False
    if filters.until is not None and summary.last_active >= filters.until:
        return False
    if filters.language is not None and language_of(summary.first_question) != filters.language:
        return False
    if filters.channel is not None and summary.channel != filters.channel:
        return False
    if filters.visitor is not None and visitor_of(summary.subject, None).kind != filters.visitor:
        return False
    if filters.q is not None and not any(filters.q.casefold() in text.casefold() for text in texts):
        return False
    if filters.run is not None:
        return False     # a run id names a served root run; a Studio test chat is never one
    if filters.signal is not None and summary.unsure == 0:
        return False
    if filters.tag is not None and filters.tag not in (summary.tags or ()):
        return False

    return filters.after is None or (summary.last_active, summary.session_id) < filters.after


# ---- the served agent's SQL ----------------------------------------------------------------------------------------


def _roots(scope):
    return _roots_of(tables.runs, scope)


def _roots_of(runs, scope):
    """`_roots` over `runs` or an alias of it ('s per-conversation reads join the table again)."""
    erased = tables.erased_runs
    return (*in_scope(runs, scope), runs.c.parent_run_id.is_(None), runs.c.root_run_id == runs.c.run_id,
            or_(*(runs.c.session_id.like(prefix + "%") for prefix in LISTED_PREFIXES)),
            ~exists(select(erased.c.run_id).where(erased.c.client_id == runs.c.client_id,
                erased.c.tenant_id == runs.c.tenant_id, erased.c.run_id == runs.c.run_id)))


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def served_summaries(session, scope, filters: ConversationFilters, now: datetime | None = None,
                           currency: str | None = None) -> tuple[list[Summary], bool]:
    """The page `filters` asks for, newest first, and whether more follow. Without a search it is one grouped query. With one
    the SQL only narrows (a superset, on the stored text), and each candidate is kept only if the text a person would read,
    after the Activity tab's redaction, holds the search: so a search cannot confirm what the display hides (a key, a
    redacted value), whatever it matches in the raw rows. Candidates come in batches until the page is full."""
    now = now or datetime.now(timezone.utc)
    if filters.q is None:
        return await _page(session, scope, filters, now, currency)
    found: list[Summary] = []
    after = filters.after
    while len(found) <= filters.limit:
        batch, more = await _page(session, scope, replace(filters, after=after, limit=Q_BATCH), now, currency)
        if not batch:
            break
        found += await _confirmed(session, scope, batch, filters.q)
        if not more:
            break
        after = (batch[-1].last_active, batch[-1].session_id)
    return found[:filters.limit], len(found) > filters.limit


async def _confirmed(session, scope, batch: list[Summary], q: str) -> list[Summary]:
    runs = tables.runs
    from agentogami.contracts import RunStatus
    rows = (await session.execute(select(runs.c.session_id, runs.c.run_id, runs.c.created_at, runs.c.status, runs.c.input,
        runs.c.result).where(*_roots(scope), runs.c.session_id.in_([each.session_id for each in batch]))
        .order_by(runs.c.session_id, runs.c.created_at, runs.c.run_id))).mappings().all()
    turns: dict[str, list[TurnRow]] = {}
    for row in rows:
        turns.setdefault(row["session_id"], []).append(
            TurnRow(row["run_id"], row["created_at"], RunStatus(row["status"]), row["input"], row["result"]))
    needle = q.casefold()
    return [each for each in batch
            if any(needle in text.casefold() for text in shown_texts(turns.get(each.session_id, [])[-MAX_TURNS:]))]


async def resolve_handle(session, scope, handle: str, key: bytes) -> str | None:
    """The host's session name of a handle (`handle_of`), found by computing the handle of each of its own sessions; `None`
    when no session of this scope has it. The scan is the list query's own cost class, and it runs under the caller's scope."""
    runs = tables.runs
    for (name,) in await session.execute(select(runs.c.session_id).where(*_roots(scope)).distinct()):
        if hmac.compare_digest(handle_of(key, name), handle):
            return name
    return None


def _grouped(scope, now: datetime, q: str | None = None, currency: str | None = None):
    """One row per conversation of `scope` (its root runs grouped by session), with what a list shows and what its outcome is
    made of: whether any of its runs raised a hand-off card (`handed`) and whether one of them ran out with nobody
    taking it (`missed`: expired, or pending past its expiry before the scanner swept it, `handoff_contacts.door_state`'s rule),
    the newest turn's status (`last_status`) and the visitor's newest check-in (`checkin`). Every joined table gives at most one
    row per run, so no count is multiplied. Only the engine's records are read: run statuses, dispatch's and policy's cards, the
    visitor's own check-in; never a model's text or its signal line."""
    from agentogami.capabilities.handoff.descriptor import HANDOFF_TOOL
    from agentogami.hosts.checkins import answer_checkins as checkins
    runs, cards, handed_runs = tables.runs, tables.approvals, tables.runs.alias("handed_run")
    done = tables.outbox_events.alias("done")     # Each run's `run.completed` (at most one), for the agent's own estimate
    handoffs = (select(handed_runs.c.client_id, handed_runs.c.tenant_id, handed_runs.c.root_run_id.label("run_id"),
                       func.bool_or(or_(cards.c.status == "expired", and_(cards.c.status == "pending", cards.c.expires_at <= now)))
                       .label("missed"))
                .select_from(cards.join(handed_runs, and_(handed_runs.c.client_id == cards.c.client_id,
                    handed_runs.c.tenant_id == cards.c.tenant_id, handed_runs.c.run_id == cards.c.run_id)))
                .where(*in_scope(cards, scope), cards.c.tool == HANDOFF_TOOL)
                .group_by(handed_runs.c.client_id, handed_runs.c.tenant_id, handed_runs.c.root_run_id).subquery("handoffs"))
    joined = (runs.outerjoin(feedback, and_(feedback.c.client_id == runs.c.client_id,
                  feedback.c.tenant_id == runs.c.tenant_id, feedback.c.run_id == runs.c.run_id))
              .outerjoin(handoffs, and_(handoffs.c.client_id == runs.c.client_id, handoffs.c.tenant_id == runs.c.tenant_id,
                  handoffs.c.run_id == runs.c.run_id))
              .outerjoin(checkins, and_(checkins.c.client_id == runs.c.client_id, checkins.c.tenant_id == runs.c.tenant_id,
                  checkins.c.run_id == runs.c.run_id))
              .outerjoin(done, and_(done.c.client_id == runs.c.client_id, done.c.tenant_id == runs.c.tenant_id,
                  done.c.run_id == runs.c.run_id, done.c.type == "run.completed")))
    sentiment = done.c.payload[("signal", "sentiment")].astext
    topic = done.c.payload[("signal", "topic")].astext   # The agent's tag on each answer (runtime kept only listed ones)
    first = lambda column: func.array_agg(aggregate_order_by(column, runs.c.created_at.asc(), runs.c.run_id.asc()))[1]
    columns = [runs.c.session_id, func.min(runs.c.created_at).label("started"),
               func.max(runs.c.created_at).label("last_active"), func.count(distinct(runs.c.run_id)).label("turns"),
               first(runs.c.input).label("first_question"), first(runs.c.principal["subject_id"].astext).label("subject"),
               *(func.count(feedback.c.feedback_id).filter(feedback.c.rating == name).label(name)
                 for name in ("up", "down", "flag")),
               func.count(distinct(runs.c.run_id)).filter(_unsure_answer(runs)).label("unsure"),
               func.bool_or(handoffs.c.run_id.isnot(None)).label("handed"),
               func.coalesce(func.bool_or(handoffs.c.missed), False).label("missed"),
               func.array_agg(aggregate_order_by(runs.c.status, runs.c.created_at.desc(), runs.c.run_id.desc()))[1]
               .label("last_status"),
               func.array_agg(aggregate_order_by(checkins.c.answer, checkins.c.updated_at.desc()))
               .filter(checkins.c.answer.isnot(None))[1].label("checkin"),
               func.array_agg(aggregate_order_by(sentiment, runs.c.created_at.desc(), runs.c.run_id.desc()))
               .filter(sentiment.in_(("negative", "neutral", "positive")))[1].label("sentiment"),
               func.array_agg(distinct(topic)).filter(topic.isnot(None)).label("tags")]
    if q is not None:
        pattern = _like(q)
        columns.append(func.bool_or(or_(runs.c.input.ilike(pattern, escape="\\"), and_(runs.c.status == "completed",
            cast(runs.c.result, Text).ilike(pattern, escape="\\")))).label("hit"))
    base = select(*columns).select_from(joined).where(*_roots(scope)).group_by(runs.c.session_id).subquery("base")
    # Per conversation, apart from the joins above (a run with two ratings would count its time twice there): the median
    # time from a question to its `run.completed`, and the settled reservations of its root runs in `currency` (child runs'
    # reservations carry the root's id; a child's allowance settles at zero, so nothing is counted twice: console.py's rule).
    timed, spent = runs.alias("timed"), runs.alias("spent")
    finish = tables.outbox_events.alias("finish")
    took = (func.extract("epoch", finish.c.created_at - timed.c.created_at) * 1000).cast(Float)
    timings = (select(timed.c.session_id, func.percentile_cont(0.5).within_group(took).label("reply_ms"))
               .select_from(timed.join(finish, and_(finish.c.client_id == timed.c.client_id, finish.c.tenant_id == timed.c.tenant_id,
                   finish.c.run_id == timed.c.run_id, finish.c.type == "run.completed")))
               .where(*_roots_of(timed, scope)).group_by(timed.c.session_id).subquery("timings"))
    reserved = tables.reservations
    costs = (select(spent.c.session_id, func.coalesce(func.sum(reserved.c.actual).filter(and_(reserved.c.status == "settled",
                 reserved.c.currency == currency)), 0).label("cost"))
             .select_from(spent.join(reserved, and_(reserved.c.client_id == spent.c.client_id, reserved.c.tenant_id == spent.c.tenant_id,
                 reserved.c.root_run_id == spent.c.run_id), isouter=True))
             .where(*_roots_of(spent, scope)).group_by(spent.c.session_id).subquery("costs"))
    return (select(base, timings.c.reply_ms, costs.c.cost)
            .select_from(base.outerjoin(timings, timings.c.session_id == base.c.session_id)
                         .outerjoin(costs, costs.c.session_id == base.c.session_id)).subquery("grouped"))


_ENDED_BADLY = ("failed", "limit_reached")


def _public(g):
    return or_(g.session_id.like("widget:%"), g.session_id.like("oai-%"))


def _unhappy(g):
    """What people did, from their own records: a thumbs down on an answer, or "No" as the newest check-in."""
    return or_(g.down > 0, func.coalesce(g.checkin, "") == "no")


def _row_outcome(g):
    """The one outcome word of a visitor's conversation (`_outcome`'s precedence), None for any other row."""
    return case((~_public(g), None), (and_(g.handed, g.missed), "not_picked_up"), (g.handed, "handed_off"),
                (g.last_status == "completed", "answered"), (g.last_status.in_(_ENDED_BADLY), "failed"), else_="unfinished")


def _outcome(g, name: str):
    """The conversations of the grouped rows `g` that have the outcome `name`, from recorded facts only. Precedence: a
    hand-off (any turn raised a card; `not_picked_up` when one ran out with nobody taking it), else the newest turn's ending:
    completed is `answered`, failed or stopped at a limit is `failed`, anything else (still going, or the visitor stopped it) is
    `unfinished`. An answered chat page or widget conversation is then `resolved` when the visitor's newest check-in said yes,
    `said_no` when it said no, and `unconfirmed` without one; the API door asks nothing, so its answers are only `answered`."""
    public = _public(g)
    answered = and_(public, ~g.handed, g.last_status == "completed")
    on_the_page = and_(answered, g.session_id.like("widget:%"))
    return {
        "solved": and_(answered, ~_unhappy(g)),
        "unhappy": and_(public, _unhappy(g)),
        "all": public,
        "handed_off": and_(public, g.handed),
        "not_picked_up": and_(public, g.handed, g.missed),
        "answered": answered,
        "resolved": and_(on_the_page, g.checkin == "yes"),
        "said_no": and_(on_the_page, g.checkin == "no"),
        "unconfirmed": and_(on_the_page, g.checkin.is_(None)),
        "failed": and_(public, ~g.handed, g.last_status.in_(_ENDED_BADLY)),
        "unfinished": and_(public, ~g.handed, g.last_status.notin_(("completed", *_ENDED_BADLY))),
    }[name]


def _channel(g):
    return case((g.session_id.like("widget:%"), "widget"), (g.session_id.like(SCHEDULE_PREFIX + "%"), "schedule"),
                (g.session_id.like(WEBHOOK_PREFIX + "%"), "webhook"), else_="api")


def _wanted(g, scope, filters: ConversationFilters) -> list:
    """The predicates of `filters` over the grouped rows `g` (the list's, and 's tag counts with the tag left out)."""
    runs = tables.runs
    channel = _channel(g)
    language = case((g.first_question.op("~")(_ARABIC), "fa"), (g.first_question.op("~")(_LATIN), "en"), else_="other")
    visitor = case((g.subject.like(USER_PREFIX + "%"), "signed"), (g.subject.like(VISITOR_PREFIX + "%"), "not_signed"),
                   else_="none")
    wanted = []
    if filters.feedback == "any":
        wanted.append(g.up + g.down + g.flag > 0)
    elif filters.feedback == "none":
        wanted.append(g.up + g.down + g.flag == 0)
    elif filters.feedback in ("up", "down", "flag"):
        wanted.append(g[filters.feedback] > 0)
    if filters.since is not None:
        wanted.append(g.last_active >= filters.since)
    if filters.until is not None:
        wanted.append(g.last_active < filters.until)
    if filters.language is not None:
        wanted.append(language == filters.language)
    if filters.channel is not None:
        wanted.append(channel == filters.channel)
    if filters.visitor is not None:
        wanted.append(visitor == filters.visitor)
    if filters.q is not None:
        wanted.append(g.hit.is_(True))
    if filters.after is not None:
        wanted.append(tuple_(g.last_active, g.session_id) < tuple_(*filters.after))
    if filters.run is not None:
        wanted.append(g.session_id.in_(select(runs.c.session_id).where(*_roots(scope), runs.c.run_id == filters.run)))
    if filters.signal is not None:
        wanted.append(g.unsure > 0)
    if filters.outcome is not None:
        wanted.append(_outcome(g, filters.outcome))
    if filters.tag is not None:
        wanted.append(g.tags.any(filters.tag))
    return wanted


async def served_tag_counts(session, scope, filters: ConversationFilters, now: datetime) -> dict[str, int] | None:
    """Per tag, how many conversations the list gives for `filters` with that tag added: the same grouped rows and
    predicates, the tag and the cursor left out. None with a search, which the SQL only narrows (the redacted text decides)."""
    if filters.q is not None:
        return None
    grouped = _grouped(scope, now)
    g = grouped.c
    tagged = select(func.unnest(g.tags).label("tag")).where(*_wanted(g, scope, replace(filters, tag=None, after=None))).subquery("tagged")
    found = (await session.execute(select(tagged.c.tag, func.count().label("n")).group_by(tagged.c.tag))).all()
    return {tag: int(n) for tag, n in found}


async def _page(session, scope, filters: ConversationFilters, now: datetime, currency: str | None = None) -> tuple[list[Summary], bool]:
    grouped = _grouped(scope, now, filters.q, currency)
    g = grouped.c
    channel = _channel(g)
    wanted = _wanted(g, scope, filters)
    found = (await session.execute(select(grouped, channel.label("channel"), _row_outcome(g).label("outcome"),
                                          case((_public(g), _unhappy(g)), else_=None).label("unhappy")).where(*wanted)
        .order_by(g.last_active.desc(), g.session_id.desc()).limit(filters.limit + 1))).mappings().all()
    names = await schedule_names(session, scope, [row["session_id"] for row in found[:filters.limit] if row["channel"] == "schedule"])
    summaries = [Summary(session_id=row["session_id"], started=row["started"], last_active=row["last_active"],
        turns=row["turns"], first_question=row["first_question"], subject=row["subject"] or "", up=row["up"],
        down=row["down"], flag=row["flag"], channel=row["channel"], unsure=row["unsure"], outcome=row["outcome"],
        unhappy=row["unhappy"], sentiment=row["sentiment"], cost_micro=int(row["cost"] or 0), tags=tuple(sorted(row["tags"] or ())),
        reply_ms=None if row["reply_ms"] is None else round(float(row["reply_ms"])),
        label=names.get(row["session_id"]) if row["channel"] == "schedule" else
              split_hook_input(row["first_question"])[1] if row["channel"] == "webhook" else None)
        for row in found[:filters.limit]]
    return summaries, len(found) > filters.limit


async def served_numbers(session, scope, *, since: datetime, until: datetime, now: datetime, feedback_on: bool,
                         signals: bool, currency: str | None = None) -> LiveNumbers:
    """The numbers of the visitors' conversations last active in [since, until), with the list's own predicates over the
    same grouped rows (`_grouped`, `_outcome`), so a number and its list cannot disagree. The time to the first word is the
    console's own measure (`console._first_word`) over the model calls that started in the period."""
    from agentogami.hosts.console import _first_word
    grouped = _grouped(scope, now, currency=currency)
    g = grouped.c
    in_period = (g.last_active >= since, g.last_active < until, _outcome(g, "all"))
    counted = lambda condition: func.count().filter(condition)
    names = ("answered", "handed_off", "not_picked_up", "failed", "unfinished", "resolved", "said_no", "unconfirmed")
    row = (await session.execute(select(
        func.count().label("conversations"), *(counted(_outcome(g, name)).label(name) for name in names),
        counted(g.up > 0).label("thumbs_up"), counted(g.down > 0).label("thumbs_down"), counted(g.unsure > 0).label("unsure"),
        counted(and_(_outcome(g, "answered"), g.session_id.like("widget:%"))).label("asked"),
        func.count(distinct(g.subject)).label("people"), counted(_outcome(g, "solved")).label("solved"),
        counted(_outcome(g, "unhappy")).label("unhappy"), counted(g.sentiment == "negative").label("negative"),
        func.coalesce(func.sum(g.cost), 0).label("cost"))
        .select_from(grouped).where(*in_period))).mappings().one()
    word = await _first_word(session, scope, since, until)
    reply = await _replies(session, scope, select(g.session_id).where(*in_period))
    shown = {"first_day": since.date().isoformat(), "last_day": (until - timedelta(days=1)).date().isoformat(),
             "feedback": feedback_on, "signals": signals, "conversations": int(row["conversations"]),
             "first_word_calls": word["calls"], "first_word_p50_ms": word["p50_ms"], "replies": reply["n"]}
    if row["conversations"] == 0:
        return LiveNumbers(**shown)       # nothing happened: every row is "not measured", never 0
    shown |= {name: int(row[name]) for name in ("answered", "handed_off", "not_picked_up", "failed", "unfinished", "people")}
    shown |= {"cost_micro": int(row["cost"]), "currency": currency, "reply_p50_ms": reply["p50_ms"]}
    if feedback_on:
        shown |= {name: int(row[name]) for name in ("asked", "resolved", "said_no", "unconfirmed", "thumbs_up", "thumbs_down",
                                                    "solved", "unhappy")}
    if signals:
        shown |= {"unsure": int(row["unsure"]), "negative": int(row["negative"])}
    return LiveNumbers(**shown)


async def _replies(session, scope, sessions) -> dict:
    """How many answers of the conversations `sessions` finished, and the median time from their question to `run.completed`."""
    runs, finish = tables.runs, tables.outbox_events
    took = (func.extract("epoch", finish.c.created_at - runs.c.created_at) * 1000).cast(Float)
    row = (await session.execute(select(func.count().label("n"), func.percentile_cont(0.5).within_group(took).label("p50"))
        .select_from(runs.join(finish, and_(finish.c.client_id == runs.c.client_id, finish.c.tenant_id == runs.c.tenant_id,
            finish.c.run_id == runs.c.run_id, finish.c.type == "run.completed")))
        .where(*_roots(scope), runs.c.session_id.in_(sessions)))).one()
    return {"n": int(row.n), "p50_ms": None if row.p50 is None else round(float(row.p50))}


async def deployment_currency(session, scope, spec_currency: str | None) -> str | None:
    """The currency costs are counted in: the spec's budget currency, else the one most of this scope's reservations are
    in (console.py's `_money` rule), else None (nothing was ever reserved)."""
    if spec_currency is not None:
        return spec_currency
    reserved = tables.reservations
    found = (await session.execute(select(reserved.c.currency, func.count().label("n")).where(*in_scope(reserved, scope))
        .group_by(reserved.c.currency).order_by(func.count().desc(), reserved.c.currency).limit(1))).first()
    return None if found is None else found.currency


async def spend_and_time_by_run(session, scope, run_ids: Sequence[str], currency: str | None) -> tuple[dict[str, int], dict[str, int]]:
    """for runs read by id (the Studio's test chats): each root run's settled reservations in `currency`, and its time from
    the question to `run.completed`, from the same records `_grouped` reads for a served agent."""
    if not run_ids:
        return {}, {}
    reserved, finish, runs = tables.reservations, tables.outbox_events, tables.runs
    spent = dict((await session.execute(select(reserved.c.root_run_id, func.sum(reserved.c.actual)).where(
        *in_scope(reserved, scope), reserved.c.root_run_id.in_(list(run_ids)), reserved.c.status == "settled",
        reserved.c.currency == currency).group_by(reserved.c.root_run_id))).all())
    took = (func.extract("epoch", finish.c.created_at - runs.c.created_at) * 1000).cast(Float)
    timed = dict((await session.execute(select(runs.c.run_id, took).select_from(runs.join(finish, and_(
        finish.c.client_id == runs.c.client_id, finish.c.tenant_id == runs.c.tenant_id, finish.c.run_id == runs.c.run_id,
        finish.c.type == "run.completed"))).where(*in_scope(runs, scope), runs.c.run_id.in_(list(run_ids))))).all())
    return {run: int(value or 0) for run, value in spent.items()}, {run: round(float(value)) for run, value in timed.items()}


def served_tag_list(kernel: Any) -> list[TagOut]:
    """The served spec's conversation tags (the client's list it was built with)."""
    return [TagOut(id=tag.id, label=tag.label, meaning=tag.meaning) for tag in getattr(kernel.spec, "conversation_tags", ())]


def spec_currency_of(kernel: Any) -> str | None:
    """The served spec's budget currency, as `console_router` reads it."""
    currency = getattr(getattr(getattr(kernel, "spec", None), "budget", None), "currency", None)
    return currency if currency is None or isinstance(currency, str) else getattr(currency, "value", str(currency))


def _unsure_answer(runs):
    """The run's answer carries a signal (the `run.completed` payload) the agent marked low-confidence or
    unresolved. The agent's own estimate: it puts an answer on a list and decides nothing."""
    events = tables.outbox_events
    signal = events.c.payload["signal"]
    return exists(select(events.c.run_id).where(events.c.client_id == runs.c.client_id, events.c.tenant_id == runs.c.tenant_id,
        events.c.run_id == runs.c.run_id, events.c.type == "run.completed",
        or_(signal["confidence"].astext == "low", signal["resolved"].astext == "no")))


async def estimates_by_run(session, scope, run_ids: Sequence[str]) -> dict[str, AgentEstimate]:
    """Each answer's signal, from its `run.completed` payload, as the agent's own estimate."""
    if not run_ids:
        return {}
    events = tables.outbox_events
    found = (await session.execute(select(events.c.run_id, events.c.payload["signal"]).where(*in_scope(events, scope),
        events.c.run_id.in_(list(run_ids)), events.c.type == "run.completed",
        events.c.payload.has_key("signal")))).all()
    estimates: dict[str, AgentEstimate] = {}
    for run_id, signal in found:
        try:
            estimates[run_id] = AgentEstimate.model_validate(signal)
        except ValueError:
            continue    # a payload the registry did not write is shown as no estimate, never as a value
    return estimates


async def schedule_names(session, scope, session_ids: Sequence[str]) -> dict[str, str]:
    """session -> the id of the schedule its first run was an occurrence of (`cap_trg.occurrences.run_id`)."""
    if not session_ids:
        return {}
    from agentogami.hosts.trigger_schema import occurrences
    runs = tables.runs
    found = (await session.execute(select(runs.c.session_id, occurrences.c.schedule_id).join(occurrences, and_(
        occurrences.c.client_id == runs.c.client_id, occurrences.c.tenant_id == runs.c.tenant_id,
        occurrences.c.run_id == runs.c.run_id)).where(*in_scope(runs, scope), runs.c.session_id.in_(list(session_ids)))
        .order_by(runs.c.created_at))).all()
    names: dict[str, str] = {}
    for session_id, schedule_id in found:
        names.setdefault(session_id, schedule_id)
    return names


# ---- one conversation ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TurnRow:
    run_id: str
    created_at: datetime
    status: Any
    input: str
    result: Any


async def served_turns(session, scope, session_id: str) -> tuple[list[TurnRow], int, str]:
    """(the newest `MAX_TURNS` root runs of the session, oldest first; how many there are; the first subject)."""
    runs = tables.runs
    where = (*_roots(scope), runs.c.session_id == session_id)
    total = (await session.execute(select(func.count()).select_from(runs).where(*where))).scalar_one()
    if total == 0:
        raise NotFound("no conversation")
    newest = (await session.execute(select(runs.c.run_id, runs.c.created_at, runs.c.status, runs.c.input, runs.c.result,
        runs.c.principal["subject_id"].astext.label("subject")).where(*where)
        .order_by(runs.c.created_at.desc(), runs.c.run_id.desc()).limit(MAX_TURNS))).mappings().all()
    newest.reverse()
    from agentogami.contracts import RunStatus
    turns = [TurnRow(row["run_id"], row["created_at"], RunStatus(row["status"]), row["input"], row["result"]) for row in newest]
    first = (await session.execute(select(runs.c.principal["subject_id"].astext).where(*where)
        .order_by(runs.c.created_at, runs.c.run_id).limit(1))).scalar_one()
    return turns, total, first or ""


async def ratings_by_run(session, scope, run_ids: Sequence[str]) -> dict[str, list[dict]]:
    """The ratings of these runs, oldest first, as stored (the comment was redacted and bounded when it was recorded)."""
    if not run_ids:
        return {}
    found = (await session.execute(select(feedback.c.run_id, feedback.c.rating, feedback.c.giver_kind, feedback.c.comment,
        feedback.c.state, feedback.c.updated_at).where(*in_scope(feedback, scope), feedback.c.run_id.in_(list(run_ids)))
        .order_by(feedback.c.created_at, feedback.c.feedback_id))).mappings().all()
    grouped: dict[str, list[dict]] = {}
    for row in found:
        grouped.setdefault(row["run_id"], []).append(dict(row))
    return grouped


async def citations_by_run(session, scope, run_ids: Sequence[str]) -> dict[str, list[Citation]]:
    """The sources each answer named (P39), read the way `run_citations` reads them but under the staff reader's tenant
    scope: the runs are the end users', so the runtime's own-subject check is not the one that applies here."""
    if not run_ids:
        return {}
    events = tables.outbox_events
    found = (await session.execute(select(events.c.run_id, events.c.payload).where(*in_scope(events, scope),
        events.c.run_id.in_(list(run_ids)), events.c.type == "citation.emitted", not_structure(events)).order_by(events.c.run_id, events.c.seq)
        .limit(_READ_SOURCES * len(run_ids)))).all()
    payloads: dict[str, list[Any]] = {}
    for run_id, payload in found:
        payloads.setdefault(run_id, []).append(payload)
    return {run_id: citations_of(items) for run_id, items in payloads.items()}


def _shown(turns: Sequence[TurnRow]) -> list[tuple[str, str]]:
    """(question, answer) of each turn as a person reads it: an answer only for a run that completed, and one pass of the
    Activity tab's redaction over the whole visible text, so a secret split between two turns is caught as it is there."""
    from agentogami.contracts import RunStatus
    messages = []
    for turn in turns:
        answer = answer_text(redact_result(turn.result)) if turn.status is RunStatus.COMPLETED else ""
        messages += [{"role": "user", "parts": [{"kind": "text", "text": turn.input}]},
                     {"role": "assistant", "parts": [{"kind": "text", "text": answer}]}]
    safe = admin_safe_transcript(messages)
    return [(safe[2 * index]["parts"][0]["text"], safe[2 * index + 1]["parts"][0]["text"]) for index in range(len(turns))]


def shown_texts(turns: Sequence[TurnRow]) -> list[str]:
    """Every string `detail_of` would show for these turns: what a search is matched against."""
    return [text for pair in _shown(turns) for text in pair]


def detail_of(session_id: str, channel: Channel, subject: str, key: bytes | None, turns: Sequence[TurnRow], total: int,
              ratings: dict[str, list[dict]], sources: dict[str, list[Citation]], label: str | None = None,
              estimates: dict[str, AgentEstimate] | None = None) -> ConversationDetail:
    """The transcript as staff read it (`_shown`), the sources, the ratings. A webhook run's input is split, after the redaction,
    into the instruction (`question`) and the body (`data`), so the body is shown apart, as data."""
    shown = _shown(turns)
    shaped = []
    for turn, (question, answer) in zip(turns, shown):
        data = None
        if channel == "webhook":
            question, name, data = split_hook_input(question)
            label = label or name
        shaped.append(TurnOut(
            run_id=turn.run_id, at=turn.created_at.isoformat(), state=_state(turn.status), question=question, answer=answer, data=data,
            sources=sources.get(turn.run_id, []), agent_estimate=(estimates or {}).get(turn.run_id),
            ratings=[RatingOut(rating=r["rating"], giver=r["giver_kind"], at=r["updated_at"].isoformat(),
                               untrusted_comment=r["comment"]) for r in ratings.get(turn.run_id, [])]))
    first = turns[0].input if turns else ""
    return ConversationDetail(
        session_id=session_id, started=turns[0].created_at.isoformat(), last_active=turns[-1].created_at.isoformat(),
        channel=channel, language=language_of(first), visitor=visitor_of(subject, key), total_turns=total,
        truncated=total > len(turns), turns=shaped, label=label)


def rewash(turns: Sequence[TurnOut]) -> list[TurnOut]:
    """A transcript this host did not make (a live agent's, read through the deployer) through the Activity tab's redaction once
    more, in one pass over its whole visible text, and each rating's comment too: the Studio shows and keeps nothing it has
    not redacted itself."""
    messages = []
    for turn in turns:
        messages += [{"role": "user", "parts": [{"kind": "text", "text": turn.question}]},
                     {"role": "assistant", "parts": [{"kind": "text", "text": turn.answer}]}]
    safe = admin_safe_transcript(messages)
    return [turn.model_copy(update={
        "question": safe[2 * index]["parts"][0]["text"], "answer": safe[2 * index + 1]["parts"][0]["text"],
        "data": None if turn.data is None else admin_redact(turn.data),
        "ratings": [rated.model_copy(update={"untrusted_comment": None if rated.untrusted_comment is None
                                             else admin_redact(rated.untrusted_comment)}) for rated in turn.ratings]})
            for index, turn in enumerate(turns)]


# ---- the routes ----------------------------------------------------------------------------------------------------


async def _root_key(kernel: Any, gate: Any, fallback: bytes) -> bytes:
    """The deployment's secret the subkeys come from: the widget's session secret, else the credential sealing key, else the
    process's own random bytes (`fallback`; a handle then lasts until the process restarts)."""
    if gate is not None:
        try:
            return (await gate.keys())[0]
        except HTTPException:
            pass
    spec = getattr(getattr(kernel, "client", None), "deploy", None)
    sealing = getattr(spec, "credentials", None)
    if sealing is not None and kernel.host.secrets is not None:
        try:
            return (await kernel.host.secrets.resolve(sealing.keys[sealing.active_key_id])).reveal().strip().encode("utf-8")
        except Exception:   # noqa: BLE001 - no key from this source: the next, never an error to the reader
            pass
    return fallback


def conversations_router(kernel: Any, authenticator: Any, service: Any, *, gate: Any = None,
                         fallback: bytes | None = None) -> APIRouter:
    """`GET /api/conversations` and `GET /api/conversations/{session_id}` (the module docstring). `service` is the
    feedback service (its `is_staff` is the one staff test); `gate` is the widget's gate, for the subkeys' root, and
    `fallback` the root without one (the host shares it with the appliance's console, `hosts/console.py`)."""
    from agentogami.hosts.api import bearer
    router = APIRouter(prefix="/api/conversations", tags=["conversations"])
    token = bearer(authenticator)
    fallback = fallback if fallback is not None else secrets.token_bytes(32)

    async def staff(request: Request) -> Principal:
        header = request.headers.get("authorization", "")
        if header.startswith("Bearer ") and header[7:].strip().startswith(SESSION_PREFIX):
            raise HTTPException(403, "conversations are the client's staff's")   # a visitor's token is not a staff token
        principal = await token(request)
        if principal.kind is not PrincipalKind.USER or not await service.is_staff(principal):
            raise HTTPException(403, "conversations are the client's staff's")
        return principal

    staff_dep = Annotated[Principal, Depends(staff)]

    async def keys() -> Keys:
        return keys_of(await _root_key(kernel, gate, fallback))

    @router.get("", summary="The agent's conversations, newest first")
    async def listing(principal: staff_dep, filters: Annotated[ConversationFilters, Depends(conversation_filters)]) -> JSONResponse:
        if filters.channel == "test":
            return JSONResponse(ConversationList(items=[]).model_dump(mode="json"))   # a served agent has no Studio test chats
        held = await keys()
        async with kernel.host.units(scope_of(principal)) as uow:
            if filters.after is not None:       # the cursor names its last row by handle: back to the host's own name
                moment, handle = filters.after
                name = await resolve_handle(uow.session, uow.scope, handle, held.session) if HANDLE.fullmatch(handle) else None
                filters = replace(filters, after=(moment, name or ""))   # a vanished row: the time alone places the page
            currency = await deployment_currency(uow.session, uow.scope, spec_currency_of(kernel))
            summaries, more = await served_summaries(uow.session, uow.scope, filters, kernel.clock(), currency)
            counts = await served_tag_counts(uow.session, uow.scope, filters, kernel.clock())
        last = summaries[-1] if summaries else None
        body = ConversationList(items=[row_of(each, held.visitor, held.session) for each in summaries],
                                next_cursor=encode_cursor(last.last_active, handle_of(held.session, last.session_id))
                                if more and last else None, signals=bool(getattr(kernel.spec, "answer_signals", False)),
                                currency=currency, tag_list=served_tag_list(kernel), tag_counts=counts)
        return JSONResponse(body.model_dump(mode="json"))

    @router.get("/numbers", summary="The live agent's numbers for a period")
    async def numbers(principal: staff_dep, from_: Annotated[date, Query(alias="from")], to: Annotated[date, Query()]) -> JSONResponse:
        """Counts over the visitors' conversations last active from `from` to `to` (UTC days, both included, at most
        `NUMBERS_MAX_DAYS`), for the same staff as the list. Read-only."""
        if to < from_ or (to - from_).days >= NUMBERS_MAX_DAYS:
            raise HTTPException(422, f"a period is one to {NUMBERS_MAX_DAYS} days, from its first day to its last")
        try:
            since = datetime.combine(from_, time.min, tzinfo=timezone.utc)
            until = datetime.combine(to, time.min, tzinfo=timezone.utc) + timedelta(days=1)
        except OverflowError:
            raise HTTPException(422, "that day is out of range") from None
        from agentogami.capabilities.quality import feedback_rows
        async with kernel.host.engine.connect() as conn:
            feedback_on = await feedback_rows.is_enabled(conn, principal.client_id, principal.tenant_id)
        async with kernel.host.units(scope_of(principal)) as uow:
            found = await served_numbers(uow.session, uow.scope, since=since, until=until, now=kernel.clock(),
                                         feedback_on=feedback_on, signals=bool(getattr(kernel.spec, "answer_signals", False)),
                                         currency=await deployment_currency(uow.session, uow.scope, spec_currency_of(kernel)))
        return JSONResponse(found.model_dump(mode="json"))

    @router.get("/{session_id}", summary="One conversation, redacted")
    async def one(session_id: Annotated[str, Path(max_length=255)], principal: staff_dep) -> JSONResponse:
        if not HANDLE.fullmatch(session_id):
            raise NotFound("no conversation")        # the host's own session names are never accepted: they are not handles
        held = await keys()
        async with kernel.host.units(scope_of(principal)) as uow:
            name = await resolve_handle(uow.session, uow.scope, session_id, held.session)
            if name is None:
                raise NotFound("no conversation")
            turns, total, subject = await served_turns(uow.session, uow.scope, name)
            run_ids = [turn.run_id for turn in turns]
            ratings = await ratings_by_run(uow.session, uow.scope, run_ids)
            sources = await citations_by_run(uow.session, uow.scope, run_ids)
            estimates = await estimates_by_run(uow.session, uow.scope, run_ids)
            channel = channel_of(name)
            label = (await schedule_names(uow.session, uow.scope, [name])).get(name) if channel == "schedule" else None
        return JSONResponse(detail_of(session_id, channel, subject, held.visitor, turns, total, ratings,
                                      sources, label, estimates).model_dump(mode="json"))

    @router.get("/{session_id}/turns/{run_id}/calls", summary="What the agent did for one answer")
    async def calls(session_id: Annotated[str, Path(max_length=255)], run_id: Annotated[str, Path(pattern=RUN_ID.pattern)],
                    principal: staff_dep) -> JSONResponse:
        """The tool calls of one turn of this conversation (hosts/turn_calls.py), for the same staff as the conversation.
        A run that is not a turn of this conversation, in the caller's tenant, is the conversation's own 404."""
        from agentogami.hosts.turn_calls import read_turn_calls
        if not HANDLE.fullmatch(session_id):
            raise NotFound("no conversation")
        held = await keys()
        async with kernel.host.units(scope_of(principal)) as uow:
            name = await resolve_handle(uow.session, uow.scope, session_id, held.session)
            runs = tables.runs
            if name is None or (await uow.session.execute(select(runs.c.run_id).where(
                    *_roots(uow.scope), runs.c.session_id == name, runs.c.run_id == run_id))).first() is None:
                raise NotFound("no conversation")
            found = await read_turn_calls(uow.session, uow.scope, run_id)
        return JSONResponse(found.model_dump(mode="json"))

    return router
