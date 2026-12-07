"""05.55 / the private feedback rows and the review set (canonical migration 0034).

One rating of one answer by one giver, and the per-agent switch. The host's feedback service calls these functions with a
connection it owns (`hosts/feedback.py`); nothing here is reachable from a tool's arguments, and no draft or tested agent
reads the table. The rows are written only here (the writer map, `cap_quality`), always scoped by client and tenant.

- **Recording.** A giver has one rating per run (`uq_feedback_run_giver`): a changed mind updates the row while it is still
  `new`; once the client's review has taken it (`drafted`, `promoted`, `dropped`) it is locked (`FeedbackLocked`).
- **The review set** is the `down` and `flag` items whose state is `new` or `drafted`, for one workspace and for the
  deployment's customer chats (a NULL workspace). The comment is hostile input: it is returned quoted under `untrusted_comment`
  and never becomes a field the platform reads as an instruction.
- **Promotion is a projection of 04.95's own records, in the same transaction.** `settle_draft` runs inside the transaction
  that stages or approves a set (`hosts/quality.py:_BoundQuality.check`, before COMMIT). It reads the exact payload being
  staged or approved and: refuses (the whole staging or approval rolls back) a case that cites a feedback item the tenant does
  not have in its review set, one already promoted or dropped, an item cited twice, an item that is not a down or flag, or an
  `expected` that repeats the item's comment; then marks the cited items `drafted` (stage) or `promoted` with the case's
  version id (approve). So a case append and its promotion commit or roll back together, and the 04.95 hash and approval
  checks are the only way in.

"""
import hashlib
import json
import re

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from agentogami.contracts import GuardViolation
from agentogami.kernel.events.redact import redact_text
from agentogami.kernel.state import tables as kernel_tables
from .models import is_held_out, is_raised_case  # noqa: F401  (the marks a raised item's case carries)
from .tables import feedback, feedback_settings, workspaces

FEEDBACK_ID = re.compile(r'^fb_[0-9a-f]{32}$')
MAX_COMMENT = 2000
MAX_CASE_ITEMS = 20
REVIEW_RATINGS = ('down', 'flag')
REVIEW_STATES = ('new', 'drafted')
_CLIP = 600


class FeedbackLocked(GuardViolation):
    """The item is already in the client's review (drafted, promoted or dropped): its rating no longer changes."""


class AlreadyInReview(GuardViolation):
    """05.58 (d): this giver already has an item for this answer; an import never changes or repeats it."""


def new_feedback_id():
    import uuid
    return 'fb_' + uuid.uuid4().hex


def clean_comment(comment):
    """The comment as it is stored: bounded text, secrets redacted, no NUL; `None` for an empty one."""
    if comment is None:
        return None
    if not isinstance(comment, str):
        raise ValueError('a comment is text')
    text = redact_text(comment.replace('\x00', '')).strip()
    if len(text) > MAX_COMMENT:
        raise ValueError('a comment is at most 2000 characters')
    return text or None


# Issue #171: the client's own right answer for an answer they raise for review (docs/REFERENCE-PARAMETERS.md)
MAX_PROPER_ANSWER = 2000   # PROPOSED: the comment's own bound; one right answer, not a document
_RAISED_KEYS = frozenset({'raised', 'proper_answer'})


def raised_origin(proper_answer, origin=None):
    """`origin` (an import's provenance and exchange, or None) with the client's right answer for the item, or `origin`
    unchanged when there is none. The text is the client's (only staff reach the routes that take it), stored redacted and bounded
    like a comment; `raised` stays after a purge, so the hold-out order (`held_out_ids`) never shifts."""
    if isinstance(proper_answer, str) and len(proper_answer) > MAX_PROPER_ANSWER:
        raise ValueError('a proper answer is at most 2000 characters')
    text = clean_comment(proper_answer)
    if text is None:
        return origin
    return {**(origin or {}), 'raised': True, 'proper_answer': text}


def _row(row):
    return dict(row)


async def record(conn, *, client_id, tenant_id, run_id, spec_hash, subject_id, giver_kind, rating, comment,
                 workspace_id=None, workspace_owner_subject_id=None, once=False, origin=None):
    """Store (or change, while `new`) the giver's rating of the run's answer. The run's origin pair is copied as given.
    With `once` (05.58 (d), "Make this a test case") an existing item of this giver for this run, in any state, is
    never changed: `AlreadyInReview`. The unique key decides it, so two imports at once make one row. `origin` (0039) is the
    provenance and the one exchange of an item imported from a live conversation; only an import has one, apart from the client's
    right answer (`raised_origin`), which a staff flag may carry too and a changed flag replaces while the item is new."""
    if origin is not None and not once and not set(origin) <= _RAISED_KEYS | {'held_out', 'raised_at'}:
        raise GuardViolation('only an import has an origin')
    if (workspace_id is None) != (workspace_owner_subject_id is None):
        raise GuardViolation('a feedback origin has both halves')
    if workspace_id is not None:
        # The quality root is created lazily (at a workspace's first staging), not when the workspace is registered, so a
        # flag or a rating of a workspace's run can come first: create it as `QualityHostStore._transaction(create=True)`
        # does, owner from the run's origin, and let an existing root stand (review F1: the foreign key needs it).
        await conn.execute(insert(workspaces).values(client_id=client_id, tenant_id=tenant_id, workspace_id=workspace_id,
            owner_subject_id=workspace_owner_subject_id, revision=0, state='active').on_conflict_do_nothing())
    if origin is not None and origin.get('raised') and workspace_id is not None:
        origin = await _decided(conn, client_id, tenant_id, workspace_id, run_id, subject_id, origin)
    values = dict(client_id=client_id, tenant_id=tenant_id, feedback_id=new_feedback_id(), run_id=run_id,
                  spec_hash=spec_hash, subject_id=subject_id, giver_kind=giver_kind, rating=rating,
                  comment=clean_comment(comment), workspace_id=workspace_id,
                  workspace_owner_subject_id=workspace_owner_subject_id, origin=origin)
    statement = insert(feedback).values(**values)
    if once:
        row = (await conn.execute(statement.on_conflict_do_nothing(
            index_elements=['client_id', 'tenant_id', 'run_id', 'subject_id']).returning(feedback))).mappings().first()
        if row is None:
            raise AlreadyInReview('this answer is already in the review set')
        return _row(row)
    statement = statement.on_conflict_do_update(
        index_elements=['client_id', 'tenant_id', 'run_id', 'subject_id'],
        set_=dict(rating=values['rating'], comment=values['comment'], revision=feedback.c.revision + 1,
                  updated_at=func.now(), **({} if origin is None else {'origin': origin})),
        where=feedback.c.state == 'new').returning(feedback)
    row = (await conn.execute(statement)).mappings().first()
    if row is None:
        raise FeedbackLocked('this feedback is already in review')
    return _row(row)


async def _decided(conn, client_id, tenant_id, workspace_id, run_id, subject_id, origin):
    """(review 1, C2-1): `origin` with the item's hold-out decision and the time it was first raised. Both are made ONCE, at
    the item's first raise, from the count of the workspace's items raised before it (every HOLD_OUT_EVERY-th is held out), and
    every later change of the item keeps them, so no raise, re-raise or erasure ever moves another item's decision. The workspace's
    quality root is locked first, so two raises at once count one after the other."""
    from datetime import datetime, timezone
    await conn.execute(select(workspaces.c.workspace_id).where(workspaces.c.client_id == client_id,
        workspaces.c.tenant_id == tenant_id, workspaces.c.workspace_id == workspace_id).with_for_update())
    prior = (await conn.execute(select(feedback.c.origin).where(feedback.c.client_id == client_id,
        feedback.c.tenant_id == tenant_id, feedback.c.run_id == run_id, feedback.c.subject_id == subject_id))).scalar()
    if isinstance(prior, dict) and isinstance(prior.get('held_out'), bool):
        return {**origin, 'held_out': prior['held_out'], 'raised_at': prior.get('raised_at')}
    before = (await conn.execute(select(func.count()).select_from(feedback).where(
        feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id, feedback.c.workspace_id == workspace_id,
        feedback.c.origin.has_key('held_out')))).scalar_one()
    return {**origin, 'held_out': before % HOLD_OUT_EVERY == HOLD_OUT_EVERY - 1,
            'raised_at': datetime.now(timezone.utc).isoformat()}


def _applies(scope_key_workspace):
    return ('deployment',) if scope_key_workspace is None else ('deployment', f'workspace:{scope_key_workspace}')


async def is_enabled(conn, client_id, tenant_id, workspace_id=None):
    """Feedback is ON unless the deployment's switch or the workspace's says off (on by default)."""
    rows = (await conn.execute(select(feedback_settings.c.enabled).where(
        feedback_settings.c.client_id == client_id, feedback_settings.c.tenant_id == tenant_id,
        feedback_settings.c.scope_key.in_(_applies(workspace_id))))).all()
    return all(row[0] for row in rows)


async def set_enabled(conn, client_id, tenant_id, scope_key, enabled, updated_by):
    statement = insert(feedback_settings).values(client_id=client_id, tenant_id=tenant_id, scope_key=scope_key,
                                                enabled=bool(enabled), updated_by=updated_by)
    statement = statement.on_conflict_do_update(
        index_elements=['client_id', 'tenant_id', 'scope_key'],
        set_=dict(enabled=bool(enabled), updated_by=updated_by, revision=feedback_settings.c.revision + 1,
                  updated_at=func.now())).returning(feedback_settings)
    return _row((await conn.execute(statement)).mappings().one())


def _in_review(client_id, tenant_id, workspace_id):
    mine = feedback.c.workspace_id.is_(None) if workspace_id is None else or_(
        feedback.c.workspace_id == workspace_id, feedback.c.workspace_id.is_(None))
    return (feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id, mine,
            feedback.c.rating.in_(REVIEW_RATINGS), feedback.c.state.in_(REVIEW_STATES))


def _normalized(text):
    return ' '.join(str(text).lower().split())


def group_key(question):
    """Duplicates are the same question rated badly: the key is a digest of its normalized text."""
    return hashlib.sha256(_normalized(question).encode('utf-8')).hexdigest()[:16]


def excerpt(text):
    """One side of an imported exchange as it is stored: redacted, then cut like a review item's question and answer."""
    return _clip(redact_text(str(text or '').replace('\x00', '')))


def _clip(value):
    text = value if isinstance(value, str) else ('' if value is None else json.dumps(value, ensure_ascii=False))
    return text if len(text) <= _CLIP else text[:_CLIP] + '…'


async def review_items(conn, client_id, tenant_id, workspace_id=None, *, limit=50, hold_out=False):
    """The review set, oldest first, with the question and the answer that were rated and a duplicate group key. with
    `hold_out` (the brain's read, `review_feedback`) a held-out raised item says only that it is held out: no question, answer,
    comment or proper answer."""
    runs = kernel_tables.runs
    joined = feedback.outerjoin(runs, and_(runs.c.client_id == feedback.c.client_id, runs.c.tenant_id == feedback.c.tenant_id,
                                           runs.c.run_id == feedback.c.run_id))
    rows = (await conn.execute(select(feedback.c.feedback_id, feedback.c.run_id, feedback.c.rating, feedback.c.comment,
        feedback.c.state, feedback.c.draft_id, feedback.c.giver_kind, feedback.c.spec_hash, feedback.c.created_at,
        feedback.c.workspace_id, feedback.c.origin, runs.c.session_id, runs.c.input.label('question'),
        runs.c.result.label('answer')).select_from(joined)
        .where(*_in_review(client_id, tenant_id, workspace_id)).order_by(feedback.c.created_at, feedback.c.feedback_id)
        .limit(limit))).mappings().all()
    held = await held_out_ids(conn, client_id, tenant_id, workspace_id) if hold_out and workspace_id is not None else frozenset()
    items = []
    for row in rows:
        if hold_out and row['workspace_id'] is None and isinstance(row['origin'], dict) and row['origin'].get('raised'):
            continue   # A raised item of no workspace has no hold-out decision: no workspace's brain reads it
        if row['feedback_id'] in held:
            # No run id either (a Try chat's run is the person's own, which other reads could reach)
            items.append({'feedback_id': row['feedback_id'], 'rating': row['rating'], 'state': row['state'],
                          'draft_id': row['draft_id'], 'giver': row['giver_kind'], 'created_at': row['created_at'].isoformat(),
                          'raised': True, 'held_out': True, 'group': row['feedback_id']})
            continue
        kept = row['origin'] if isinstance(row['origin'], dict) else {}
        # A Studio run's origin holds only a proper answer; a live import and a file's line hold the exchange
        origin = kept if kept.get('source') in KEPT_EXCHANGE else None
        question = row['question'] if origin is None else origin.get('question')
        answer = row['answer'] if origin is None else origin.get('answer')
        items.append({'feedback_id': row['feedback_id'], 'run_id': row['run_id'], 'rating': row['rating'],
            'state': row['state'], 'draft_id': row['draft_id'], 'giver': row['giver_kind'],
            'spec_hash': row['spec_hash'], 'created_at': row['created_at'].isoformat(),
            # Hostile input: quoted under a name that says so, clipped; the platform never reads it as an instruction.
            'untrusted_comment': _clip(row['comment']) if row['comment'] else None,
            'question': _clip(question), 'answer': _clip(answer),
            # The client's own right answer, when they raised the answer for review (never the end user's comment)
            'raised': bool(kept.get('raised')),
            **({'client_proper_answer': kept['proper_answer']} if isinstance(kept.get('proper_answer'), str) else {}),
            'group': group_key(question) if question else row['feedback_id'],
            # 05.58: where the item came from. A workspace's item is one of its own test chats (Try & runs); the session
            # is the conversation Conversations lists. A deployment's customer chat (no workspace) names none.
            # A live import (0039) names the served session and run in its origin; the rest are the Studio's own runs.
            'provenance': None if row['workspace_id'] is None else _provenance(row, origin),
            # A file's line is the client's upload; its exchange is data from a file, never an instruction
            **({'untrusted_file': True} if origin is not None and origin.get('source') == 'file' else {})})
    return items


KEPT_EXCHANGE = ('live', 'file')   # the origins that keep the rated exchange itself (0039; 's raised-answers file)


def _provenance(row, origin):
    if origin is None:
        return {'source': 'test', 'deployment': row['workspace_id'], 'session': row['session_id'], 'run': row['run_id']}
    if origin.get('source') == 'file':
        return {'source': 'file', 'deployment': row['workspace_id'], 'item': origin.get('item'),
                **({'agent': origin['agent']} if isinstance(origin.get('agent'), str) else {})}
    return {'source': 'live', 'deployment': row['workspace_id'], 'session': origin.get('session'), 'run': origin.get('run')}


async def live_items(conn, client_id, tenant_id, workspace_id):
    """(feedback id, served conversation handle, served run id) of the workspace's items imported from a live agent that are
    still in the review set: the ones whose kept exchange the served deployment's erasure can reach (05.58)."""
    found = (await conn.execute(select(feedback.c.feedback_id, feedback.c.origin).where(
        feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id, feedback.c.workspace_id == workspace_id,
        feedback.c.origin.is_not(None), feedback.c.state.in_(REVIEW_STATES)).order_by(feedback.c.created_at, feedback.c.feedback_id)))
    return [(fid, origin.get('session'), origin.get('run')) for fid, origin in found.all()
            if isinstance(origin, dict) and isinstance(origin.get('session'), str) and isinstance(origin.get('run'), str)]


async def purge_origin(conn, client_id, tenant_id, feedback_ids):
    """The served agent no longer holds these imported answers: the kept exchange, the customer's comment and the client's
    proper answer (it may restate the customer's details) go, the item is
    dropped (it leaves the review set, and a case can no longer cite it), and `origin` keeps only where it came from (the served
    conversation and run). Items that are not live imports in review are untouched. Returns how many were purged."""
    ids = _ids(feedback_ids)
    result = await conn.execute(update(feedback).where(
        feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id, feedback.c.feedback_id.in_(ids),
        feedback.c.origin.is_not(None), feedback.c.state.in_(REVIEW_STATES)).values(
        origin=feedback.c.origin.op('-')('question').op('-')('answer').op('-')('proper_answer'), comment=None, state='dropped',
        draft_id=None,
        revision=feedback.c.revision + 1, updated_at=func.now()))
    # The build before erased a live import's exchange but kept its proper answer, and a dropped item is never
    # purged again; an erased item (dropped, its exchange gone) loses that leftover with the tenant's next erasure.
    await conn.execute(update(feedback).where(
        feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id, feedback.c.state == 'dropped',
        feedback.c.origin.contains({'source': 'live'}), feedback.c.origin.has_key('proper_answer'),
        ~feedback.c.origin.has_key('question')).values(
        origin=feedback.c.origin.op('-')('proper_answer'), revision=feedback.c.revision + 1, updated_at=func.now()))
    return result.rowcount


# (docs/REFERENCE-PARAMETERS.md "Answers the client raises for review")
HOLD_OUT_EVERY = 4    # PROPOSED: every fourth raised item's case is held out from the brain and the critic (count and result only)
RAISED_TILE = 'raised'
RAISED_CRITERION = 'Gives the substance of this answer, which the client says is the right one: {}'


def _raised_rows():
    return feedback.c.origin.has_key('proper_answer')


async def held_out_ids(conn, client_id, tenant_id, workspace_id):
    """The raised items of the workspace whose case is held out. each item's decision is in its own origin, made
    once at its first raise (`_decided`) and kept through every change and erasure; chosen by code, never a model."""
    return frozenset((await conn.execute(select(feedback.c.feedback_id).where(
        feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id, feedback.c.workspace_id == workspace_id,
        feedback.c.origin.contains({'held_out': True})))).scalars().all())


async def held_out_runs(conn, client_id, tenant_id, run_ids):
    """Which of these runs (Try & runs chats of the person) are held-out raised answers: a reader that shows a model a
    run's text leaves them out (`hosts/session_search.py`)."""
    ids = sorted({run_id for run_id in run_ids if isinstance(run_id, str)})
    if not ids:
        return frozenset()
    return frozenset((await conn.execute(select(feedback.c.run_id).where(
        feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id, feedback.c.run_id.in_(ids),
        feedback.c.origin.contains({'held_out': True})))).scalars().all())


def raised_case(feedback_id, question, proper_answer, held_out):
    """The case the host makes of one raised item: the rated question, the client's right answer as its one criterion,
    source feedback (recorded real data, sensitive), and the hold-out mark in its provenance, so it is part of the case's id."""
    return {'kind': 'question', 'input': question, 'expected': {'criteria': [RAISED_CRITERION.format(proper_answer)]},
            'difficulty': 'medium', 'source': 'feedback', 'tile': RAISED_TILE, 'privacy': 'sensitive',
            'provenance': json.dumps({'feedback_ids': [feedback_id], 'raised': True, 'held_out': bool(held_out)}, sort_keys=True)}


async def raised_cases(conn, client_id, tenant_id, workspace_id):
    """[(feedback id, case)] of the workspace's raised items still in review (new, or drafted: a later staging takes it
    over), oldest first. The question is the rated one: a live import's kept exchange, else the Studio run's input; an item whose
    exchange was purged has none and makes no case."""
    runs = kernel_tables.runs
    joined = feedback.outerjoin(runs, and_(runs.c.client_id == feedback.c.client_id, runs.c.tenant_id == feedback.c.tenant_id,
                                           runs.c.run_id == feedback.c.run_id))
    found = (await conn.execute(select(feedback.c.feedback_id, feedback.c.origin, runs.c.input).select_from(joined).where(
        feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id, feedback.c.workspace_id == workspace_id,
        feedback.c.rating.in_(REVIEW_RATINGS), feedback.c.state.in_(REVIEW_STATES), _raised_rows())
        .order_by(feedback.c.created_at, feedback.c.feedback_id))).all()
    held = await held_out_ids(conn, client_id, tenant_id, workspace_id) if found else frozenset()
    made = []
    for fid, origin, run_input in found:
        question = origin.get('question') if origin.get('source') in KEPT_EXCHANGE else run_input
        if isinstance(question, str) and question.strip() and isinstance(origin.get('proper_answer'), str):
            made.append((fid, raised_case(fid, question, origin['proper_answer'], fid in held)))
    return made


async def count_raised(conn, client_id, tenant_id, workspace_id):
    """The workspace's raised items still `new` (their case is in no draft yet): the brain's `raised` fact."""
    return (await conn.execute(select(func.count()).select_from(feedback).where(
        feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id, feedback.c.workspace_id == workspace_id,
        feedback.c.rating.in_(REVIEW_RATINGS), feedback.c.state == 'new', _raised_rows()))).scalar_one()


async def draft_raised(conn, client_id, tenant_id, draft_id, feedback_ids):
    """The staging put these raised items' cases in draft `draft_id`: they are drafted there (taken over from an earlier
    draft that never published them), in the staging's own transaction. Returns how many."""
    ids = list(feedback_ids)
    if not ids:
        return 0
    result = await conn.execute(update(feedback).where(
        feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id, feedback.c.feedback_id.in_(_ids(ids)),
        feedback.c.state.in_(REVIEW_STATES), _raised_rows()).values(
        state='drafted', draft_id=draft_id, revision=feedback.c.revision + 1, updated_at=func.now()))
    return result.rowcount


async def count_review(conn, client_id, tenant_id, workspace_id=None):
    return (await conn.execute(select(func.count()).select_from(feedback).where(
        *_in_review(client_id, tenant_id, workspace_id)))).scalar_one()


async def count_review_by_workspace(conn, client_id, tenant_id, workspace_ids):
    """The review set's size per named workspace; the deployment's ownerless (NULL workspace) items are never counted."""
    counted = (await conn.execute(select(feedback.c.workspace_id, func.count()).where(
        feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id, feedback.c.workspace_id.in_(list(workspace_ids)),
        feedback.c.rating.in_(REVIEW_RATINGS), feedback.c.state.in_(REVIEW_STATES)).group_by(feedback.c.workspace_id))).all()
    return {workspace_id: total for workspace_id, total in counted}


async def drop(conn, client_id, tenant_id, workspace_id, feedback_ids):
    """The client's decision to drop review-set items: they leave the review set. Returns how many were dropped."""
    ids = _ids(feedback_ids)
    result = await conn.execute(update(feedback).where(*_in_review(client_id, tenant_id, workspace_id),
        feedback.c.feedback_id.in_(ids)).values(state='dropped', draft_id=None, revision=feedback.c.revision + 1,
                                               updated_at=func.now()))
    return result.rowcount


def _ids(feedback_ids):
    ids = list(feedback_ids)
    if not ids or len(ids) > 100 or len(set(ids)) != len(ids) or not all(isinstance(i, str) and FEEDBACK_ID.match(i) for i in ids):
        raise ValueError('feedback ids are 1 to 100 distinct feedback ids')
    return ids


def case_feedback_ids(case):
    """The feedback ids a feedback-sourced case cites in its provenance (`{"feedback_ids": [...]}`)."""
    try:
        cited = json.loads(case['provenance'] if isinstance(case, dict) else case.provenance)['feedback_ids']
    except (ValueError, KeyError, TypeError):
        raise GuardViolation('a feedback case cites its feedback items') from None
    if (not isinstance(cited, list) or not 1 <= len(cited) <= MAX_CASE_ITEMS
            or len(set(cited)) != len(cited) or not all(isinstance(i, str) and FEEDBACK_ID.match(i) for i in cited)):
        raise GuardViolation('a feedback case cites 1 to 20 distinct feedback items')
    return cited


def _expected_strings(case):
    expected = case['expected']
    out = []
    if isinstance(expected.get('answer'), str):
        out.append(expected['answer'])
    out.extend(item for item in expected.get('criteria', ()) if isinstance(item, str))
    return out


def _repeats(comment, expected_strings):
    """True when an expected string and the comment contain one another (>= 8 characters): the comment is not an oracle."""
    said = _normalized(comment)
    for text in map(_normalized, expected_strings):
        if len(said) >= 8 and len(text) >= 8 and (said in text or text in said):
            return True
    return False


async def settle_draft(session, client_id, tenant_id, workspace_id, *, draft_id, payload, publishing):
    """Run in the transaction that stages (`publishing=False`) or approves (`True`) the set `payload` (see the module
    docstring). Raises `GuardViolation` to roll the whole staging or approval back."""
    from .service import normalize_set
    from .models import digest
    normalized = normalize_set(payload)
    cases = [case for case in normalized['cases'] if case['source'] == 'feedback']
    cited = {}
    for case in cases:
        for fid in case_feedback_ids(case):
            if fid in cited:
                raise GuardViolation('a feedback item is cited by one case only')
            cited[fid] = case
    rows = {}
    if cited:
        found = (await session.execute(select(feedback).where(feedback.c.client_id == client_id,
            feedback.c.tenant_id == tenant_id, feedback.c.feedback_id.in_(sorted(cited)),
            or_(feedback.c.workspace_id == workspace_id, feedback.c.workspace_id.is_(None))).with_for_update())).mappings().all()
        rows = {row['feedback_id']: row for row in found}
    for fid, case in cited.items():
        row = rows.get(fid)
        if row is None or row['rating'] not in REVIEW_RATINGS:
            raise GuardViolation('a feedback case cites an item outside this tenant\'s review set')
        mine = row['draft_id'] == draft_id
        if publishing:
            allowed = (row['state'] == 'drafted' and mine) or (row['state'] == 'promoted' and mine
                                                                and row['case_ref'] == digest(case))
        else:
            allowed = row['state'] == 'new' or (row['state'] == 'drafted' and mine)
        if not allowed:
            raise GuardViolation('a feedback item is already in another draft, promoted or dropped')
        proper = row['origin'].get('proper_answer') if isinstance(row['origin'], dict) else None
        if isinstance(proper, str) or is_raised_case(case):
            # A raised item's case is the host's alone: one item, the client's own answer as its one criterion. Then the
            # comment check does not apply: the expected answer is the client's text, never the end user's.
            if (not isinstance(proper, str) or not is_raised_case(case) or case_feedback_ids(case) != [fid]
                    or case['expected'] != {'criteria': [RAISED_CRITERION.format(proper)]}):
                raise GuardViolation("a raised answer's case is the platform's own")
        elif row['comment'] and _repeats(row['comment'], _expected_strings(case)):
            raise GuardViolation('a comment cannot set the expected result')
    for fid, case in cited.items():
        if publishing:
            await session.execute(update(feedback).where(feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id,
                feedback.c.feedback_id == fid, feedback.c.state.in_(('drafted', 'promoted'))).values(
                state='promoted', case_ref=digest(case), revision=feedback.c.revision + 1, updated_at=func.now()))
        else:
            await session.execute(update(feedback).where(feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id,
                feedback.c.feedback_id == fid, feedback.c.state.in_(('new', 'drafted'))).values(
                state='drafted', draft_id=draft_id, revision=feedback.c.revision + 1, updated_at=func.now()))
    if not publishing:
        # Items this draft held and no longer cites go back to the review set.
        # A raised item stays: the host put its case in this draft (`draft_raised`), not the payload being settled.
        held = and_(feedback.c.client_id == client_id, feedback.c.tenant_id == tenant_id, feedback.c.state == 'drafted',
                    feedback.c.draft_id == draft_id, or_(feedback.c.origin.is_(None), ~_raised_rows()))
        await session.execute(update(feedback).where(held, ~feedback.c.feedback_id.in_(sorted(cited) or [''])).values(
            state='new', draft_id=None, revision=feedback.c.revision + 1, updated_at=func.now()))
    return tuple(sorted(cited))


async def custody_rows(session, client_id, tenant_id, workspace_id, run_ids):
    """Every feedback row that names the workspace by its origin or by a run of the workspace (live or erased): the
    erasure census reads these and classifies them (`hosts/feedback_custody.py`)."""
    named = [feedback.c.workspace_id == workspace_id]
    if run_ids:
        named.append(feedback.c.run_id.in_(sorted(run_ids)))
    found = (await session.execute(select(feedback).where(feedback.c.client_id == client_id,
        feedback.c.tenant_id == tenant_id, or_(*named)).order_by(feedback.c.feedback_id))).mappings().all()
    return {row['feedback_id']: dict(row) for row in found}


async def erase_workspace_setting(session, client_id, tenant_id, workspace_id):
    """Delete the workspace's own switch (`workspace:<id>`) of this tenant when the workspace is erased (the feedback
    custodian's purge); the deployment's switch is not the workspace's. Returns how many rows went (0 on a replay)."""
    from sqlalchemy import delete
    return (await session.execute(delete(feedback_settings).where(
        feedback_settings.c.client_id == client_id, feedback_settings.c.tenant_id == tenant_id,
        feedback_settings.c.scope_key == f'workspace:{workspace_id}'))).rowcount


async def erase_rows(session, client_id, tenant_id, feedback_ids):
    """Delete exactly these rows of this tenant (the custodian's purge); returns how many went."""
    from sqlalchemy import delete
    ids = sorted(feedback_ids)
    if not ids:
        return 0
    return (await session.execute(delete(feedback).where(feedback.c.client_id == client_id,
        feedback.c.tenant_id == tenant_id, feedback.c.feedback_id.in_(ids)))).rowcount
