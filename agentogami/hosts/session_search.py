"""04.69 / design 4.4/7.3/8.1: host-owned canonical recall reader.

No new message writer or index. The SQL selects bounded candidates; the existing
workspace verifier grants authority. Client deps receive only one read callback.
"""

import asyncio
import hashlib
import re

from pydantic_ai.messages import ToolCallPart
from sqlalchemy import select, text

from agentogami.contracts import GuardViolation, PrincipalKind, RunFence
from brain import records
from brain.note_destination import _MODELS, _PATHS
from brain.session_search_destination import _BoundSessionSearch, SessionSearchInput
from brain.ext.workspace import _canonical_json
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.receipt import receipt_parts
from agentogami.kernel.dispatch.tool_context import _ClientDepsBinding, bind_client_deps
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.compatibility import require_contract_origin
from agentogami.kernel.runtime.lifecycle import _readable
from agentogami.kernel.runtime.workspace_reads import verified_workspace
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope


# Ported from hermes-agent@0a374d167 tools/session_search_tool.py:_discover,
# _hydrate_hit, _shape_message and _format_timestamp (with changes): Postgres
# simple FTS, strict principal/workspace provenance, text-only excerpts and ISO
# dates. No SQLite/profile fallback, lineage hydration or raw tool-result reads.
# 1,200 chars is Hermes's discovery bookend cap. SQL limits precede hydration.
# The simple/websearch query follows capabilities/knowledge/store.py:hybrid_search.
_SCAN_LIMIT = 300  # Hermes tools/session_search_tool.py:_DISCOVER_SCAN_LIMIT.
_SEARCH = text("""
    SELECT m.run_id, m.session_id, m.idx, m.payload, m.sdk_version, m.created_at AS date,
           p->>'part_kind' AS part_kind, p->>'tool_call_id' AS call_id,
           left(ts_headline('simple', searchable.content, websearch_to_tsquery('simple', :query),
                'StartSel="",StopSel="",MaxWords=60,MinWords=15,MaxFragments=1'), 1200) AS excerpt
    FROM messages m JOIN runs r ON r.run_id = m.run_id
    CROSS JOIN LATERAL jsonb_array_elements(m.payload->'parts') p
    CROSS JOIN LATERAL (SELECT CASE
        WHEN p->>'part_kind' IN ('user-prompt', 'text') AND jsonb_typeof(p->'content') = 'string'
            THEN p->>'content'
        WHEN p->>'part_kind' = 'tool-call' AND p->>'tool_name' IN ('design_decision', 'write_adr')
            THEN p->>'args' END AS content) searchable
    WHERE m.client_id = :client AND m.tenant_id = :tenant
      AND r.client_id = :client AND r.tenant_id = :tenant
      AND r.principal->>'subject_id' = :subject AND r.principal->>'kind' = :kind
      AND r.parent_run_id IS NULL AND r.root_run_id = r.run_id
      AND r.status = 'completed' AND m.session_id = r.session_id
      AND NOT EXISTS (SELECT 1 FROM erased_runs x WHERE x.client_id = r.client_id
          AND x.tenant_id = r.tenant_id AND x.run_id = r.run_id)
      AND m.session_id <> :current_session AND r.session_id NOT LIKE 'trial:%'
      AND EXISTS (SELECT 1 FROM outbox_events e
          WHERE e.run_id = r.run_id AND e.client_id = :client AND e.tenant_id = :tenant
            AND e.type = 'run.admitted' AND e.payload->'workspace'->>'workspace_id' = :workspace)
      AND to_tsvector('simple', searchable.content) @@ websearch_to_tsquery('simple', :query)
    ORDER BY ts_rank_cd(to_tsvector('simple', searchable.content), websearch_to_tsquery('simple', :query)) DESC,
             m.created_at DESC, m.run_id, m.idx
    LIMIT :scan_limit
""")
_HISTORY = text("""
    SELECT m.run_id, m.session_id, m.idx, m.payload, m.sdk_version
    FROM messages m JOIN runs r ON r.run_id = m.run_id
    WHERE m.client_id = :client AND m.tenant_id = :tenant
      AND r.client_id = :client AND r.tenant_id = :tenant
      AND r.principal->>'subject_id' = :subject AND r.principal->>'kind' = :kind
      AND r.parent_run_id IS NULL AND r.root_run_id = r.run_id
      AND r.status = 'completed' AND m.session_id = r.session_id
      AND NOT EXISTS (SELECT 1 FROM erased_runs x WHERE x.client_id = r.client_id
          AND x.tenant_id = r.tenant_id AND x.run_id = r.run_id)
      AND m.session_id <> :current_session AND m.session_id = :source_session AND r.session_id NOT LIKE 'trial:%' 
      AND EXISTS (SELECT 1 FROM outbox_events e
          WHERE e.run_id = r.run_id AND e.client_id = :client AND e.tenant_id = :tenant
            AND e.type = 'run.admitted' AND e.payload->'workspace'->>'workspace_id' = :workspace)
    ORDER BY r.created_at, r.run_id, m.idx LIMIT :history_limit
""")
_EXCERPT = text("""
    SELECT left(ts_headline('simple', :content, websearch_to_tsquery('simple', :query),
        'StartSel="",StopSel="",MaxWords=60,MinWords=15,MaxFragments=1'), 1200)
    WHERE to_tsvector('simple', :content) @@ websearch_to_tsquery('simple', :query)
""")


class SessionSearchHost:
    def __init__(self, products, *, units, fence, authority, clock):
        self.products, self.units, self.fence = products, units, fence
        self.authority, self.clock = authority, clock

    def client_binding(self, original):
        async def bind(identity):
            action = authorized_action()
            if action is None or action.prepared.tool != "search_sessions":
                return await bind_client_deps(original, identity)
            async def search(args):
                return await self.search(identity, args)
            return _BoundSessionSearch(search)

        def refuse(identity):
            raise GuardViolation("session search requires authenticated dispatch")

        return _ClientDepsBinding(refuse, _bind_async=bind,
            _volatile=original._volatile if isinstance(original, _ClientDepsBinding) else None)

    async def _member(self, identity):
        principal = identity.principal
        current = await self.authority.current(principal.client_id, principal.tenant_id, principal.subject_id)
        if (current is None or current.principal != principal or principal.kind is not PrincipalKind.USER
                or "tools.read" not in current.principal.scopes):
            raise GuardViolation("session search authority changed")

    async def _workspace(self, identity):
        principal = identity.principal
        async with self.units(scope_of(principal)) as uow:
            run = await self.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
            if (run.principal != principal or run.session_id != identity.session_id
                    or run.root_run_id != identity.root_run_id or run.parent_run_id != identity.parent_run_id
                    or "search_sessions" not in run.scope.allowed_tools):
                raise GuardViolation("session search run changed")
            self._live(run)
            workspace = await verified_workspace(uow, run)
            # The fence holds ownership/generation stable until this transaction
            # ends, but wall time keeps advancing during provenance SQL.
        self._live(run)
        if workspace is None:
            raise GuardViolation("session search requires workspace provenance")
        return workspace

    def _live(self, run):
        now = self.clock()
        active = run.active_time_s + (0 if run.active_since is None else (now - run.active_since).total_seconds())
        if (now >= run.deadline or active >= run.scope.limits.active_time_s
                or run.lease_expires_at is None or now >= run.lease_expires_at):
            raise GuardViolation("session search run expired")

    async def _guard(self, identity):
        await self._member(identity)
        workspace = await self._workspace(identity)
        await asyncio.to_thread(self.products.owned, identity.principal, workspace.workspace_id)
        # The filesystem await can consume the lease/deadline or allow current
        # membership to change. Re-fence after it, before SQL or delivery.
        await self._member(identity)
        if await self._workspace(identity) != workspace:
            raise GuardViolation("session search workspace changed")
        return workspace

    async def _source(self, uow, run_id, principal, workspace):
        run = await uow.runs.get(run_id)
        require_contract_origin(run.contracts_version)
        if ((run.principal.client_id, run.principal.tenant_id, run.principal.subject_id, run.principal.kind)
                != (principal.client_id, principal.tenant_id, principal.subject_id, principal.kind)
                or await verified_workspace(uow, run) != workspace):
            raise GuardViolation("session search source provenance changed")

    @staticmethod
    def _written(call, part, operation, workspace):
        """Plain acknowledgements only authorize recall with an exact durable WRITE receipt.

        Past notes may since have been appended/replaced: the successful operation
        records history, and grants no authority over the current canvas.
        """
        try:
            if operation is None or (operation["status"], operation["effect"], operation["tool_version"],
                    operation["tool"], operation["resource_key"]) != (
                    "succeeded", "write_idempotent", "1", call.tool_name,
                    f"brain:workspace:{workspace.workspace_id}:{_PATHS[call.tool_name]}"):
                return None
            args = records._call_args(call)
            if args != operation["args"] or operation["receipt"] is None:
                return None
            content = _MODELS[call.tool_name].model_validate(args).model_dump()
            destination, result = receipt_parts(operation["receipt"])
            if not isinstance(destination, dict) or set(destination) != {
                    "operation_key", "request", "path", "content_hash", "model_result", "checksum"}:
                return None
            request = "sha256:" + hashlib.sha256(_canonical_json([
                [call.tool_name, "1", operation["resource_key"]], args, operation["preconditions"]
            ]).encode("utf-8")).hexdigest()
            checksum = hashlib.sha256(_canonical_json({key: value for key, value in destination.items()
                if key != "checksum"}).encode("utf-8")).hexdigest()
            if (not operation["idempotency_key"] or destination["operation_key"] != operation["idempotency_key"]
                    or destination["request"] != request or destination["checksum"] != checksum
                    or destination["path"] != _PATHS[call.tool_name]
                    or not isinstance(destination["content_hash"], str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", destination["content_hash"])
                    or part.content != result or result != destination["model_result"]):
                return None
            return records._json(content)
        except (ValueError, TypeError, KeyError, RecursionError):
            return None

    async def _records(self, uow, params, principal, workspace):
        rows = (await uow.session.execute(_HISTORY, {**params, "history_limit": _SCAN_LIMIT + 1})).all()
        if len(rows) > _SCAN_LIMIT:
            # Never validate a partial fold that lost its earlier calls/needs/IDs.
            raise GuardViolation("session search record history exceeds the bounded scan")
        decoded = _readable(rows)
        for run_id in dict.fromkeys(row.run_id for row in rows):
            await self._source(uow, run_id, principal, workspace)
        projected = {}
        for call, state in records._record_states(decoded):
            if call.tool_name in {"design_decision", "write_adr"}:
                projected[id(call)] = state.decisions[-1] if call.tool_name == "design_decision" else state.adrs[-1]
        operations = tables.operations
        # Only selected, scoped canonical runs participate; the extra row detects
        # overflow rather than dropping a successful pair before validation.
        written = (await uow.session.execute(select(operations).where(
            *in_scope(operations, uow.scope), operations.c.run_id.in_({row.run_id for row in rows}),
            operations.c.tool.in_({"design_decision", "write_adr"}),
        ).limit(_SCAN_LIMIT + 1))).mappings().all()
        if len(written) > _SCAN_LIMIT:
            raise GuardViolation("session search note history exceeds the bounded scan")
        by_call = {(op["run_id"], op["tool_call_id"]): op for op in written}
        origins = {id(part): row for row, message in zip(rows, decoded) for part in message.parts
            if isinstance(part, ToolCallPart)}
        calls = {id(part): part for message in decoded for part in message.parts if isinstance(part, ToolCallPart)}
        for call, part in records._paired_calls(decoded):
            if call.tool_name in {"design_decision", "write_adr"}:
                origin = origins[id(call)]
                value = self._written(call, part, by_call.get((origin.run_id, call.tool_call_id)), workspace)
                if value is not None:
                    projected[id(call)] = value
        return {(origins[key].run_id, origins[key].idx, calls[key].tool_call_id): value
            for key, value in projected.items()}

    async def search(self, identity, args):
        # Bound again here: a retained callback never makes its arguments trusted.
        args = SessionSearchInput.model_validate(args)
        workspace = await self._guard(identity)
        principal = identity.principal
        async with self.units(scope_of(principal)) as uow:
            params = {"query": args.query, "scan_limit": _SCAN_LIMIT,
                "client": principal.client_id, "tenant": principal.tenant_id, "subject": principal.subject_id,
                "kind": principal.kind.value, "current_session": identity.session_id,
                "workspace": workspace.workspace_id}
            rows = (await uow.session.execute(_SEARCH, params)).mappings().all()
            # A held-out raised answer of a Try & runs chat is never shown to the brain, here either
            from agentogami.capabilities.quality.feedback_rows import held_out_runs
            held = await held_out_runs(uow.session, principal.client_id, principal.tenant_id, [row["run_id"] for row in rows])
            rows = [row for row in rows if row["run_id"] not in held]
            results, projections = [], {}
            for row in rows:
                _readable([row])  # Existing codec guard; never reinterpret unreadable stored history.
                await self._source(uow, row["run_id"], principal, workspace)
                excerpt = row["excerpt"]
                if row["part_kind"] == "tool-call":
                    if row["session_id"] not in projections:
                        projections[row["session_id"]] = await self._records(uow,
                            {**params, "source_session": row["session_id"]}, principal, workspace)
                    content = projections[row["session_id"]].get((row["run_id"], row["idx"], row["call_id"]))
                    if content is None:
                        continue
                    excerpt = (await uow.session.execute(_EXCERPT, {"query": args.query, "content": content})).scalar()
                    if excerpt is None:
                        continue
                results.append({"session_id": row["session_id"], "date": row["date"].isoformat(),
                    "excerpt": excerpt, "untrusted": True})
                if len(results) == args.limit:
                    break
        if await self._guard(identity) != workspace:
            raise GuardViolation("session search workspace changed")
        return results
