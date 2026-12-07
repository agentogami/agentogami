"""Build list item 2 (docs/use-cases/BRAIN-VISION-GAPS.md, "An attempts log the platform writes"): the host's half.

`project/attempts.md` is rendered on read (`brain.attempts.render_attempts`) from three records, none of them written from what a
model says:

* the failed trial receipts (`project/trials.json`, hosts/trial_receipts.py): a dry run that ran and failed; a passed or a
  "checked, cannot run here" receipt is a success of its tool;
* dispatch's own operation rows of the quality tools the brain is offered unwrapped (`QUALITY_TOOLS`: the self-test admission and
  the test-set staging): `failed` is a refusal with no effect, `succeeded` a success unless its stored result says `ok: false`;
* `project/attempts.json` (this module, its one writer): the outcomes the brain guard (clients/brain/src/brain/guards.py) sees
  for the tools it wraps, appended here where the outcome is returned. They lived only in process memory before. A refusal is
  kept with its stable code and a bounded detail; a success only when it closes an open refusal of its tool, so an ordinary call
  writes nothing.

`project/` is engine-owned (`brain.ext.workspace._AUTHORITY_MAP`): no file tool, no Studio editor and no model can plant, edit or
forge a row. The store is the one the run's person owns (`ProductServices.owned`); every read is of this workspace's own file and of
the runs the transcript verifies as this workspace's design conversations (`associated_workspace_runs`), so another workspace's
or another person's attempts are never read. No table, no migration.

The newest `ATTEMPTS_MAX` rows are kept; older ones fold into a count, as the receipts do. A folded row leaves its group: the group
counts what is kept (never less than zero, never twice), its first turn moves to the oldest kept failure, and the file says how
many records were folded. Rows fold oldest first, so a folded success never reopens a group: every failure before it folded first.

Pattern from hermes-agent@0a374d16 tools/memory_tool_store.py:MemoryStore (bounded, locked, atomic writes; a threat-scanned load):
ours keeps platform records only, and its cap folds the oldest into a count instead of refusing the write.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections import OrderedDict
from datetime import datetime, timezone


_log = logging.getLogger(__name__)

ATTEMPTS_PATH = 'project/attempts.json'
# NET-NEW (docs/REFERENCE-PARAMETERS.md): rows kept per workspace, as the receipts' 50 with room for the guard's refusals and
# the successes that close them; at about 300 bytes a row, a 30 KB file, far inside the store's 2 MiB file cap.
ATTEMPTS_MAX = 100
# The quality capability's tools the brain is offered without its turn guard (agentogami/capabilities/quality/): their outcomes are
# dispatch's operation rows. Their refusals carry no stable code yet (grouped under brain.attempts.GENERIC).
QUALITY_TOOLS = ('eval_run', 'run_agent_test', 'stage_quality_set', 'stage_quality_fixture')
# the receipt kinds as the tools that write them (hosts/trial_receipts.KINDS)
KIND_TOOLS = {'named_query': 'try_named_query', 'connector_read': 'try_connector_read', 'draft_trial': 'try_draft',
              'workbench': 'run_code', 'custom_tool': 'try_custom_tool'}
_ID = re.compile(r'at_[0-9a-f]{12}')
_OPEN: "OrderedDict[str, tuple]" = OrderedDict()   # file path -> (its stat, the tools whose newest row is a refusal)
_OPEN_FILES = 256   # NET-NEW: files whose open tools this process remembers (one short set each), as project_files._POINTER_RUNS


def _now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def bounded_detail(text) -> str | None:
    """A failure's detail as it may be kept: one line, at most `brain.attempts.DETAIL_CHARS`, and `WITHHELD` when it (or its cut)
    looks like a credential (the receipts' own test, `trial_receipts._holds_secret`)."""
    from brain.attempts import DETAIL_CHARS
    from agentogami.hosts.trial_receipts import WITHHELD, _holds_secret
    if not isinstance(text, str) or not text.strip():
        return None
    flat = ' '.join(text.split())[:DETAIL_CHARS]
    return WITHHELD if _holds_secret(text) or _holds_secret(flat) else flat


_ROW = frozenset({'id', 'tool', 'outcome', 'code', 'detail', 'run_id', 'at'})
_CALL = re.compile(r'[0-9a-f]{16}')   # brain.attempts.call_hash
_STATE = re.compile(r'[0-9a-f]{16}')  # `card_state`, the client's connection cards as they were at a refusal


# W3 (batch 3): the model response a run's calls came from, as the host's per-request read numbers it (`note_step`: the responses
# already in the run's history when the request is made). Calls of one response share it, so its parallel calls are one attempt.
_STEPS: "OrderedDict[str, int]" = OrderedDict()


def note_step(run_id, step: int) -> None:
    """Record that the run's next model response is its `step`th (0 first), read by the host before each request."""
    if not isinstance(run_id, str) or type(step) is not int or step < 0:
        return
    _STEPS[run_id] = step
    _STEPS.move_to_end(run_id)
    while len(_STEPS) > _OPEN_FILES:
        _STEPS.popitem(last=False)


def step_of(run_id) -> int | None:
    """The model response the run's current calls came from, or None when the host has not numbered this run."""
    return _STEPS.get(run_id) if isinstance(run_id, str) else None


def _valid(row) -> bool:
    from brain.attempts import CODE, TOOL
    extra = set(row) - _ROW if isinstance(row, dict) else set()
    return (isinstance(row, dict) and _ROW <= set(row) and extra <= {'call', 'step', 'state', 'receipt'}
            and ('call' not in row or isinstance(row['call'], str) and _CALL.fullmatch(row['call']) is not None)
            and ('state' not in row or isinstance(row['state'], str) and _STATE.fullmatch(row['state']) is not None)
            and ('receipt' not in row or row['receipt'] is True)
            and ('step' not in row or type(row['step']) is int and row['step'] >= 0)
            and isinstance(row['id'], str) and _ID.fullmatch(row['id']) is not None
            and isinstance(row['tool'], str) and TOOL.fullmatch(row['tool']) is not None
            and row['outcome'] in ('refused', 'succeeded') and isinstance(row['at'], str)
            and (row['code'] is None if row['outcome'] == 'succeeded' else isinstance(row['code'], str)
                 and CODE.fullmatch(row['code']) is not None)
            and (row['detail'] is None or isinstance(row['detail'], str)) and (row['run_id'] is None or isinstance(row['run_id'], str)))


def _load(store, wid) -> tuple[list[dict], int]:
    """(the kept rows, oldest first; the folded count), read under the caller's writer. A missing file is empty; a file that is not
    an attempts record raises (only this module writes it)."""
    from brain.ext.workspace import WorkspaceError
    from agentogami.hosts.project_record import _read_text
    text = _read_text(store, wid, ATTEMPTS_PATH)
    if text is None:
        return [], 0
    try:
        record = json.loads(text)
        rows, folded = record['rows'], record['folded']
        if record.get('schema') != 1 or not isinstance(rows, list) or type(folded) is not int or folded < 0:
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise WorkspaceError('the attempts record could not be read') from error
    return [row for row in rows if _valid(row)], folded


def _open_tools(rows) -> frozenset:
    newest = {}
    for row in rows:
        newest[row['tool']] = row['outcome']
    return frozenset(tool for tool, outcome in newest.items() if outcome == 'refused')


def _stat(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_size, stat.st_mtime_ns


def _remember(path, rows):
    _OPEN[str(path)] = (_stat(path), _open_tools(rows))
    _OPEN.move_to_end(str(path))
    while len(_OPEN) > _OPEN_FILES:
        _OPEN.popitem(last=False)


def record_outcome(store, wid, *, tool: str, code: str | None, detail=None, run_id: str | None = None,
                   path=None, call: str | None = None, step: int | None = None, state: str | None = None,
                   receipt: bool = False) -> dict | None:
    """Append one outcome of `tool` to workspace `wid`'s attempts record: a refusal (`code` a stable code, `detail` bounded and
    withheld here), or with `code` None a success, kept only when the tool's newest row is a refusal (it closes that group); the
    row, or None when nothing was written. `store` is the store the run's person owns (the host binding's own), never one a model
    names. Blocking file I/O under the workspace writer: call it with `asyncio.to_thread`. ValueError for a row outside the shape;
    what the store raises otherwise (`WorkspaceBusy` when the writer is held). `path` is the record's path as the store resolved
    it before (`attempts_path`), so a run's many calls do not look the workspace up again. `call` is the exact call's
    identity (`brain.attempts.call_hash`), kept on the row when given, so the guard can count the same exact call across turns.
    `state` is `card_state` at the refusal (a refusal counts only while the cards are as they were), and `receipt` marks a
    refusal whose trial receipt is already its record: the row serves the exact-call count only, never a group (`store_attempts`)."""
    from brain.attempts import CODE, TOOL
    from brain.ext.workspace import _atomic_write
    if not isinstance(tool, str) or TOOL.fullmatch(tool) is None:
        raise ValueError('an attempt names its tool')
    if code is not None and (not isinstance(code, str) or CODE.fullmatch(code) is None):
        raise ValueError('an attempt reason is a stable code')
    if call is not None and (not isinstance(call, str) or _CALL.fullmatch(call) is None):
        raise ValueError('an attempt call is its hash')
    if state is not None and (not isinstance(state, str) or _STATE.fullmatch(state) is None):
        raise ValueError('an attempt state is its hash')
    path = path or attempts_path(store, wid)
    if code is None:
        # the common case, every successful call of a guarded tool: no lock and no read unless this tool may be open
        cached = _OPEN.get(str(path))
        stat = _stat(path)
        if stat is None or (cached is not None and cached[0] == stat and tool not in cached[1]):
            return None
    row = {'id': 'at_' + uuid.uuid4().hex[:12], 'tool': tool, 'outcome': 'refused' if code is not None else 'succeeded',
           'code': code, 'detail': None if code is None else bounded_detail(detail),
           'run_id': None if run_id is None else str(run_id)[:128], 'at': _now(), **({} if call is None else {'call': call}),
           **({'step': step} if type(step) is int and step >= 0 else {}),
           **({'state': state} if state is not None and code is not None else {}), **({'receipt': True} if receipt and code else {})}
    with store.writer(wid):
        rows, folded = _load(store, wid)
        if code is None and tool not in _open_tools(rows):
            _remember(path, rows)
            return None
        rows.append(row)
        while len(rows) > ATTEMPTS_MAX:
            rows.pop(0)
            folded += 1
        _atomic_write(path, json.dumps({'schema': 1, 'folded': folded, 'rows': rows}, sort_keys=True, ensure_ascii=False),
                      durable=True)
        _remember(path, rows)
    return row


def attempts_path(store, wid):
    """The record's path in `wid`'s folder, resolved by the store (an alias is refused)."""
    return store._proposal_path(wid, ATTEMPTS_PATH)


def read_attempts(store, wid) -> tuple[list[dict], int]:
    """(the kept rows of `wid`, oldest first; the folded count). Blocking."""
    with store.writer(wid):
        return _load(store, wid)


def refused_before(rows, tool: str, call: str, since: str = '', state: str | None = None) -> int:
    """How many times the exact call `call` of `tool` was refused since its tool's last reset: the tool's newest success (item
    2's rule: a success of the same tool closes its groups) and `since` (the host's newest build or new client material, `reset_at`;
    '' for none). Pure, over the kept rows (`read_attempts`). W3: the refusals of one model response (the same run and `step`) are
    one, so parallel identical calls count once; a row with no step (before W3, or a run the host did not number) counts alone.
    The count is per stable code (the same call refused for the same reason; the largest), and with `state` (the client's
    connection cards now, `card_state`) a refusal made while the cards were otherwise is not counted: the client changed something
    the refusal may have depended on (ticked "This database belongs only to this client", entered or tested a login)."""
    from brain.attempts import _when
    floor = _when(since) if since else ''
    for row in rows:
        if row['tool'] == tool and row['outcome'] == 'succeeded':
            floor = max(floor, _when(row['at']))
    counted: dict[str, set] = {}
    for row in rows:
        if (row['tool'] == tool and row['outcome'] == 'refused' and row.get('call') == call and _when(row['at']) > floor
                and (state is None or row.get('state') in (None, state))):
            counted.setdefault(row['code'], set()).add(
                (row.get('run_id'), row['step']) if type(row.get('step')) is int else row['id'])
    return max((len(found) for found in counted.values()), default=0)


class _Recorder:
    """The guard's emitter for one run (`_BoundBrain.attempts`), bound to this run's own workspace store: called as an async
    (tool, code, detail, call) -> None, and asked `refused_before(tool, call)` before a call runs. A record that
    cannot be written or read is logged and never changes the tool's answer, except that a count it cannot read is 0 (the guard
    then refuses nothing). `resets` is the host's async read of the newest build or new client material (`reset_at`), read at most
    once per run and only when the exact call was refused before."""

    def __init__(self, store, wid, run_id, resets=None, state=None, workbench=None):
        self._store, self._wid, self._run_id, self._resets, self._state = store, wid, run_id, resets, state
        self._path, self._since, self._workbench = None, None, workbench

    async def workbench(self) -> str | None:
        """What the designer's workbench holds now (`agent_folder_read.workbench_digest`), or None (no read given, or it
        failed: the guard then keys the call on its arguments alone, as before)."""
        if self._workbench is None:
            return None
        try:
            found = await self._workbench()
        except Exception:   # noqa: BLE001 - an unread state lifts nothing
            _log.warning('the workbench of %s not read', self._wid, exc_info=True)
            return None
        return found if isinstance(found, str) else None

    async def _cards(self) -> str | None:
        """`card_state` now, or None (no read given, or it failed: every refusal then counts, as before)."""
        if self._state is None:
            return None
        try:
            found = await self._state()
        except Exception:   # noqa: BLE001 - an unread state lifts nothing
            _log.warning('the connection cards of %s not read', self._wid, exc_info=True)
            return None
        return found if isinstance(found, str) and _STATE.fullmatch(found) else None

    def _resolved(self):
        if self._path is None:
            self._path = attempts_path(self._store, self._wid)
        return self._path

    def step(self) -> int | None:
        """W3: the model response this run's current calls came from (`step_of`), or None."""
        return step_of(self._run_id)

    def _write(self, tool, code, detail, call, step=None, state=None, receipt=False):
        return record_outcome(self._store, self._wid, tool=tool, code=code, detail=detail, run_id=self._run_id, path=self._resolved(),
                              call=call, step=step, state=state, receipt=receipt)

    async def __call__(self, tool, code, detail=None, call=None, receipt=False):
        try:
            state = await self._cards() if code is not None and call is not None else None
            await asyncio.to_thread(self._write, tool, code, detail, call, self.step(), state, receipt)
        except Exception:   # noqa: BLE001 - a projection of an outcome already returned: its row is missing, nothing else
            _log.warning('attempt of %s not recorded', tool, exc_info=True)

    def _rows(self, tool):
        """The kept rows, or () when the tool's newest row is not a refusal (nothing of it is open): the success path's cache."""
        path = self._resolved()
        cached, stat = _OPEN.get(str(path)), _stat(path)
        if stat is None or (cached is not None and cached[0] == stat and tool not in cached[1]):
            return ()
        rows, _ = read_attempts(self._store, self._wid)
        _remember(path, rows)
        return rows

    async def refused_before(self, tool, call) -> int:
        try:
            rows = await asyncio.to_thread(self._rows, tool)
        except Exception:   # noqa: BLE001 - an unreadable record refuses nothing
            _log.warning('attempts of %s not read', tool, exc_info=True)
            return 0
        if not refused_before(rows, tool, call):
            return 0
        state = await self._cards()
        if self._since is None and self._resets is not None:
            try:
                self._since = await self._resets() or ''
            except Exception:   # noqa: BLE001 - an unread reset grants nothing: the refusals since the tool's success count
                _log.warning('the reset time of %s not read', self._wid, exc_info=True)
        return refused_before(rows, tool, call, self._since or '', state)


def recorder(store, wid, run_id, resets=None, state=None, workbench=None):
    """The guard's emitter for one run (`_Recorder`), bound to this run's own workspace store; `resets` the host's `reset_at` read,
    `state` its `card_state` read, `workbench` its `workbench_digest` read."""
    return _Recorder(store, wid, run_id, resets, state, workbench)


async def card_state(credentials, principal) -> str:
    """The person's connection cards as one 16-hex digest of what a refusal may depend on and only the client changes: each
    card's ref, revision, its "belongs only to this client" mark (and the count of marks), its last test and when. No value, no
    destination, nothing secret: the cards' own listing (`CredentialService.list`)."""
    import hashlib
    cards = await credentials.list(principal)
    rows = sorted([card.get('ref'), card.get('revision'), card.get('dedicated'), card.get('dedicated_mark'), card.get('last_test'),
                   card.get('last_tested_at')] for card in cards)
    return hashlib.sha256(json.dumps(rows, default=str, separators=(',', ':')).encode()).hexdigest()[:16]


async def reset_at(kernel, products, principal, wid) -> str:
    """The newest of this workspace's builds (the project record's build facts) and of the client's ready knowledge sources
    (new client material), as a time `brain.attempts._when` compares; '' when there is none. The exact-call refusal counts only the
    refusals after it."""
    from agentogami.hosts.project_files import _source_facts
    from agentogami.hosts.project_record import project_record
    from brain.attempts import _when
    facts = (await project_record(kernel, products, principal, wid))[0]
    times = [fact.at for fact in facts.timeline if fact.kind == 'build' and isinstance(fact.at, str)]
    times += [fact.at for fact in await _source_facts(kernel, principal, wid) if isinstance(fact.at, str)]
    return max(times, key=_when, default='')


# --------------------------------------------------------------------------------------------------------------------------- #
# the reads
# --------------------------------------------------------------------------------------------------------------------------- #
def store_attempts(products, principal, wid):
    """(Attempts from the receipts and the attempts record of the owned workspace, the folded count of both). Blocking."""
    from brain.attempts import Attempt
    from agentogami.hosts.trial_receipts import read_receipts
    store = products.owned(principal, wid)
    receipts, receipts_folded = read_receipts(store, wid)
    rows, rows_folded = read_attempts(store, wid)
    found = []
    for receipt in receipts:
        tool = KIND_TOOLS.get(receipt['kind'], receipt['kind'])
        if receipt['outcome'] == 'failed':
            found.append(Attempt(tool, 'failed', receipt['at'], receipt['reason'] or 'failed', None, receipt['run_id']))
        else:
            found.append(Attempt(tool, 'succeeded', receipt['at'], run_id=receipt['run_id']))
    for row in rows:
        if row.get('receipt'):   # Kept for the exact-call count; its trial receipt above is the attempt
            continue
        found.append(Attempt(row['tool'], row['outcome'], row['at'], row['code'], row['detail'], row['run_id']))
    return found, receipts_folded + rows_folded


async def _runs_and_quality(kernel, principal, wid):
    """(run id -> turn number of this workspace's design conversations, oldest first; Attempts from dispatch's operation rows of
    `QUALITY_TOOLS` in those runs)."""
    from sqlalchemy import select
    from brain.attempts import Attempt, _body, refusal_parts
    from agentogami.hosts.project_record import _stamp
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.runtime.workspace_reads import associated_workspace_runs
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    ops = tables.operations
    async with kernel.host.units(scope_of(principal)) as uow:
        associated = await associated_workspace_runs(uow, principal, wid, source_session=f"brain:{wid}")
        turns = {run.run_id: number for number, (run, _) in enumerate(associated, start=1)}
        rows = [] if not turns else (await uow.session.execute(select(
            ops.c.tool, ops.c.status, ops.c.receipt, ops.c.run_id, ops.c.created_at).where(
            *in_scope(ops, uow.scope), ops.c.tool.in_(QUALITY_TOOLS), ops.c.run_id.in_(sorted(turns)),
            ops.c.status.in_(('failed', 'succeeded'))).order_by(ops.c.created_at, ops.c.op_id))).all()
    found = []
    for tool, status, receipt, run_id, created_at in rows:
        at = (created_at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ') if isinstance(created_at, datetime)
              else _stamp(created_at))
        if at is None:
            continue
        result = receipt.get('model_result') if isinstance(receipt, dict) else None
        body = _body(result)
        if status == 'succeeded' and not (body is not None and body.get('ok') is False):
            found.append(Attempt(tool, 'succeeded', at, run_id=run_id))
            continue
        code, detail = refusal_parts(result)
        found.append(Attempt(tool, 'refused', at, code, bounded_detail(detail), run_id))
    return turns, found


async def attempt_groups(kernel, products, principal, wid, facts=None):
    """(the groups of this workspace's failures, `brain.attempts.group_attempts`; the folded count). `facts` is the project
    record's facts (`project_record.project_record`), whose build lines date the builds that reset every group; read when None."""
    from brain.attempts import group_attempts
    if facts is None:   # only its build lines are used here, so the Go live reads are left out
        from agentogami.hosts.project_record import project_record
        facts = (await project_record(kernel, products, principal, wid))[0]
    stored, folded = await asyncio.to_thread(store_attempts, products, principal, wid)
    turns, quality = await _runs_and_quality(kernel, principal, wid)
    builds = [fact.at for fact in facts.timeline if fact.kind == 'build']
    return group_attempts([*stored, *quality], builds=builds, turns=turns), folded



def attempts_stat(products, principal, wid):
    """The attempts record's size and time, so the pointer line is counted again after a refusal (`project_files.pointer_key`)."""
    try:
        stat = (products.owned(principal, wid)._find(wid) / ATTEMPTS_PATH).stat()
        return stat.st_size, stat.st_mtime_ns
    except FileNotFoundError:
        return None
