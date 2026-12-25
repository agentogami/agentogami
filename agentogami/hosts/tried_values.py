"""The example values the client's own systems answered while the agent was designed, for whoever writes a test question.

A question like "Is the [item] in stock?" was written because nobody who wrote it was given an item. The Brain had tried every fixed
question and every connector read with real examples by then, and the engine's history of the design conversation holds each call and its
result. This reads them there; nothing new is stored, and no word of a model says whether a try answered: its recorded result does.

What is left out, because a question of a stranger must not carry it: the values of a look-up by something only one person knows and of
a read bound to the signed visitor (both are about one person), and any value that looks like an address, a long number or a secret.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re

TRY_QUERY, TRY_READ = 'try_named_query', 'try_connector_read'
MAX_TRIED = 12      # NET-NEW (docs/REFERENCE-PARAMETERS.md): the newest tries whose values a question writer is given
VALUE_CHARS = 60    # NET-NEW: a longer text is no value a person types into a question
_PERSONAL = re.compile(r'@|(?!\d{4}-\d{2}-\d{2})(?<!\d)(?:\d[ .()/-]?){7,}')


def _parsed(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _shown(value) -> bool:
    from agentogami.hosts.trial_receipts import _holds_secret
    if type(value) not in (str, int, float):
        return False
    text = str(value).strip()
    return 0 < len(text) <= VALUE_CHARS and not _PERSONAL.search(text) and not _holds_secret(text)


def values_of(tool, args, answer, public_reads) -> dict:
    """The values of one recorded try that a question may hold; {} when it answered nothing or is about one person. `public_reads`: the
    operations of this workspace's connectors that name nobody (`_public_reads`)."""
    args, answer = _parsed(args), _parsed(answer)
    if tool == TRY_QUERY:
        if not (answer.get('rows_read') is True and answer.get('row_count')) or args.get('lookup') or args.get('visitor_parameter'):
            return {}
        given = args.get('examples')
    elif tool == TRY_READ:
        if answer.get('ok') is not True or args.get('operation') not in public_reads:
            return {}
        given = args.get('arguments')
    else:
        return {}
    return {str(name): value for name, value in given.items() if _shown(value)} if isinstance(given, dict) else {}


def _public_reads(store, workspace_id, root) -> frozenset[str]:
    """The operations of the staged connectors that neither match a look-up nor are bound to the visitor. One that cannot be read is
    left out, and so is a name that any staged version declares about one person."""
    from agentogami.hosts.brain_designer_ops import staged_kept_modules
    from agentogami.adapters.http import recipe
    from agentogami.kernel.compose.kept_queries import module_text
    public, personal = set(), set()
    for module in staged_kept_modules(store, workspace_id) if root is not None else ():
        if not module.startswith(recipe.PREFIX):
            continue
        try:
            tools = recipe.decode(recipe.read_declaration(module, module_text(root, module))).tools
        except (ValueError, OSError, TypeError, SyntaxError, RecursionError):
            continue
        for item in tools:
            (personal if item.get('lookup') or item.get('visitor') else public).add(item['name'])
    return frozenset(public - personal)


async def tried_values(kernel, products, principal, workspace_id) -> tuple[dict, ...]:
    """The distinct value sets of the newest MAX_TRIED answered tries of this workspace's design conversation, newest first; () when there
    are none or they cannot be read (a question writer without them is told to use the client's words)."""
    from pydantic_ai.messages import ToolCallPart, ToolReturnPart
    from sqlalchemy import select
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.runtime.execution import decode_history
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    runs, messages, made = tables.runs, tables.messages, tables.message_tool_calls
    try:
        store = await asyncio.to_thread(products.owned, principal, workspace_id)
        public = await asyncio.to_thread(_public_reads, store, workspace_id, kernel.client.root)
        async with kernel.host.units(scope_of(principal)) as uow:
            tried = select(made.c.run_id).join(runs, (runs.c.client_id == made.c.client_id) & (runs.c.tenant_id == made.c.tenant_id)
                                               & (runs.c.run_id == made.c.run_id)).where(
                *in_scope(made, uow.scope), runs.c.session_id == f'brain:{workspace_id}', made.c.tool_name.in_((TRY_QUERY, TRY_READ)))
            rows = (await uow.session.execute(select(messages.c.run_id, messages.c.payload).join(
                runs, (runs.c.client_id == messages.c.client_id) & (runs.c.tenant_id == messages.c.tenant_id)
                & (runs.c.run_id == messages.c.run_id)).where(*in_scope(messages, uow.scope), messages.c.run_id.in_(tried))
                .order_by(runs.c.created_at, runs.c.run_id, messages.c.idx))).all()
    except Exception as error:   # noqa: BLE001 - a help to the writer, never a reason a test is not made
        logging.getLogger(__name__).warning('tried values not read (%s)', type(error).__name__)
        return ()
    calls, found = {}, []
    for run_id, payload in rows:
        try:
            [message] = decode_history([payload])
        except ValueError:
            continue
        for part in message.parts:
            key = (run_id, getattr(part, 'tool_call_id', None))
            if isinstance(part, ToolCallPart):
                calls[key] = part.args
            elif isinstance(part, ToolReturnPart) and key in calls:
                values = values_of(part.tool_name, calls[key], part.content, public)
                if values:
                    found = [item for item in found if item != values] + [values]
    return tuple(found[::-1][:MAX_TRIED])


def in_words(values) -> str:
    """The tried values as the refusal of a blank names them: `store "North", weekday "monday"; item "oak desk"`."""
    return '; '.join(', '.join(f'{name} {json.dumps(value, ensure_ascii=False)}' for name, value in item.items()) for item in values)
