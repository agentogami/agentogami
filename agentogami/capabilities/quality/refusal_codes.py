"""The stable reason codes of the quality tools' named refusals.

The platform's attempts log groups failed calls by (tool, stable reason code) and its loop guard reacts to the same failure three
times (`brain.attempts.refusal_parts` reads a one-word `error`, a `code`, or the sorted `rule`s of a result, never a
word out of a sentence). A quality refusal was a sentence only, so every one of them fell under the generic code `refused`. Each
`QualityRefused` raised by the self-test admission (`hosts/quality_evaluation.py`) and the drafts and publications
(`capabilities/quality/service.py`) now names its cause here, where it is made; the tool answers `{"error": <the unchanged
sentence>, "code": <code>}` (`refusal_result`). One code per distinct cause, lowercase snake_case; a test sweeps both modules so a
new refusal without a registered code fails (tests/capabilities/test_quality_refusal_codes.py).
"""

REFUSAL_CODES = {
    # the self-test admission (eval_run, run_agent_test and the Quality tab's start)
    'no_committed_build': 'the workspace has no committed build',
    'target_other_client': 'the target agent belongs to another client',
    'workspace_mismatch': "the run's workspace attribution is not the workspace named",
    'set_of_another_build': 'the test set or test world was published for another build',
    'limits_too_low': "the limits are below what the built agent needs to answer one case",
    'over_self_test_cap': 'the spend is over the self-test cap the client approved',
    'over_task_cap': "the spend is over the task's own cap",
    'day_limit': "the room left of today's spending limit is smaller than one answer of the built agent needs",
    'payment_needed': "the host's start gate refuses new runs for payment: the account cannot pay for a test answer",
    'no_self_test_cap': 'the committed build card has no self-test cap',
    'already_running': 'a self-test of this build is already running',
    'already_tested': 'the same build, cases and test world were already tested',
    'candidate_not_build': 'the target is a candidate, not the committed build',
    'improvement_task': "the task named is the build's improvement task, which runs no evaluation",
    'nothing_to_send': 'every case of the set is withheld, so nothing can be sent to the model',
    'no_judge': 'the named test world lets no judge see some of the cases',
    'never_judged_here': 'no test world here lets the judge see some of the cases',
    'world_unpinned': "the test world pins none of the documents the built agent reads",
    'test_documents_changed': 'a document was replaced or removed, or has no text, since the test was put together',
    'world_unbuildable': 'no test world can be made from the named test world (a row its column can never hold)',
    'autopilot_window': "the spend is over what is left of the autopilot window's one budget",
    'fixing_budget_used': "what is left of the build card's testing budget cannot run the cases: the designer's own fixing is over",
    'autopilot_window_closed': 'the autopilot window is closed for another reason than its budget (rounds, a pass, a stop)',
    'cap_too_small': 'the self-test cap cannot give each case one full run',
    'no_test_set': 'the workspace has no approved test set that can be named exactly',
    'set_unavailable': 'the test set named cannot be read as it was approved: no such set, or a question of it was taken out or changed since',
    'no_test_world': 'the workspace has no approved test world that can be named exactly',
    'tools_unreadable': "the built agent's tools could not be read",
    'policy_refused': 'the policy does not simply allow the self-test',
    'build_approval_changed': 'the build approval changed before the commit',
    'guard_refused': "another guard of the admission refused the call (its own sentence names it)",
    'weekly_cap_currency': "the weekly check's cap is not in the build card's currency",   
    'weekly_already_ran': "the weekly check of this week already ran (another run asked for it again)",   
    'switched_off': 'the weekly check was switched off while its start was admitted',   
    # the drafts and publications (stage_quality_*, approve_quality_*, publish_quality_change, transition_quality_case)
    'revision_mismatch': "the draft revision the call names is not the draft's current one",
    'no_sample_world': 'sample_world was named on a deployment that has no made-up world to stage',
    'blank_in_question': 'a test question holds a blank such as [item] where a person would type a real value',
    'draft_mismatch': 'the publication names another content than the stored draft',
    'approval_unavailable': 'no approval the publication could be published under',
    'already_published': 'a version was already published under this build approval',
    'change_before_first': "a change before the build's first version",
    'removes_on_first_set': "removes in a build's first set, which keeps every case",
    'removes_unknown': 'removes names something that is not a case of the current set',
    'removes_ambiguous': 'removes names a question that matches several cases',
    'removes_twice': 'removes names the same case twice',
    'removes_and_kept': 'a case both kept in cases and named in removes',
    'removes_need_card': "a draft that names removes published without the client's change card",
    'change_unkept': "a change that cannot hold every current case it does not name",
    'change_drops_cases': 'a change that would drop current cases it does not name',
    'set_changed_after_card': "the test set changed after the client's card was shown",
    'case_changed_after_card': "the case changed after the client's card was shown",
    'case_retired': 'a case of the draft was retired or quarantined by the client',
    'relabelled_real_data': 'a copy of data the platform recorded as real, staged with weaker marks',
    'grounded_missing': 'a question case written without grounded, which says whether its material answers it',
    # The platform's cases from the client's own words are never the brain's to write, remove or leave out
    'client_request_platform_only': "a case staged with the platform's own source client_request",
    'client_request_kept': "removes names a case the platform wrote from the client's own words",
    'client_request_room': "a set too full to hold the platform's cases from the client's own words",
    # The case of an answer the client raised for review, with the right answer, is the host's own
    'raised_platform_only': "a case for an answer the client raised for review, which only the platform makes",
    # Not a tool refusal: the judge starter's code for a case of recorded real data in a test world the client has not
    # approved on its card (`hosts/test_world.REAL_DATA_REFUSED`); the case is left unjudged and the report says so
    'real_data_world_not_approved': 'the client has not approved this test world for real data',
    # Not a tool refusal: the self-test's target host refused the build (`SpecRejected` in the test world), so no case of that
    # build can run; its cases end invalid and final, and the drive is never retried (hosts/quality_evidence.CANNOT_BUILD_LINE)
    'world_cannot_build': 'the test world cannot build the agent, so no case of that build can run',
    # a lock wait that ran out in a quality tool's one unit (`service.busy_refusal`): nothing was written
    'busy': 'a lock wait ran out before anything was written',
    # Not a quality refusal, kept in this one list of stable codes: a named query (propose_named_query, try_named_query) on a
    # connection the client has not marked "This database belongs only to this client" (`hosts/brain_named_queries.NOT_DEDICATED_CODE`);
    # only the client lifts it, on the database card
    'not_dedicated': 'the database connection is not marked as belonging only to this client; only the client can mark it',
}


def refusal_result(refused):
    """What a quality tool answers for `refused` (a QualityRefused): `{"error": <its sentence>, "code": <its code>}` when it names
    a registered code, else its sentence alone, as before."""
    code = getattr(refused, 'code', None)
    if code not in REFUSAL_CODES:
        return str(refused)
    return {'error': str(refused), 'code': code}
