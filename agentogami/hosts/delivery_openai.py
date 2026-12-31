"""The OpenAI-compatible chat endpoint (work item 05.53; I2, I11; T05.53a).

**Needs security review.** `POST /v1/chat/completions` (streaming or not) and `GET /v1/models`, so a client's existing
OpenAI SDK, Open WebUI or LangChain code can talk to the delivered agent. It is a thin skin over the host's one runtime:

- **The API key is a deploy-file token.** `Authorization: Bearer <key>` goes through the same `Authenticator` as every
  `/api` route (a table of digests compared in constant time with `hmac.compare_digest`; Hermes `_check_auth`, L1586), so
  a key maps to exactly one `Principal` and nothing in the body, header or query can name another. A missing, unknown or
  malformed key is `401` in OpenAI's error envelope. A key on the query string is refused.
- **.** For an `internal` agent only a key whose deployment record is client staff is served; any other key is
  `403`, whatever scopes it holds. An end user's signed widget identity never reaches this endpoint (it is not a table
  token). There is no anonymous mode.
- **One key, many end users.** The key is the principal, so the conversation is named by the key plus what the caller
  sends: the OpenAI `user` field or `X-Agentogami-Session`, else the opening words. A front end that serves many people with
  one key MUST send `user` (or the header) per person, or two people who open with "Hi" share a conversation.
- **I11: the caller's history is not history.** An OpenAI client sends the whole conversation on every call. The runtime
  keeps the conversation (`session_id`), so only the last `user` message is the input; earlier `assistant` and `tool`
  messages and every `system` message are read for the session name (Hermes `_derive_chat_session_id`, L1072) and
  otherwise ignored. A request that carries `tools`, `functions` or `n != 1` is `400`: the agent's tools are the
  deployment's, not the caller's.
- **The turn is governed.** It is an ordinary run: dispatch, budgets, approvals and limits apply. A run that needs an
  approval does not complete inside the request: the answer is `200` with a fixed sentence, `finish_reason: "stop"`,
  and `x_agentogami: {run_id, status: "waiting_approval"}`; the staff approve it through the host's approval routes and
  the caller reads the result at `GET /api/runs/<run_id>`.
- **A slow answer is never lost.** A request that outlives `openai_timeout_s` is `202` with the same completion
  shape: the fixed sentence `WORKING_TEXT`, `finish_reason: "stop"` and `x_agentogami: {run_id, status: "working"}`, and the
  `X-Agentogami-Run-Id` header; the run goes on and its answer is read by its id (`GET /api/runs/<run_id>`, on the platform
  `GET /agents/<slug>/v1/runs/<run_id>`). Never a 5xx: a proxy in
  front (Cloudflare) replaces a 502 or 504 from the origin with its own HTML page, which dropped the run id (live test,
  2026-11-07: 6 of 52 answers lost at 90 s). A stream that reaches the deadline ends the same way: a last chunk with the
  sentence and those extras, then `[DONE]`.
- **A retry joins the answer being written.** A start on a conversation whose answer is still being written, with
  the same last message as that answer's question, is the same request asked again (an OpenAI SDK retries a request that
  timed out by itself): it follows that run, as the first request would have, even one that ended a moment ago. Once the answer
  is done, the same request is a new question and a new run: read the answer by its id instead. Any other message while an answer is being
  written is `409` `session_busy`, with `x_agentogami: {run_id, status}` naming the answer to wait for.
- **One model.** The caller's `model` is ignored, whatever it says; every answer names this agent's own id, the one
  `GET /v1/models` lists (a live test sent `gpt-4o-does-not-exist` and had it echoed back as if it existed).
- **A run cut short at a limit (review)** answers `LIMIT_TEXT`, `finish_reason: "length"`, never its saved partial text,
  which is the note the model wrote beside a tool call.
- **An action whose outcome is unknown ends the turn.** The run stops (`needs_reconciliation`) and never sends the action again; the
  answer is the platform's one fixed sentence, `finish_reason: "stop"` and `x_agentogami: {run_id, status: "needs_reconciliation"}`,
  and the next message of the conversation is taken (hosts/run_refusal.py).
- **A provider's content-filter refusal is an answer (H2 X03).** A run the provider's content filter refused is `200` with the
  platform's one fixed sentence, `finish_reason: "stop"` and `x_agentogami: {run_id, status: "failed", refused: "content_filter"}`,
  never `502` (hosts/run_refusal.py). Any other failed run with no text stays `502`.
- **A viewer who leaves does not cancel the run** (design section 14 #9; the host's events route does the same).
- **Sources (P39).** An answer carries `x_agentogami: {run_id, status, citations}`: `citations` is the list of
  `{title, url}` the run took it from (`url` is `null` for a document; hosts/run_citations.py), `[]` when it cited nothing.
  A document that was in the agent's prompt as a whole carries `in_view: true`: the agent had it, whether or not it used it.
  A streamed answer has it on its last chunk, the one with the finish reason.

Streaming sends the role chunk at once, keep-alive comments while the agent works, the answer's text as ordinary
`{"content": piece}` chunks, then a last chunk with the finish reason and `x_agentogami`, then `data: [DONE]` (which
refines ). The model's text is held until `OPENAI_HOLD_CHARS` of one response have been written (hosts/delivery_widget.py:
`AnswerFilter`): text written before a tool call is the model's working note, and a short note never leaves. A chunk's format
only appends, so text that has left cannot be taken back: a note longer than the hold that is followed by a tool call is
withdrawn by a chunk `{"content": ""}` with `x_agentogami: {"retract": true}`, and the first text after it is prefixed with
`"\n\n"` once (a client that only concatenates then reads the note and the answer as two paragraphs). At the end the last
chunk sends what the saved answer has beyond the text already sent, nothing when all of it was sent; an answer that does not
begin with that text (a redaction, a fixed sentence such as `LIMIT_TEXT`) is sent whole after `"\n\n"` and the last chunk
carries `"replaced": true`; when that answer is a refusal's or a limit's fixed sentence and text has left, a retract chunk
comes first, as for a failed run, so a client that reads the marks withdraws what it holds. A retry that joins a run already
being written gets no live text (it would start mid-answer): the saved answer, once, whole. A stream past its wait that had
sent answer text sends `WORKING_TEXT` after `"\n\n"`. Sources and progress steps are not sent here. The non-streamed answer is the run's final output.

**`X-Agentogami-Voice: on`: the answer is spoken** (docs/VOICE.md). A voice platform reads the stream aloud as it comes, so the text
leaves by the sentence instead of after the hold (`delivery_widget.spoken_end`), a note before a tool call is spoken, and nothing is
withdrawn: no `retract` chunk is sent, and a fixed sentence or a saved answer that differs is spoken after what was said, with
`"replaced": true` as above. Thinking text, a claim to be the gateway's own assistant and a typed answer before its check are held as
without the header. An answer past its wait says `SPOKEN_WORKING_TEXT`, which reads no run id aloud. `off` is the same as no header;
any other value is `400`.

Pattern from hermes-agent@0a374d167 gateway/platforms/api_server.py:_openai_error (L933: the error envelope),
api_server_openai_routes.py:_handle_chat_completions (L636: messages to one input, a stable session id, the chunk
and finish shapes) and api_server.py:_handle_models (L2502), with changes: the principal and the session belong to the
host's runtime; history, system prompts and tools from the caller are not honoured.
"""

import asyncio
import hashlib
import json
import logging
import secrets as _secrets
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select

from agentogami.contracts import (
    Conflict, GuardViolation, NotFound, Principal, RunStatus, StateUnavailable, TERMINAL_RUN_STATUSES,
)
from agentogami.hosts.auth import Authenticator, Unauthorized
from agentogami.hosts.delivery import DeliveryConfig, shown_agent_name
from agentogami.hosts.delivery_widget import OPENAI_HOLD_CHARS, AnswerFilter, answer_hold, answer_text
from agentogami.hosts.run_citations import run_citations
from agentogami.hosts.run_refusal import REFUSAL_MARK, close_unconfirmed, content_filter_refusal, unconfirmed_answer
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.request_keys import request_key_digest

__all__ = ["LIMIT_TEXT", "OpenAIError", "SPOKEN_WORKING_TEXT", "WAITING_TEXT", "WORKING_TEXT", "final_text", "joinable_run", "openai_error_handler", "openai_router", "outcome", "rest_of"]

logger = logging.getLogger(__name__)

# The statuses at which a request is answered: the run ended, waits for a person's approval, or stopped on an action whose outcome is
# unknown (it goes no further by itself, and the caller is told so).
ENDED_FOR_THE_CALLER = TERMINAL_RUN_STATUSES | {RunStatus.WAITING_APPROVAL, RunStatus.NEEDS_RECONCILIATION}
WAITING_TEXT = "This request needs approval from the team before it can continue."
# The answer to a request that outlived its wait; the run goes on and the caller reads it by its id.
WORKING_TEXT = "The answer is still being written. Read it by its run id ({run_id}) when it is ready."
# The same for an answer that is spoken: the run id is in `x_agentogami` and the header, where nobody hears it.
SPOKEN_WORKING_TEXT = "I need a little longer for this. Please ask me again in a moment."
# review: a run cut short at a limit saved the text of its last response with words in it, which is the note the model
# wrote beside a tool call (no limit reason cuts the answer itself), so a customer reads this sentence instead.
LIMIT_TEXT = "The agent stopped before it could finish this answer. Please ask again, or ask a narrower question."
_POLL_S = 0.2
_MAX_SESSION_HEADER = 128


class OpenAIError(Exception):
    """An answer in OpenAI's error envelope (Hermes `_openai_error`)."""

    def __init__(self, status: int, message: str, *, kind: str = "invalid_request_error", code: str | None = None,
                 param: str | None = None, headers: dict[str, str] | None = None, extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status, self.message, self.kind, self.code, self.param = status, message, kind, code, param
        self.headers = headers or {}
        self.extra = extra or {}


def _envelope(error: OpenAIError) -> dict[str, Any]:
    body = {"error": {"message": error.message, "type": error.kind, "param": error.param, "code": error.code}}
    body["error"].update(error.extra)
    return body


async def openai_error_handler(request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, OpenAIError)
    return JSONResponse(_envelope(error), status_code=error.status, headers=error.headers)


def _text(content: Any, where: str) -> str:
    """A message's content as text. A list of parts must be `text` parts; an image or audio part is `400`."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                raise OpenAIError(400, "only text content is supported", param=where, code="unsupported_content")
            parts.append(part["text"])
        return "".join(parts)
    raise OpenAIError(400, "content must be a string or a list of text parts", param=where)


def _split(messages: Any) -> tuple[str, str, str, int]:
    """(the input, the system text, the first user text, the message count) of an OpenAI `messages` list."""
    if not isinstance(messages, list) or not messages:
        raise OpenAIError(400, "Missing or invalid 'messages' field", param="messages")
    system: list[str] = []
    first_user = None
    last: tuple[str, str] | None = None
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or not isinstance(message.get("role"), str):
            raise OpenAIError(400, "each message needs a role", param=f"messages[{index}]")
        role = message["role"]
        text = _text(message.get("content"), f"messages[{index}].content")
        if role in {"system", "developer"}:
            system.append(text)
        elif role == "user":
            first_user = text if first_user is None else first_user
        elif role not in {"assistant", "tool"}:
            raise OpenAIError(400, f"unsupported role {role!r}", param=f"messages[{index}].role")
        if role in {"user", "assistant", "tool"}:
            last = (role, text)
    if last is None or last[0] != "user" or not last[1].strip():
        raise OpenAIError(400, "The last message must be a non-empty user message", param="messages")
    return last[1], "\n".join(system), first_user or "", len(messages)


def _session(principal: Principal, header: str, system: str, first_user: str, user: str = "") -> str:
    """A stable session name for one conversation of one principal (Hermes `_derive_chat_session_id`, L1072: the system
    prompt and the first user message, which stay constant across the turns of an Open WebUI-style conversation),
    with the principal in the seed: another key never meets this session, and the runtime refuses it anyway.

    **A key shared by several end users** (Open WebUI's default, a chat front end with one server key) must send the OpenAI
    `user` field or `X-Agentogami-Session` with each end user's id: both are in the seed, so two people who open with the same
    words get two conversations. Without either, they are one principal and, if they start alike, one session."""
    seed = "\0".join((principal.tenant_id, principal.subject_id, header, user,
                      "" if header else system, "" if header else first_user))
    return "oai-" + hashlib.sha256(seed.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _chunk(completion_id: str, model: str, created: int, delta: dict[str, Any], finish: str | None = None,
           extra: dict[str, Any] | None = None) -> bytes:
    body = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if extra is not None:
        body["x_agentogami"] = extra
    return f"data: {json.dumps(body)}\n\n".encode()


def rest_of(content: str, sent: str, separate: bool) -> tuple[str, bool]:
    """(what a stream still owes, whether the answer replaced what it had sent) at its end. `sent` is the answer text
    that has left since the last retract and `separate` says a retract has happened with no text after it. Chunks only append
    (Hermes `_post_stream_transform`: the appended suffix, else the whole rewrite after a notice), so: the saved `content`'s
    rest when it begins with `sent` (nothing when all of it left, and a `sent` longer only by trailing whitespace counts as
    all), the whole `content` when nothing has left (after a separator when a retract came first), and otherwise the whole
    `content` after `"\\n\\n"`, replaced."""
    if not sent:
        return ("\n\n" if separate else "") + content, False
    if content.startswith(sent):
        return content[len(sent):], False
    if sent.startswith(content) and not sent[len(content):].strip():
        return "", False
    return "\n\n" + content, True


def final_text(current) -> str:
    """The run's answer as text: its output, or (cut short at a limit) its partial output; a question card as its text and
    any other JSON output as a JSON string (`delivery_widget.answer_text`)."""
    # A JSON output is read-only after validation (contracts.py `_JsonValue`) and `json.dumps` cannot read the proxy: dump
    # the record (G4 run 5, X03 r1: a 500 "Object of type mappingproxy is not JSON serializable").
    plain = current.model_dump(mode="json", include={"output", "partial"})
    output = plain["output"] if plain["output"] is not None else (plain["partial"] if current.status.value == "limit_reached" else None)
    return answer_text(output)  # a question card as its text, other data as its JSON


def outcome(current, citations: list[dict[str, Any]], refusal: str | None = None,
            unconfirmed: str | None = None) -> tuple[str | None, str, dict[str, Any] | None]:
    """(the content, the finish reason, the `x_agentogami` extras) of a run that is terminal or waiting. The content
    is `None` for a failed run with no usable text (Hermes: a 502 envelope, so SDK clients raise). `citations` are
    the sources of an answer the run gave (`cited`); they ride on the extras of a finished or cut-short answer.
    Shared with the MCP server (`hosts/delivery_mcp.py`), so the two never tell one run differently."""
    status = current.status
    if status is RunStatus.WAITING_APPROVAL:
        return WAITING_TEXT, "stop", {"run_id": current.run_id, "status": "waiting_approval"}
    if refusal is not None:  # a refusal, whatever partial text the run held: the model's words are never shown
        return refusal, "stop", {"run_id": current.run_id, "status": status.value, "refused": REFUSAL_MARK}
    if unconfirmed is not None:   # an action's outcome is unknown (`run_refusal.unconfirmed_answer`): the turn is over
        return unconfirmed, "stop", {"run_id": current.run_id, "status": status.value}
    text = final_text(current)
    if status is RunStatus.COMPLETED:
        return text, "stop", {"run_id": current.run_id, "status": status.value, "citations": citations}
    if status is RunStatus.LIMIT_REACHED:   # never its saved partial: that is the model's working note (review)
        return LIMIT_TEXT, "length", {"run_id": current.run_id, "status": status.value, "citations": []}
    return None, "stop", {"run_id": current.run_id, "status": status.value}


async def joinable_run(kernel: Any, principal: Principal, busy: Conflict, session_id: str, text: str) -> str | None:
    """The run that holds `session_id`, when the request now being refused is the same question asked again: the same
    caller, the same conversation, the same message. `None` for anything else, and for a conflict that names no run.
    Read in the caller's own scope: another subject's run is `NotFound` and is never joined."""
    from agentogami.contracts import ConflictKind
    if busy.kind is not ConflictKind.SESSION_BUSY or not busy.active_run_id:
        return None
    try:
        async with kernel.host.units(scope_of(principal)) as uow:
            run = await uow.runs.get(busy.active_run_id)
    except (NotFound, StateUnavailable):
        return None
    if (run.principal.subject_id, run.session_id, run.input, run.parent_run_id) != (principal.subject_id, session_id, text, None):
        return None
    # A run that ended between the conflict and this read is joined too: following it answers at once, where a 409 would
    # make an SDK retry and start (and pay for) the same question a second time (review).
    return run.run_id


async def already_asked(kernel: Any, principal: Principal, request_key: str) -> bool:
    """Whether `principal` already started a run under `request_key`: this request is that one sent again."""
    requests = tables.run_requests
    async with kernel.host.units(scope_of(principal)) as uow:
        return (await uow.session.execute(select(requests.c.run_id).where(
            requests.c.client_id == principal.client_id, requests.c.tenant_id == principal.tenant_id,
            requests.c.subject_id == principal.subject_id,
            requests.c.request_key == request_key_digest(request_key)))).first() is not None


def openai_router(kernel: Any, authenticator: Authenticator, delivery: DeliveryConfig, *,
                  stop: asyncio.Event | None = None, limiter: Any = None) -> APIRouter:
    """`/v1/models` and `/v1/chat/completions` (the module docstring)."""
    from agentogami.hosts.erased_replay import refuse_erased_start
    from agentogami.kernel.events.sse import sse_frames

    router = APIRouter(prefix="/v1", tags=["openai"])
    internal = kernel.spec.audience == "internal"
    model_id = shown_agent_name(kernel.spec.name, "agent")  # M8: never Studio's internal agent id

    async def caller(request: Request) -> Principal:
        try:
            principal = authenticator.authenticate(request)
        except Unauthorized as refused:
            logger.warning("OpenAI API request refused (%s): %s %s", refused, request.method, request.url.path)
            raise OpenAIError(401, "Invalid API key", kind="authentication_error", code="invalid_api_key",
                              headers={"WWW-Authenticate": "Bearer"}) from None
        if internal:
            current = await authenticator.current(principal.client_id, principal.tenant_id, principal.subject_id)
            if current is None or not current.client_staff:
                logger.warning("OpenAI API request refused: internal agent, key is not client staff")
                raise OpenAIError(403, "This agent is internal: only client staff keys may use it", kind="permission_error",
                                  code="internal_agent")
        return principal

    @router.get("/models", summary="The one model this agent answers as")
    async def models(request: Request) -> JSONResponse:
        await caller(request)
        return JSONResponse({"object": "list", "data": [
            {"id": model_id, "object": "model", "created": 0, "owned_by": "agentogami"}]})

    async def result(run_id: str, principal: Principal):
        return await kernel.runtime.result(run_id, principal)

    async def await_run(run_id: str, principal: Principal, deadline: float):
        """The run's result once it is terminal, waits for an approval or stopped on an unknown outcome; `None` at the deadline."""
        while True:
            current = await result(run_id, principal)
            if current.status in ENDED_FOR_THE_CALLER:
                return current
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(_POLL_S)

    async def cited(current, principal: Principal) -> list[dict[str, Any]]:
        """The sources of an answer the run gave (a finished one, or one cut short at a limit); none for any other run."""
        if current.status is RunStatus.COMPLETED:
            return [citation.model_dump(mode="json") for citation in await run_citations(kernel, principal, current.run_id)]
        return []

    @router.post("/chat/completions", summary="A chat completion, streamed or not")
    async def chat_completions(request: Request) -> Any:
        if limiter is not None:  # per client address, before the key is even looked at (hosts/delivery_limits.py)
            allowed, wait = limiter.check(request, "completions")
            if not allowed:
                logger.warning("OpenAI API request limited: POST /v1/chat/completions")
                raise OpenAIError(429, "Rate limit exceeded: slow down", kind="rate_limit_error",
                                  code="rate_limit_exceeded", headers={"Retry-After": str(wait)})
        principal = await caller(request)
        try:
            raw = await request.body()
            body = json.loads(raw)
        except ValueError:
            raise OpenAIError(400, "Invalid JSON in request body") from None
        if not isinstance(body, dict):
            raise OpenAIError(400, "The request body must be a JSON object")
        for name in ("tools", "functions"):
            if body.get(name):
                raise OpenAIError(400, "The agent's tools are the deployment's: remove the caller's tools",
                                  param=name, code="unsupported_parameter")
        if body.get("n", 1) != 1:
            raise OpenAIError(400, "Only n=1 is supported", param="n", code="unsupported_parameter")
        stream = body.get("stream", False)
        if not isinstance(stream, bool):
            raise OpenAIError(400, "stream must be a boolean", param="stream")
        text, system, first_user, count = _split(body.get("messages"))
        if "\x00" in text or len(text) > 200_000:
            raise OpenAIError(400, "The last message cannot be used as an input", param="messages")
        header = request.headers.get("x-agentogami-session", "").strip()
        if header and (len(header) > _MAX_SESSION_HEADER or not header.isprintable()):
            raise OpenAIError(400, "Invalid X-Agentogami-Session", param="X-Agentogami-Session")
        spoken = request.headers.get("x-agentogami-voice", "").strip().lower()
        if spoken not in ("", "on", "off"):
            raise OpenAIError(400, "X-Agentogami-Voice is on or off", param="X-Agentogami-Voice")
        voice = spoken == "on"
        idem = request.headers.get("idempotency-key", "").strip()
        if idem and (len(idem) > _MAX_SESSION_HEADER or not idem.isprintable()):
            raise OpenAIError(400, "Invalid Idempotency-Key", param="Idempotency-Key")
        user = body.get("user", "")
        if user is None:
            user = ""
        if not isinstance(user, str) or len(user) > _MAX_SESSION_HEADER or not (user.isprintable() or user == ""):
            raise OpenAIError(400, "user must be at most 128 printable characters", param="user")
        session_id = _session(principal, header, system, first_user, user)
        joined_run = False   # a retry that follows a run already being written (below)
        request_key = f"oai-{hashlib.sha256(idem.encode()).hexdigest()[:40]}" if idem else f"oai-{_secrets.token_hex(16)}"
        known_key = False    # the host already held this Idempotency-Key when the request came
        model = model_id   # The caller's `model` is read by nothing; the answer names this agent's one model (GET /v1/models)
        try:
            await refuse_erased_start(kernel.host.units, principal, session_id, text, request_key, False)
            known_key = bool(idem) and await already_asked(kernel, principal, request_key)
            try:
                run_id = await kernel.runtime._start_authenticated(principal, session_id, text, request_key, False, mode="work")
            except Conflict as busy:
                # the same question again reads that run's answer (below); any other message goes on from it
                if (await joinable_run(kernel, principal, busy, session_id, text) is not None
                        or not await close_unconfirmed(kernel, principal, busy)):
                    raise
                run_id = await kernel.runtime._start_authenticated(principal, session_id, text, request_key, False, mode="work")
        except Conflict as busy:
            joined = await joinable_run(kernel, principal, busy, session_id, text)
            if joined is None:
                # The run's state in the words of the 202: being written is `working`, any other is its own (waiting_approval, ...).
                shown = None if busy.status is None else (
                    "working" if busy.status in (RunStatus.ADMITTED, RunStatus.RUNNING) else busy.status.value)
                extra = {"x_agentogami": {"run_id": busy.active_run_id, "status": shown}} if busy.active_run_id and shown else None
                raise OpenAIError(409, "A reply to this conversation is still being written", kind="conflict_error",
                                  code=busy.kind.value, extra=extra) from None
            run_id, joined_run = joined, True   # the same question asked again: follow the answer already being written
        except GuardViolation:
            raise OpenAIError(403, "run start refused", kind="permission_error") from None
        except NotFound:
            raise OpenAIError(404, "not found", kind="invalid_request_error") from None
        except StateUnavailable:
            raise OpenAIError(503, "durable state is unavailable", kind="server_error") from None
        if known_key and not joined_run:
            # A replay with the same Idempotency-Key returns the stored run with no Conflict, so it is a join too when that run is
            # past ADMITTED (it may be mid-answer). A first request is no join, however soon the worker took its run. A read that fails counts as joined: that only costs this request its live text.
            try:
                async with kernel.host.units(scope_of(principal)) as uow:
                    joined_run = (await uow.runs.get(run_id)).status is not RunStatus.ADMITTED
            except (NotFound, StateUnavailable):
                joined_run = True
        completion_id = f"chatcmpl-{run_id[-24:]}" if len(run_id) >= 24 else f"chatcmpl-{_secrets.token_hex(12)}"
        created = int(time.time())
        deadline = time.monotonic() + delivery.openai_timeout_s
        headers = {"X-Agentogami-Run-Id": run_id}

        if not stream:
            current = await await_run(run_id, principal, deadline)
            if current is None:   # 202 with the run id, never a 5xx a proxy would replace with its own page
                return JSONResponse(working(completion_id, model, created, run_id, voice), status_code=202, headers=headers)
            return JSONResponse(_completion(completion_id, model, created, current, await cited(current, principal),
                                            await refused(current, principal), await unconfirmed(current, principal)), headers=headers)

        async def body_stream() -> AsyncIterator[bytes]:
            yield _chunk(completion_id, model, created, {"role": "assistant"})
            current = None
            sent = ""             # the answer text that has left since the last retract (the separator is not counted)
            separate = False      # a retract has happened and no text has left since: the next text starts a new paragraph
            anything = False      # any text has left on this connection
            try:
                async with kernel.deltas.subscribe(run_id, follow=True) as feed:
                    frames = sse_frames(kernel.events.stream(scope_of(principal), run_id, 0), deltas=feed, stop=stop)
                    shown = AnswerFilter(answer_hold(kernel.spec, OPENAI_HOLD_CHARS), spoken=voice)   # a typed answer: whole
                    try:
                        async for chunk in frames:
                            if time.monotonic() >= deadline:
                                break
                            for kind, value in shown.feed(chunk):
                                if joined_run and kind in ("answer", "retract"):
                                    continue   # a joined stream has only the rest of the live text, from mid-answer: the saved answer, whole, below
                                if kind == "raw" and value.startswith(b": keepalive"):
                                    yield value
                                elif kind == "answer":
                                    piece = ("\n\n" if separate else "") + value
                                    sent, separate, anything = sent + value, False, True
                                    yield _chunk(completion_id, model, created, {"content": piece})
                                elif kind == "retract":
                                    sent, separate = "", True
                                    if not voice:   # spoken words cannot be withdrawn
                                        yield _chunk(completion_id, model, created, {"content": ""}, extra={"retract": True})
                                elif kind == "refresh":
                                    latest = await result(run_id, principal)
                                    if latest.status in ENDED_FOR_THE_CALLER:
                                        current = latest
                            if current is not None:
                                break
                    finally:
                        await frames.aclose()
            except StateUnavailable:
                logger.warning("the OpenAI stream of run %s stopped: durable state is unavailable", run_id)
            if current is None:
                current = await await_run(run_id, principal, min(deadline, time.monotonic() + 1.0))
            if current is None:   # The stream ends as an answer that is still being written, with its run id
                lead = "\n\n" if anything else ""
                yield _chunk(completion_id, model, created, {"content": lead + working_text(run_id, voice)})
                yield _chunk(completion_id, model, created, {}, "stop", {"run_id": run_id, "status": "working"})
            else:
                content, finish, extra = outcome(current, await cited(current, principal), await refused(current, principal),
                                                 await unconfirmed(current, principal))
                if content is None:  # failed with no text: an envelope in the stream, as the 502 of the other mode
                    if sent and not voice:   # what already left was never the answer
                        yield _chunk(completion_id, model, created, {"content": ""}, extra={"retract": True})
                    err = OpenAIError(502, "The agent did not produce a response", kind="server_error",
                                      code="agent_incomplete", extra={"x_agentogami": extra})
                    yield f"data: {json.dumps(_envelope(err))}\n\n".encode()
                else:
                    fixed_sentence = (extra or {}).get("refused") is not None or finish == "length"
                    if sent and fixed_sentence and not voice:
                        # A refusal and a limit answer a fixed sentence, never the model's words: a client that reads the marks
                        # withdraws what it holds first, as for a failed run (the sentence follows as before, `replaced` too)
                        yield _chunk(completion_id, model, created, {"content": ""}, extra={"retract": True})
                    rest, replaced = rest_of(content, sent, separate)
                    if rest:
                        yield _chunk(completion_id, model, created, {"content": rest})
                    yield _chunk(completion_id, model, created, {}, finish, {**extra, "replaced": True} if replaced else extra)
            yield b"data: [DONE]\n\n"

        return StreamingResponse(body_stream(), media_type="text/event-stream",
                                 headers={**headers, "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})

    async def refused(current, principal: Principal) -> str | None:
        """H2 X03: the platform's fixed sentence when the provider's content filter refused the run (hosts/run_refusal.py)."""
        return await content_filter_refusal(kernel, principal, current, delivery.widget.language if delivery.widget else "auto")

    async def unconfirmed(current, principal: Principal) -> str | None:
        """The platform's fixed sentence when the run stopped on an action whose outcome is unknown (hosts/run_refusal.py)."""
        return await unconfirmed_answer(kernel, principal, current, delivery.widget.language if delivery.widget else "auto")

    def working_text(run_id: str, voice: bool) -> str:
        return SPOKEN_WORKING_TEXT if voice else WORKING_TEXT.format(run_id=run_id)

    def working(completion_id: str, model: str, created: int, run_id: str, voice: bool) -> dict[str, Any]:
        """The body of a request that outlived its wait: a completion, so an OpenAI SDK reads it without raising."""
        return {"id": completion_id, "object": "chat.completion", "created": created, "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": working_text(run_id, voice)},
                             "finish_reason": "stop"}],
                "x_agentogami": {"run_id": run_id, "status": "working"}}

    def _completion(completion_id: str, model: str, created: int, current, citations: list[dict[str, Any]],
                    refusal: str | None = None, unconfirmed: str | None = None) -> dict[str, Any]:
        content, finish, extra = outcome(current, citations, refusal, unconfirmed)
        if content is None:
            raise OpenAIError(502, "The agent did not produce a response", kind="server_error", code="agent_incomplete",
                              headers={"X-Agentogami-Run-Id": current.run_id}, extra={"x_agentogami": extra})
        body = {"id": completion_id, "object": "chat.completion", "created": created, "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish}]}
        if extra is not None:
            body["x_agentogami"] = extra
        return body

    return router
