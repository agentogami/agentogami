"""The judge is never silently the agent's own model (issue #168; the coordinator's addition to ).

`quality_judge.deployment_judge` pins the deployment's `judge` role, else the agent's own `main` role, which
REFERENCE-PARAMETERS' judge row ("never the agent's own") says a judge should not be. No new model requirement is added: when the
set's judge is the evaluated agent's own main model, the report says so in one plain line, OWN_JUDGE_NOTE, which the client sees on
the report card (`judge.own_model`) and the brain in `read_agent_quality.latest_self_test.judge`. Read-only."""
from __future__ import annotations

from pydantic import ValidationError

from agentogami.contracts import SpecRef, SpecRejected

OWN_JUDGE_NOTE = "The judge is the agent's own model, so its verdicts are weaker evidence."


async def judge_is_agents_own(kernel, report) -> bool:
    """Whether the judge of `report` (a stored report body or a report card: both carry `judge.model` and
    `pins.agent_spec_ref`) is the evaluated agent's own `main` model. False when there is no judge, no composer to read the
    agent's snapshot with, or no readable snapshot: the line is said only when it is known."""
    model = (report.get('judge') or {}).get('model')
    ref = (report.get('pins') or {}).get('agent_spec_ref')
    composer = getattr(kernel, 'composer', None)
    if not model or not ref or composer is None:
        return False
    try:
        spec = await composer._snapshot(SpecRef.model_validate(ref))
    except (SpecRejected, ValidationError):
        return False
    main = spec.models.get('main')
    return main is not None and main.model.partition(':')[2] == model


async def judge_line(kernel, report) -> dict:
    """The brain's view (`read_agent_quality.latest_self_test`): {"judge": OWN_JUDGE_NOTE} when the judge is the agent's own model,
    else nothing (no token spent on a judge that is another model)."""
    return {'judge': OWN_JUDGE_NOTE} if await judge_is_agents_own(kernel, report) else {}
