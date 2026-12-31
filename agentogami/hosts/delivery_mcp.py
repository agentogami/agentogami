"""The agent's MCP server: `POST /mcp` beside `/v1` (phase 2).

**Needs security review.** A developer points Claude Code, Cursor, VS Code or any MCP client at the agent and asks it things. It is
a thin skin over the host's one runtime, as `delivery_openai.py` is: the same run start, the same answer rules (`delivery_openai.outcome`),
the same fixed sentences and citations. It is on when the delivery file says `mcp: true` (the go-live deployer writes it for a customer
agent; the appliance may set it); without it `/mcp` does not exist (404).

- **Transport.** The MCP SDK's low-level `Server` behind `StreamableHTTPSessionManager(stateless=True, json_response=False)`: every
  POST is its own session, answered as a server-sent stream (so a progress notification can ride on it), nothing is kept between
  requests and a restart loses nothing (the conversation lives in the runtime). `GET` and `DELETE` are `405` (no server-initiated
  stream, no sessions). The manager's task group is entered by the host's loop exit stack (`hosts/__main__.py`; uvicorn runs with
  `lifespan="off"`): `McpEndpoint.run()`.
- **Two tools, exactly.** `ask(message, conversation_id?)` and `get_run(run_id, wait_s?)`, both with the `RunAnswer` output schema.
  `ask` waits at most `ASK_WAIT_S` for the answer, then says `working`; `get_run` waits at most `wait_s` (0 to `GET_RUN_MAX_WAIT_S`).
  With a `progressToken` both send a progress notification every `PROGRESS_EVERY_S` while they wait. No `search_knowledge` (it would
  hand documents out verbatim, around dispatch); answers carry citations. The resource `agent://card` tells what the agent is.
- **Who calls.** The principal rules are `/v1`'s: `Authorization: Bearer <key>` through the host's `Authenticator` (an appliance `ak_`
  key or deploy-file token), or the platform's gateway assertion (`hosts/developer_gateway.py`, a developer key `developer-key:<id>`).
  An internal agent answers only client staff. A cookie alone is no credential here. A key NEVER decides an approval: there is
  no tool for it, and a run that needs one says `waiting_approval` and waits for the agent's team.
- **The same-host Origin check.** A request that carries an `Origin` of another host than its `Host` is `403` before anything is read
  (a program sends none; a page of another site must never call this with a visitor's cookie or key).
- **What the SDK transport can echo, and DNS rebinding.** The SDK answers a body it cannot parse with `Parse error: ...` or `Validation error: ...`
  (400) and those messages can quote the CALLER'S OWN input back to the caller (never anything of ours: they come from parsing the request).
  Nothing else of the transport's text leaves: every handler of ours is wrapped. DNS rebinding needs a victim's browser to send an ambient
  credential to a name the attacker controls; here there is none: a bearer key is required in `Authorization` (a cookie alone is refused, so the
  appliance owner's session cookie cannot ride), a page cannot set that header for a name it rebinds to without already holding the key, and a
  request with an `Origin` of another host than its `Host` is refused (the same-host check above). The SDK's own `TransportSecuritySettings`
  (`allowed_hosts`) is therefore NOT turned on: an appliance's host name is the owner's own (any domain, a tunnel, an IP), so a fixed list would
  refuse real installs, and it would add nothing to the rule above. Chosen: `security_settings=None`.
- **Conversations.** `conversation_id` is the caller's word; the session is `mcp-` + the first 32 hex of sha256(tenant, subject,
  conversation_id), so another key never meets it. Without one a fresh id is made and returned.
- **Errors** are `isError` results with a fixed sentence and a code (`invalid_arguments`, `conversation_busy`, `refused`,
  `run_not_found`, `rate_limited`, `unavailable`, `agent_incomplete`, `internal_error`): never a model's or an exception's text. EVERY
  handler is wrapped: anything unforeseen is `internal_error` (the SDK's own wrapper would send `str(exception)`). An unknown tool is
  the protocol's `-32602`, as the specification says.

Benchmark: Hermes `mcp_serve.py` (0a374d16): short task-named tools, a long-poll with a clamped wait (`_coerce_int`, `events_wait` L584-598),
server instructions (L696). openclaw `src/mcp/channel-server.ts` (c074824a): bounded inputs, `structuredContent` plus a text summary,
`isError` for not-found. MCP Python SDK 1.28.1: `server/streamable_http_manager.py` (`_handle_stateless_request`), `server/lowlevel/server.py`
(`call_tool` L498-595: input validation text and `str(e)` reach the client, so the tool handler is registered directly),
`server/session.py:send_progress_notification`. Numbers: docs/REFERENCE-PARAMETERS.md, "Developer platform".
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets as _secrets
import time
from collections.abc import Awaitable, Callable
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
from mcp import types
from mcp.server.lowlevel.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import McpError
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from agentogami import __version__
from agentogami.contracts import (
    Conflict, GuardViolation, NotFound, Principal, RunStatus, StateUnavailable,
)
from agentogami.hosts.auth import Authenticator, Unauthorized
from agentogami.hosts.delivery import DeliveryConfig, readable_title, shown_agent_name
from agentogami.hosts.delivery_openai import ENDED_FOR_THE_CALLER, joinable_run, outcome
from agentogami.hosts.delivery_widget import activity_step, step_words
from agentogami.hosts.developer_gateway import MCP_WWW_AUTHENTICATE, MCP_WWW_AUTHENTICATE_NO_TOKEN, origin_allowed
from agentogami.hosts.run_citations import run_citations
from agentogami.hosts.run_refusal import close_unconfirmed, content_filter_refusal, unconfirmed_answer
from agentogami.kernel.events.tool_progress import ToolStarted

__all__ = ["ASK_WAIT_S", "CARD_URI", "GET_RUN_MAX_WAIT_S", "McpEndpoint", "PROGRESS_EVERY_S", "TOOL_NAMES", "build_server"]

logger = logging.getLogger(__name__)

# NET-NEW (docs/REFERENCE-PARAMETERS.md "Developer platform"): Cloudflare cuts a request that is silent for 100 s, so a call that waits
# answers (or says "working") well inside it; a client that sends a progress token hears from us every 10 s while it waits.
ASK_WAIT_S = 50.0
GET_RUN_MAX_WAIT_S = 60
PROGRESS_EVERY_S = 10.0
# OBSERVED: delivery_openai's own bounds (a message over 200 000 characters, a name over 128 printable characters, a poll every 0.2 s).
MESSAGE_CHARS = 200_000
ID_CHARS = 128
POLL_S = 0.2

CARD_URI = "agent://card"
RESOURCE_NOT_FOUND = -32002      # the specification's code for a resource that is not there
_RUN_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
STATUSES = ("completed", "working", "waiting_approval", "needs_reconciliation", "limit_reached", "failed", "cancelled")

SENTENCES = {
    "invalid_arguments": "The arguments do not fit this tool: see its input schema.",
    "conversation_busy": "A reply to this conversation is still being written. Wait for it, then ask again.",
    "refused": "The agent cannot take this request.",
    "run_not_found": "No run with this id was found for your key.",
    "rate_limited": "Too many questions in a minute: wait a little, then ask again.",
    "unavailable": "The agent's state is not available right now. Try again in a moment.",
    "agent_incomplete": "The agent did not produce a response.",
    "internal_error": "The agent could not process this request.",
}

RUN_ANSWER: dict[str, Any] = {
    "type": "object",
    "title": "RunAnswer",
    "description": "How a run stands: its status and, once there is one, the agent's answer.",
    "properties": {
        "status": {"type": "string", "enum": list(STATUSES),
                   "description": "completed: the answer is final. working: the agent is still busy, call get_run. waiting_approval: a person "
                                  "on the agent's team has to approve a step first. needs_reconciliation: an action was sent and its outcome "
                                  "is not known; it is not tried again and the team checks it. limit_reached: the agent stopped at a limit; answer "
                                  "holds what it had. failed: the provider refused the request (see refused). cancelled: the run was stopped."},
        "answer": {"type": ["string", "null"], "description": "The agent's answer; null while it is working or when the run was cancelled."},
        "citations": {"type": "array", "description": "The sources the answer was taken from.",
                      "items": {"type": "object", "properties": {"title": {"type": "string"}, "url": {"type": ["string", "null"]},
                                                             "in_view": {"type": "boolean", "description":
                                                                         "true: a document the agent had in front of it, not one it searched."}},
                                "required": ["title", "url"], "additionalProperties": False}},
        "run_id": {"type": "string", "description": "This turn's run. Pass it to get_run."},
        "conversation_id": {"type": ["string", "null"], "description": "Pass it to ask to continue this conversation; null from get_run."},
        "refused": {"type": "string", "enum": ["content_filter"],
                    "description": "Present when the provider's content filter refused the request; answer then holds the platform's fixed sentence."},
    },
    "required": ["status", "answer", "citations", "run_id", "conversation_id"],
    "additionalProperties": False,
}

TOOLS = (
    types.Tool(
        name="ask",
        title="Ask the agent",
        description=(
            "Ask this agent a question or give it a task, and get its answer: one turn of a conversation. Pass the conversation_id of an "
            "earlier answer to continue that conversation; leave it out to start a new one. The call waits up to 50 seconds for the answer. "
            "If status is 'working' the agent is still busy: call get_run with the run_id to collect the answer. If status is "
            "'waiting_approval' a person on the agent's team has to approve a step first; this key cannot approve anything, so check "
            "get_run later. Answers carry citations when the agent used its knowledge."),
        inputSchema={
            "type": "object",
            "properties": {
                "message": {"type": "string", "minLength": 1, "maxLength": MESSAGE_CHARS,
                            "description": "What to ask or tell the agent, in your own words."},
                "conversation_id": {"type": "string", "minLength": 1, "maxLength": ID_CHARS,
                                    "description": "The conversation_id of an earlier answer, to continue that conversation. Omit to start a new one."},
            },
            "required": ["message"],
            "additionalProperties": False,
        },
        outputSchema=RUN_ANSWER,
        annotations=types.ToolAnnotations(title="Ask the agent", readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                                          openWorldHint=True),   # the agent may reach the client's systems and the web; a write waits for approval
    ),
    types.Tool(
        name="get_run",
        title="Get a run",
        description=(
            "Read the state and the answer of a run that ask started with this key. Waits up to wait_s seconds (0 to 60, default 0) for a run "
            "that is still working or waiting for approval to finish. A run id that is not yours is reported as not found."),
        inputSchema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "pattern": _RUN_ID.pattern, "description": "The run_id that ask returned."},
                "wait_s": {"type": "integer", "minimum": 0, "maximum": GET_RUN_MAX_WAIT_S, "default": 0,
                           "description": "How many seconds to wait for the run to finish (0 to 60)."},
            },
            "required": ["run_id"],
            "additionalProperties": False,
        },
        outputSchema=RUN_ANSWER,
        annotations=types.ToolAnnotations(title="Get a run", readOnlyHint=True, idempotentHint=True, openWorldHint=False),
    ),
)
TOOL_NAMES = tuple(tool.name for tool in TOOLS)

INSTRUCTIONS = ("Use ask to talk to this agent and get_run to collect an answer that is still being prepared. Read the agent://card resource "
                "to learn what the agent is for. Anything that changes something for real may wait for approval from the agent's team.")

_CAPABILITY_WORDS = {"retrieval": "search of its knowledge", "memory": "memory", "woocommerce": "the shop connector",
                     "web": "web search", "delegation": "sub-agents for separate lookups"}


class ToolFailure(Exception):
    """A refusal with one of the fixed codes (`SENTENCES`): the tool's `isError` result."""

    def __init__(self, code: str, run_id: str | None = None) -> None:
        super().__init__(code)
        self.code, self.run_id = code, run_id


def _error(code: str, run_id: str | None = None) -> types.CallToolResult:
    meta: dict[str, Any] = {"code": code}
    if run_id is not None:
        meta["run_id"] = run_id
    return types.CallToolResult(content=[types.TextContent(type="text", text=f"{code}: {SENTENCES[code]}")], isError=True, _meta=meta)


def _ok(answer: dict[str, Any]) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(answer, ensure_ascii=False))],
                                structuredContent=answer, isError=False)


def _exact(arguments: dict[str, Any], allowed: tuple[str, ...]) -> None:
    if any(name not in allowed for name in arguments):
        raise ToolFailure("invalid_arguments")


def _text_id(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= ID_CHARS or not value.isprintable():
        raise ToolFailure("invalid_arguments")
    return value


def session_for(principal: Principal, conversation_id: str) -> str:
    """`mcp-` + sha256(tenant, subject, conversation_id)[:32]: another key's conversation_id never names this key's session."""
    seed = "\0".join((principal.tenant_id, principal.subject_id, conversation_id))
    return "mcp-" + hashlib.sha256(seed.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def build_server(kernel: Any, authenticator: Authenticator, delivery: DeliveryConfig, *, limiter: Any = None) -> Server:
    """The low-level MCP server of this agent: the two tools, the card, and the catch-all around every handler."""
    from agentogami.hosts.erased_replay import refuse_erased_start

    title = readable_title(kernel.spec.name, "Agent")
    model_id = shown_agent_name(kernel.spec.name, "agent")
    language = delivery.widget.language if delivery.widget else "auto"
    server: Server = Server(model_id, version=__version__, instructions=INSTRUCTIONS)

    # -- the caller --

    def caller(request: Request | None) -> Principal:
        principal = None if request is None else request.scope.get("agentogami.principal")
        if not isinstance(principal, Principal):
            raise RuntimeError("an MCP call that reached a handler without a principal")
        return principal

    # -- waiting for a run --

    async def wait_for(run_id: str, principal: Principal, seconds: float, notify: Callable[[int, str], Awaitable[None]] | None):
        """The run's result once it is terminal or waits for an approval, or the latest one at the deadline. Each progress
        note names the run's current step (one word of `ACTIVITY_STEPS`, read from its tool frames; nothing else)."""
        deadline = time.monotonic() + seconds
        next_progress = time.monotonic() + PROGRESS_EVERY_S
        sent = 0
        step = ["work"]

        async def watch() -> None:
            async with kernel.deltas.subscribe(run_id, follow=True) as feed:
                async for item in feed:
                    if isinstance(item, ToolStarted):
                        step[0] = activity_step(item.tool)

        watcher = None
        try:
            while True:
                current = await kernel.runtime.result(run_id, principal)   # NotFound for another caller's run, before any watch
                if watcher is None and notify is not None:
                    watcher = asyncio.create_task(watch())
                if current.status in ENDED_FOR_THE_CALLER:
                    return current
                now = time.monotonic()
                if now >= deadline:
                    return current
                if notify is not None and now >= next_progress:
                    next_progress = now + PROGRESS_EVERY_S
                    sent += 1
                    await notify(sent, step_words(step[0], language))
                await asyncio.sleep(max(0.0, min(POLL_S, deadline - time.monotonic())))
        finally:
            if watcher is not None:
                watcher.cancel()
                try:
                    await watcher
                except asyncio.CancelledError:
                    pass
                except Exception:   # the notes fall back to "Working"; the answer is not affected, but say so
                    logger.warning("MCP progress of run %s: the step watcher failed", run_id, exc_info=True)

    def notifier(context: Any) -> Callable[[int, str], Awaitable[None]] | None:
        token = None if context.meta is None else context.meta.progressToken
        if token is None:
            return None

        async def notify(count: int, words: str) -> None:
            try:   # The current step in words ("Searching the documents"); MCP cannot stream a tool's result
                await context.session.send_progress_notification(token, float(count), None, f"{words}…",
                                                                 related_request_id=context.request_id)
            except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                pass      # the caller left: the run goes on (design section 14 #9), nothing to tell

        return notify

    # -- the answer --

    async def answer_of(current: Any, principal: Principal, conversation_id: str | None) -> types.CallToolResult:
        status = current.status
        if status not in ENDED_FOR_THE_CALLER:
            return _ok({"status": "working", "answer": None, "citations": [], "run_id": current.run_id, "conversation_id": conversation_id})
        refusal = await content_filter_refusal(kernel, principal, current, language)
        citations: list[dict[str, Any]] = []
        if refusal is None and status is RunStatus.COMPLETED:   # a cut-short run answers LIMIT_TEXT, with no sources
            citations = [citation.model_dump(mode="json") for citation in await run_citations(kernel, principal, current.run_id)]
        content, _finish, extra = outcome(current, citations, refusal, await unconfirmed_answer(kernel, principal, current, language))
        extra = extra or {}
        if content is None:
            if status is RunStatus.CANCELLED:
                return _ok({"status": "cancelled", "answer": None, "citations": [], "run_id": current.run_id, "conversation_id": conversation_id})
            raise ToolFailure("agent_incomplete", current.run_id)
        body: dict[str, Any] = {"status": extra["status"], "answer": content, "citations": extra.get("citations", []),
                                "run_id": current.run_id, "conversation_id": conversation_id}
        if "refused" in extra:
            body["refused"] = extra["refused"]
        return _ok(body)

    # -- the tools --

    async def ask(arguments: dict[str, Any], context: Any) -> types.CallToolResult:
        _exact(arguments, ("message", "conversation_id"))
        message = arguments.get("message")
        if not isinstance(message, str) or not message.strip() or "\x00" in message or len(message) > MESSAGE_CHARS:
            raise ToolFailure("invalid_arguments")
        given = arguments.get("conversation_id")
        conversation_id = _text_id(given) if given is not None else _secrets.token_urlsafe(16)
        request = context.request
        principal = caller(request)
        if limiter is not None:       # per key (a gateway request) or per address: the same limit as POST /v1/chat/completions
            allowed, wait = limiter.check(request, "completions")
            if not allowed:
                logger.warning("MCP ask limited")
                return _error_with_wait(wait)
        session_id = session_for(principal, conversation_id)
        request_key = f"mcp-{_secrets.token_hex(16)}"
        try:
            await refuse_erased_start(kernel.host.units, principal, session_id, message, request_key, False)
            try:
                run_id = await kernel.runtime._start_authenticated(principal, session_id, message, request_key, False, mode="work")
            except Conflict as busy:
                if (await joinable_run(kernel, principal, busy, session_id, message) is not None   # the same question again
                        or not await close_unconfirmed(kernel, principal, busy)):
                    raise
                run_id = await kernel.runtime._start_authenticated(principal, session_id, message, request_key, False, mode="work")
        except Conflict as busy:
            joined = await joinable_run(kernel, principal, busy, session_id, message)
            if joined is None:
                raise ToolFailure("conversation_busy") from None
            run_id = joined   # the same question asked again: wait for the answer already being written
        except GuardViolation:
            raise ToolFailure("refused") from None
        except NotFound:
            raise ToolFailure("unavailable") from None
        current = await wait_for(run_id, principal, ASK_WAIT_S, notifier(context))
        return await answer_of(current, principal, conversation_id)

    def _error_with_wait(wait: int) -> types.CallToolResult:
        result = _error("rate_limited")
        result.meta = {**(result.meta or {}), "retry_after_s": int(wait)}
        return result

    async def get_run(arguments: dict[str, Any], context: Any) -> types.CallToolResult:
        _exact(arguments, ("run_id", "wait_s"))
        run_id = arguments.get("run_id")
        if not isinstance(run_id, str) or _RUN_ID.fullmatch(run_id) is None:
            raise ToolFailure("invalid_arguments")
        wait = arguments.get("wait_s", 0)
        if isinstance(wait, bool) or not isinstance(wait, int) or not 0 <= wait <= GET_RUN_MAX_WAIT_S:
            raise ToolFailure("invalid_arguments")
        principal = caller(context.request)
        try:
            current = await wait_for(run_id, principal, float(wait), notifier(context))
        except NotFound:
            raise ToolFailure("run_not_found") from None      # another key's run and an unknown id are the same answer
        return await answer_of(current, principal, None)

    handlers: dict[str, Callable[[dict[str, Any], Any], Awaitable[types.CallToolResult]]] = {"ask": ask, "get_run": get_run}

    # -- the handlers the SDK dispatches to (each one wrapped: nothing but a fixed sentence leaves) --

    async def list_tools(_request: types.ListToolsRequest) -> types.ServerResult:
        return types.ServerResult(types.ListToolsResult(tools=list(TOOLS)))

    async def call_tool(request: types.CallToolRequest) -> types.ServerResult:
        name = request.params.name
        handler = handlers.get(name)
        if handler is None:
            raise McpError(types.ErrorData(code=types.INVALID_PARAMS, message="Unknown tool"))
        try:
            context = server.request_context
            return types.ServerResult(await handler(dict(request.params.arguments or {}), context))
        except ToolFailure as refused:
            return types.ServerResult(_error(refused.code, refused.run_id))
        except NotFound:
            return types.ServerResult(_error("run_not_found"))
        except StateUnavailable:
            return types.ServerResult(_error("unavailable"))
        except Exception:
            logger.exception("MCP tool %s failed", name)       # the traceback stays in the log; the caller gets the fixed sentence
            return types.ServerResult(_error("internal_error"))

    def card() -> dict[str, Any]:
        spec = kernel.spec
        body: dict[str, Any] = {"name": title, "model": model_id}
        if delivery.agent_purpose:
            body["purpose"] = delivery.agent_purpose
        body["tools"] = sorted({_CAPABILITY_WORDS[name] for name in spec.capabilities if name in _CAPABILITY_WORDS})
        body["approvals"] = ("A step that changes something outside the conversation waits for approval from the agent's team. "
                             "A developer key cannot approve: ask returns waiting_approval and get_run shows the result later.")
        return body

    async def list_resources(_request: types.ListResourcesRequest) -> types.ServerResult:
        resource = types.Resource(uri=AnyUrl(CARD_URI), name="card", title="Agent card", mimeType="application/json",
                                  description="What this agent is: its name, the model name it answers as, what it is for, what it can use "
                                              "and how approvals work.")
        return types.ServerResult(types.ListResourcesResult(resources=[resource]))

    async def read_resource(request: types.ReadResourceRequest) -> types.ServerResult:
        if str(request.params.uri) != CARD_URI:
            raise McpError(types.ErrorData(code=RESOURCE_NOT_FOUND, message="Resource not found"))
        text = json.dumps(card(), ensure_ascii=False)       # (a failure here is `guarded`'s: a fixed -32603)
        return types.ServerResult(types.ReadResourceResult(
            contents=[types.TextResourceContents(uri=AnyUrl(CARD_URI), mimeType="application/json", text=text)]))

    def guarded(handler: Callable[[Any], Awaitable[types.ServerResult]]) -> Callable[[Any], Awaitable[types.ServerResult]]:
        async def wrapper(request: Any) -> types.ServerResult:
            try:
                return await handler(request)
            except McpError:
                raise
            except Exception:
                logger.exception("MCP handler failed")
                raise McpError(types.ErrorData(code=types.INTERNAL_ERROR, message="Internal error")) from None
        return wrapper

    # Registered on the table itself, not through the SDK's decorators: those validate against the schema with jsonschema (its message
    # carries the caller's value) and answer `str(exception)` for anything a tool raises.
    server.request_handlers[types.ListToolsRequest] = guarded(list_tools)
    server.request_handlers[types.CallToolRequest] = call_tool
    server.request_handlers[types.ListResourcesRequest] = guarded(list_resources)
    server.request_handlers[types.ReadResourceRequest] = guarded(read_resource)
    return server


# ---- the ASGI door -----------------------------------------------------------------------------------------------------------


def _refusal(status: int, message: str, kind: str, code: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": kind, "param": None, "code": code}}, status_code=status,
                        headers={"Cache-Control": "no-store", **(headers or {})})


class McpEndpoint:
    """`POST /mcp` as an ASGI app, mounted by `api._mount_delivery`. `run()` is the SDK manager's lifetime: the host enters it in its
    loop exit stack (`__main__.serve`); a request that arrives while it is not running is `503`, never an exception."""

    def __init__(self, kernel: Any, authenticator: Authenticator, delivery: DeliveryConfig, *, limiter: Any = None) -> None:
        self.kernel, self.authenticator = kernel, authenticator
        self.internal = kernel.spec.audience == "internal"
        self.server = build_server(kernel, authenticator, delivery, limiter=limiter)
        self.manager = StreamableHTTPSessionManager(self.server, json_response=False, stateless=True)
        self.running = False      # true only inside `run()`: the SDK needs its task group, which `run()` makes

    @asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        async with self.manager.run():
            self.running = True
            try:
                yield
            finally:
                self.running = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        started = False

        async def watched(message: Any) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            refusal = await self.judge(request, scope)
            if refusal is not None:
                await refusal(scope, receive, send)
                return
            if not self.running:      # a flag `run()` sets, not the SDK's error text
                logger.error("MCP was called before its session manager runs")
                await _refusal(503, "The MCP server is not ready.", "server_error", "unavailable", {"Retry-After": "5"})(scope, receive, send)
                return
            await self.manager.handle_request(scope, receive, watched)
        except Exception as failure:
            if started:
                logger.warning("MCP answer broke off (%s)", type(failure).__name__)
                return
            logger.exception("MCP request failed")
            await _refusal(500, "The MCP server could not process this request.", "server_error", "internal_error")(scope, receive, send)

    async def judge(self, request: Request, scope: Scope) -> JSONResponse | None:
        """The refusal for this request, or `None` when it may go to the SDK (the principal is then in the scope for the handlers)."""
        if request.method != "POST":
            return _refusal(405, "Use POST: this server sends no server-initiated stream and keeps no session.",
                            "invalid_request_error", "method_not_allowed", {"Allow": "POST"})
        if not origin_allowed(request.headers.get("origin"), request.headers.get("host")):
            logger.warning("MCP request refused: an Origin of another host")
            return _refusal(403, "Cross-origin requests are not accepted.", "permission_error", "forbidden_origin")
        gateway = getattr(self.authenticator, "gateway", None)
        asserted = gateway is not None and gateway.present(request)
        if not asserted and not request.headers.get("authorization", "").startswith("Bearer "):
            return self.unauthorized(token=False)      # a cookie alone is no credential here; no bearer token came
        try:
            principal = self.authenticator.authenticate(request)
        except Unauthorized as refused:
            logger.warning("MCP request refused (%s)", refused)
            return self.unauthorized()
        if self.internal:
            current = await self.authenticator.current(principal.client_id, principal.tenant_id, principal.subject_id)
            if current is None or not current.client_staff:
                logger.warning("MCP request refused: internal agent, key is not client staff")
                return _refusal(403, "This agent is internal: only client staff keys may use it", "permission_error", "internal_agent")
        scope["agentogami.principal"] = principal
        return None

    @staticmethod
    def unauthorized(token: bool = True) -> JSONResponse:
        """The 401 with the challenge of RFC 6750: the realm alone when no bearer token came, `error="invalid_token"` when one did not hold
        (the platform's gateway says the same bytes)."""
        return _refusal(401, "Invalid API key", "authentication_error", "invalid_api_key",
                        {"WWW-Authenticate": MCP_WWW_AUTHENTICATE if token else MCP_WWW_AUTHENTICATE_NO_TOKEN})
