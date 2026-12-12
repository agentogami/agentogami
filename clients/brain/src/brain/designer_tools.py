"""05.37 the designer's typed-operation tool: `propose_agent_ops`.

A WRITE_IDEMPOTENT workspace write of the DRAFT only (`design/agent-draft.json`): it is not built, not live and not an
approval, so it is ApprovalNever like the working notes; building is `brain.build_agent` and needs the client. The
destination, the strict operation union and the fix-cycle rule live in `designer_ops` / `designer_destination`; this
module is the declaration, its lost-response fixture and the history consumer that lets the client's quoted words be
checked against what they actually wrote.
"""
from __future__ import annotations

import asyncio
from functools import partial

from agentogami.api import NEVER, EffectClass, NativeToolLostResponseFixture, ToolOutcome, ToolSpec, tool
from brain.designer_destination import BrainDesignerDestination, _BoundDesigner
from brain.designer_ops import MAX_PINNED, OpsRequest, ops_of
from brain.proposal import PROPOSAL_REPLAY_WINDOW_S
from brain.ext.workspace import WorkspaceError


def _bound(ctx):
    from brain.bound_services import _BoundBrain
    bound = ctx.deps.designer if isinstance(ctx.deps, _BoundBrain) else ctx.deps
    if not isinstance(bound, _BoundDesigner):
        raise WorkspaceError('the designer draft requires the authenticated host binding')
    return bound


def user_texts(messages, client_texts=None):
    """What the client wrote in this conversation (their prompts only), for checking quoted words. RF-21 review (finding 1,
    round-2 (6)): `client_texts` is the host's allow-list, the inputs of the runs a person sent (their admission's origin): a
    prompt that is not one of them (the platform's own event text, a run whose origin cannot be read) is never the client's
    words, in the run it starts or in any later turn's history. None only for a bare binding with no host (as before)."""
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    from brain.carried import carried_words
    found = []
    for message in messages:
        if not isinstance(message, ModelRequest):
            continue
        for index, part in enumerate(message.parts):
            if not (isinstance(part, UserPromptPart) and isinstance(part.content, str)):
                continue
            carried = carried_words(message, index)
            if carried is not None:
                # The platform's copy of a failed turn's message; its words count when the client sent them (the
                # allow-list decides: the whole input, or its start when the copy was cut), never the platform's line
                words, cut = carried
                if words and (client_texts is None or words in client_texts
                              or (cut and any(text.startswith(words) for text in client_texts))):
                    found.append(words)
            elif client_texts is None or part.content in client_texts:
                found.append(part.content)
            else:
                # A message with files is one prompt, the typed text, a blank line and the attachment blocks (the runtime's
                # first request, `run.input + "\n\n" + rendered files`). The typed text is the person's words; the file's text never is
                typed = max((text for text in client_texts if part.content.startswith(text + ATTACHMENT_SEPARATOR)), key=len,
                            default=None)
                if typed is not None:
                    found.append(typed)
    return tuple(found)


ATTACHMENT_SEPARATOR = '\n\n'   # = agentogami/kernel/runtime/lifecycle.py: between a run's input and its rendered attachments


def _resource(args, ctx):
    bound = _bound(ctx)
    if bound.check is not None:
        bound.check()
    return bound.destination.resource()


@tool(ToolSpec(name='propose_agent_ops', version='1', input_model=OpsRequest, scopes=('workspace.propose',),
    effect=EffectClass.WRITE_IDEMPOTENT, approval=NEVER, resolve_resource=_resource,
    resolve_preconditions=lambda args, ctx: _bound(ctx).destination.preconditions(),
    idempotency_window_s=PROPOSAL_REPLAY_WINDOW_S,
    # P97a: a refusal that asks the brain to read first carries the whole instructions (up to 16,000 characters, Persian is two
    # bytes a letter): a result over the default 10,000 bytes would be spilled to an artifact the brain must open to copy from
    max_result_tokens=40_000))
async def propose_agent_ops(action, ctx):
    """Edit the agent's draft with typed operations (set_purpose, edit_purpose, add_capability, set_tool, add_knowledge,
    add_connection, set_guardrail, set_model, set_subagent, add_skill, remove_skill, remove_capability, record_setting). Every operation carries its evidence:
    the client's exact words, a page, or a test. The whole batch is validated and lands or is refused; after three
    refused batches ask the client. This never builds or deploys."""
    bound = _bound(ctx)
    if (action.prepared.call_key[0], action.generation) != (bound.run_id, bound.generation):
        raise WorkspaceError('designer run binding changed')
    if bound.catch_up is not None:
        # WS-C (docs/use-cases/CLAUDE-CODE-STUDY.md section 3.3, rule 10): the first change after a reset names the record stamp it
        # read; checked before the batch is read, so a refusal here spends no fix cycle
        refusal = await bound.catch_up(str(action.prepared.args.get('stamp') or ''))
        if refusal is not None:
            return ToolOutcome.no_effect_failure(model_result=refusal)
    texts = user_texts(getattr(ctx, '_messages', ()) or (),
                       None if bound.client_texts is None else await bound.client_texts())
    check = None if bound.check is None else partial(bound.check, action)
    # The workspace's knowledge sources are read here, on the loop, before the blocking write takes the writer lock.
    # The sources a batch pins are measured with them (their content hash and pinned size), and only those
    pins = _pinned_names(action.prepared.model_dump(mode='json')['args'])
    known = {} if bound.knowledge is None else {'knowledge': await (bound.knowledge(pins) if pins else bound.knowledge())}
    if bound.cases is not None:
        # The current set's cases, read on the loop, to resolve a test named by its question or number; read only
        # when the batch has such a test (an empty tuple resolves nothing and still lets one that names no case through)
        sent = action.prepared.model_dump(mode='json')['args']
        named = [op.get('evidence') or {} for op in sent.get('ops') or () if isinstance(op, dict)]
        known['cases'] = (await bound.cases() if any(item.get('kind') == 'test' and not str(item.get('text', '')).startswith('case:')
                                                     for item in named if isinstance(item, dict)) else ())
    return await asyncio.to_thread(partial(bound.destination.execute, action, check=check, user_texts=texts, **known))


def _pinned_names(args) -> tuple[str, ...]:
    """Every name or id the batch's add_knowledge operations pin, or () (an unreadable batch is refused later, as before);
    And their sources (the default carries them all when they fit)."""
    try:
        request = ops_of(args)
    except ValueError:
        return ()
    # An add_knowledge that names no pin has every source measured too, for the platform's default (at most MAX_PINNED);
    # And one that names some, so a small set is carried whole when it all fits
    return tuple(dict.fromkeys(name for op in request.ops if getattr(op, 'op', None) == 'add_knowledge'
                               for name in (*op.pinned, *(op.sources if len(op.sources) <= MAX_PINNED else ()))))


propose_agent_ops.fn._agentogami_platform_history_consumer = True


def _lost_response_setup():
    # The lost-response proof is routed through the one reviewed setup seam (proposal -> testing), as the notes' are.
    from brain.proposal import _lost_response_setup as seam
    return seam(note='propose_agent_ops')


propose_agent_ops = propose_agent_ops.model_copy(update={'fixtures': (
    NativeToolLostResponseFixture(propose_agent_ops.spec, propose_agent_ops.fn, _lost_response_setup),)})


from brain.tool_text import describe  # noqa: E402  (Lane P: p11 rules live in the description)
# The turn guards (ext/brain/guards.py) wrap the body of each declared brain tool.
from brain.guards import guarded  # noqa: E402
propose_agent_ops = describe(guarded(propose_agent_ops, replay=lambda action, ctx: _bound(ctx).destination.has_applied(action)))
