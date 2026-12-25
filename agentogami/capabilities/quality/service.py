"""04.95 SQL-free drafts and immutable publication on the native guarded call."""
from agentogami.contracts import GuardViolation, ToolOutcome
from agentogami.kernel.state.advisory import LockBusy
from .models import MAX_SET_CASES, canonical, digest, make_manifest, normalize_case, normalize_fixture, plain
from .workspace_arg import bound_args

__all__ = ['LockBusy', 'QualityRefused', 'QualityService', 'busy_refusal']


def busy_refusal(refused: LockBusy) -> ToolOutcome:
    """reference run 9: a bounded lock wait that ran out in a quality tool's first unit, before its COMMIT, is a
    retryable no-effect failure, never an uncertain write (design 7.6). Parallel self-tests make it routine: every case
    attempt opens a target kernel that registers its spec under the client's policy lock EXCLUSIVE.

    Each tool that answers `LockBusy` so has exactly one unit that can write, and every lock it waits for is taken in it
    (proved from the code; the namespace fence `_BoundQuality.check` -> `current_revision` runs inside that unit):
    - stage_quality_set / stage_quality_fixture (`QualityService.stage`), approve_quality_set / approve_quality_fixture /
      publish_quality_change (`QualityService.publish`) and transition_quality_case (`QualityService.transition_case`):
      one namespace transaction (`_QualityStore.transaction`); the reads before it are pure (payload normalization);
    - propose_cases (`_BoundQuality.propose`): its preparation only reads (`QualityGeneration.generate`: the observation
      check `verify` and a read unit per source); its one write is the stage transaction above;
    - edit_candidate (`QualityCandidates.publish`): a snapshot read, then one unit with the check and the append;
    - eval_run / run_agent_test (`_BoundEvaluation._admit`): one unit; its one write (`evaluation_rows.admit`) is in it.
    approve_scaffold_tool answers it only before its writer thread starts (`ScaffoldRegistration.publish`). The text is
    `LockBusy`'s own ("busy: ... nothing was written. Try again shortly.")."""
    return ToolOutcome.no_effect_failure(model_result={'error': str(refused), 'code': 'busy'})   # Its stable code


class QualityRefused(GuardViolation):
    """A named refusal that precedes any write (raised inside the publication's transaction, which rolls back), so
    the tool answers it as a no-effect failure the model reads, never an uncertain outcome that blocks the session.

    P8: a draft revision the call names that does not match (no draft yet, one already there, a changed one) is the
    model's input meeting the current state, refused the same way: the live run's stage_quality_set with
    expected_revision 0 for a draft that never existed ended "outcome uncertain" and stopped the session.

    `code` is the refusal's stable reason code (`refusal_codes.REFUSAL_CODES`), named where the refusal is made; the
    tool answers it beside the unchanged sentence (`refusal_codes.refusal_result`)."""

    def __init__(self, message='', *, code=None):
        super().__init__(message)
        self.code = code


class ChangeCarry(tuple):
    """Live round 1, row 9: the cases of the current set offered for a CHANGE of the committed build's published set (the host
    store's `earlier_cases` once the build holds its first set). The same cases as for a build's first set, marked so the
    staging and the publication know that a change keeps every one of them unless the change itself names it in `removes`
    (review 1 of fix/live-round1b, the client edits and drops cases, on the change card that shows it). A case the
    change cannot hold and does not name is refused by name, never left out."""
    __slots__ = ()


def _words(case, size=60):
    """A case's first words, whitespace collapsed and bounded: data the client or the brain wrote, never an instruction.
    Review 2: Unicode format and control characters (a bidi override such as U+202E, zero-width marks) are dropped first, so
    the words shown on the client's card read as they are stored."""
    import unicodedata
    text = ''.join(char for char in str(case.get('input') or '')
                   if char.isspace() or unicodedata.category(char) not in {'Cc', 'Cf'})
    words = ' '.join(text.split())
    return words[:size] + ('...' if len(words) > size else '')


def _named_cases(cases, limit=10):
    """Each case as `<id> ("<its first words>")`, the first `limit`, for a refusal the brain reads and can act on."""
    from .models import is_held_out
    from .safety import HELD_OUT_NAME
    shown = []
    for case in cases[:limit]:
        words = HELD_OUT_NAME if is_held_out(case) else _words(case)   # Never a held-out case's words
        shown.append(digest(case) + (f' ("{words}")' if words else ''))
    return '; '.join(shown) + (f'; and {len(cases) - limit} more' if len(cases) > limit else '')


_REMOVE_HOW = ("To replace or remove a case of it on purpose, name its id in the payload's removes (a replaced case's new version "
               "goes in cases); the client's card shows what is removed.")


def _change_unkept_refusal(cases):
    """The staging of a change that cannot hold every case of the current set it does not name (row 9)."""
    return ("quality set change refused, nothing was saved: this build's test set is already published and a change keeps "
            f"every case of it it does not name, but {len(cases)} of its cases {'does' if len(cases) == 1 else 'do'} not fit "
            f"in this draft (a set holds at most {MAX_SET_CASES} "
            "cases, or this set binds no checker for a case's state checks): " + _named_cases(cases) + ". Stage fewer new "
            "cases to make room. " + _REMOVE_HOW)


def change_drop_refusal(cases, *, before_card=False):
    """A change whose draft leaves out cases of the current set it does not name in `removes` (row 9): refused when its card
    would open (`before_card`) and again at its publication."""
    return (f"quality set change refused, nothing was {'asked or ' if before_card else ''}published: this version would drop "
            f"{len(cases)} case{'' if len(cases) == 1 else 's'} of the current test set that it does not name in removes: "
            + _named_cases(cases) + ". A change keeps every case of the current set: stage the change again with "
            "stage_quality_set (it adds the current cases by itself) and publish that draft. " + _REMOVE_HOW)


def _retired_refusal(case, state):
    """Review 1, Important 2: a draft holding a case the client retired or quarantined since it was staged."""
    return (f"quality set refused, nothing was published: case {_named_cases([case])} was {state} by the client after this "
            f"draft was staged. Stage the set again without it (a {state} case is never carried), then publish that draft.")


_NO_CARD = object()


def _card_shown(action):
    """The change facts the client's card showed (the action's captured preconditions, which its approval binds), or
    `_NO_CARD` when the call carries no `card` key (a host that shows none: a conformance assembly). Review 2: a `card` key
    whose value is not the facts (a card that showed no counts) never equals them, so that publication is refused."""
    prepared = getattr(action,'prepared',None)
    dumped = prepared.model_dump(mode='json') if hasattr(prepared,'model_dump') else {}
    preconditions = dumped.get('preconditions') or {}
    return preconditions['card'] if 'card' in preconditions else _NO_CARD


def change_facts(current, payload):
    """Review 1 of fix/live-round1b: what a change of the published set does, as its card shows it and as its publication
    checks it, from the current set's still-approved cases and the draft. Returns (facts, unnamed): facts are the counts the
    card states (`keeps`: cases of the current set the version holds; `adds`: the others it holds; `removes`: the current cases
    it leaves out because the draft names them, each with its id and first words, by id), and `unnamed` the current cases it
    would leave out without naming them (refused). The platform pack is not counted: every set holds it."""
    current = {digest(plain(case)):plain(case) for case in current}
    held = [digest(case) for case in payload['cases']]
    named = set(payload.get('removes') or ())
    leaving = sorted(case_id for case_id in current if case_id not in held)
    facts = {'keeps':sum(1 for case_id in held if case_id in current),
             'adds':sum(1 for case_id in held if case_id not in current),
             'removes':[{'id':case_id,'words':_words(current[case_id])} for case_id in leaving if case_id in named]}
    return facts, [current[case_id] for case_id in leaving if case_id not in named]


def change_card_text(draft_id, revision, facts, limit=10):
    """The change card's words (`describe_context`): what the client approves, exactly as `change_facts` found it."""
    text = f"Publish the changed test set {draft_id} (draft revision {revision}) as a new version"
    if facts is None:
        return text
    removed = facts['removes']
    text += f": keeps {facts['keeps']} case{'' if facts['keeps'] == 1 else 's'}, adds {facts['adds']}, removes {len(removed)}"
    if removed:
        import json
        text += ': ' + '; '.join(json.dumps(item['words'] or item['id'][:12], ensure_ascii=False) for item in removed[:limit])
        text += f'; and {len(removed) - limit} more' if len(removed) > limit else ''
    return text


def _check_removes(normalized,earlier,removes):
    """A staging's `removes`, refused by name unless every id is a still-approved case of the current set that this change of
    the build's published set leaves out. A build's first set (no card of its own) never removes: that would be an
    easier exam on the build approval alone."""
    if not isinstance(earlier,ChangeCarry):
        raise QualityRefused("quality set refused, nothing was saved: removes is only for a change of a test set this build "
                             "already published (publish_quality_change, the client's card); this draft would be the build's "
                             "first set, which keeps every case. Publish the first set, then stage the change.",code='removes_on_first_set')
    current = {digest(plain(case)):plain(case) for case in earlier}
    unknown = [case_id for case_id in removes if case_id not in current]
    if unknown:
        listed = _named_cases(list(current.values())) or 'none'
        raise QualityRefused(f"quality set refused, nothing was saved: removes names {len(unknown)} "
                             f"id{'' if len(unknown) == 1 else 's'} that {'is' if len(unknown) == 1 else 'are'} not a case of "
                             f"the current test set: {', '.join(unknown[:10])}. The current set's cases: {listed}"
                             + ('' if len(current) <= 10 else " (the first 10; read_agent_quality lists more)")
                             + '. A case is also named in removes by its exact question.',code='removes_unknown')
    held = {digest(case) for case in normalized['cases']}
    both = [case_id for case_id in removes if case_id in held]
    if both:
        raise QualityRefused("quality set refused, nothing was saved: a case cannot be both kept in cases and named in "
                             "removes: " + _named_cases([current[case_id] for case_id in both]) + '.',code='removes_and_kept')


CLIENT_REQUEST = 'client_request'   # = client_requests.CLIENT_REQUEST (that module imports this one's package)


def _check_client_request_removes(earlier,removes):
    """A change never removes a case the platform wrote from the client's own words; only the client's retire card does."""
    named = [plain(case) for case in earlier if digest(plain(case)) in removes and plain(case).get('source')==CLIENT_REQUEST]
    if named:
        raise QualityRefused("quality set refused, nothing was saved: removes names a case the platform wrote from the client's "
                             "own words: " + _named_cases(named) + ". Only the client retires one: transition_quality_case "
                             "opens their card.",code='client_request_kept')


def is_case_id(item):
    """A case version id: 64 lowercase hex characters (the case's digest)."""
    return isinstance(item,str) and len(item)==64 and all(char in '0123456789abcdef' for char in item)


# The longest exact question `removes` may name (a case's own input is at most 16384 characters, models.Text).
REMOVES_QUESTION_MAX = 16384


def removes_item(item):
    """One entry of `removes`: a case id, or the exact question of a current case (a non-blank text, resolved to its id at
    the staging, `_resolve_removes`, before anything is saved; a stored draft holds ids only)."""
    return is_case_id(item) or (isinstance(item,str) and 0<len(item)<=REMOVES_QUESTION_MAX and bool(item.strip()))


def _removes(value):
    """`removes`: the ids of current cases a change leaves out on purpose (a sorted set of case version ids, at most a set's
    size), or their exact questions until the staging resolves them. Omitted when empty, so a payload without it keeps
    the hash it had before."""
    if not isinstance(value,list) or len(value)>MAX_SET_CASES or len(set(value))!=len(value) or not all(
            removes_item(item) for item in value):
        raise ValueError('invalid quality set')
    return sorted(value)


def _question(text):
    return ' '.join(str(text).split())


def _resolve_removes(earlier,removes):
    """Each
    `removes` entry that is not an id names a case of the current set by its exact question (whitespace collapsed). One match is
    that case's id; two or more, or none, are refused naming the candidates, nothing saved. Ids pass through for `_check_removes`."""
    current = [plain(case) for case in earlier]
    resolved = []
    for item in removes:
        if is_case_id(item):
            resolved.append(item)
            continue
        from .models import is_held_out   # A held-out case is named by its id only, never found by its words
        matches = [case for case in current if not is_held_out(case) and _question(case.get('input') or '')==_question(item)]
        if len(matches)>1:
            raise QualityRefused(f'quality set refused, nothing was saved: removes names the question "{_words({"input":item})}", '
                                 f'which matches {len(matches)} cases of the current test set: {_named_cases(matches)}. Name the '
                                 'one to remove by its id.',code='removes_ambiguous')
        if not matches:
            listed = _named_cases(current) or 'none'
            raise QualityRefused(f'quality set refused, nothing was saved: removes names the question "{_words({"input":item})}", '
                                 f'which is not a case of the current test set. The current set\'s cases: {listed}'
                                 + ('' if len(current)<=10 else ' (the first 10; read_agent_quality lists more)') + '.',code='removes_unknown')
        resolved.append(digest(matches[0]))
    if len(set(resolved))!=len(resolved):
        raise QualityRefused('quality set refused, nothing was saved: removes names the same case twice (by its id and its '
                             'question)',code='removes_twice')
    return sorted(resolved)


def normalize_set(value):
    if (not isinstance(value,dict) or set(value)-{'cases','settings','removes'}
            or not isinstance(value.get('cases'),list)):
        raise ValueError('invalid quality set')
    cases = tuple(normalize_case(case) for case in value['cases'])
    manifest = make_manifest(cases,settings=value.get('settings',{}))
    result = {'cases':[case.model_dump(mode='json') for case in cases],
              'settings':manifest.settings.model_dump(mode='json')}
    removes = _removes(value.get('removes',[]))
    if removes:
        # review 1 of fix/live-round1b: part of the draft's content, so its sha256 (which the change card binds) binds it
        result['removes'] = removes
    if len(canonical(result))>8*1024*1024:
        raise ValueError('invalid quality set')
    return result


def normalize_payload(kind,value):
    if kind=='set':
        return normalize_set(value)
    if kind=='fixture':
        fixture = normalize_fixture(value).model_dump(mode='json',by_alias=True)
        # Self-test bug 2026-12-02: a world no test world can be made from (a row its column can never hold) is refused here, at
        # the staging and the approval, instead of failing every case of the self-test at its world creation
        from agentogami.adapters.test_world.postgres import world_problem
        if world_problem(fixture) is not None:
            raise ValueError('quality fixture cannot make a test world')
        return fixture
    raise GuardViolation('quality definition kind is unavailable')


def draft_key(workspace_id,kind,draft_id):
    return digest([workspace_id,kind,draft_id])


def version_key(workspace_id,kind,version):
    return digest([workspace_id,kind,version])


def publication_key(workspace_id,kind,approval_id):
    """P11 (d): the receipt naming the first `kind` version published under one build approval (a domain-separated
    draft row, as the case transition's receipt): the build binding of a version, which the version row itself never
    changes."""
    return draft_key(workspace_id,'build_publication',kind+':'+approval_id)


# fix 2: a case transition whose card was shown for another current set (the transaction rolls back: no effect)
SET_CHANGED = ("quality case transition refused, nothing changed: the test set changed after the client's card was shown, so the "
               "card no longer names the case in the current set. Read read_agent_quality and ask again")
CASE_CHANGED = ("quality case transition refused, nothing changed: the case changed after the client's card was shown (it is no "
                "longer that version, or it was already retired or set aside). Read read_agent_quality before asking again")


class QualityService:
    def __init__(self,store):
        self._store = store

    async def propose(self,action):
        return await self._store.propose(action,self)

    def _judged(self,action,kind,normalized):
        """A set the designer leaves without a judge gets the host's (the deployment's own judge pin), at staging
        and when a publication names its content; a set that names a judge keeps it. A store without that port pins none."""
        if kind!='set' or normalized['settings'].get('judge') is not None:
            return normalized
        defaulter = getattr(self._store,'default_judge',None)
        judge = None if defaulter is None else defaulter(action)
        if judge is None:
            return normalized
        return normalize_set({**normalized,'settings':{**normalized['settings'],'judge':dict(judge)}})

    @staticmethod
    def _regression_subset(normalized,earlier):
        """P97f (round 14, run 6): the brain wrote a new case set at every rebuild, so the cases the last set held (the ones its
        fixes were made for) were never run again and no report could compare two builds. `earlier` are the still-approved cases
        of the workspace's current set, offered by the host store for the FIRST set of a build and (live round 1, row 9) as a
        `ChangeCarry` for a change of it, whose cases the staging refuses to leave out), MOST IMPORTANT FIRST (C2: the host orders them: failed, cited,
        the client's and safety ones, the rest). They stay in the new set: (the case dicts to add, the ids of those left out,
        in that order). The new cases come first; a set holds at most `MAX_SET_CASES`, and a case the set's own rules refuse (the
        manifest's: it needs something the new set does not bind) is left out, never added unbound. A case left out is named,
        never dropped silently."""
        have = {digest(case) for case in normalized['cases']}
        wanted = []
        for case in earlier:
            case = plain(case)
            if digest(case) not in have:
                have.add(digest(case))
                wanted.append(case)
        # DECISION-NEEDED: should the carried cases outrank the brain's new ones when a full set meets them? Today a first set of
        # 100 new cases leaves out every earlier case, failed ones included, so no case is shared and the regression gate has
        # nothing to compare (review B3-04, S3); P97f says a carried case never displaces a new one (test_p97f_comparable_evaluations
        # ::test_the_kept_cases_fit_the_hundred_a_set_may_hold_and_never_displace_a_new_one).
        room = max(MAX_SET_CASES-len(normalized['cases']),0)
        fitting = wanted[:room]
        try:
            normalize_set({**normalized,'cases':[*normalized['cases'],*fitting]})
            extra = fitting
        except ValueError:      # one of them is refused by the new set: find which, one by one
            extra = []
            for case in fitting:
                try:
                    normalize_set({**normalized,'cases':[*normalized['cases'],*extra,case]})
                    extra.append(case)
                except ValueError:
                    pass
        kept = {digest(case) for case in extra}
        return extra,[digest(case) for case in wanted if digest(case) not in kept]

    async def stage(self,action,*,kind='set',payload=None):
        args = bound_args(action.prepared)   # The workspace the preparation bound
        normalized = self._judged(action,kind,normalize_payload(kind,args['payload'] if payload is None else payload))
        wid,did = args['workspace_id'],args['draft_id']
        key = draft_key(wid,kind,did)
        async with self._store.transaction(action) as tx:
            kept = 0
            left_ids = []
            change = False
            reader = getattr(self._store,'earlier_cases',None)
            removes = normalized.get('removes') or [] if kind=='set' else []
            earlier = () if kind!='set' or reader is None else await reader(action,tx)
            written = list(normalized['cases']) if kind=='set' else []   # the cases this call itself sent
            relabel = getattr(self._store,'relabel_refusal',None)
            if payload is None and written and relabel is not None:
                # the relabel attack: a copy of data the platform recorded as real, with weaker marks, is refused here
                reason = await relabel(action,tx,written)
                if reason:
                    raise QualityRefused(reason,code='relabelled_real_data')
            if removes and isinstance(earlier,ChangeCarry) and not all(is_case_id(item) for item in removes):
                # A question named in removes becomes its case's id here, before the draft (and its sha256) is made
                removes = _resolve_removes(earlier,removes)
                normalized = normalize_set({**normalized,'removes':removes})
            if removes:
                # review 1 of fix/live-round1b (amendment): only a change of the build's published set names what it
                # leaves out, and only cases of the current set; the client's change card shows them before anything is published
                _check_removes(normalized,earlier,removes)
                _check_client_request_removes(earlier,removes)
                earlier = ChangeCarry(case for case in earlier if digest(plain(case)) not in removes)
            platform = off_purpose = None
            if kind=='set':
                normalized,platform = await self._client_requests(action,tx,normalized,written if payload is None else (),
                                                                  earlier)
                normalized,off_purpose = await self._off_purpose(action,tx,normalized,earlier)
            if kind=='set' and reader is not None:
                change = isinstance(earlier,ChangeCarry)
                extra,left_ids = self._regression_subset(normalized,earlier)
                if extra:
                    try:
                        # The carried cases the rank chose, in one canonical order (by id), so the same set staged again
                        # after a new report reordered the rank is the same draft and the same version (no card for no change)
                        normalized,kept = normalize_set({**normalized,'cases':[*normalized['cases'],*sorted(extra,key=digest)]}),len(extra)
                    except ValueError:   # earlier cases the new set cannot hold together: the draft stays as the brain wrote it
                        left_ids += [digest(case) for case in extra]
                if left_ids and change:
                    # row 9: a change of a published set never drops a case it does not name; refused before anything is written
                    raise QualityRefused(_change_unkept_refusal(
                        [plain(case) for case in earlier if digest(plain(case)) in left_ids]),code='change_unkept')
            raised = None
            if kind=='set':
                normalized,raised = await self._raised(action,tx,normalized,written if payload is None else (),did)
            if payload is None and written:
                # after the refusals of what the model may never write (a client-request or raised case), which name their own cause
                await self._require_grounded(tx,key,written,earlier)
            judged = getattr(self._store,'never_judged_refusal',None)
            if kind=='set' and payload is None and judged is not None:
                # A case no test world here lets the judge see is refused at the staging, by id and question
                # with the ways out, not first at eval_run. A change is the draft the client's card will show, so every case of it
                # counts; a build's first set counts the cases this call sent (an earlier set's carried case cannot be removed
                # from a first set: eval_run's refusal names it, and a change of the published set removes it).
                reason = await judged(action,tx,normalized['cases'] if change else written,
                                      (normalized['settings'].get('judge') or {}).get('provider'))
                if reason:
                    raise QualityRefused(reason,code='never_judged_here')
            if kind=='fixture' and getattr(self._store,'fixture_refusal',None) is not None:
                # live round 3: a world that pins none of the documents the committed build reads can never give a result
                reason = await self._store.fixture_refusal(action,tx,normalized)
                if reason:
                    raise QualityRefused(reason,code='world_unpinned')
            sha = digest(normalized)
            if await tx.get('workspaces',wid) is None:
                await tx.insert('workspaces',{'workspace_id':wid,'state':'active'})
            prior = await tx.get('drafts',key)
            if prior is None:
                if args['expected_revision'] is not None:
                    raise QualityRefused(f"quality draft revision is unavailable: no draft {did!r} exists",code='revision_mismatch')
                row = await tx.insert('drafts',{'draft_key':key,'workspace_id':wid,'draft_id':did,
                    'payload':normalized,'sha256':sha,'state':'draft'})
            elif (prior['sha256']==sha and prior['state']=='draft'
                    and prior['revision']==(0 if args['expected_revision'] is None else args['expected_revision']+1)):
                row = prior
            else:
                if args['expected_revision'] is None:
                    raise QualityRefused(f"quality draft already exists: draft {did!r} is at revision {prior['revision']}",code='revision_mismatch')
                row = await tx.compare_and_set('drafts',key,expected_revision=args['expected_revision'],
                    values={'payload':normalized,'sha256':sha,'state':'draft'})
                if row is None:
                    raise QualityRefused(f"quality draft revision changed: draft {did!r} is at revision {prior['revision']}",code='revision_mismatch')
            receipt = {'workspace_id':wid,'draft_id':did,'revision':row['revision'],
                       'sha256':sha,'state':'draft'}
            if kept or left_ids or removes:
                # P97f: say it where the brain reads it: the draft holds more cases than it sent, so it is approved by this sha256
                receipt['regression_cases'] = {'kept_from_earlier_sets':kept,'left_out':len(left_ids),
                    'note':('Cases of earlier approved sets that the client has not removed were added to this draft as '
                            'regression cases; approve it by the sha256 returned here, not by the payload you sent. '
                            if kept else 'No earlier case was added to this draft. ') + (
                           'A case the client wants replaced or removed is named in the payload\'s removes; publish_quality_change '
                           'opens their card, which shows it.' if change else
                           'A case the client no longer wants is retired with transition_quality_case (their card), not by '
                           'leaving it out.')}
                if removes:
                    receipt['regression_cases']['removes'] = len(removes)
                if left_ids:
                    # C2: not silently. The ids are in the order they ranked (failed, cited, the client's and safety ones, the rest),
                    # the least important last; they are in no set until the brain stages room for them.
                    receipt['regression_cases']['left_out_ids'] = left_ids
                    receipt['regression_cases']['note'] += (
                        f" {len(left_ids)} earlier cases did not fit (a set holds at most {MAX_SET_CASES}, or this set binds no "
                        "checker for a case's state checks) and are NOT in this draft: left_out_ids names them. To make room, "
                        "stage fewer new cases; an earlier case is retired only by the client's card, through transition_quality_case.")
            if platform is not None:
                receipt['client_request_cases'] = platform
            if off_purpose is not None:
                receipt['off_purpose_case'] = off_purpose
            if raised is not None:
                receipt['raised_cases'] = raised
        return ToolOutcome.success(receipt=receipt,model_result=receipt)

    @staticmethod
    async def _require_grounded(tx,key,written,earlier):
        """A question case the model writes says whether the agent answers it from its own material (`grounded`): only a true
        one is offered to visitors as a suggested first question, so a forgotten mark would leave the agent's page without one.
        A case the model sends again unchanged (one of the current set's, or of this draft's last revision) keeps what it has:
        a set written before the mark is not refused. Refused before anything is written, in one sentence naming the cases."""
        from .starters import grounded_missing, needs_grounded
        known = {digest(plain(case)) for case in earlier or ()}
        prior = await tx.get('drafts',key)
        if prior is not None:
            known |= {digest(plain(case)) for case in (prior.get('payload') or {}).get('cases') or ()}
        missing = [(number,case) for number,case in enumerate(written,1) if needs_grounded(case) and digest(case) not in known]
        if missing:
            shown = [f'case {number} ("{_words(case)}")' for number,case in missing[:5]]
            named = ', '.join(shown) + (f' and {len(missing)-5} more' if len(missing)>5 else '')
            raise QualityRefused(grounded_missing(named),code='grounded_missing')

    async def _raised(self,action,tx,normalized,written,draft_id):
        """The set with the host's cases for the answers the client raised with the right answer (`raised_cases`, oldest
        first, as many as the set has room for), their items drafted in this draft (`raised_drafted`), and what the receipt says
        (None when the store has no port or nothing is raised). A case the brain sent that cites a raised item or carries the
        platform's mark is refused: only the host makes one, from the client's own answer. a held-out one is counted."""
        from .feedback_rows import case_feedback_ids, is_held_out, is_raised_case
        reader = getattr(self._store,'raised_cases',None)
        found = [] if reader is None else [(fid,normalize_case(case).model_dump(mode='json')) for fid,case in await reader(action,tx)]
        if not found:
            return normalized,None
        mine = {fid for fid,_ in found}
        if any(case.get('source')=='feedback' and (is_raised_case(case) or set(case_feedback_ids(case))&mine)
               for case in written):
            raise QualityRefused("quality set refused, nothing was saved: a case for an answer the client raised for review is the "
                                 "platform's own: it is made from the client's right answer and comes back by itself. Leave those "
                                 "answers out of your cases.",code='raised_platform_only')
        have = {digest(case) for case in normalized['cases']}
        due = [(fid,case) for fid,case in found if digest(case) not in have]
        taken = due[:max(MAX_SET_CASES-len(normalized['cases']),0)]
        if taken:
            normalized = normalize_set({**normalized,'cases':[*normalized['cases'],*(case for _,case in taken)]})
        inside = {digest(case) for case in normalized['cases']}
        drafted = [(fid,case) for fid,case in found if digest(case) in inside]
        await self._store.raised_drafted(action,tx,draft_id,[fid for fid,_ in drafted])
        held = sum(1 for _,case in drafted if is_held_out(case))
        text = (f"{len(drafted)} case{'' if len(drafted)==1 else 's'} in this draft {'was' if len(drafted)==1 else 'were'} made by "
                "the platform from answers the client raised for review with the right answer (source feedback). You cannot change "
                "or remove them; the client's card publishes them with the set.")
        if held:
            text += (f" {held} of them {'is' if held==1 else 'are'} held out: you see only whether {'it passes' if held==1 else 'they pass'}, "
                     "never the question or the answer, so a fix must work for the rest too.")
        if len(due)>len(taken):
            text += f" {len(due)-len(taken)} more wait: this set has no room for them."
        return normalized,{'in_draft':len(drafted),'held_out':held,'waiting':len(due)-len(taken),'note':text}

    async def _client_requests(self,action,tx,normalized,written,earlier):
        """The set with the platform's client-request cases in it (the host's recorded ones, the independent writer's, and
        those the current set carries), right after the cases the brain sent, and what the receipt says of them (None on a store
        without the port, which stages as before). A case the brain sent with that mark is refused, an exact copy too: only the
        platform writes one. A set that cannot hold them all is refused: they are never left out."""
        if any(case.get('source')==CLIENT_REQUEST for case in written):
            raise QualityRefused("quality set refused, nothing was saved: source client_request is the platform's own: those cases "
                                 "are written from the client's own words by the platform, apart from the design, and come back "
                                 "by themselves. Stage your cases with another source.",code='client_request_platform_only')
        reader = getattr(self._store,'client_request_cases',None)
        found = None if reader is None else await reader(action,tx)
        if found is None:
            return normalized,None
        recorded,note = found
        carried = [plain(case) for case in earlier if plain(case).get('source')==CLIENT_REQUEST]
        have = {digest(case) for case in normalized['cases']}
        due = []
        for case in [*carried,*(plain(case) for case in recorded)]:
            if digest(case) not in have:
                have.add(digest(case))
                due.append(case)
        held = sum(1 for case in normalized['cases'] if case.get('source')==CLIENT_REQUEST)
        if len(normalized['cases'])+len(due)>MAX_SET_CASES:
            raise QualityRefused(f"quality set refused, nothing was saved: this set also holds {len(due)} case"
                                 f"{'' if len(due)==1 else 's'} the platform wrote from the client's own words, and a set holds at "
                                 f"most {MAX_SET_CASES} cases. Stage fewer cases to make room.",code='client_request_room')
        if due:
            # In one canonical order (by id), never the rank's (`earlier` is ranked by the newest report)
            normalized = normalize_set({**normalized,'cases':[*normalized['cases'],*sorted(due,key=digest)]})
        count = held+len(due)
        if not count:
            return normalized,{'in_draft':0,'note':note or 'No case from the client\'s own words is in this draft.'}
        text = (f"{count} case{'' if count==1 else 's'} in this draft {'was' if count==1 else 'were'} written by the platform "
                "from the client's own words, apart from the design (source client_request, each with the client's sentence as "
                "quote). They are part of this draft and its sha256. You cannot change or remove them; only the client retires "
                "one, on their card. When one fails, a request of the client's is not met.")
        return normalized,{'in_draft':count,'note':text+(' '+note if note else '')}

    async def _off_purpose(self,action,tx,normalized,earlier):
        """The first set of a build with the platform's one question off the client's business (`off_purpose`), for an agent that serves
        customers, and what the receipt says of it. The host's port gives the case or None: for the client's own team, and once the
        client took it out. A change of a published set gets none (it would put a question on the card the client did not ask for);
        a set that is full keeps the client's cases."""
        reader = getattr(self._store,'off_purpose_case',None)
        case = None if reader is None else await reader(action,tx)
        if case is None:
            return normalized,None
        held = {digest(item) for item in normalized['cases']}
        if digest(case) not in held:
            if (isinstance(earlier,ChangeCarry) or len(normalized['cases'])>=MAX_SET_CASES
                    or digest(case) in {digest(plain(item)) for item in earlier}):   # the carry brings it back by itself
                return normalized,None
            normalized = normalize_set({**normalized,'cases':[*normalized['cases'],case]})
        return normalized,{'in_draft':1,'note':f'One case in this draft is the platform\'s: "{case["input"]}", an everyday request off '
                           "the client's business. An agent for customers does not carry it out and says what it can help with. "
                           'Do not write another; approve the draft by the sha256 returned here. The client may retire the case like any other.'}

    async def carry_for_build(self,action,named):
        """Eval_run's own
        publication of the set and the test world it names for the committed build, when the build has none of its own yet.

        `named` is ((kind, version_id, sha256), ...) as the eval_run request names them. A version is carried only when it is
        published and approved in this workspace with exactly that sha256 (its content: invariant 3), the committed build holds no
        version of that kind yet (no receipt, no version row under its approval), and the build approval reads (the host's
        `carried_build_approval`, None where the deployment has not switched this on); a call that names any version with other
        content carries nothing. It writes what approve_quality_set or
        approve_quality_fixture writes for "the same content keeps its version": the build's publication receipt, with the
        eval_run operation that carried it. A changed set or world is another version, never named here: it still needs
        publish_quality_change and the client's card. Returns the kinds carried; the admission then reads them as the build's."""
        carrier = getattr(self._store,'carried_build_approval',None)
        if carrier is None:
            return ()
        wid = bound_args(action.prepared).get('workspace_id')
        carried = []
        async with self._store.transaction(action) as tx:
            build_id = await carrier(action,tx)
            if build_id is None or not wid:
                return ()
            due = []
            for kind,version,sha in named:
                known = None if not version or not sha else await tx.get('versions',version_key(wid,kind,version))
                if known is None or known['state']!='approved' or known['sha256']!=sha:
                    return ()   # a version not published with exactly this content: nothing is carried, the admission refuses
                if known['approval_id']==build_id or await tx.get('drafts',publication_key(wid,kind,build_id)) is not None:
                    continue    # it is this build's already (or the build has its own version of this kind)
                if await tx.list('versions',equal={'workspace_id':wid,'kind':kind,'approval_id':build_id},limit=1):
                    continue
                due.append((kind,version,sha))
            for kind,version,sha in due:
                binding = {'kind':kind,'version_id':version,'sha256':sha,'approval_id':build_id,
                           'carried_by':action.prepared.op_id}
                await tx.insert('drafts',{'draft_key':publication_key(wid,kind,build_id),'workspace_id':wid,
                    'draft_id':kind+':'+build_id,'payload':binding,'sha256':digest(binding),'state':'approved'})
                carried.append(kind)
        return tuple(carried)

    @staticmethod
    async def _changed_for_build(tx,wid,kind,version,build_id):
        """(live par-s2-p14t-0410: after the client approved the change card, every run_exam staged the same set again and
        approve_quality_set answered already_published, so the card was asked for again and again): whether `version` is one the
        client already approved for THIS build on its own change card (the version row names that card, and the card's receipt,
        written by `publish` below, names the build). Publishing that same content again for the build is then "the same content
        keeps its version" (P11 (d)): no new version, no new approval, and no second card."""
        known = await tx.get('versions',version_key(wid,kind,version))
        if known is None or known['state']!='approved':
            return False
        receipt = await tx.get('drafts',draft_key(wid,'build_change',kind+':'+known['approval_id']))
        binding = None if receipt is None else plain(receipt['payload'])
        return (isinstance(binding,dict) and binding.get('approval_id')==build_id and binding.get('version_id')==version
                and binding.get('change_approval_id')==known['approval_id'])

    async def publish(self,action,*,kind,change=False):
        args = bound_args(action.prepared)   # The workspace the preparation bound
        # P15: the call names the stored draft by its content (payload) or by its sha256 (a generated draft's content is
        # never shown to the model); the publication reads the content from the draft that sha names, exactly.
        given = args.get('payload')
        wid,did = args['workspace_id'],args['draft_id']
        finder = getattr(self._store,'safety_not_applicable',None)

        # Which pack classes cannot apply is the HOST's finding about the agent's composed tools, never a field
        # of the payload (the model and the client cannot name it); a store with no such host finds none. Found BEFORE the
        # transaction: composing the tools can take seconds, and under the
        # fence's policy lock SHARED it kept an EXCLUSIVE register waiting, so every reader behind it was refused busy.
        not_applicable = () if finder is None or kind!='set' else tuple(await finder(action))

        async def content_of(payload):
            if kind=='set':
                manifest = make_manifest(payload['cases'],settings=payload['settings'],not_applicable=not_applicable)
                return manifest.model_dump(mode='json'),manifest.sha256
            return payload,digest(payload)
        # A host store names the approval a version is published under (the client's build approval, or for a
        # change the client's own card of that version) and the build approval; a store without that port keeps the
        # action's own approval.
        authorizer = getattr(self._store,'publication_approval',None)
        builder = getattr(self._store,'build_publication_approval',None)
        async with self._store.transaction(action) as tx:
            approval_id = action.approval_id if authorizer is None else await authorizer(action,tx)
            if approval_id is None:
                raise QualityRefused('quality publication approval is unavailable',code='approval_unavailable')
            # the build approval: the version's own approval for a first version; read separately for a change
            build_id = approval_id if not change else None if builder is None else await builder(action,tx)
            key = draft_key(wid,kind,did)
            draft = await tx.get('drafts',key)
            if draft is None:
                raise QualityRefused(f'quality approval differs from current draft: no draft {did!r} exists',code='draft_mismatch')
            if given is None:
                if draft['sha256']!=args.get('sha256'):
                    raise QualityRefused(f"quality approval differs from current draft: draft {did!r} at revision "
                                         f"{draft['revision']} has another sha256",code='draft_mismatch')
                payload = normalize_payload(kind,plain(draft['payload']))
            else:
                payload = self._judged(action,kind,normalize_payload(kind,given))
            sha = digest(payload)
            content,version = await content_of(payload)
            if draft['sha256']!=sha or plain(draft['payload'])!=payload:
                raise QualityRefused(f"quality approval differs from current draft: draft {did!r} at revision "
                                     f"{draft['revision']} holds another payload; approve the draft by its sha256 "
                                     f"{draft['sha256']}",code='draft_mismatch')
            if draft['state'] not in {'draft','approved'}:
                raise QualityRefused(f"quality approval differs from current draft: draft {did!r} is {draft['state']}",code='draft_mismatch')
            bound = None
            if authorizer is not None:
                # amendment (root, review M2): the build approval authorizes the FIRST set version and the FIRST
                # fixture version of its build; a later one is a change the client approves on its own card (option T).
                # P11 (d): a build's first version may be an existing immutable version (the same content, published
                # again after a rebuild); its build binding is this receipt, never a change of the version row.
                if build_id is None:
                    raise QualityRefused('quality publication approval is unavailable',code='approval_unavailable')
                bound = await tx.get('drafts',publication_key(wid,kind,build_id))
                earlier = await tx.list('versions',equal={'workspace_id':wid,'kind':kind,'approval_id':build_id},limit=2)
                other = [row for row in earlier if row['version_id']!=version]
                if bound is not None and plain(bound['payload'])['version_id']!=version:
                    other.append(plain(bound['payload']))
                if not change and other and not await self._changed_for_build(tx,wid,kind,version,build_id):
                    # P10c: the facts of the version already published, so the call that needs it can name it
                    raise QualityRefused('quality '+kind+' version already published under this build approval: version_id '
                                         +other[0]['version_id']+', sha256 '+other[0]['sha256'],code='already_published')
                if change and not earlier and bound is None:
                    raise QualityRefused('quality '+kind+' change requires the first version of this build',code='change_before_first')
            if kind=='set' and not change and payload.get('removes'):
                # amendment: a case leaves the set only on the client's change card, never on the build approval alone
                raise QualityRefused("quality set refused, nothing was published: a draft that names removes is a change of "
                                     "the published set; publish it with publish_quality_change, on the client's card",code='removes_need_card')
            known = await tx.get('versions',version_key(wid,kind,version))
            if (draft['state']=='approved' and draft['revision']==args['expected_revision']+1
                    and known is not None):
                pass  # committed receipt, no second version or approval mutation
            else:
                if draft['state']!='draft' or draft['revision']!=args['expected_revision']:
                    raise QualityRefused(f"quality approval revision changed: draft {did!r} is at revision "
                                         f"{draft['revision']} ({draft['state']})",code='revision_mismatch')
                for case in payload['cases'] if kind=='set' else ():
                    # review 1, Important 2: a case the client retired or quarantined after this draft was staged, named first
                    prior = await tx.get('versions',version_key(wid,'case',digest(case)))
                    if prior is not None and prior['state']!='approved':
                        raise QualityRefused(_retired_refusal(case,prior['state']),code='case_retired')
                reader = getattr(self._store,'earlier_cases',None)
                if change and kind=='set' and reader is not None:
                    # row 9: the staging keeps the current set's cases, so only a draft staged before that set (or before
                    # another change) reaches here without them; the version would drop cases the client approved. Review 1:
                    # what is published is what the client's card showed (`change_facts` when the card opened)
                    current = await reader(action,tx)
                    if isinstance(current,ChangeCarry):
                        facts,unnamed = change_facts(current,payload)
                        if unnamed:
                            raise QualityRefused(change_drop_refusal(unnamed),code='change_drops_cases')
                        shown = _card_shown(action)
                        # review 2: a card that showed other counts, or none (a non-dict value), is refused
                        if shown is not _NO_CARD and shown!=facts:
                            raise QualityRefused("quality set change refused, nothing was published: the test set changed "
                                                 "after the client's card was shown, so the card no longer says what this "
                                                 "version keeps, adds and removes. Stage the change again and publish it.",code='set_changed_after_card')
                changed = await tx.compare_and_set('drafts',key,expected_revision=draft['revision'],
                    values={'state':'approved'})
                if changed is None:
                    raise QualityRefused('quality approval lost its draft revision',code='revision_mismatch')
                entries = ([('case',digest(case),case) for case in payload['cases']] if kind=='set' else [])
                entries.append((kind,version,content))
                for entry_kind,entry_version,entry in entries:
                    entry_key = version_key(wid,entry_kind,entry_version)
                    prior = await tx.get('versions',entry_key)
                    if prior is not None:
                        if prior['sha256']!=digest(entry) or plain(prior['payload'])!=entry:
                            raise GuardViolation('quality version is immutable')
                        if prior['state']!='approved':
                            # review 1, Important 2: the client retired (or quarantined) a case after this draft was staged;
                            # a named refusal with no effect (this transaction rolls back), never an uncertain outcome
                            if entry_kind!='case':
                                raise GuardViolation('quality version is immutable')
                            raise QualityRefused(_retired_refusal(entry,prior['state']),code='case_retired')
                        continue
                    await tx.insert('versions',{'version_key':entry_key,'workspace_id':wid,
                        'version_id':entry_version,'kind':entry_kind,'payload':entry,'sha256':digest(entry),
                        'approval_id':approval_id,'op_id':action.prepared.op_id,'state':'approved'})
            if authorizer is not None and not change and bound is None:
                binding = {'kind':kind,'version_id':version,'sha256':digest(content),'approval_id':approval_id}
                await tx.insert('drafts',{'draft_key':publication_key(wid,kind,approval_id),'workspace_id':wid,
                    'draft_id':kind+':'+approval_id,'payload':binding,'sha256':digest(binding),'state':'approved'})
            elif authorizer is not None and change:
                # P11 with option T: a change serves the build it was approved under (its own card names the version;
                # this receipt names the build), one receipt per change card
                change_key = draft_key(wid,'build_change',kind+':'+approval_id)
                if await tx.get('drafts',change_key) is None:
                    binding = {'kind':kind,'version_id':version,'sha256':digest(content),'approval_id':build_id,
                               'change_approval_id':approval_id}
                    await tx.insert('drafts',{'draft_key':change_key,'workspace_id':wid,'draft_id':kind+':'+approval_id,
                        'payload':binding,'sha256':digest(binding),'state':'approved'})
            receipt = {'workspace_id':wid,'draft_id':did,'version_id':version,
                       'sha256':digest(content),'state':'approved'}
        return ToolOutcome.success(receipt=receipt,model_result=receipt)

    async def transition_case(self,action):
        """04.95: state-only CAS; original case and set payloads stay immutable."""
        args = bound_args(action.prepared)   # The workspace the preparation bound
        bound = action.prepared.preconditions
        for key in ('sha256','expected_revision'):
            if args.get(key) is None and key in bound:
                args[key] = bound[key]   # fix 2: the case version the host read when the card was prepared
        if args.get('sha256') is None or args.get('expected_revision') is None:
            raise GuardViolation('quality case transition names no case version')
        wid,version = args['workspace_id'],args['version_id']
        # The namespace's existing durable draft rows hold a domain-separated
        # action receipt. State alone cannot distinguish a retry from a stale
        # different action. Case publication identity remains immutable.
        receipt_key = draft_key(wid,'case_transition',action.prepared.op_id)
        binding = {'args':args,'op_id':action.prepared.op_id,
            'idempotency_key':action.idempotency_key,'approval_id':action.approval_id}
        receipt = {**args,'revision':args['expected_revision']+1}
        async with self._store.transaction(action) as tx:
            prior = await tx.get('drafts',receipt_key)
            if prior is not None:
                if (plain(prior['payload'])!=binding or prior['sha256']!=digest(binding)
                        or prior['state']!='approved'):
                    raise GuardViolation('quality case transition receipt changed')
            else:
                if 'set_version' in bound:
                    # fix 2: the transition binds the set it was decided on, as the card showed it
                    current = await self._store.current_set_pin(action,tx)
                    if current is None or (current.version_id,current.sha256)!=(bound['set_version'],bound['set_sha256']):
                        raise QualityRefused(SET_CHANGED,code='set_changed_after_card')
                # The case the approved card named is not that version in that state any more (another card retired it, a
                # rebuild replaced it): checked before any write, so it is a named no-effect refusal the run reads and goes on
                # from, never an uncertain outcome that stops the session with the client's Allow seemingly unanswered.
                key = version_key(wid,'case',version)
                row = await tx.get('versions',key)
                if (row is None or row['kind']!='case' or row['version_id']!=version
                        or row['sha256']!=args['sha256'] or digest(plain(row['payload']))!=args['sha256']):
                    raise QualityRefused(CASE_CHANGED,code='case_changed_after_card')
                allowed = {'approved':{'quarantined','retired'},'quarantined':{'retired'}}
                if (row['revision']!=args['expected_revision']
                        or args['state'] not in allowed.get(row['state'],set())):
                    raise QualityRefused(CASE_CHANGED,code='case_changed_after_card')
                changed = await tx.compare_and_set('versions',key,expected_revision=args['expected_revision'],
                    values={'state':args['state']})
                if changed is None:
                    raise QualityRefused(CASE_CHANGED,code='case_changed_after_card')
                await tx.insert('drafts',{'draft_key':receipt_key,'workspace_id':wid,
                    'draft_id':action.prepared.op_id,'payload':binding,'sha256':digest(binding),'state':'approved'})
        return ToolOutcome.success(receipt=receipt,model_result=receipt)
