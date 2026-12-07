"""Build list item 1, trial receipts (docs/use-cases/BRAIN-VISION-GAPS.md): every dry run leaves a record.

A dry run (try_named_query, try_connector_read; later try_draft, a workbench check, a custom tool) is an allowed READ, so dispatch
keeps no operation row for it, and before this module a restart forgot every try. Now the host side of each try appends one
RECEIPT, written from what ran and never from what the model says, to the workspace file store, as the designer's notes are
kept: no table, no migration. `project/` is engine-owned (`brain.ext.workspace._AUTHORITY_MAP`), so no public write surface (the
brain's file tools, Studio's file editor) can plant, edit or forge one.

The shape (stable: the attempts log, the loop guard and "verify before you add" read it; add fields only with a default):

    {"id": "tr_<12 hex>", "kind": "named_query", "content_hash": "sha256:<64 hex>", "outcome": "passed",
     "reason": null | "<fixed code>", "facts": {...}, "run_id": "<the turn's run>", "at": "YYYY-MM-DDTHH:MM:SSZ"}

* `kind` one of `KINDS`; `outcome` one of `OUTCOMES`: passed, failed, or `cannot_run_here` (checked, but this try may not run it
  here: a shared database before the client's review, a write, a send);
* `content_hash` what was tried, hashed (`content_hash`; `named_query_hash` for a named query, so a later check of the draft's
  query computes the same value: an edit after the try needs a new try, invariant 3);
* `reason` a fixed platform code (the try's own error code), never words of the model, the client or an API;
* `facts` a few bounded values: counts, flags, short names (column names, an operation, an HTTP status). Never a row value,
  never a body and never a secret: keys in `_NEVER` are dropped, any text that looks like a credential is `WITHHELD`.

The newest `RECEIPTS_MAX` are kept; older ones fold into a count. Each workspace has its own file, reached only through the
store the caller owns (`ProductServices.owned`), so another workspace or person can neither read nor cite a receipt.

Benchmark: Claude Code keeps each command's record in the session transcript and a large output under `tool-results/`
(benchmark spec, dimension 8); hermes-agent@0a374d16 tools/memory_tool.py keeps a bounded store whose oldest entries give way.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone

RECEIPTS_PATH = 'project/trials.json'
# NET-NEW (docs/REFERENCE-PARAMETERS.md): receipts kept per workspace; older ones fold into a count. A design makes a few
# dozen tries; 50 at about 400 bytes each is a 20 KB file, far inside the store's 2 MiB file cap.
RECEIPTS_MAX = 50
KINDS = ('named_query', 'connector_read', 'draft_trial', 'workbench', 'custom_tool')
OUTCOMES = ('passed', 'failed', 'cannot_run_here')
RECEIPT_ID = re.compile(r'tr_[0-9a-f]{12}')
_HASH = re.compile(r'sha256:[0-9a-f]{64}')
_CODE = re.compile(r'[a-z][a-z0-9_]{0,47}')
_KEY = re.compile(r'[a-z][a-z0-9_]{0,31}')
# NET-NEW: a receipt's facts stay a few short values (the receipt is a record of a try, not its result)
FACTS_MAX = 8        # facts per receipt
LIST_MAX = 30        # names in one list fact (the columns of a query)
TEXT_CHARS = 64      # one text fact or one name
WITHHELD = '[withheld]'
_NEVER = frozenset({'rows', 'row', 'body', 'values', 'value', 'sample', 'samples', 'arguments', 'examples', 'statement', 'sql',
                    'answer', 'text', 'message', 'secret', 'key', 'token', 'password'})


def content_hash(subject) -> str:
    """`sha256:` and the hash of `subject`'s canonical JSON (sorted keys, no spaces)."""
    text = json.dumps(subject, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str)
    return 'sha256:' + hashlib.sha256(text.encode('utf-8')).hexdigest()


def named_query_hash(args: dict) -> str:
    """The content hash of a named query as `propose_named_query` takes it: what decides the rows the agent reads. The name, the
    try's example values and its limit are not part of it (a query tried without a name and proposed with one is the same)."""
    return content_hash({'credential': args.get('credential'), 'sql': args.get('sql'),
                         'parameters': dict(sorted((args.get('parameters') or {}).items())),
                         'tenant_column': args.get('tenant_column'), 'row_cap': args.get('row_cap', 100),
                         'timeout_ms': args.get('timeout_ms', 5000), 'visitor_parameter': args.get('visitor_parameter')})


def _holds_secret(text: str) -> bool:
    from agentogami.kernel.events.redact import looks_like_secret
    from agentogami.hosts.client_export_knowledge import holds_secret_literal
    return looks_like_secret(text) or holds_secret_literal(text)


def _text(value: str) -> str:
    flat = ' '.join(value.split())[:TEXT_CHARS]
    return WITHHELD if not flat or _holds_secret(value) or _holds_secret(flat) else flat


def _fact(value):
    """A bounded fact value, or `_DROP`: a bool, an int, a short text, or a list of short texts."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if abs(value) < 10 ** 12 else _DROP
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, (list, tuple)):
        return [_text(item) for item in value[:LIST_MAX] if isinstance(item, str)]
    return _DROP


_DROP = object()


def bounded_facts(facts) -> dict:
    """The facts a receipt may keep (module docstring): at most `FACTS_MAX` keys of the pattern, never a key of `_NEVER`."""
    kept = {}
    for key, value in (facts or {}).items() if isinstance(facts, dict) else ():
        if len(kept) >= FACTS_MAX or not isinstance(key, str) or not _KEY.fullmatch(key) or key in _NEVER:
            continue
        value = _fact(value)
        if value is not _DROP:
            kept[key] = value
    return kept


def _valid(row) -> bool:
    return (isinstance(row, dict) and set(row) == {'id', 'kind', 'content_hash', 'outcome', 'reason', 'facts', 'run_id', 'at'}
            and isinstance(row['id'], str) and RECEIPT_ID.fullmatch(row['id']) is not None and row['kind'] in KINDS
            and row['outcome'] in OUTCOMES and isinstance(row['content_hash'], str) and _HASH.fullmatch(row['content_hash'])
            and (row['reason'] is None or isinstance(row['reason'], str) and _CODE.fullmatch(row['reason']) is not None)
            and isinstance(row['facts'], dict) and (row['run_id'] is None or isinstance(row['run_id'], str))
            and isinstance(row['at'], str))


def _load(store, wid) -> tuple[list[dict], int]:
    """The stored receipts (oldest first) and the folded count, read under the caller's writer. A missing file is empty; a file
    that is not a receipts record raises (it is engine-owned: nothing but this module writes it)."""
    from brain.ext.workspace import WorkspaceError
    from agentogami.hosts.project_record import _read_text
    text = _read_text(store, wid, RECEIPTS_PATH)
    if text is None:
        return [], 0
    try:
        record = json.loads(text)
        receipts, folded = record['receipts'], record['folded']
        if record.get('schema') != 1 or not isinstance(receipts, list) or type(folded) is not int or folded < 0:
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise WorkspaceError('the trial receipts record could not be read') from error
    return [row for row in receipts if _valid(row)], folded


def append_receipt(store, wid, *, kind: str, content_hash: str, outcome: str, reason: str | None = None,
                   facts: dict | None = None, run_id: str | None = None) -> dict:
    """Append one receipt to workspace `wid`'s record and return it (its `id` is what the try's result shows). `store` is the
    workspace store the caller already owns (`ProductServices.owned(principal, wid)`, or a host binding's own store); never a
    store or a workspace named by a model. Blocking file I/O under the workspace writer: call it with `asyncio.to_thread`.
    Raises ValueError for a receipt outside the shape, and what the store raises (`WorkspaceBusy` when the writer is held)."""
    from brain.ext.workspace import _atomic_write
    if kind not in KINDS or outcome not in OUTCOMES:
        raise ValueError(f'a receipt is one of {KINDS} with an outcome of {OUTCOMES}')
    if not isinstance(content_hash, str) or _HASH.fullmatch(content_hash) is None:
        raise ValueError('a receipt names what was tried by its sha256 content hash')
    if reason is not None and (not isinstance(reason, str) or _CODE.fullmatch(reason) is None):
        raise ValueError('a receipt reason is a fixed code')
    receipt = {'id': 'tr_' + uuid.uuid4().hex[:12], 'kind': kind, 'content_hash': content_hash, 'outcome': outcome,
               'reason': reason, 'facts': bounded_facts(facts), 'run_id': None if run_id is None else str(run_id)[:128],
               'at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}
    with store.writer(wid):
        receipts, folded = _load(store, wid)
        receipts.append(receipt)
        while len(receipts) > RECEIPTS_MAX:
            receipts.pop(0)
            folded += 1
        text = json.dumps({'schema': 1, 'folded': folded, 'receipts': receipts}, sort_keys=True, ensure_ascii=False)
        _atomic_write(store._proposal_path(wid, RECEIPTS_PATH), text, durable=True)
    return receipt


def read_receipts(store, wid) -> tuple[list[dict], int]:
    """(the kept receipts of `wid`, oldest first; how many older ones are folded into the count). Blocking."""
    with store.writer(wid):
        return _load(store, wid)


def find_receipt(store, wid, receipt_id: str) -> dict | None:
    """The kept receipt `receipt_id` of `wid`, or None (made up, another workspace's, or folded). Blocking."""
    if not isinstance(receipt_id, str) or RECEIPT_ID.fullmatch(receipt_id) is None:
        return None
    return next((row for row in read_receipts(store, wid)[0] if row['id'] == receipt_id), None)


# ------------------------------------------------------------------------------------------------------------------- #
# what each try's answer says, as a receipt (hosts/brain_trials.BrainTrials)
# ------------------------------------------------------------------------------------------------------------------- #
def _code(value, fallback: str) -> str:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else fallback


def named_query_outcome(answer: dict) -> tuple[str, str | None, dict]:
    """(outcome, reason, facts) of a try_named_query answer (`BrainTrials.named_query`)."""
    if answer.get('rows_read') is True:
        return 'passed', None, {'columns': list(answer.get('columns') or ()), 'row_count': answer.get('row_count'),
                                'capped': answer.get('capped'), 'limit': answer.get('limit')}
    if answer.get('stage') == 'declaration':
        return 'failed', _code(answer.get('code'), 'declaration_refused'), {}   # A refusal's own stable code first
    if answer.get('stage') == 'read' or answer.get('error'):
        return 'failed', _code(answer.get('error'), 'read_failed'), {}
    if answer.get('ok') is True:   # every check passed; on a shared database no row is read before the client's review
        return 'cannot_run_here', 'shared_database', {'limit': answer.get('limit')}
    return 'failed', 'check_problems', {'problems': len(answer.get('problems') or ())}


def connector_outcome(answer: dict) -> tuple[str, str | None, dict]:
    """(outcome, reason, facts) of a try_connector_read answer (`BrainTrials.connector_read`)."""
    if answer.get('ok') is True:
        return 'passed', None, {'operation': answer.get('operation'), 'status': answer.get('status'),
                                'body_chars': answer.get('body_chars'), 'cut': answer.get('cut')}
    error = _code(answer.get('error'), 'api_error')
    facts = {'status': answer['status']} if type(answer.get('status')) is int else {}
    return ('cannot_run_here' if error == 'changes_data' else 'failed'), error, facts
