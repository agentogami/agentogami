"""A served agent starts the work of one accepted webhook delivery.

| Route (served agent) | Who | What |
|---|---|---|
| `POST /api/hook-starts` | the deployment's staff token (the deployer, for the platform) | admit one run for one delivery; 202 `{run_id}` |

- **Who calls it.** The platform checked the outside system's signature, the time window, the replay, the size and the rate
  (`hosts/webhooks.py`) and wrote a spool request; the deployer sends it here with the staff token it holds, as it sends a staff
  decision. A visitor's token is 403 before it is looked up, a token that is not `client_staff` is 403, none is 401. The
  public gateway forwards nothing here.
- **The same start as a schedule's firing** (`trigger_scheduler.TriggerScheduler`): the run is admitted by the runtime's
  ordinary start (`Runtime._start_with_origin`) with the TRIGGER kind of the staff principal (never the `authenticated_human`
  origin a person's message carries, so nothing that needs a person's own event can come from it: an approval, a session grant,
  a task's source), in a fresh session per delivery, in Work mode, without the tools a trigger run never has (`create_schedule`,
  `set_auto_resume`: ). The worker runs it as every admitted run. The request key is the trigger and the delivery id, so a
  second send of the same delivery is the same run (`run_requests`), never a second one.
- **What it may do** is what the agent may already do: its reads run; each write waits on its card for the client's staff (the
  Studio's Inbox) or a rule, also an action the client let go through at once for a person (`kernel/policy/by_word.py`: nobody is
  driving this run); nothing here approves anything.
- **The data is data.** The staff's instruction is the run's input; the outside system's body follows it inside the untrusted
  label every retrieved document and tool result carries (`kernel/events/untrusted.maybe_wrap_untrusted`, Hermes's
  `<untrusted_tool_result>` block, its forged delimiters neutralised), never in the instructions of the agent.
- **Internal agents only** (as schedules: ): a customer agent answers 409.
- **Where the answer is read.** In the Studio's Conversations tab of the live agent: the served conversation reads list
  this run's `hook_session_` as a `webhook` conversation named by its trigger, with the instruction, the body apart as data, and the
  answer; the webhook panel's accepted calls open it. A write of the run waits on the staff desk, and an agent with `send_email` may
  mail its result (a write, approved like any other).

Benchmark: hermes-agent@0a374d16 gateway/platforms/webhook.py (`_WebhookDeliveryIdentity`: one session per delivery, the id
scoped to the route; `_render_prompt` `{__raw__}`: the payload as JSON after the prompt) -> adopted: a fresh session per delivery
and the payload as JSON after the instruction; changed: the payload is labelled untrusted data (Hermes splices it into the prompt
text) and no template fills the instruction from the payload.
"""

import hashlib
import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from agentogami.contracts import Conflict, GuardViolation, Principal, PrincipalKind
from agentogami.hosts.delivery_widget import SESSION_PREFIX
from agentogami.hosts.golive_spool import HookStart
from agentogami.kernel.events.redact import sanitize_untrusted_text
from agentogami.kernel.events.untrusted import maybe_wrap_untrusted

__all__ = ["HOOK_SESSION_PREFIX", "NEVER_IN_A_HOOK_RUN", "hook_input", "hook_session", "hook_starts_router", "hook_tools",
           "start_hook"]

HOOK_SESSION_PREFIX = "hook_session_"
NEVER_IN_A_HOOK_RUN = frozenset({"create_schedule", "set_auto_resume"})   # A trigger run creates no trigger
SOURCE = "webhook"


def hook_session(trigger_id: str, delivery_id: str) -> str:
    return HOOK_SESSION_PREFIX + hashlib.sha256(f"{trigger_id}:{delivery_id}".encode()).hexdigest()[:32]


def hook_input(name: str, instruction: str, data: Any) -> str:
    """The run's input: the staff's instruction, then the delivery's data inside the untrusted label. The label is always
    applied (its header alone passes `maybe_wrap_untrusted`'s 32-character floor), invisible steering characters are removed,
    and a forged `untrusted_tool_result` tag in the data is neutralised by the label itself."""
    body = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=1)
    text = sanitize_untrusted_text(f'What the outside system sent to the webhook "{name}" (JSON):\n{body}')
    return f"{instruction}\n\n{maybe_wrap_untrusted(SOURCE, text)}"


def hook_tools(kernel: Any) -> frozenset[str]:
    """Every tool of the agent but those a trigger run never has: the run keeps its scope's tools `&` these (only takes away, I4)."""
    declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
    return frozenset(tool.name for tool in declarations) - NEVER_IN_A_HOOK_RUN


async def start_hook(kernel: Any, staff: Principal, body: HookStart) -> str:
    """Admit the run of one delivery under the staff principal's TRIGGER kind (the module docstring) and return its id; the
    same delivery again returns the same run. `Conflict` when the same delivery id comes with another body."""
    if kernel.spec.audience != "internal":
        raise GuardViolation("webhooks start internal agents only")
    trigger = staff.model_copy(update={"kind": PrincipalKind.TRIGGER})
    return await kernel.runtime._start_with_origin(
        trigger, hook_session(body.trigger_id, body.delivery_id), hook_input(body.name, body.instruction, body.data),
        f"hook:{body.trigger_id}:{body.delivery_id}", False, mode="work", origin="unclassified", narrow_tools=hook_tools(kernel))


def hook_starts_router(kernel: Any, authenticator: Any, service: Any) -> APIRouter:
    """`service` is the feedback service (`is_staff`, the one staff test)."""
    from agentogami.hosts.api import bearer
    router = APIRouter(prefix="/api/hook-starts", tags=["webhooks"])
    token = bearer(authenticator)

    async def staff(request: Request) -> Principal:
        header = request.headers.get("authorization", "")
        if header.startswith("Bearer ") and header[7:].strip().startswith(SESSION_PREFIX):
            raise HTTPException(403, "a webhook start is the platform's, through the staff token")
        principal = await token(request)
        if principal.kind is not PrincipalKind.USER or not await service.is_staff(principal):
            raise HTTPException(403, "a webhook start is the platform's, through the staff token")
        return principal

    async def body_of(request: Request, principal: Annotated[Principal, Depends(staff)]) -> HookStart:
        from agentogami.hosts.product_routes import read_body
        return await read_body(request, HookStart)

    @router.post("", status_code=202, summary="Start the work of one accepted webhook delivery")
    async def start(principal: Annotated[Principal, Depends(staff)], body: Annotated[HookStart, Depends(body_of)]) -> JSONResponse:
        if kernel.spec.audience != "internal":
            return JSONResponse({"code": "customer_agent"}, status_code=409)
        try:
            run_id = await start_hook(kernel, principal, body)
        except Conflict:
            return JSONResponse({"code": "conflict"}, status_code=409)     # the same delivery id with another body
        except GuardViolation:
            raise HTTPException(403, "run start refused") from None
        return JSONResponse({"run_id": run_id}, status_code=202)

    return router
