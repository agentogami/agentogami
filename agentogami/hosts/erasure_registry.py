"""What erasing a workspace removes, in one place.

Every table of the migrated schema and every file family that can hold a workspace's data is named here with the step of the
workspace retirement (`hosts/workspace_retirement.py`, `WorkspaceRetirement._steps`) whose purge removes it (`Purged`), or with
the reason it needs none (`Kept`): it holds nothing of a workspace, or it must outlive the workspace (a tombstone, a receipt,
accounting). `tests/kernel/runtime/test_erasure_registry.py` discovers the tables from the migrated schema and the file families
from the source and the Go live spool, and fails for anything not named here, and for a `Purged` step the coordinator does not run.

How a new table or file family is registered:

1. If the workspace's rows or files must go: write the purge in the table's own writer module (one writer per table, design
   §8.1), have a census if anything must be frozen or can refuse, call the purge from a step of `WorkspaceRetirement._steps`
   (a step records its receipt and runs again only when it has none: it must be replay-safe), and register `Purged(step, how)`.
2. If it holds nothing of a workspace (a deployment setting, a count), or must outlive it, register `Kept(why)`.

This module is data only: nothing imports it at run time but the test.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Purged:
    """Removed by `step` (a receipt name of `WorkspaceRetirement._steps`, `physical` or `decision`)."""

    step: str
    how: str


@dataclass(frozen=True)
class Kept:
    """Not removed by a workspace erasure, and why."""

    why: str


#: Steps that are not in `PURGE_ORDER`: the folder and blob purge after the database purges, and the hooks that run inside the
#: decide transaction itself (`on_decided`).
STEPS_OUTSIDE_PURGE_ORDER = ("physical", "decision")

_ACCOUNTING = "billing library: accounts, amounts and ids, no workspace content; usage is kept for billing (notice)"
_RUNTIME = "the workspace's runs (by their 0027 origin, design conversations `brain:<ws>` included) and their child rows"

TABLES: dict[str, Purged | Kept] = {
    # ------------------------------------------------------------------ kernel (public schema)
    "account_members": Kept("the account's team list (an address, a member id, dates), keyed by tenant like "
                            "`google_invites`, not a workspace's; removal ends a membership and the row stays as its record"),
    "agent_addresses": Kept("retired by the `developer_keys` step and kept so its slug is never reused (a slug and ids)"),
    "agent_copies": Kept("the record of a consented copy between two workspaces (ids, digests, consent hashes, counts; no "
                         "content); a copy is erased under a legal order by `agent_copy.erase_copy`"),
    "agent_copy_offers": Purged("decision", "the workspace's open offers fail in the decide transaction and the names they "
                                "carry are cleared (`agent_copy.close_offers_for_workspace`); ids and hashes stay"),
    "approval_rules": Purged("golive", "only in a served agent's own database (the platform's stays empty); that database "
                             "is the agent's Compose volume, removed by the `golive` step"),
    "approvals": Purged("policy", "the approvals of the workspace's runs, `rule:<id>` ones and hand-off cards "
                        "included; a served agent's own approvals go with its database (`golive`)"),
    "artifact_write_intents": Purged("dispatch", "the intents of the workspace's operations"),
    "artifacts": Purged("dispatch", "the artifacts of the workspace's operations; their blobs by `physical`"),
    "attachment_sources": Purged("dispatch", "the uploads of the workspace's conversations"),
    "billing_agent_cursors": Kept(_ACCOUNTING),
    **{name: Kept(_ACCOUNTING) for name in (
        "bk_accounts", "bk_affiliates", "bk_campaigns", "bk_commissions", "bk_grants", "bk_holds", "bk_ledger", "bk_payouts",
        "bk_referrals", "bk_settings", "bk_subscriptions", "bk_usage", "bk_webhook_events")},
    "brain_skill_revisions": Kept("the deployment's brain playbooks, written by the platform's admins; no workspace key"),
    "brain_skill_sets": Kept("the deployment's brain playbook pins, written by the platform's admins; no workspace key"),
    "budget_caps": Kept("the deployment's spending caps per tenant (amounts); no workspace key"),
    "budget_scopes": Purged("budget", "the budget rows of the workspace's runs"),
    "developer_key_days": Kept("daily request counts of a key, kept with the revoked key (counts only)"),
    "developer_keys": Kept("revoked by the `developer_keys` step and kept listed (a hash and a label, no secret)"),
    "erased_runs": Kept("the runtime receipts of the erased runs (ids and digests): they fence every reader and replay"),
    "event_sequences": Purged("events", "the sequences of the workspace's runs"),
    "google_invites": Kept("the tenant's list of invited Google accounts (people admin), not a workspace's"),
    "handoff_contacts": Purged("golive", "the contact a visitor left for a hand-off, only in a served agent's own database "
                               "(the platform's stays empty: its doors are the served agents'); that database is the agent's Compose "
                               "volume, removed by the `golive` step; an end user's own erasure is `agentogami memory forget`"),
    "handoff_erasures": Purged("golive", "the hand-off cards whose visitor an end user's erasure removed (card ids only), "
                               "only in a served agent's own database; that database is the agent's Compose volume, removed by "
                               "the `golive` step"),
    "answer_checkins": Purged("golive", "a visitor's Yes or No on an answer (no text, no identity), only in a served "
                              "agent's own database; that database is the agent's Compose volume, removed by the `golive` step"),
    "history_projections": Purged("context", "the history projections of the workspace's runs"),
    "home_generations": Kept("a person's Home conversation generation (a number per subject), not a workspace's"),
    "message_tool_calls": Purged("runtime", _RUNTIME),
    "messages": Purged("runtime", _RUNTIME),
    "operations": Purged("dispatch", "the operations of the workspace's runs, after tasks, triggers and exec"),
    "operator_model_routes": Kept("the deployment operator's model route (model names and revisions); no workspace key"),
    "outbox_events": Purged("events", "the events of the workspace's runs"),
    "operator_audit": Kept("the deployment operator's list of changes (provider key references and hints, route revisions); "
                           "no workspace key"),
    "policy_revisions": Kept("the deployment's trusted policy (client-wide; a designed spec's policy must equal it)"),
    "reservations": Purged("budget", "the reservations of the workspace's runs"),
    "run_requests": Kept("never deleted: a replayed request key meets a receipted run, not a new run (key digests only)"),
    "run_segments": Purged("runtime", _RUNTIME),
    "runs": Purged("runtime", _RUNTIME),
    "session_grants": Purged("policy", "the grants the workspace's approvals issued"),
    "spec_snapshots": Kept("OPEN, a client-wide row keyed by the spec's hash (state-events.md, client-wide rows); the "
                           "same hash may be the deployment's own spec or another workspace's identical one, so no reference census "
                           "proves it is the workspace's alone yet. Holds the designed agent's spec text: follow-up"),
    "tenant_provider_credentials": Kept("the tenant's own provider keys (encrypted, a key suffix, probe results), keyed by tenant, "
                                        "not a workspace's; the owner removes them on Models & Providers"),
    "usage_daily_rollups": Kept("daily usage counts per workspace id (tokens, attempts, credits, an estimated cost, model ids; "
                                "no content), kept for usage and billing like `bk_usage`"),
    "webhook_deliveries": Purged("webhooks", "the deliveries of the workspace's triggers (`webhook_rows.purge_workspace`)"),
    "webhook_triggers": Purged("webhooks", "the workspace's triggers and the signing secret sealed in each row "
                               "(`webhook_rows.purge_workspace`)"),
    "workspace_model_defaults": Kept("the tenant's default models and billing mode (model ids, flags), keyed by tenant despite its "
                                     "name; no workspace key"),
    "workspace_lifecycle": Kept("the retirement's own record (state, the frozen manifest of ids and blob names, receipts of "
                                "counts): it is what answers `erased`"),
    # ------------------------------------------------------------------ capability namespaces
    "cap_credentials.invites": Purged("credentials", "the owner's links for the credential refs only this workspace names"),
    "cap_credentials.sealed": Purged("credentials", "the owner's sealed cards only this workspace names, `smtp` "
                                     "included; a card another workspace names is kept and listed"),
    "cap_exec.journal": Purged("exec", "the sandbox executions of the workspace's runs"),
    "cap_exec.pr_phases": Purged("exec", "the PR journal of the workspace's operations"),
    "cap_exec.rpc": Purged("exec", "the code-bridge requests of the workspace's runs"),
    "cap_knowledge.chunks": Purged("knowledge", "the chunks of the workspace's sources"),
    "cap_knowledge.indexes": Kept("an index definition (name, model, dimensions) shared by the tenant's sources; no content"),
    "cap_knowledge.ingest_results": Purged("knowledge", "the ingest results of the workspace's sources"),
    "cap_knowledge.ocr_jobs": Purged("knowledge", "deleted with their source (fk_knowledge_ocr_jobs_source ON DELETE "
                                     "CASCADE)"),
    "cap_knowledge.sources": Purged("knowledge", "the workspace's sources (`workspace_id`)"),
    "cap_memory.files": Purged("memory", "the try-out memory of the workspace's designed agent"),
    "cap_memory.receipts": Purged("memory", "the receipts of the try-out memory of the workspace's designed agent "
                                  "(`pg_store.erase_workspace_rows`)"),
    "cap_memory.session_indexes": Purged("memory", "the conversation snapshots of the try-out memory of the workspace's "
                                        "designed agent (`pg_store.erase_workspace_rows`)"),
    **{f"cap_quality.{name}": Purged("quality", "the quality store's `purge_payloads` (worlds dropped first)") for name in (
        "build_tasks", "candidates", "drafts", "evaluation_attempt_states", "evaluation_attempts", "evaluation_jobs",
        "evaluation_reports", "source_captures", "versions", "worlds")},
    "cap_quality.feedback": Purged("quality", "05.55: the feedback custodian, inside the quality step and before the payloads"),
    "cap_quality.feedback_settings": Purged("quality", "the workspace's own switch (`workspace:<ws>`) goes with its "
                                            "feedback; the deployment's switch stays"),
    "cap_quality.workspaces": Kept("the quality root of the workspace, tombstoned `deleted` by the quality step (ids and a "
                                   "revision): a late writer meets it and refuses"),
    **{f"cap_tasks.{name}": Purged("tasks", "the workspace's tasks and their children") for name in (
        "automatic_resumes", "files", "links", "mutation_receipts", "starts", "tasks", "todos", "workspaces")},
    "cap_trg.occurrences": Purged("triggers", "the occurrences of the workspace's schedules"),
    "cap_trg.receipts": Purged("triggers", "the receipts of the workspace's schedules"),
    "cap_trg.schedules": Purged("triggers", "the schedules the workspace's operations created"),
    "cap_ver.results": Purged("tasks", "the verification results of the workspace's tasks"),
}

FILES: dict[str, Purged | Kept] = {
    # ------------------------------------------------------------------ the products root
    "workspace folder": Purged("physical", "`<root>/<owner>/<ws>/` is emptied but for its `.writer.lock`: notes, specs, status, "
                               "events, exports, the dry-run receipts `project/trials.json`, the attempts log "
                               "`project/attempts.json` and anything else a feature writes inside it"),
    ".platform/workspace-ids": Kept("the id reservation and the permanent retirement marker (ids and the owner's binding): the id "
                                    "is never reused and every late writer meets the marker"),
    ".platform/memory": Kept("the brain's memory of a person (`user/<digest>`) or tenant (`tenant/<digest>`), shared by all "
                             "their workspaces: a person's data, not one workspace's"),
    ".platform/copy-staging": Kept("transient: a copy attempt's staged tree, published into the target workspace's folder or "
                                   "discarded by `agent_copy` (and by the next attempt)"),
    ".platform/brain-skill-root": Kept("the built-in playbooks, keyed by their own paths and pins; no client data"),
    ".platform/research": Kept("the research pack the owner copies in (platform knowledge, no client data)"),
    ".platform/enhancements.sqlite3": Kept("generic gaps and counts only: no workspace id, no client text (brain/ext/enhancements)"),
    ".platform/email-relay": Purged("live_mail", "the platform's relay ledger of a Go live agent's sends (`<ws>/<key>.json`: "
                                    "outcomes and message ids, no text): `email_platform.erase_workspace_ledger`"),
    ".platform/live-notices": Purged("live_mail", "the staff-notice setting and record of a live agent (`<ws>.setting.json`, "
                                     "`<ws>.record.json`): `Notices.erase`"),
    ".platform/usage.sqlite3": Kept("usage intents (run refs, account ids, amounts), kept for billing (notice)"),
    # ------------------------------------------------------------------ the Go live spool, the deployer and the download builder
    "spool:gl-": Purged("golive", "a workspace's serve and stop requests, their exports (`.zip`) and sealed values in `requests/`, "
                        "`requests/done/` and `requests/refused/`: deleted by the deployer's erase"),
    "spool:cv-": Kept("05.58: a conversation read's request and result live at most `RESULT_TTL_S` (60 s): the deployer deletes "
                      "a result once read and sweeps the rest"),
    "spool:dl-": Purged("golive", "a workspace's download builds (requests, exports, states): deleted by the builder's erase"),
    "spool:er-": Kept("the erase request is removed by the app once answered; each answer (`state/er-*.<by>.json`) "
                      "holds the workspace id and counts only"),
    "spool:state/<workspace>.json": Purged("golive", "the deployer's state of the workspace: deleted by its erase"),
    "spool:state/<workspace>.route.json": Purged("golive", "the route record of the serving version: deleted by the "
                                                 "deployer's erase (and by every stop)"),
    "golive:<home>/<workspace>/": Purged("golive", "the agent's folder (agent.json, unpacked versions with their knowledge files, "
                                         "secrets, env files) and its route: removed by the deployer's erase"),
    "golive:volumes": Purged("golive", "the agent's Compose volumes, its own database among them (conversations, approvals, "
                             "approval_rules, memory, knowledge): `docker compose down -v`, then verified gone by label"),
    "downloads:<downloads>/<workspace>/": Purged("golive", "the workspace's built downloads: removed by the builder's erase"),
}

#: Modules that hand the `.platform` folder itself to a store, and the families that store writes there.
PLATFORM_DIR_USERS: dict[str, tuple[str, ...]] = {
    "agentogami/hosts/buildspec_destination.py": (".platform/enhancements.sqlite3", ".platform/research"),
    "agentogami/testing/brain_pending_ports.py": (".platform/enhancements.sqlite3",),
    "clients/brain/src/brain/ext/research.py": (".platform/research",),
    "clients/brain/src/brain/ext/workspace.py": (".platform/usage.sqlite3", ".platform/enhancements.sqlite3",
                                                 ".platform/research"),
    "clients/brain/src/brain/hosted_spec.py": (".platform/enhancements.sqlite3", ".platform/research"),
    "clients/brain/src/brain/kernel.py": (".platform/research", ".platform/enhancements.sqlite3"),
    "clients/brain/src/brain/proposal.py": (".platform/research",),
}

__all__ = ["FILES", "Kept", "PLATFORM_DIR_USERS", "Purged", "STEPS_OUTSIDE_PURGE_ORDER", "TABLES"]
