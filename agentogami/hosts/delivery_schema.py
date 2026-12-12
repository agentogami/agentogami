"""The schema of the delivery surface (work item 05.53; T05.53c).

One table, `OPERATIONS`, says which routes of the host a client integrates with, what each is called, and what each
answers. `delivery_openapi(app, kernel)` builds the OpenAPI document from the app's real routes and this table:

- a delivered route that is not a route of the app, or a route of `/v1/` or `/widget/v1/` that the table does not list,
  is an error (a route cannot be missing from the schema, or in it without existing);
- the request body of a route is the model of its body dependency (`Depends(start_body)` returns `StartBody`), found on
  the route itself, so the schema cannot say something the handler does not read; a route that reads its body by hand
  (the OpenAI endpoint) names its model here;
- the answers are the models below (or the contract's own: `RunResult`, `Approval`), because the handlers return
  `JSONResponse` and FastAPI cannot see through it.

`scripts/gen_ts_sdk.py` turns that document into the TypeScript SDK (`sdk/typescript/`). The models here are documentation of
what the handlers send; the handlers do not validate against them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, get_type_hints

from pydantic import BaseModel, ConfigDict
from pydantic.json_schema import models_json_schema

from agentogami.contracts import Approval, Principal, RunResult
from agentogami.hosts.checkins import CheckinBody
from agentogami.hosts.conversations import ConversationDetail, ConversationList, LiveNumbers
from agentogami.hosts.handoff_contacts import ContactBody
from agentogami.hosts.delivery import shown_agent_name
from agentogami.hosts.run_citations import Citation

__all__ = ["DELIVERED_ROUTES", "OPERATIONS", "SSE", "Operation", "delivery_openapi"]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunStarted(_Out):
    run_id: str


class RunCancelOut(_Out):
    run_id: str
    status: str | None = None


class HealthOut(_Out):
    status: Literal["ok", "degraded"]


class ModelEntry(_Out):
    id: str
    object: Literal["model"]
    created: int
    owned_by: str


class ModelList(_Out):
    object: Literal["list"]
    data: list[ModelEntry]


class TextPart(BaseModel):
    type: Literal["text"]
    text: str


class ChatMessage(BaseModel):
    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | list[TextPart] | None = None


class ChatCompletionRequest(BaseModel):
    """What the endpoint reads. Only the last user message is the input: earlier messages and system text name the
    conversation and are otherwise ignored, and `tools` and `functions` are refused. Other OpenAI parameters are ignored."""

    model_config = ConfigDict(extra="allow")

    messages: list[ChatMessage]
    model: str | None = None
    stream: bool = False
    n: Literal[1] = 1
    user: str | None = None  # the end user of a shared key: part of the conversation's name (at most 128 printable characters)


class ChatCompletionMessage(_Out):
    role: Literal["assistant"]
    content: str


class ChatCompletionChoice(_Out):
    index: int
    message: ChatCompletionMessage
    finish_reason: Literal["stop", "length"]


class AgentogamiStatus(_Out):
    run_id: str
    status: str
    citations: list[Citation] | None = None  # P39: the sources of a finished answer (`[]` when it cited none), else absent


class ChatCompletion(_Out):
    id: str
    object: Literal["chat.completion"]
    created: int
    model: str
    choices: list[ChatCompletionChoice]
    x_agentogami: AgentogamiStatus | None = None


class ChatCompletionDelta(_Out):
    role: Literal["assistant"] | None = None
    content: str | None = None


class ChatCompletionChunkChoice(_Out):
    index: int
    delta: ChatCompletionDelta
    finish_reason: Literal["stop", "length"] | None = None


class ChatCompletionChunk(_Out):
    """One `data:` line of a streamed completion (the stream ends with `data: [DONE]`)."""

    id: str
    object: Literal["chat.completion.chunk"]
    created: int
    model: str
    choices: list[ChatCompletionChunkChoice]
    x_agentogami: AgentogamiStatus | None = None


class WidgetFilesOut(_Out):
    """Who may attach documents and the visitor's limits; present only when the agent takes files (hosts/widget_uploads.py)."""
    who: Literal["signed_in", "anyone"]
    max_file_bytes: int
    max_files: int
    types: list[str]


class AttachedFile(_Out):
    ref: str
    name: str


class FileAttached(_Out):
    """The file is bound to this visitor and this conversation; send `ref` in the message's `attachment_refs`."""
    conversation_id: str
    file: AttachedFile


class WidgetConfigOut(_Out):
    feedback: bool
    public_key: str
    title: str
    language: str
    direction: Literal["ltr", "rtl", "auto"]
    signed_identity: bool
    max_input_chars: int
    starters: list[str] | None = None  # The empty chat's questions; None means the page offers its own one
    files: WidgetFilesOut | None = None  # Absent when the agent takes no files


class SessionOut(_Out):
    token: str
    expires_at: int
    identified: bool


class MessageStarted(_Out):
    run_id: str
    conversation_id: str


class RunCancelled(_Out):
    run_id: str


class WidgetRunOut(_Out):
    run_id: str
    state: Literal["working", "waiting", "done", "failed"]
    answer: str
    citations: list[Citation]  # P39: the sources of a `done` answer, `[]` otherwise; a title and a link, never a passage


class ContactStored(_Out):
    """The visitor's contact for a hand-off was kept; `shown` is it masked."""
    stored: Literal[True]
    kind: Literal["email", "phone"]
    shown: str


class CheckinStored(_Out):
    """The visitor's answer to "Did you get your answer?" was kept."""
    stored: Literal[True]
    answer: Literal["yes", "no"]


class FeedbackRecorded(_Out):
    status: Literal["recorded"]
    rating: Literal["up", "down", "flag"]


class _Sse:
    """Marker: the answer is a `text/event-stream`."""

    def __repr__(self) -> str:
        return "SSE"


SSE = _Sse()
Kind = Any  # a model class, `[Model]` (a list of it), `SSE`, or None (no body)


@dataclass(frozen=True)
class Operation:
    method: str
    path: str
    operation_id: str
    summary: str
    responses: dict[int, Kind | tuple[Kind, ...]]
    request: type[BaseModel] | None = None  # for a route that reads its body by hand
    public: bool = False  # no bearer token
    stream_flag: str | None = None  # a body field that makes the answer a stream (chat completions' `stream`)
    stream_item: type[BaseModel] | None = None  # what each `data:` line of that stream is
    tag: str = "runs"
    optional: bool = False  # a route only some agents have (the visitor's file upload): documented when the app has it
    upload: bool = False  # the body is one multipart file part named `file`


OPERATIONS: tuple[Operation, ...] = (
    Operation("GET", "/api/healthz", "getHealth", "The host's health (no token)", {200: HealthOut, 503: HealthOut},
              public=True, tag="health"),
    Operation("POST", "/api/sessions/{session_id}/runs", "startRun", "Start a run on a session", {202: RunStarted}),
    Operation("GET", "/api/runs/{run_id}", "getRun", "What a run came to", {200: RunResult}),
    Operation("GET", "/api/runs/{run_id}/events", "streamRunEvents", "A run's events and live text, as a stream",
              {200: SSE}),
    Operation("POST", "/api/runs/{run_id}/cancel", "cancelRun", "Cancel a run",
              {202: RunStarted, 200: RunCancelOut}),
    Operation("POST", "/api/runs/{run_id}/resume", "resumeRun", "Resume an interrupted run", {202: RunStarted}),
    Operation("POST", "/api/runs/{run_id}/continue-fresh", "continueRunFresh", "Continue a run in a fresh one",
              {202: RunStarted}),
    Operation("GET", "/api/approvals", "listApprovals", "The approvals waiting for the caller", {200: [Approval]},
              tag="approvals"),
    Operation("POST", "/api/approvals/{approval_id}", "decideApproval", "Decide one approval", {200: Approval},
              tag="approvals"),
    Operation("GET", "/v1/models", "listModels", "The one model this agent answers as", {200: ModelList}, tag="openai"),
    Operation("POST", "/v1/chat/completions", "createChatCompletion", "A chat completion, streamed or not",
              {200: (ChatCompletion, SSE)}, request=ChatCompletionRequest, stream_flag="stream",
              stream_item=ChatCompletionChunk, tag="openai"),
    Operation("POST", "/v1/feedback", "sendFeedback", "Rate an answer", {201: FeedbackRecorded}, tag="openai"),
    Operation("GET", "/api/conversations", "listConversations",
              "The end users' conversations, newest first, with filters (staff token only)", {200: ConversationList},
              tag="conversations"),
    Operation("GET", "/api/conversations/{session_id}", "getConversation",
              "One conversation, redacted, with each answer's sources and ratings (staff token only)",
              {200: ConversationDetail}, tag="conversations"),
    Operation("GET", "/api/conversations/numbers", "getConversationNumbers",
              "The live agent's numbers for a period, each the count of a filtered list (staff token only)", {200: LiveNumbers},
              tag="conversations"),
    Operation("GET", "/widget/v1/config", "getWidgetConfig", "The chat page's public settings", {200: WidgetConfigOut},
              public=True, tag="widget"),
    Operation("POST", "/widget/v1/session", "createWidgetSession", "Start a visitor session", {201: SessionOut},
              public=True, tag="widget"),
    Operation("POST", "/widget/v1/messages", "sendWidgetMessage", "Send one message", {202: MessageStarted},
              tag="widget"),
    Operation("POST", "/widget/v1/feedback", "sendWidgetFeedback", "Rate an answer", {201: FeedbackRecorded}, tag="widget"),
    Operation("POST", "/widget/v1/conversations/{conversation_id}/files", "attachWidgetFile",
              "Attach one document to the conversation", {201: FileAttached}, tag="widget", optional=True, upload=True),
    Operation("DELETE", "/widget/v1/conversations/{conversation_id}/files", "deleteWidgetFiles",
              "Delete the files of one of this visitor's conversations", {204: None}, tag="widget", optional=True),
    Operation("GET", "/widget/v1/runs/{run_id}", "getWidgetRun", "The state of one message", {200: WidgetRunOut},
              tag="widget"),
    Operation("POST", "/widget/v1/runs/{run_id}/contact", "leaveWidgetContact",
              "Leave a way to reach the visitor for a hand-off", {201: ContactStored}, request=ContactBody, tag="widget"),
    Operation("POST", "/widget/v1/runs/{run_id}/checkin", "checkInWidgetAnswer", "Did you get your answer?",
              {201: CheckinStored}, request=CheckinBody, tag="widget"),
    Operation("POST", "/widget/v1/runs/{run_id}/cancel", "cancelWidgetRun", "Stop one message", {202: RunCancelled},
              tag="widget"),
    Operation("GET", "/widget/v1/runs/{run_id}/events", "streamWidgetRunEvents", "The progress of one message",
              {200: SSE}, tag="widget"),
)

# The routes every delivered host has; an optional one (`Operation.optional`) is documented only where the host has it.
DELIVERED_ROUTES: tuple[tuple[str, str], ...] = tuple((op.method, op.path) for op in OPERATIONS if not op.optional)
_OPTIONAL_ROUTES = frozenset((op.method, op.path) for op in OPERATIONS if op.optional)
_PREFIXES = ("/v1/", "/widget/v1/")


def _request_model(route: Any, declared: type[BaseModel] | None) -> type[BaseModel] | None:
    """The model of the route's body dependency (an `async def x_body(...) -> Model`), else the one the table names."""
    if declared is not None:
        return declared
    found: type[BaseModel] | None = None
    for dependency in route.dependant.dependencies:
        call = dependency.call
        try:
            hint = get_type_hints(call).get("return")
        except Exception:  # noqa: BLE001 - a dependency whose hints cannot resolve is not a body
            continue
        if isinstance(hint, type) and issubclass(hint, BaseModel) and hint is not Principal:
            found = hint
    return found


def _ref(model: type[BaseModel]) -> dict[str, str]:
    return {"$ref": f"#/components/schemas/{model.__name__}"}


def _content(kind: Kind) -> dict[str, Any]:
    if kind is None:
        return {}
    if kind is SSE:
        return {"text/event-stream": {"schema": {"type": "string"}}}
    if isinstance(kind, list):
        return {"application/json": {"schema": {"type": "array", "items": _ref(kind[0])}}}
    return {"application/json": {"schema": _ref(kind)}}


def _models_of(kind: Kind) -> list[type[BaseModel]]:
    if isinstance(kind, list):
        return list(kind)
    return [kind] if isinstance(kind, type) and issubclass(kind, BaseModel) else []


def delivery_openapi(app: Any, kernel: Any) -> dict[str, Any]:
    """The OpenAPI 3.1 document of the delivery surface of `app` (the module docstring). Raises `RuntimeError` when
    the table and the app's routes disagree."""
    from fastapi.openapi.utils import get_openapi
    from fastapi.routing import iter_route_contexts

    present = {(method, route.path): route for route in iter_route_contexts(app.routes) if getattr(route, "path", None)
               for method in (getattr(route, "methods", None) or ())}
    missing = [pair for pair in DELIVERED_ROUTES if pair not in present]
    unlisted = sorted(f"{method} {path}" for (method, path) in present
                      if path.startswith(_PREFIXES) and (method, path) not in set(DELIVERED_ROUTES) | _OPTIONAL_ROUTES
                      and method not in {"HEAD", "OPTIONS"})
    if missing or unlisted:
        raise RuntimeError(f"the delivery table and the host's routes disagree: missing {missing}, unlisted {unlisted}")
    operations = [op for op in OPERATIONS if (op.method, op.path) in present and (
        op.optional or (op.method, op.path) in DELIVERED_ROUTES)]
    routes = [present[(op.method, op.path)] for op in operations]
    schema = get_openapi(title=f"{shown_agent_name(kernel.spec.name, 'Agent')} API", version=str(kernel.spec.version), routes=routes,
                         description="The integration surface of this agent.")
    wanted: list[tuple[type[BaseModel], str]] = []
    paths: dict[str, Any] = {}
    for op in operations:
        generated = schema["paths"][op.path][op.method.lower()]
        operation = {key: generated[key] for key in ("parameters",) if key in generated}
        operation.update(operationId=op.operation_id, summary=op.summary, tags=[op.tag])
        request = _request_model(present[(op.method, op.path)], op.request)
        if request is not None:
            operation["requestBody"] = {"required": True, "content": {"application/json": {"schema": _ref(request)}}}
            wanted.append((request, "validation"))
        if op.upload:
            operation["requestBody"] = {"required": True, "content": {"multipart/form-data": {"schema": {
                "type": "object", "required": ["file"], "properties": {"file": {"type": "string", "format": "binary"}}}}}}
        responses: dict[str, Any] = {}
        for status, kind in op.responses.items():
            kinds = kind if isinstance(kind, tuple) else (kind,)
            content: dict[str, Any] = {}
            for each in kinds:
                content.update(_content(each))
                wanted.extend((model, "serialization") for model in _models_of(each))
            responses[str(status)] = {"description": "Answer", **({"content": content} if content else {})}
        operation["responses"] = responses
        operation["security"] = [] if op.public else [{"bearer": []}]
        if op.stream_flag:
            operation["x-agentogami-stream-flag"] = op.stream_flag
        if op.stream_item is not None:
            operation["x-agentogami-stream-item"] = _ref(op.stream_item)
            wanted.append((op.stream_item, "serialization"))
        paths.setdefault(op.path, {})[op.method.lower()] = operation
    _, definitions = models_json_schema(wanted, ref_template="#/components/schemas/{model}")
    schema["paths"] = paths
    schema["components"] = {"schemas": dict(sorted(definitions.get("$defs", {}).items())),
                            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer",
                                                           "description": "A token of this deployment's token table."}}}
    schema["security"] = [{"bearer": []}]
    return schema
