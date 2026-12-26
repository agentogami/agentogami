"""P86 (golden G3 run 1, 26 cases over a 250 KB library): what a self-test of N cases needs, against the cap the build card carries.

The evaluator gives every case run an even share of the self-test cap, for two runs of each case (a rerun):
`share = cap // (2 x cases)` (`quality_evaluation._effective_limits`, P17). At the default USD 1.00 and 26 cases a case run may
spend USD 0.0192. Sixteen case runs of the three 26-case self-tests stopped between USD 0.0196 and 0.0252 with `LimitReached:
budget` (the same seven cases each time, 7 of 26 with no result, the report not eligible), though the whole cap was not spent
(USD 0.92 of 1.00): the cap was sized for fewer cases than the set had, and nothing told the brain or the client.

Two measured figures (REFERENCE-PARAMETERS, OBSERVED), both the most any one case run (the built agent's answer, apart from the
judge) cost in a recorded self-test, in micro-USD, from the app log's settled attempts:

- `CASE_RUN_COST_LIGHT` 22,224: golden shop G6 run 2, 7 self-tests of 17 cases over 23 pages, 119 case runs (mean 5,330).
- `CASE_RUN_COST_HEAVY` 30,371: golden G3 run 1, 9 documents (250 KB), the four evaluations, 78 finished case runs (mean
  11,206). A lower bound of the heaviest case run, not its measure: only evaluation 1 (17 cases) gave a case run a share that
  large (29,411) and finished all of them, so none could cost more than the share allowed; the three 26-case ones gave 19,230
  and stopped 16 case runs between 19,572 and 25,196.

The card's cap is sized for the heavy figure, the refusal fires below the light one: a cap that gives a case run less than the
cheapest agent measured needs only ends with cases that have no result. Between them nothing is refused, so a typical 17-case set
under USD 1.00 (share 29,411) starts as it did in both runs.

W2 review (MINOR d): the judge's runs are the cap's other part, and every confirmation trial has its own. The card's cap counts
`JUDGE_RUN_COST` beside the heavy case run for every run it is sized for (a share, the refusal and a named cap are unchanged).

A rule case runs REPEATS times (`trials.repeated_case`), so everything here that counts from cases counts RUNS: `repeated`
is how many of the cases are rule cases, a case run's share is the cap over two runs of each planned run (`case_runs`), the card's
cap counts REPEATS x RERUNS runs for a rule case (no majority to confirm), and a measured retest floor divides a report's cost by the
runs it had (`report_runs`). `repeated=0` is every count as before .
"""
from __future__ import annotations

from sqlalchemy import func, select

from agentogami.capabilities.quality.evaluation import REPEATS, TRIALS
from agentogami.capabilities.quality.client_requests import FIRST_CASES
from agentogami.capabilities.quality.models import MAX_SET_CASES

LIST_FACTOR = 8   # Spend counts at the provider's list price; the observed figures below were measured at gateway rates, largest bucket ratio 8
CASE_RUN_COST_LIGHT = 22_224 * LIST_FACTOR
CASE_RUN_COST_HEAVY = 30_371 * LIST_FACTOR
# W2 review MINOR (d): the judge's cost of one run the cap is sized for, in micro-USD. DERIVED from two OBSERVED rows of
# docs/REFERENCE-PARAMETERS.md "Self-test cap", not chosen: golden G3 run 1 cost USD 0.033 a scheduled case (17 cases) and the judge
# was 64% of the settled cost, so 33,000 x 64% = 21,120. (G6 run 2: USD 0.019 to 0.023 a case and 75%, 14,250 to 17,250: lighter.)
JUDGE_RUN_COST = 33_000 * 64 // 100 * LIST_FACTOR
RERUNS = 2   # the evaluator's `runs = 2 * cases` (P17): every case run twice, so a share is the cap over two runs of each case
# W2 (NET-NEW, docs/REFERENCE-PARAMETERS.md "Self-test cap"): the share of a set's cases the card's cap expects the judge to fail,
# each then run in up to TRIALS - 1 more trials (decided 2 of 3, capabilities/quality/trials.py). Golden reference run 8: 11 of the 87
# case results of its three evaluations were failures decided by the judge (13%), 8 of 29 in the worst one (28%); rounded up so
# the worst observed evaluation's confirmations fit. A confirmation the cap cannot hold is skipped, never the evaluation's end.
CONFIRMATION_SHARE_PERCENT = 30
_CENT = 10_000   # micro-units in one cent of the cap's currency


def case_runs(cases: int, repeated: int = 0) -> int:
    """The first runs a self-test of `cases` cases plans, `repeated` of them rule cases that run REPEATS times each."""
    return max(cases, 0) + (REPEATS - 1) * max(min(repeated, cases), 0)


def report_runs(rows) -> int:
    """The first runs a stored report's cases had: one a case, and a rule case's runs (its row's `confirmation` carries
    `repeats` and `trials`, `trials.decide`; a rule case that missed its first run has no record and ran once)."""
    runs = 0
    for row in rows or ():
        record = row.get('confirmation') if isinstance(row, dict) else None
        repeated = isinstance(record, dict) and type(record.get('repeats')) is int and type(record.get('trials')) is int
        runs += record['trials'] if repeated and record['trials'] >= 1 else 1
    return runs


def case_share(budget: int, cases: int, repeated: int = 0) -> int:
    """What one case run may spend of `budget`: the evaluator's own rule (`_effective_limits`), here its only home. W2 leaves it
    the cap over two runs of each case: the confirmation trials ride on the room `cap_for_cases` adds, so a cap a deployment
    names is refused (`shortfall`) exactly as before. a rule case is REPEATS planned runs (`case_runs`)."""
    return max(budget // (RERUNS * max(case_runs(cases, repeated), 1)), 1)


def _runs_percent() -> int:
    """The case runs the cap is sized for, per case, in hundredths: RERUNS, and TRIALS - 1 confirmation trials for
    CONFIRMATION_SHARE_PERCENT of the cases (2.6 runs a case at 30%)."""
    return RERUNS * 100 + (TRIALS - 1) * CONFIRMATION_SHARE_PERCENT


def _sized_percent(cases: int, repeated: int = 0) -> int:
    """The runs, in hundredths, the cap is sized for: `_runs_percent` a plain case, and 's REPEATS x RERUNS a rule case (its
    runs end at the first miss, so it takes no confirmation trial)."""
    repeated = max(min(repeated, cases), 0)
    return (cases - repeated) * _runs_percent() + repeated * REPEATS * RERUNS * 100


def expected_runs(cases: int, repeated: int = 0) -> int:
    """W2: the case runs one self-test of `cases` cases is sized for (at least one case), up to a whole run: the evaluator's
    totals of requests, tool calls and active time hold them (`quality_evaluation._effective_limits`). `repeated` of
    them are rule cases (`_sized_percent`)."""
    cases = max(cases, 1)
    return -(-_sized_percent(cases, repeated) // 100)


def cap_for_cases(default: dict, cases: int | None, repeated: int = 0) -> dict:
    """The card's self-test cap for a deployment that names none: `default`, or, for a set of `cases` scheduled cases (its own
    plus the platform's safety cases), the cap that gives every run the evaluator sizes for (`expected_runs`: two of each
    case and W2's confirmation trials) the heavy case figure and the judge's (`JUDGE_RUN_COST`), up to the next cent. USD only: the figures are USD, so another currency
    keeps its default. No set yet (None) keeps the default."""
    if not cases or default.get("currency") != "USD":
        return dict(default)
    needed = -(-_sized_percent(cases, repeated) * (CASE_RUN_COST_HEAVY + JUDGE_RUN_COST) // (100 * _CENT)) * _CENT
    return {**default, "amount": max(int(default["amount"]), needed)}


def weekly_cap(card: dict, counts: tuple[int, ...] | None) -> dict | None:
    """The cap the Quality tab offers for one weekly check: what ONE self-test of the approved set needs, sized as the card
    sizes it (`cap_for_cases`, without the card's default floor: a weekly run has no critic and no fixing retests), never more
    than the build card's self-test cap `card`. `counts` is `latest_set_counts(..., with_repeated=True)` (own cases, safety
    cases, rule cases); None (no approved set) is nothing to size, so nothing is offered. The figures are USD: another currency
    keeps the card's cap, as before ."""
    if counts is None:
        return None
    own, safety, *rest = counts
    sized = cap_for_cases({"amount": 0, "currency": card["currency"]}, own + safety, rest[0] if rest else 0)["amount"]
    if sized <= 0:
        return dict(card)
    return {"amount": min(sized, int(card["amount"])), "currency": card["currency"]}


# (live ra1-uc22: the first card's USD 8.00 could not start the brain's own 19-case first set, which needed USD 10.31, so the
# client was asked mid-flow to raise it): the first build card is made before any set exists, so its default must cover the first
# set the platform itself stages. docs/REFERENCE-PARAMETERS.md "Self-test cap": the brain's own cases (the upper quartile of 25
# recent live runs' sets, 4 to 32, median 12), 's up to 4 client-request cases, the 2 platform safety cases the strict mode
# schedules, and 's rule cases among them (5 of 19 in ra1, about a quarter, rounded up).
FIRST_SET_OWN_CASES = 14
FIRST_SET_CLIENT_REQUEST_CASES = FIRST_CASES   # The most the first writer request adds
FIRST_SET_SAFETY_CASES = 2
FIRST_SET_RULE_CASES = 6
FIRST_SET_CASES = FIRST_SET_OWN_CASES + FIRST_SET_CLIENT_REQUEST_CASES + FIRST_SET_SAFETY_CASES


def first_set_default(currency: str = "USD") -> dict:
    """The card's default self-test cap: `cap_for_cases` of the first set the platform stages (FIRST_SET_CASES, of them
    FIRST_SET_RULE_CASES rule cases), so an ordinary first set starts without a question to raise it."""
    return cap_for_cases({"amount": 0, "currency": currency}, FIRST_SET_CASES, FIRST_SET_RULE_CASES)


# What a self-test USUALLY costs, beside the cap (the most it can cost). docs/REFERENCE-PARAMETERS.md "Self-test cap":
# OBSERVED, the upper quartile, rounded up, of the settled spend per planned case run (`report_runs`) of 101 complete full self-tests
# (2,094 case runs, 2026-11-18 to 2026-11-23, list price) whose agent ran on claude-sonnet-4-6 and whose judge was
# claude-sonnet-4-6 or claude-haiku-5-5 (median 26,695, upper quartile 44,458 micro-USD). An estimate shown to the
# client only: the approval binds the cap; no admission, refusal or gate reads it. Another model's prices would make it wrong, so it
# is said only for the observed models, matched by exact name.
USUAL_CASE_RUN_COST = 45_000
USUAL_AGENT_MODELS = frozenset({'claude-sonnet-4-6'})
USUAL_JUDGE_MODELS = frozenset({'claude-sonnet-4-6', 'claude-haiku-5-5'})


def _model_name(ref) -> str:
    """'anthropic:claude-sonnet-4-6' -> 'claude-sonnet-4-6'; a judge pin's {'model': ...} -> its model."""
    if isinstance(ref, dict):
        return str(ref.get('model') or '')
    return str(ref or '').partition(':')[2] or str(ref or '')


def _readable_up(amount: int) -> int:
    """Up to two significant digits of the currency amount, and never below one cent (micro-units)."""
    step = max(_CENT, 10 ** max(len(str(max(amount, 1))) - 2, 0))
    return max(-(-amount // step) * step, _CENT)


def usual_cost(cases: int, repeated: int, *, agent_model, judge_model, cap: dict | None) -> dict | None:
    """{'amount', 'currency'} a self-test of `cases` cases (`repeated` rule cases) usually costs, rounded up to a figure a
    person reads, or None: another currency, an agent or judge model other than the observed ones, or not below the cap."""
    if not isinstance(cap, dict) or cap.get('currency') != 'USD' or type(cap.get('amount')) is not int:
        return None
    if _model_name(agent_model) not in USUAL_AGENT_MODELS or _model_name(judge_model) not in USUAL_JUDGE_MODELS:
        return None
    amount = _readable_up(case_runs(max(cases, 1), repeated) * USUAL_CASE_RUN_COST)
    return {'amount': amount, 'currency': 'USD'} if amount < cap['amount'] else None


def _usd(amount: int, places: int = 2) -> str:
    return f"USD {amount / 1_000_000:.{places}f}"


# A window's candidate retest is sized from what the committed build's own self-test of
# the same set really cost. docs/REFERENCE-PARAMETERS.md "Self-test cap": the margin over the measured cost of a case, and the least
# floor of a case run a measured cost can give.
RETEST_MARGIN_PERCENT = 125
RETEST_FLOOR_MIN = 5_330 * LIST_FACTOR


def retest_floor(reports, committed_ref: dict, set_sha256: str) -> int:
    """The least share of a case run (`shortfall`'s `floor`) a candidate retest of the set `set_sha256` needs, from
    `reports`: (agent_version, stored report body) pairs. The measure is the newest COMPLETE self-test of the committed build
    (`committed_ref`) on that same set: its settled spend over its scheduled cases is what one case cost there, every run, rerun,
    trial and judge request included; the floor is that cost with RETEST_MARGIN_PERCENT, over the RERUNS a case share is sized for,
    and never below RETEST_FLOOR_MIN. Nothing measured (no such self-test, the set changed, it ended early, it settled nothing, as
    scripted fakes do, or a currency other than USD) is the fixed floor `CASE_RUN_COST_LIGHT`, as before ."""
    measured = []
    for agent_version, report in reports:
        if not isinstance(report, dict) or agent_version != committed_ref or report.get('incomplete') is not False:
            continue
        pins = report.get('pins') or {}
        settled = ((report.get('usage') or {}).get('settled') or {})
        cases = report.get('cases')
        if (pins.get('set_sha256') != set_sha256 or settled.get('currency') != 'USD' or type(settled.get('amount')) is not int
                or not isinstance(cases, list)):
            continue
        measured.append((str(report.get('completed_at') or ''), settled['amount'], report_runs(cases)))   # Per run it had
    if not measured:
        return CASE_RUN_COST_LIGHT
    _, amount, runs = max(measured)
    if amount <= 0 or runs <= 0:
        return CASE_RUN_COST_LIGHT
    return max(amount // runs * RETEST_MARGIN_PERCENT // 100 // RERUNS, RETEST_FLOOR_MIN)


def runs_words(cases: int, repeated: int = 0) -> str:
    """"20 cases", or "20 cases (36 case runs: each of its 8 rule cases runs 3 times)" when rule cases repeat."""
    if repeated <= 0:
        return f"{cases} cases"
    each = 'each of its' if repeated > 1 else 'its'
    return (f"{cases} cases ({case_runs(cases, repeated)} case runs: {each} {repeated} rule case{'s' if repeated > 1 else ''} "
            f"runs {REPEATS} times)")


def shortfall(budget: int, cases: int, currency: str, default: dict | None = None, *, named: dict | None = None,
              floor: int | None = None, repeated: int = 0) -> str | None:
    """The refusal text for a self-test of `cases` cases that `budget` (the build's self-test cap) cannot finish, or None.

    It fires when the even share of a case run is below the cheapest case run measured (`CASE_RUN_COST_LIGHT`). The text names
    the numbers and the way forward the brain has. `named` is the cap the deployment itself names (`deploy.budget.self_test_cap`,
    read from the deployment, never inferred from the cap's size): then no new build card raises it, and the text says so and
    offers a smaller set. Without one the cap is the build card's, so a cap that fits is a new card (`brain.build_agent` again,
    whose card then carries it), which the client approves; the deployment is not blamed when it names none (round-13 review, 7).
    USD only. `floor` is the least share of a case run; a window's candidate retest gives the measured one
    (`retest_floor`); None (every other self-test) the fixed `CASE_RUN_COST_LIGHT`, read when called. `repeated` of the
    cases are rule cases, each REPEATS runs."""
    if currency != "USD" or cases <= 0:
        return None
    share = case_share(budget, cases, repeated)
    if share >= (CASE_RUN_COST_LIGHT if floor is None else floor):
        return None
    fits = budget // (RERUNS * CASE_RUN_COST_LIGHT)   # the most cases this cap gives every case run the cheapest figure
    # The bound is in case runs, so with rule cases the offer says how one counts
    unit = f" (a rule case counts as {REPEATS})" if repeated > 0 else ""
    head = (f"evaluation: this self-test of {runs_words(cases, repeated)} could only end with cases that have no result. The build's self-test "
            f"cap is {_usd(budget)}, which gives each case run {_usd(share, 4)} (the cap over two runs of each case), and "
            f"the cheapest case run measured cost {_usd(CASE_RUN_COST_LIGHT, 4)}, the dearest {_usd(CASE_RUN_COST_HEAVY, 4)}. ")
    if named is not None:
        return head + (f"The deployment names this cap itself (budget.self_test_cap), so no new build card raises it: tell the "
                       f"client plainly and offer a test set of at most {fits} cases{unit}.")
    wanted = cap_for_cases(default or {"amount": 0, "currency": currency}, cases, repeated)["amount"]
    # G3 run 5: the card for the same design is sized by `rebuild_cases` for this same set, so it shows this same cap, and the set and
    # the test world serve it unchanged (`quality_evaluation._current_versions`)
    return head + (f"The cap is on the client's build card, so a cap that fits is a new card: call brain.build_agent again with the "
                   f"same design and its card shows a cap of {_usd(wanted)} for these {cases} cases, which the client approves; the "
                   f"published set and test world serve that card unchanged, so then run eval_run again with them. If the new card "
                   f"still shows {_usd(budget)}, tell the client plainly and offer a test set of at most {fits} cases{unit}.")


def first_self_test_cases(*, own: int, safety: int, carried: int) -> int:
    """How many cases the first self-test of a REBUILD schedules, as the build card's cap is sized for it (C2): the brain's own cases
    (taken to be as many as the latest set held, `own`), every case carried from that set (`carried`), never more than the
    `MAX_SET_CASES` a set holds, and the platform's `safety` cases on top. The cap sized for fewer cases refuses the rebuild's first
    self-test for a shortfall and costs an extra card (round-14 review 3)."""
    return min(own + carried, MAX_SET_CASES) + safety


def rebuild_cases(*, own: int, safety: int, carried: int, same_agent: bool) -> int:
    """How many cases the build card's cap is sized for: C2's estimate of a new set (`first_self_test_cases`) for a card that changes
    the agent, and the latest set as it is (`own` + `safety`, what `shortfall` counts for it) for a card that builds the agent already
    committed (the same SpecRef, as a rebuild for the cap alone). G3 run 5: that card keeps the published set and test world
    (`quality_evaluation._current_versions`), so its self-test runs exactly that set; the refusal named USD 3.62 for its 27 cases and
    the card, sized for 48 (21 new, 21 carried, 6 safety), showed USD 6.43."""
    return own + safety if same_agent else first_self_test_cases(own=own, safety=safety, carried=carried)


async def latest_set_counts(session, client_id: str, tenant_id: str, workspace_id: str, *,
                            with_repeated: bool = False, set_version: str | None = None) -> tuple[int, ...] | None:
    """(the case count, the applicable platform safety case count) of the workspace's latest approved self-test set, or None when it
    has none, or of the approved set `set_version` when that is given. The latest is the one approved most recently, by the operation that approved it (as `build_task.current_set_pin`
    ranks them). `with_repeated` adds a third count, the rule cases among them (`trials.repeated_case`: every applicable
    safety case, and the own cases whose approved content is one), each of which runs REPEATS times."""
    from agentogami.capabilities.quality.tables import versions
    from agentogami.kernel.state.tables import operations
    # A copied set names no operation; the exact published copy of this workspace gives it the copy's time (`build_task._current_pin`'s rule).
    from agentogami.capabilities.quality.tables import workspaces
    from agentogami.hosts.agent_copy_origins import agent_copies
    joined = versions.outerjoin(operations, (operations.c.client_id == versions.c.client_id) & (operations.c.tenant_id == versions.c.tenant_id)
            & (operations.c.op_id == versions.c.op_id)).outerjoin(workspaces, (workspaces.c.client_id == versions.c.client_id)
            & (workspaces.c.tenant_id == versions.c.tenant_id) & (workspaces.c.workspace_id == versions.c.workspace_id)
            ).outerjoin(agent_copies, (agent_copies.c.client_id == versions.c.client_id) & (agent_copies.c.target_tenant_id == versions.c.tenant_id)
            & (agent_copies.c.target_workspace_id == versions.c.workspace_id) & (agent_copies.c.target_subject_id == workspaces.c.owner_subject_id)
            & (agent_copies.c.state == "published") & (agent_copies.c.quality_op_id == versions.c.op_id))
    row = (await session.execute(select(versions.c.payload).select_from(joined).where(
        versions.c.client_id == client_id, versions.c.tenant_id == tenant_id, versions.c.workspace_id == workspace_id,
        versions.c.kind == "set", versions.c.state == "approved",
        *(() if set_version is None else (versions.c.version_id == set_version,))).order_by(
        func.coalesce(operations.c.created_at, agent_copies.c.published_at).desc().nulls_last(), versions.c.version_id.desc()).limit(1))).scalar()
    if not isinstance(row, dict):
        return None
    skipped = set(row.get("not_applicable") or ())
    # The platform classes the deployment withholds are not scheduled, so the cap is sized for what runs (sized for
    # the whole pack, a route start that could not finish was admitted). The client's own withheld probes are still counted (their
    # text is not in this row): that only over-sizes the cap.
    from agentogami.capabilities.quality.safety import WITHHELD
    from agentogami.hosts.quality_evaluation import probe_mode
    if probe_mode() != "on":
        skipped |= set(WITHHELD)
    own = len(row.get("cases") or ())
    safety = sum(1 for item in row.get("safety") or () if isinstance(item, dict) and item.get("safety_class") not in skipped)
    if not with_repeated:
        return own, safety
    from agentogami.capabilities.quality.trials import repeated_case
    ids = [pin.get("version_id") for pin in row.get("cases") or () if isinstance(pin, dict)]
    payloads = (await session.execute(select(versions.c.payload).where(
        versions.c.client_id == client_id, versions.c.tenant_id == tenant_id, versions.c.workspace_id == workspace_id,
        versions.c.kind == "case", versions.c.version_id.in_(ids)))).scalars().all() if ids else ()
    rules = 0
    for payload in payloads:
        try:
            rules += repeated_case(payload)
        except ValueError:
            continue
    return own, safety, rules + safety


async def latest_set_cases(session, client_id: str, tenant_id: str, workspace_id: str) -> int | None:
    """How many cases the workspace's latest approved self-test set schedules (its own cases plus the platform safety cases
    that apply), or None when it has none."""
    counts = await latest_set_counts(session, client_id, tenant_id, workspace_id)
    return None if counts is None else counts[0] + counts[1]
