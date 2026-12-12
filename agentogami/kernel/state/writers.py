"""The single-writer map (work item 02.13; state-events.md section 4, "Single-writer map" L45-L58;
design section 8.1 L775-798: "Any component may read any table; only the listed writer writes it").

`WRITERS` tags every table on `agentogami.kernel.state.tables.metadata` with the one kernel component whose
package may write it, and the others only read. A component's package is its folder under
`agentogami/kernel/`: runtime owns the run, its segments and its messages; budget owns the scopes and the
reservations (the attempt record); events owns the outbox and its sequences; policy owns the policy
revisions, the approvals and the session grants; dispatch owns the artifact rows and the operations;
compose owns the spec snapshots. state itself writes no table: it is the layer below every writer, and
holds no business rules (design section 4.3 L318).

The map is kept in its own module because other items edit `tables.py` in parallel, and it must not
import it (the map names tables, the metadata declares them). `tests/kernel/state/test_state_single_writer.py`
holds the two checks: `test_single_writer_map_matches_design` pins this map to the spec's table and
requires a writer for every table the metadata declares, and `test_kernel_dml_only_in_writer_package`
scans `agentogami/kernel/` and fails on kernel DML on a table outside its writer's package.

Migration 0002 (item 03.01) added spec 03's `operations` (dispatch), `approvals` and `session_grants`
(policy). Their row writes live in one module each (`dispatch/operation_rows.py`, `policy/approval_rows.py`,
`policy/grant_rows.py`), and `.importlinter` (block 5, the writer map) forbids every other component to
import them, so the scan and import-linter hold the map together. Migration 0004 (04.70) adds
`history_projections` (context). A new table needs its row here in the commit that adds it to
`tables.py`, or the first test fails. Migration 0005 (04.39 / ) adds
`attachment_sources` (dispatch). Migration 0030 adds `erased_runs` (runtime) and
`artifact_write_intents` (dispatch); runtime's receipts come from `runtime/run_erasure.py` (S6.1), whose
purge is the one DELETE of `messages` that migration 0032's insert-only trigger admits. Migration 0043 adds
`budget_caps` (budget). Migration 0044 adds `google_invites` (policy). Migration 0046 adds `agent_addresses`,
`developer_keys` and `developer_key_days` (policy). Migration 0047 adds the column `budget_caps.subscribed_accounts` (budget,
`caps.set_subscribed`), the billing library's `bk_*` tables (written only by billingkit, called from a billing host plugin; outside the
kernel's metadata) and the host table `billing_agent_cursors` (the plugin's live-agent usage poller; a host's, so not in this map). Migration 0048
 adds the columns `budget_caps.per_run` and `budget_caps.task_runs_max` (budget, `caps.save_caps` only). Migration 0058
 adds `approval_rules` (policy, `policy/approval_rule_rows.py`). Migration 0065 adds `account_members` (policy,
`policy/account_members.py`).
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

# table name -> the kernel component (a package under `agentogami/kernel/`) that writes it.
WRITERS: Mapping[str, str] = MappingProxyType(
    {
        "spec_snapshots": "compose",
        "run_requests": "runtime",
        "workspace_lifecycle": "runtime",  # D263/D272 private maintenance decision
        "erased_runs": "runtime",  # D272 0030: receipts from the retirement transaction only
        "runs": "runtime",
        "run_segments": "runtime",
        "messages": "runtime",
        "message_tool_calls": "runtime",
        "budget_scopes": "budget",
        "budget_caps": "budget",  # 0043: the operator's caps, written by kernel/budget/caps.py only
        "google_invites": "policy",  # 0044: the panel's invited people, written by kernel/policy/google_invites.py only
        "account_members": "policy",  # 0065: people invited into an account, written by kernel/policy/account_members.py only
        "agent_addresses": "policy",  # 0046: a live agent's public slug, written by kernel/policy/developer_keys.py only
        "developer_keys": "policy",  # 0046: the alk_ keys (sha256 only), written by kernel/policy/developer_keys.py only
        "developer_key_days": "policy",  # 0046: the per-day request counts, written by kernel/policy/developer_keys.py only
        "reservations": "budget",
        "outbox_events": "events",
        "event_sequences": "events",
        "policy_revisions": "policy",
        "artifacts": "dispatch",
        "attachment_sources": "dispatch",
        "artifact_write_intents": "dispatch",  # D272 0030: private pending-write ownership
        "operations": "dispatch",
        "approvals": "policy",
        "session_grants": "policy",
        "approval_rules": "policy",  # 0058: the staff's approval rules, written by kernel/policy/approval_rule_rows.py only
        "history_projections": "context",
    }
)

# 04.40 / all tables in a shipped capability schema have one owner.
NAMESPACE_WRITERS: Mapping[str, str] = MappingProxyType({
    "cap_tasks": "capabilities/tasks", "cap_exec": "capabilities/exec",
    "cap_trg": "capabilities/trg", "cap_ver": "capabilities/ver",
    "cap_knowledge": "capabilities/knowledge",
    "cap_quality": "capabilities/quality",
    "cap_memory": "capabilities/memory",  # 0045: pg_store.py only
    "cap_credentials": "private-credential-custody",
})

# Host-only RPC attestations cannot borrow the capability's general DML owner.
PRIVATE_TABLE_WRITERS: Mapping[str, str] = MappingProxyType({
    'agent_copies': 'agentogami/hosts/agent_copy.py',   # 0053: the copy of a built agent; a host's private table
    'agent_copy_offers': 'agentogami/hosts/agent_copy.py',   # 0054: an offer of a copy to another person; the same writer
    'brain_skill_revisions': 'agentogami/hosts/brain_skill_store.py',   # SK-A2 0056: the brain skills the owner adds; insert-only
    'brain_skill_sets': 'agentogami/hosts/brain_skill_store.py',        # SK-A2 0056: the switched-on set per client; the same writer
    'cap_exec.rpc': 'agentogami/capabilities/exec/rpc.py',
    'webhook_triggers': 'agentogami/hosts/webhook_rows.py',     # 0059: a live agent's webhook triggers; a host's private table
    'webhook_deliveries': 'agentogami/hosts/webhook_rows.py',   # 0059: the calls that reached them; the same writer
    'handoff_contacts': 'agentogami/hosts/handoff_contacts.py',   # 0061: how a visitor handed to a person can be reached
    'answer_checkins': 'agentogami/hosts/checkins.py',   # 0062: the visitor's own "Did you get your answer?"
    'handoff_erasures': 'agentogami/hosts/handoff_contacts.py',   # 0063: the hand-off cards whose visitor was erased
    'tenant_provider_credentials': 'agentogami/hosts/tenant_providers.py',   # 0066: multi-tenant Cloud BYOK AEAD vault
    'workspace_model_defaults': 'agentogami/hosts/tenant_providers.py',   # 0066: per-tenant default models & BYOK mode
    'usage_daily_rollups': 'agentogami/hosts/usage_ledger.py',   # 0066: 4-subsystem daily token & cost rollups
    'operator_audit': 'agentogami/hosts/operator_audit.py',   # 0068: the Operator area's changes; insert-only
    'operator_model_routes': 'agentogami/hosts/operator_routes.py',   # 0070: the operator's model route per client
})
