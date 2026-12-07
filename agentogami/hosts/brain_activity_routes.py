"""05.27 / the Activity tab's durable half, read only.

While a brain turn runs, the Activity tab shows 02.24's live tool frames. After a reload those frames are gone, so
this route rebuilds each step from the durable message history the transcript route already reads
(`read_workspace_transcript`: the owner's latest associated conversation, nothing else). Each step is a tool call
and its return, with:

* the input and result previews made by the SAME bounded redactor the live frames use (`preview_text`), so a
  reload shows what the run showed and never more;
* a result that carries data rows withheld, exactly as the admin transcript withholds it (`_admin_row_bearing`);
* the duration the history can prove: the model response's time to the tool return's time (None when either is
  missing). It is a display figure, never budget or billing authority.

It writes nothing and grants nothing. A view (Simple or Advanced) only decides whether the person sees it.
"""
import asyncio
import json
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from pydantic_ai.messages import ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart

from agentogami.contracts import Principal
from agentogami.hosts.admin_projection import admin_row_bearing
from agentogami.kernel.events.tool_progress import preview_text
from agentogami.kernel.runtime.workspace_reads import read_workspace_transcript

MAX_STEPS = 100          # NET-NEW display bound: the newest steps of the latest conversation
MAX_INPUT = 300
MAX_RESULT = 500
WITHHELD = 'Withheld: this result contains data rows.'


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra='forbid')


class ActivityStep(Frozen):
    run_id: str
    tool_call_id: str
    tool: str
    state: Literal['pending', 'completed', 'error']
    input: str
    result: str
    duration: float | None


class BrainActivity(Frozen):
    steps: tuple[ActivityStep, ...]
    steps_hidden: int


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 3] + '...'


def _preview(value, limit: int) -> str:
    if not isinstance(value, (str, int, float, bool, list, dict, type(None))):
        value = str(value)
    return _cut(preview_text(value), limit)


def project_activity(rows) -> BrainActivity:
    """Tool calls and returns of the owner's history, oldest first, the newest `MAX_STEPS` kept."""
    steps, open_calls = [], {}
    for run_id, _idx, message in rows:
        stamp = message.timestamp if isinstance(message, ModelResponse) else None
        for part in message.parts:
            if isinstance(part, ToolCallPart):
                step = {'run_id': run_id, 'tool_call_id': part.tool_call_id, 'tool': part.tool_name, 'state': 'pending',
                    'input': _preview(part.args if part.args is not None else {}, MAX_INPUT), 'result': '',
                    'duration': None, 'called': stamp}
                open_calls[(run_id, part.tool_call_id)] = step
                steps.append(step)
            elif isinstance(part, (ToolReturnPart, RetryPromptPart)):
                step = open_calls.get((run_id, part.tool_call_id))
                if step is None or step['tool'] != part.tool_name:
                    continue
                failed = isinstance(part, RetryPromptPart)
                content = part.content if isinstance(part.content, str) else json.dumps(part.content, default=str)
                step['state'] = 'error' if failed else 'completed'
                step['result'] = WITHHELD if admin_row_bearing(content) else _preview(content, MAX_RESULT)
                returned = getattr(part, 'timestamp', None)
                if step['called'] is not None and returned is not None:
                    step['duration'] = max(0.0, (returned - step['called']).total_seconds())
    shown = steps[-MAX_STEPS:]
    return BrainActivity(steps=tuple(ActivityStep(**{key: value for key, value in step.items() if key != 'called'})
        for step in shown), steps_hidden=len(steps) - len(shown))


def brain_activity_router(kernel, products, authenticator):
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix='/api/workspaces/{workspace_id}/brain', tags=['activity'])

    @router.get('/activity', response_model=BrainActivity)
    async def activity(workspace_id: str, principal: actor):
        await asyncio.to_thread(products.owned, principal, workspace_id)
        _session, _latest, rows = await read_workspace_transcript(kernel.host.units, principal, workspace_id)
        return project_activity(rows)

    return router
