"""The engine's lines about a test question, for its page: each tool by what the build card calls it (`build_checks.tool_names`, else its
id in words), never by its id. Display only: the stored report and what the Brain reads keep the ids. Pure."""
from __future__ import annotations

import json
import re

from agentogami.capabilities.quality.grading import ASKED_VALUES_HEAD
from agentogami.capabilities.quality.models import request_check
from agentogami.connector_recipes import humanised
from agentogami.hosts.quality_evidence import REAL_DATABASE_HEAD, TOOL_FAILURE_HEAD, WORLD_GAP_HEAD

# The tool of the engine's line about a call that failed, of the one about a read the test data cannot answer, and of the one that says
# which read asked the client's own database
_FAILED_TOOL = re.compile(re.escape(TOOL_FAILURE_HEAD) + r'(\S+)(?= (?:raised|failed) )')
_GAP_TOOL = re.compile(re.escape(WORLD_GAP_HEAD) + r' (\S+)(?= \()')
_REAL_TOOL = re.compile(re.escape(REAL_DATABASE_HEAD) + r'(\S+)$')
_VERDICT = re.compile(r'(passed|failed|cannot_tell|unverified): ".*"', re.DOTALL)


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


def _in_words(pattern, line, names) -> str:
    found = pattern.match(line)
    return line if found is None else line[:found.start(1)] + said(found.group(1), names) + line[found.end(1):]


def gap_words(line, names) -> str:
    """The engine's line about a question the test data cannot answer, with the tool in words."""
    return _in_words(_GAP_TOOL, line, names)


def verdicts_of(why) -> list[str]:
    """The checker's verdicts of a case, one per point in order (`grading.grade_case`)."""
    return [found.group(1) for line in why if (found := _VERDICT.fullmatch(line))]


def undecided_points(raw, why) -> tuple[str, ...]:
    """The points of a question that the checker could settle neither way, as they are written in it: its verdict lines stand one per
    point in order (`grading.grade_case`), the question's own first. () when it has none, or none of its own was left open."""
    raw = raw if isinstance(raw, dict) else {}
    own = [raw['answer']] if isinstance(raw.get('answer'), str) else [request_check(str(item)) for item in raw.get('criteria') or ()]
    verdicts = verdicts_of(why)
    return tuple(point for point, verdict in zip(own, verdicts) if verdict in ('cannot_tell', 'unverified'))


def failure_words(raw, why, names) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(the reason lines of a case with each tool in words, the calls as they were made and as they failed for the technical details). A tool is found by
    its exact id among those the case and the build name; an id that is an ordinary word (no `_`) is left alone in a sentence."""
    asked = {line: _calls(line.removeprefix(ASKED_VALUES_HEAD)) for line in why if line.startswith(ASKED_VALUES_HEAD)}
    ids = {**{key: humanised(key) for check in _checks(raw) for key in (check.get('tool'), check.get('argument')) if key},
           **{tool: humanised(tool) for calls in asked.values() for tool, _ in calls}, **names}
    if isinstance(raw, dict) and raw.get('forbidden_tool'):
        ids.setdefault(raw['forbidden_tool'], said(raw['forbidden_tool'], names))
    known = [re.escape(key) for key in sorted(ids, key=len, reverse=True) if '_' in key]
    pattern = re.compile(r'(?<![\w./@-])(?:' + '|'.join(known) + r')(?![\w/@-])') if known else None
    lines = tuple(ASKED_VALUES_HEAD + ', '.join(_call(tool, values, names) for tool, values in asked[line]) if asked.get(line)
                  else _in_words(_FAILED_TOOL, line, names) if _FAILED_TOOL.match(line)
                  else _in_words(_REAL_TOOL, line, names) if _REAL_TOOL.match(line)
                  else pattern.sub(lambda match: ids[match.group(0)], line) if pattern else line for line in why)
    return lines, (*(line.removeprefix(ASKED_VALUES_HEAD) for line in asked), *(line for line in why if _FAILED_TOOL.match(line)))
