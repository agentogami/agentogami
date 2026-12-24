"""The lock order of every control transaction (work item 02.11; state-events.md section 4 "Rules";
design section 9.1 "Lock order" and section 7.8 L758).

Inside any transaction, a writer takes row locks in this order, and never takes an earlier one after a
later one (a step that needs it must come first, or the transaction ends and a new one begins):

0. `run_requests`: the request key a start reserves (runtime's `start`, 02.30): the insert locks the key, and
   a concurrent start with the same key waits on it before it touches any run. Only a start takes it, and
   first;
   04.39 adds the namespaced conversation ownership transaction advisory lock
   immediately after request reservation and before any run row. Uploads acquire
   only their separate dedup lock before conversion, then this short ownership
   lock at publication; they never acquire a run row lock. Neither lock is taken
   by runtime checkpoints. See policy/conversation.py.
1. `runs`: the row of the run it fences, `SELECT ... FOR UPDATE` or the conditional write on its
   generation (I9); a start locks its session's nonterminal run. Runtime's `fence` (02.31) is this step, so
   it is the first lock of every fenced unit. A worker's `claim` (02.31) locks the runs it takes with
   `FOR UPDATE SKIP LOCKED`, in `(created_at, run_id)` order: a row another transaction holds is skipped,
   never waited on, so a claim waits on no lock here and closes no wait cycle. Its `run_segments` inserts
   follow, one per claimed run, under that run's lock (each key is new, and the lock serialises two claims
   of one run);
1b. `approval_rules`, the rules of the call's exact tool that match it, `FOR UPDATE` in `rule_id` order, taken by
   admission (`policy/by_rule.choose`) after the run row and the shared policy lock and before any budget row, under the
   admission's own lock timeout; the staff route's writes lock one rule row and nothing else, so neither waits on the other's
   later locks; the transaction advisory lock of one action that goes through on the client's word (`policy/by_word.choose`,
   bounded) is taken at the same place, before any rule row, and only by an admission, one per transaction;
2. `budget_scopes`: the rows it changes, in design section 9.1 order, which is `SCOPE_KIND_ORDER`
   (deployment, principal, root run, child run), and within one kind by `key` and then `period`
   (`scope_lock_key`). Sort with that key in Python, one statement per row: a database collation could
   order two keys differently on two servers, and `ORDER BY ... FOR UPDATE` does not promise the lock
   order. Two transactions that share two scope rows then always meet at the first of them, so neither
   waits for a row the other holds while holding one the other wants. A row made on its first use (a
   deployment or principal day row, 02.61) is inserted in its place in this order (`INSERT ... ON CONFLICT
   DO NOTHING`, then `SELECT ... FOR UPDATE`), never ahead of the rows before it: a transaction that meets
   another's uncommitted insert of the same row waits there, in order, as it would for the row's lock;
   An operator's caps save (`budget/caps.py`) locks its `budget_caps` row first, then today's deployment row (an
   upsert), then today's principal rows; an admission never locks `budget_caps` (it reads it, after the rows before it), so
   the save meets admissions only at the scope rows, in this order;
   The admin panel's invite and removal of a person who is also put on or taken off the paid plan do both in one unit, in
   the order `budget_caps` (the save above), then `google_invites`; nothing locks `google_invites` and then another table;
   `account_members` is policy's and never meets a run, a budget row or an event sequence. An invitation takes the account's
   transaction advisory lock (bounded), then reads and writes that account's rows; a Join takes the email's advisory lock, then
   reads the email's rows and updates one; a removal updates one row and takes no advisory lock. No unit takes both advisory locks,
   and nothing locks `account_members` and then another table;
   The developer keys are policy's and never meet a run, a budget row or an event sequence. Making a key locks its
   workspace's `agent_addresses` row (`FOR UPDATE`, so two creations cannot both pass the 50-key limit), then inserts the
   `developer_keys` row; a revocation updates one `developer_keys` row; the gateway's usage flush upserts `developer_key_days`
   rows and updates `developer_keys` rows, key by key in `key_id` order, in one unit; a workspace's retirement updates its
   `agent_addresses` row first, then locks its live `developer_keys` rows `ORDER BY key_id FOR UPDATE` (the order of the usage flush
   and of a revocation) and only then updates them in one statement; nothing locks `developer_keys` or
   `developer_key_days` and then `agent_addresses`;
   Billing. `set_subscribed` (a subscription started or ended) locks the `budget_caps` row (`FOR UPDATE`) and then the one
   principal row it moves, the order a caps save keeps; it never takes a deployment row. The billing library's `bk_*` rows are locked
   only inside billingkit's own transactions (its account row first) and never in the same transaction as any kernel row: a charge
   runs after the settlement's unit has committed (`budget/hooks.py`), and the library's subscription hooks run after its own
   transaction has ended, each then opening a unit of its own;
3. `event_sequences`: the row of each run it emits events for, always last. The unit of work flushes the
   transaction's events in `before_commit`, after the body's own writes, with
   ``UPDATE event_sequences SET last_seq = last_seq + n ... RETURNING``. The row lock is held until COMMIT,
   so seq N+1 cannot commit before seq N (state-events.md L65; design section 7.8 L758).

Reservation locks are an additional step before budget scope locks. Budget's `settle` locks its
actual-attempt receipt, then covering child-allocation receipts sorted by `attempt_id`, then scope rows
in step 2's order, then `event_sequences`. It never locks a run. Child closure (`release_child`, 04.61)
locks its child run first, then its parent-owned allocation receipt, then scope rows and event sequences.
Child allocation locks the admitting parent run, then scope rows; it inserts a fresh allocation receipt
and only observes existing receipts without locking them. Attempt admission also observes covering
allocations without locking them after taking scope locks, so neither reverses settlement's order.

Settlement runs in its own unit of work, or after everything else the unit locks; a unit never fences or
admits after settling (design section 7.2 steps 5 and 6). Likewise child closures must run bottom-up in
SEPARATE units of work (04.62), unless every run, receipt and scope lock is preplanned in order. Never
close another child after taking the first closure's budget locks: that would ask for a `runs` row
while holding scope rows, reversing step 1 before step 2 and risking a frontier deadlock (SQLSTATE 40P01).
Likewise a unit admits once or settles once (the gateway, 02.50, does), or it sorts all its keys first: two
admits in one unit across midnight, against a unit that settles a day-2 reservation and then a day-1 one,
can deadlock on the two deployment rows (each holds one day's row and asks for the other's).

`tests/kernel/state/test_state_lock_order.py::test_lock_order_no_deadlock_fence_budget_emit` takes steps
1-3 in this order on 50 concurrent transactions, and `tests/kernel/budget/test_scopes.py::
test_lock_order_no_deadlock` runs budget's own admit and settle so on 20 admissions at once. Budget (02.60
and 02.61) and events (02.20) read this module, and runtime's `start` (02.30) follows it; there is no lock
manager, because the order is the whole mechanism.

Issue #111 / the copy of a built agent to a new workspace (`hosts/agent_copy.py`; spec copy-agent section 2). The one transaction that
touches both sides, in this order: the `agent_copies` row `FOR UPDATE` (its state and attempt are re-checked); the target's `cap_knowledge.indexes`
rows, sorted by name; the target's quality root; the target's sources, chunks and jobs, its quality versions and carried report (all new rows
in a brand-new workspace); the `agent_copies` row updated; then the source unit's final lock, `require_publication` on the source (held through
the commit of the target unit); then `register_workspace` on the target, last, because its own publication check is that unit's final lock.
Across accounts (phase 2) the offer's `agent_copy_offers` row is the second lock, taken directly after the `agent_copies` row: it must still be
`accepting` for this recipient, and it becomes `accepted` in this transaction. Nothing locks an offer row and then a copy row: the paths that close an offer read its copy row without a lock
and fail that row in a transaction of its own. A workspace retirement holds the lifecycle lock and then closes the workspace's open offers with `SKIP LOCKED`, so it never waits for an offer a target unit holds.
No other writer locks an `agent_copies` row and then another table, and a retirement of the source waits at most for this short end.

SK-A2: the brain skills the owner adds (`hosts/brain_skill_store.py`). Both writers take the client's one `brain_skill_sets` row
`FOR UPDATE` FIRST, then touch `brain_skill_revisions`. A set save reads the versions (and `runs`, `spec_snapshots`) without a
lock and writes only the set row. A version save locks the set row, inserts one version row and may delete unused ones, deciding
what is unused from the set it holds locked (review round 1, finding 4: an unlocked read let a concurrent set save switch on a
version the prune was deleting). No other table is locked in either unit, so neither meets the order above.

The operator's model route (`hosts/operator_routes.py`): a save takes the client's one `operator_model_routes` row `FOR UPDATE`, writes
it and inserts one `operator_audit` row (insert-only, no lock). No other table is locked in that unit.

Pattern from hermes-agent@0a374d167 hermes_state.py:SessionDB._execute_write (L985-1000): Hermes takes
SQLite's one write lock up front (`BEGIN IMMEDIATE`) "so contention surfaces immediately", and with one
writer lock it has no order to keep. Postgres locks rows, so the same discipline is a total order over
the rows a transaction may touch (design section 9.1: "always taken as deployment → principal → root →
child, which prevents deadlocks"). reference's `org_wallet_repo.deduct_org` locks one wallet row, so it has no
order either.
"""

from __future__ import annotations

from agentogami.contracts import BudgetScopeKey, BudgetScopeKind

# The tables, in the order their rows are locked within one transaction (the rule above). `run_requests`
# (step 0) was added by 02.30, whose `start` reserves the request key before it locks the session's run.
LOCK_ORDER: tuple[str, ...] = ("run_requests", "runs", "budget_scopes", "event_sequences")

# `BudgetScopeKind` is declared in lock order (contracts.py: "the budget scopes, in lock order"), so the
# enum's own order is read, not retyped; the test pins it to design section 9.1.
SCOPE_KIND_ORDER: tuple[BudgetScopeKind, ...] = tuple(BudgetScopeKind)


def scope_lock_key(scope: BudgetScopeKey) -> tuple[int, str, str]:
    """The sort key that puts budget scope rows in lock order: ``sorted(keys, key=scope_lock_key)``."""
    return (SCOPE_KIND_ORDER.index(scope.kind), scope.key, scope.period)
