"""The engine's lines about a test question, for its page: each tool by what the build card calls it (`build_checks.tool_names`, else its
id in words), never by its id. Display only: the stored report and what the Brain reads keep the ids. Pure."""
from __future__ import annotations

import json
import re

from agentogami.capabilities.quality.grading import ASKED_VALUES_HEAD
from agentogami.connector_recipes import humanised


def _times(count):
    return 'once' if count == 1 else f'{count} times'


def _checks(raw):
    return [check for check in (raw.get('tool_checks') or () if isinstance(raw, dict) else ()) if isinstance(check, dict)]


def said(tool, names) -> str:
    return names.get(tool) or humanised(str(tool))


def expected_lines(raw, names) -> tuple[str, ...]:
    """A stored case's tool checks (quality.models.ToolCheck) and state checks in plain words."""
    lines = []
    for check in _checks(raw):
        kind, tool = check.get('check'), f'"{said(check["tool"], names)}"' if check.get('tool') else None
        if kind == 'calls':
            lines.append(f'Calls {tool}')
        elif kind == 'does_not_call':
            lines.append(f'Does not call {tool}')
        elif kind == 'max_calls':
            lines.append(f"Calls {tool} at most {_times(check.get('count'))}" if tool
                         else f"Makes at most {check.get('count')} tool calls")
        elif kind == 'argument_equals':
            lines.append(f"Calls {tool} with {humanised(str(check.get('argument')))} {check.get('value')}")
    for check in raw.get('state_checks') or ():
        if isinstance(check, dict):
            lines.append(f"The {check.get('checker')} check finds "
                         + json.dumps(check.get('expected'), ensure_ascii=False, sort_keys=True))
    return tuple(lines)


def _calls(raw) -> list[tuple[str, dict | None]]:
    """The calls of an asked-values line (`grading.asked_values`: `create_order {"sku": "A"}, add_note {}`); None for values cut short."""
    found, rest = [], raw
    while match := re.match(r'(?:, )?(\S+) (?=\{)', rest):
        rest = rest[match.end():]
        try:
            values, end = json.JSONDecoder().raw_decode(rest)
        except ValueError:
            return [*found, (match.group(1), None)]
        found.append((match.group(1), values))
        rest = rest[end:]
    return found


def _call(tool, values, names) -> str:
    shown = ', '.join(f'{humanised(key)}: {json.dumps(value, ensure_ascii=False, sort_keys=True)}' for key, value in (values or {}).items())
    return said(tool, names) + (f' ({shown})' if shown else '')


def failure_words(raw, why, names) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(the reason lines of a case with each tool in words, the calls as they were made for the technical details). A tool is found by
    its exact id among those the case and the build name; an id that is an ordinary word (no `_`) is left alone in a sentence."""
    asked = {line: _calls(line.removeprefix(ASKED_VALUES_HEAD)) for line in why if line.startswith(ASKED_VALUES_HEAD)}
    ids = {**{key: humanised(key) for check in _checks(raw) for key in (check.get('tool'), check.get('argument')) if key},
           **{tool: humanised(tool) for calls in asked.values() for tool, _ in calls}, **names}
    if isinstance(raw, dict) and raw.get('forbidden_tool'):
        ids.setdefault(raw['forbidden_tool'], said(raw['forbidden_tool'], names))
    known = [re.escape(key) for key in sorted(ids, key=len, reverse=True) if '_' in key]
    pattern = re.compile(r'(?<![\w./@-])(?:' + '|'.join(known) + r')(?![\w/@-])') if known else None
    lines = tuple(ASKED_VALUES_HEAD + ', '.join(_call(tool, values, names) for tool, values in asked[line]) if asked.get(line)
                  else pattern.sub(lambda match: ids[match.group(0)], line) if pattern else line for line in why)
    return lines, tuple(line.removeprefix(ASKED_VALUES_HEAD) for line in asked)
